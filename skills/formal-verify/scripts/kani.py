#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run the pinned Kani and validate its versioned discovery and result records."""

from __future__ import annotations

import signal

if __name__ == "__main__":
    # Python's SIGINT handler raises KeyboardInterrupt, which prints a traceback when it arrives during the imports.
    # Until runner.run installs its own handlers, the default action ends the process by the signal instead.
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signal.signal(signal.SIGINT, signal.SIG_DFL)

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

sys.dont_write_bytecode = True
import kani_swaps
import processes
import runner
import storage

STATUSES = {
    "Success",
    "Failure",
    "Unreachable",
    "Undetermined",
    "Satisfied",
    "Unsatisfiable",
}
# Statuses that pass and statuses that refute the property, by check category; any other is inconclusive.
# A failed unwinding check, for a loop or a recursion, means Kani stopped unrolling, not that the property fails.
# Each category gives the reason its verdict names: a recursion can have no bound at all.
BOUNDS = {
    "unwind": "bound too low",
    "recursion": "recursion did not end within the bound, as when a stub calls the function it replaces",
}
OUTCOMES = {
    "cover": ({"Satisfied"}, {"Unsatisfiable", "Unreachable"}),
    **{bound: ({"Success", "Unreachable"}, set()) for bound in BOUNDS},
    # Kani fails this check when the code reaches something that Kani cannot model.
    "unsupported_construct": ({"Success", "Unreachable"}, set()),
}
PROPERTY_OUTCOMES = ({"Success", "Unreachable"}, {"Failure"})
# Kani fails `assertion` checks for limits of its own too, so only these texts tell them from a failed property.
KANI_LIMIT = re.compile(
    r"Function `.+` with missing definition is unreachable"
    r"|The .+ supported by Kani's shadow memory model \(\d+\)"
)
# CBMC prints one such line for each loop iteration it unrolls into the formula. A loop in its own builtin library,
# such as memcmp, has no column.
UNWINDING = re.compile(
    r"^Unwinding loop \S+ iteration \d+ file (\S+) line \d+(?: column \d+)? function (.+) "
    r"thread \d+$",
    re.MULTILINE,
)
# CBMC names a standard-library file by its path in the Rust toolchain's source tree.
STANDARD_LIBRARY = "/rustlib/src/rust/library/"
# Where a compiled program says that a function's or a variable's source is.
SOURCE_LINE = re.compile(r"^Location\.+: file (.+?) line (\d+)", re.MULTILINE)


def origin(file):
    """Say where the code at a CBMC file path comes from.

    Kani 0.68.0 names the checked crate's files by relative paths, the standard library and the crates.io
    dependencies it was built with, such as hashbrown, by absolute ones, and CBMC's own models of C functions,
    such as memcmp, as `<builtin-library-memcmp>`.
    """
    if STANDARD_LIBRARY in file:
        return "standard library"
    if file.startswith("<builtin-library-"):
        return "CBMC library"
    return "dependency" if file.startswith("/") else "crate code"


class CheckError(Exception):
    pass


class Timeout(CheckError):
    pass


class OutOfMemory(CheckError):
    pass


class Verdict(IntEnum):
    """A check's or harness's result, ordered so the worst check decides the harness."""

    PASS = 0
    REFUTED = 1
    INCONCLUSIVE = 2


@dataclass(frozen=True)
class Harness:
    unwind: int
    source: Path
    should_panic: bool
    line: int
    # The program that Kani compiled for it, which names the workspace's files by relative paths.
    program: str | None
    workspace: Path

    def relative(self, path):
        return os.path.relpath(path, self.workspace.resolve())


@dataclass(frozen=True)
class Compiled:
    name: str
    source: Path
    # The line where the harness's item starts after its attributes, at `fn` or its visibility.
    line: int
    attributes: dict
    program: str | None
    workspace: Path


@dataclass(frozen=True)
class Refutation:
    category: str
    status: str
    description: str


@dataclass(frozen=True)
class Outcome:
    verdict: Verdict
    checks: int
    failures: list
    output: str
    covers: tuple | None = None
    refutations: tuple[Refutation, ...] = ()


def search_path(inherited, *directories):
    entries = [str(directory) for directory in directories]
    if inherited is not None:
        entries.append(inherited)
    return os.pathsep.join(entries)


@dataclass(frozen=True)
class CargoMetadata:
    workspace: Path
    target: Path
    packages: tuple
    local_build_script: bool


def tag_cache(directory):
    """Mark directory with a CACHEDIR.TAG, as Cargo marks its build directories, so staged crate copies omit it."""
    (directory / "CACHEDIR.TAG").write_text(
        "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="ascii"
    )


@dataclass
class CrateSources:
    roots: set
    outputs: set
    local_build_script: bool = False

    def stage(self, crate, work):
        """Copy local packages in their relative layout, omitting Cargo's build directories."""
        anchor = Path(os.path.commonpath(self.roots))
        work = work.resolve()
        # Other mutations can stage into the same workspace-local temporary root.
        tag_cache(work)
        destination = work / "source"

        def ignore(directory, names):
            # Cargo tags each build directory, including one left behind after the target directory moved.
            # A dangling symlink, such as an editor's lock file, is skipped here because copytree's
            # ignore_dangling_symlinks reaches only the top directory before Python 3.10.
            # A symlink to a folder that copytree is already in, such as npm's link from an example app to the crate
            # around it, is skipped because copytree would follow it until the copy fails. The resolved path leaves
            # out the folder that holds a followed link, so on its own it would miss a loop through two links.
            entered = (Path(directory), *Path(directory).parents)
            directory = Path(directory).resolve()
            skipped = []
            for name in names:
                path = directory / name
                if (
                    name == ".git"
                    or path == work
                    or path in self.outputs
                    or (path / "CACHEDIR.TAG").is_file()
                    or path.is_symlink()
                    and (
                        not path.exists()
                        or path.resolve().is_relative_to(work)
                        or any(path.samefile(folder) for folder in entered)
                    )
                ):
                    skipped.append(name)
            return skipped

        for root in self.roots:
            if self.roots.isdisjoint(root.parents):
                shutil.copytree(
                    root, destination / root.relative_to(anchor), ignore=ignore
                )
        return destination / crate.relative_to(anchor)


class Kani:
    version = "0.68.0"

    def __init__(self):
        home = Path(os.environ.get("KANI_HOME", Path.home() / ".kani")).resolve()
        self.timeout = os.environ.get("KANI_HARNESS_TIMEOUT", "").strip() or "5m"
        # Kani reads a number with no unit as seconds; the label names the unit when reporting the limit.
        self.limit = runner.parse_limit(
            "KANI_HARNESS_TIMEOUT", self.timeout, "harness time limit", "five minutes"
        )[0]
        bundle = home / f"kani-{self.version}"
        remedy = (
            f"run cargo install --locked kani-verifier --version {self.version} "
            "then cargo kani setup"
        )
        for binary in (
            "bin/kani-driver",
            "bin/kani-compiler",
            "bin/cbmc",
            "toolchain/bin/rustc",
            "toolchain/bin/cargo",
        ):
            path = bundle / binary
            if not path.is_file() or not os.access(path, os.X_OK):
                raise runner.Unavailable(
                    f"UNAVAILABLE Kani {self.version} bundle is incomplete; {remedy}"
                )
        if any(home.glob("*.tar.gz")):
            raise runner.Unavailable(
                f"UNAVAILABLE incomplete Kani setup at {home}; finish cargo kani setup before checking"
            )
        self.bundle = bundle
        self.driver = bundle / "bin/kani-driver"
        self.cargo = bundle / "toolchain/bin/cargo"
        self.env = os.environ | {
            "KANI_HOME": str(home),
            "RUSTUP_TOOLCHAIN": str((bundle / "toolchain").resolve()),
            "PATH": search_path(
                os.environ.get("PATH"),
                bundle / "bin",
                bundle / "pyroot/bin",
                bundle / "toolchain/bin",
            ),
            "PYTHONPATH": search_path(os.environ.get("PYTHONPATH"), bundle / "pyroot"),
            # The mutation runner builds crate copies in one target directory. A copy keeps the original's
            # modification times, older than the previous mutant's build, so Cargo must compare contents instead.
            "CARGO_UNSTABLE_CHECKSUM_FRESHNESS": "true",
            # A project can make Cargo drop a folder from the paths in its record of the compiled sources. The checker
            # needs whole paths, and no source lies in here.
            "CARGO_BUILD_DEP_INFO_BASEDIR": os.devnull,
        }
        # A parent cargo (cargo run, cargo test, a build script) exports its rustup toolchain's
        # lib directory here; the bundled compiler must load only the bundled toolchain.
        loader = (
            "DYLD_FALLBACK_LIBRARY_PATH"
            if sys.platform == "darwin"
            else "LD_LIBRARY_PATH"
        )
        if loader in self.env:
            self.env[loader] = os.pathsep.join(
                path
                for path in self.env[loader].split(os.pathsep)
                if not (
                    Path(path).name == "lib"
                    and Path(path).parent.parent.name == "toolchains"
                )
            )
        try:
            done = self.run("--version")
        except CheckError as error:
            raise runner.Unavailable(
                f"UNAVAILABLE Kani {self.version} cannot run: {error}; {remedy}"
            ) from error
        if done.returncode or not done.stdout.startswith(
            f"Kani Rust Verifier {self.version} (cargo plugin)\n"
        ):
            said = ""
            if done.returncode:
                said = f"\nkani-driver --version exited {done.returncode}\n{done.stdout}{done.stderr}".rstrip()
            raise runner.Unavailable(
                f"UNAVAILABLE Kani {self.version} is required; {remedy}{said}"
            )

    def run(self, *arguments, cwd=None, tmpdir=None, label=None):
        """Run the driver; with a label, report the elapsed time on stderr as '[kani] <label>: <N>s elapsed'."""
        env = self.env if tmpdir is None else self.env | {"TMPDIR": str(tmpdir)}
        try:
            # The driver selects Cargo mode from argv[0]; the Cargo wrapper can auto-install.
            return processes.run_captured(
                ["cargo-kani", *arguments],
                executable=str(self.driver),
                env=env,
                cwd=cwd,
                label=f"[kani] {label}" if label else None,
            )
        except OSError as error:
            raise CheckError(f"cannot execute Kani: {error}") from error

    def cargo_metadata(self, crate, resolve=False, *, cwd=None):
        """Read package declarations; resolve only when finding the full local source graph."""
        try:
            done = processes.run_captured(
                [
                    str(self.cargo),
                    "metadata",
                    *([] if resolve else ["--no-deps"]),
                    "--format-version",
                    "1",
                    "--manifest-path",
                    str(crate / "Cargo.toml"),
                ],
                cwd=cwd or crate,
                env=self.env,
            )
        except OSError as error:
            raise CheckError(f"cannot read Cargo metadata: {error}") from error
        if done.returncode:
            raise CheckError(
                f"Cargo metadata failed for {crate} (exit {done.returncode}):\n{done.stderr}"
            )
        try:
            report = json.loads(done.stdout)
            if report["version"] != 1:
                raise CheckError("unsupported Cargo metadata version")
            workspace = Path(report["workspace_root"])
            target = Path(report["target_directory"])
            packages = []
            local_build_script = False
            for package in report["packages"]:
                if package["source"] is None:
                    if any(
                        "custom-build" in item["kind"] for item in package["targets"]
                    ):
                        local_build_script = True
                    packages.append(Path(package["manifest_path"]).parent)
                    packages.extend(
                        Path(dep["path"])
                        for dep in package["dependencies"]
                        if "path" in dep
                    )
            if not all(path.is_absolute() for path in (workspace, target, *packages)):
                raise CheckError("Cargo metadata returned a relative source path")
            return CargoMetadata(workspace, target, tuple(packages), local_build_script)
        except (ValueError, KeyError, TypeError) as error:
            raise CheckError(f"malformed Cargo metadata: {error}") from error

    def crate_sources(self, crate):
        """Find local workspaces, including transitive and optional path dependencies."""
        pending, visited = {crate}, set()
        sources = CrateSources(set(), set())
        while pending:
            directory = pending.pop()
            if directory in visited:
                continue
            visited.add(directory)
            metadata = self.cargo_metadata(directory, resolve=directory == crate)
            sources.local_build_script |= metadata.local_build_script
            sources.roots.update((metadata.workspace.resolve(), directory))
            sources.outputs.add(metadata.target.parent.resolve() / metadata.target.name)
            pending.update(path.resolve() for path in metadata.packages)
        return sources


def invoke(crate, work, kani, *arguments, cwd=None, label=None):
    # Kani's tools, such as goto-cc, write their own temporary files to TMPDIR. Keep those in the
    # work directory, which the runner removes even when it stops a tool partway.
    tmpdir = work / "tmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    return kani.run(
        "--manifest-path",
        str(crate / "Cargo.toml"),
        "--target-dir",
        str(work / "target"),
        "-Z",
        "stubbing",
        *arguments,
        cwd=cwd or crate,
        tmpdir=tmpdir,
        label=label,
    )


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CheckError(
            f"missing or invalid Kani report {path.name}: {error}"
        ) from error


def compiled(crate, work, kani, *, cwd=None):
    """Return each proof harness that Kani compiles in crate's targets, one per target that compiles it.

    It compiles harness metadata without `list`, which writes into the source directory.
    """
    if not (crate / "Cargo.toml").is_file():
        raise CheckError(f"{crate}/Cargo.toml is missing")
    workspace = kani.cargo_metadata(crate, cwd=cwd).workspace
    done = invoke(crate, work, kani, "--only-codegen", cwd=cwd, label="discovery")
    if done.returncode:
        output = done.stdout + done.stderr
        if "error[E0658]" in output:
            try:
                toolchain = (
                    (kani.bundle / "rust-toolchain-version")
                    .read_text(encoding="utf-8")
                    .strip()
                )
            except OSError:
                toolchain = "Rust toolchain (version metadata unavailable)"
            output += (
                f"\nKani {kani.version} compiles with its bundled {toolchain}, which lacks a feature "
                "used at the locations above. Rewrite harness code that uses it. If every location is "
                "in production code or a dependency, report the Kani target as not checked; a feature "
                "attribute would change the production crate."
            )
        raise CheckError(f"Kani discovery failed (exit {done.returncode}):\n{output}")
    found = []
    try:
        for metadata in (work / "target").rglob("*.kani-metadata.json"):
            for harness in read_json(metadata)["proof_harnesses"]:
                name, source, line, attributes = (
                    harness["pretty_name"],
                    harness["original_file"],
                    harness["original_start_line"],
                    harness["attributes"],
                )
                if (
                    not isinstance(name, str)
                    or not name
                    or not isinstance(source, str)
                    or not source
                    or type(line) is not int
                    or line < 1
                    or not isinstance(attributes, dict)
                    or "kind" not in attributes
                ):
                    raise CheckError(
                        "malformed Kani harness name, source, line or attributes"
                    )
                found.append(
                    Compiled(
                        name,
                        (workspace / source).resolve(),
                        line,
                        attributes,
                        harness.get("goto_file"),
                        workspace,
                    )
                )
    except (KeyError, TypeError, AttributeError) as error:
        raise CheckError(f"malformed Kani discovery record: {error!r}") from error
    return found


def discover(crate, work, kani, *, cwd=None):
    """Return the checker's harnesses in crate by name: each `#[kani::proof]` with its unwind bound and source."""
    harnesses = {}
    for harness in compiled(crate, work, kani, cwd=cwd):
        if harness.attributes.get("kind") != "Proof":
            continue
        bound = harness.attributes.get("unwind_value")
        if harness.name in harnesses:
            raise CheckError("duplicate harness names; select a single crate")
        if type(bound) is not int or bound < 1:
            raise CheckError(
                f"{harness.name} needs #[kani::unwind(N)] with N greater than zero"
            )
        harnesses[harness.name] = Harness(
            bound,
            harness.source,
            harness.attributes.get("should_panic") is True,
            harness.line,
            harness.program,
            harness.workspace,
        )
    if not harnesses:
        raise CheckError("no proof harnesses found")
    return harnesses


def reject_should_panic(harnesses, names):
    """Raise CheckError for the first named harness that Kani verifies with an expected panic."""
    for name in names:
        # Kani reports the expected panic as a failed check, which would read as a refuted property.
        if harnesses[name].should_panic:
            raise CheckError(
                f"{name} is marked #[kani::should_panic], which the Rust checker does not "
                "support; remove the attribute and assert the condition that leads to the panic"
            )


def compiled_sources(work):
    """Return the Rust files of the crate and its path dependencies, from Cargo's record of what Kani compiled."""
    sources = set()
    for record in (work / "target/kani").glob("*/*/*.d"):
        listed = record.read_text(encoding="utf-8").partition(": ")[2].rstrip("\n")
        for path in re.split(r"(?<!\\) ", listed):
            if path.endswith(".rs"):
                sources.add(Path(path.replace("\\ ", " ")))
    if not sources:
        raise CheckError("Cargo left no record of the source files that Kani compiled")
    return sources


def reached_lines(name, harness, kani):
    """Return the file and line of each function and variable in the program that Kani compiled for a harness."""
    tool = str(kani.bundle / "bin/goto-instrument")
    try:
        done = processes.run_captured(
            [tool, "--show-symbol-table", str(harness.program)], env=kani.env
        )
    except OSError as error:
        raise CheckError(f"cannot execute goto-instrument: {error}") from error
    if done.returncode:
        raise CheckError(
            f"goto-instrument cannot read the program of {name} (exit {done.returncode}):\n{done.stderr}"
        )
    lines = set(SOURCE_LINE.findall(done.stdout))
    files = {file: (harness.workspace / file).resolve() for file, _ in lines}
    return {(files[file], int(line)) for file, line in lines}


def swapped_code(work):
    """Return the places where Kani compiles other code than the crate ships."""
    try:
        return kani_swaps.find(compiled_sources(work))
    except (OSError, ValueError) as error:
        raise CheckError(
            f"cannot tell whether Kani compiles the code that ships: {error}"
        ) from error


def reject_swapped_code(swaps, harnesses, names, kani):
    """Fail a harness that reaches a function or module which Kani compiles in place of the shipped one."""
    versions = [(swap, version) for swap in swaps for version in swap.versions]
    if not versions:
        return
    for name in names:
        harness = harnesses[name]
        reached = reached_lines(name, harness, kani)
        for swap, version in versions:
            # The code around a harness exists for Kani only, so a harness there replaces nothing itself.
            if version.includes(harness.source, harness.line):
                continue
            if any(version.includes(path, line) for path, line in reached):
                checked = f"{harness.relative(version.path)}:{version.lines.start}"
                shipped = f"{harness.relative(swap.path)}:{swap.line}"
                raise CheckError(
                    f"{name} checks {version.name} at {checked}, which Kani compiles in place of the code that ships "
                    f"at {shipped}: {swap.shown}\n"
                    "Keep one version. If Kani needs a replacement, name it in the harness with #[kani::stub]."
                )


@dataclass(frozen=True)
class CheckedHarness:
    checks: tuple[tuple[dict, Verdict], ...]
    verdict: Verdict
    failed_property: bool


def harness_result(report, kani, name, returncode):
    """Return the one harness result in report after checking it agrees with itself and the process."""
    if (
        report.get("metadata", {}).get("version") != "1.0"
        or report["metadata"].get("kani_version") != kani.version
    ):
        raise CheckError("unsupported Kani result schema or version")
    statuses = [
        detail.get("exit_status")
        for detail in report.get("error_details", [])
        if detail.get("harness_id") == name
    ]
    advice = (
        "stub the standard-library function the formula comes from, or give the length a "
        "concrete value or a small symbolic range, and {} only when "
        "the harness is already as small as its property allows"
    )
    if "timeout" in statuses:
        raise Timeout(
            f"the solver did not finish within the {kani.limit} harness limit; "
            + advice.format("raise KANI_HARNESS_TIMEOUT")
        )
    if "out_of_memory" in statuses:
        raise OutOfMemory(
            "Kani reports that the solver ran out of memory; "
            + advice.format("use a machine with more memory")
        )
    verification = report["verification_results"]
    summary, results = verification["summary"], verification["results"]
    if (
        summary["status"] != "completed"
        or summary["executed"] != 1
        or summary["total_harnesses"] != 1
    ):
        raise CheckError("incomplete Kani verification")
    if len(results) != 1 or results[0]["harness_id"] != name:
        raise CheckError("Kani returned an unexpected harness")
    result = results[0]
    if not isinstance(result["checks"], list) or not result["checks"]:
        ended = "".join(
            f"; its solver ended with {status}" for status in statuses if status
        )
        raise CheckError(f"Kani returned no property checks{ended}")
    if result["status"] not in {"Success", "Failure"}:
        raise CheckError("unknown Kani harness status")
    failed = result["status"] == "Failure"
    if (
        returncode != int(failed)
        or summary["failed"] != int(failed)
        or summary["successful"] != int(not failed)
    ):
        raise CheckError(f"Kani process and result disagree (exit {returncode})")
    checks = tuple((check, classify(check)) for check in result["checks"])
    verdict = max(outcome for _, outcome in checks)
    # Kani can succeed with an unreachable cover. An ordinary failed check
    # contradicts success, even when another check also lost its cover.
    failed_property = any(
        outcome is Verdict.REFUTED and check["category"] != "cover"
        for check, outcome in checks
    )
    if failed_property and not failed:
        raise CheckError("Kani reports success with a failed property")
    if failed and verdict is Verdict.PASS:
        raise CheckError("Kani reports a harness failure that no check explains")
    return CheckedHarness(checks, verdict, failed_property)


def classify(check):
    category, status = check["category"], check["status"]
    if status not in STATUSES:
        raise CheckError(f"unknown Kani check status {status}")
    passes, refutes = OUTCOMES.get(category, PROPERTY_OUTCOMES)
    if status in passes:
        return Verdict.PASS
    if status in refutes and not KANI_LIMIT.fullmatch(check["description"]):
        return Verdict.REFUTED
    return Verdict.INCONCLUSIVE


def describe(check):
    category, status = check["category"], check["status"]
    location = check["location"]
    reason = (
        f"{BOUNDS[category]}: " if category in BOUNDS and status == "Failure" else ""
    )
    # Kani names the function whose recursion reached the bound, and a stub by the function it replaces. CBMC's
    # `Unwinding recursion` lines count calls, not depth, and list recursions that ended in time too.
    function = (
        f" in {check['function']}"
        if category == "recursion" and status == "Failure"
        else ""
    )
    return (
        f"{reason}{category} {status}: {check['description']}{function} at "
        f"{location['file']}:{location['line']}:{location['column']}"
    )


def most_unwound(output, remedy):
    """Name the three functions whose loops CBMC unrolled most in output, or None when it unrolled none.

    The formula grows with each unrolled iteration, so these name the code a stub or a concrete length removes.
    With remedy, a function outside the crate at the top adds that remedy.
    """
    iterations, origins = Counter(), {}
    for file, function in UNWINDING.findall(output):
        iterations[function] += 1
        origins[function] = origin(file)
    if not iterations:
        return None
    top = iterations.most_common(3)
    named = ", ".join(
        f"{function} ({count} iteration{'' if count == 1 else 's'}, {origins[function]})"
        for function, count in top
    )
    if remedy and origins[top[0][0]] != "crate code":
        named += (
            "; stub the first or its public caller, or give its input a concrete length before raising the "
            "unwind bound"
        )
    return f"most unwound: {named}"


def replay(crate, work, kani, arguments, name, output, *, cwd):
    """Rerun a failed check with Kani's concrete playback; keep output unless the rerun prints a test.

    Playback turns off CBMC's formula slicing, which can multiply the solver's time and memory.
    """
    try:
        done = invoke(
            crate,
            work,
            kani,
            *arguments,
            "-Z",
            "concrete-playback",
            "--concrete-playback",
            "print",
            "--output-format",
            "regular",
            cwd=cwd,
            label=f"{name} playback",
        )
    except CheckError as error:
        return f"{output}concrete playback did not run: {error}\n"
    rerun = done.stdout + done.stderr
    # The pinned Kani prints this heading over each test it generates.
    if done.returncode == 1 and "Concrete playback unit test" in rerun:
        return rerun
    # The rerun's output gives Kani's reason, such as a time limit or a failure it cannot play back.
    return f"{output}concrete playback printed no test (exit {done.returncode}); its output follows:\n{rerun}"


def verify(crate, work, kani, name, bound, *, cwd=None, playback=False):
    """Check one harness; a report that is malformed or disagrees with the process is inconclusive.

    With playback, a harness with a failed property check runs again to print a concrete playback test.
    """
    result_file = work / "result.json"
    result_file.unlink(missing_ok=True)
    arguments = (
        "--harness",
        name,
        "--exact",
        "--unwind",
        str(bound),
        "-Z",
        "unstable-options",
        "--harness-timeout",
        kani.timeout,
    )
    try:
        done = invoke(
            crate,
            work,
            kani,
            *arguments,
            "--export-json",
            str(result_file),
            "--output-format",
            "regular",
            cwd=cwd,
            label=name,
        )
    except CheckError as error:
        return Outcome(Verdict.INCONCLUSIVE, 0, [str(error)], "")
    output = done.stdout + done.stderr
    covers = None
    try:
        if not result_file.exists():
            raise CheckError(f"Kani wrote no report (exit {done.returncode})")
        result = harness_result(read_json(result_file), kani, name, done.returncode)
        verdicts, harness_verdict = result.checks, result.verdict
        covers = tuple(
            (check["status"], check.get("description", ""))
            for check, _ in verdicts
            if check["category"] == "cover"
        )
        if harness_verdict is Verdict.PASS and not any(
            status == "Satisfied" for status, _ in covers
        ):
            # Kani labels compiler safety checks as assertions too: an overflow check
            # before contradictory assumptions can succeed while the property is unreachable.
            raise CheckError(
                "no satisfied kani::cover! witness; cover a boundary after the assumptions"
            )
        unsettled = [
            check for check, verdict in verdicts if verdict is not Verdict.PASS
        ]
        # A harness that stops early leaves hundreds of Undetermined checks, which Kani's own output lists below the
        # verdict line. The line gives them after the checks that failed, describing a category's only one and counting
        # the rest by category.
        undecided = [check for check in unsettled if check["status"] == "Undetermined"]
        counts = Counter(check["category"] for check in undecided)
        failures = [
            describe(check) for check in unsettled if check["status"] != "Undetermined"
        ]
        failures += [
            describe(check) for check in undecided if counts[check["category"]] == 1
        ]
        failures += [
            f"{count} {category} Undetermined"
            for category, count in counts.most_common()
            if count > 1
        ]
        # Name the loops behind an unwinding failure, or behind only Undetermined checks, which a formula too large
        # to solve leaves. An unwinding failure already says the bound is too low, and a stub there can remove the
        # loop under test, so only the Undetermined case adds the stub remedy.
        undetermined = bool(unsettled) and all(
            check["status"] == "Undetermined" for check in unsettled
        )
        if undetermined or any(check["category"] == "unwind" for check in unsettled):
            failures[:0] = filter(None, [most_unwound(output, remedy=undetermined)])
    except (KeyError, TypeError, AttributeError, CheckError) as error:
        failures = [f"verification did not complete: {error}"]
        if isinstance(error, (Timeout, OutOfMemory)):
            # The message already gives the remedy.
            failures += filter(None, [most_unwound(output, remedy=False)])
        return Outcome(Verdict.INCONCLUSIVE, 0, failures, output, covers)
    # A refuted cover has no trace to play back. A failed property has one, even beside an inconclusive check.
    if playback and result.failed_property:
        output = replay(crate, work, kani, arguments, name, output, cwd=cwd)
    refutations = tuple(
        Refutation(check["category"], check["status"], check["description"])
        for check, outcome in verdicts
        if harness_verdict is Verdict.REFUTED and outcome is Verdict.REFUTED
    )
    return Outcome(
        harness_verdict, len(verdicts), failures, output, covers, refutations
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "ready",
        help="check that the pinned Kani bundle runs, then report the temporary directory's free space",
    )
    check = commands.add_parser("check", help="verify the crate's proof harnesses")
    check.add_argument("crate")
    check.add_argument("harnesses", nargs="*")
    arguments = parser.parse_args()
    if arguments.command == "ready":
        kani = Kani()
        print(f"READY Kani {kani.version}")
        storage.report()
        return 0
    return check_crate(Path(arguments.crate).resolve(), arguments.harnesses)


def check_crate(crate, selected=(), *, source=None, evidence=None):
    """Check a crate's harnesses, optionally restricting discovery to one source file."""
    evidence = {} if evidence is None else evidence
    kani = Kani()
    evidence.update(engine="Kani", version=kani.version, harnesses=[])
    temp_root = storage.ensure_temp_root()
    storage.warn_runtime()
    with tempfile.TemporaryDirectory(prefix="formal-kani-", dir=temp_root) as temporary:
        work = Path(temporary)
        try:
            bounds = discover(crate, work, kani)
            if source is not None:
                bounds = {
                    name: harness
                    for name, harness in bounds.items()
                    if harness.source == source
                }
                if not bounds:
                    raise CheckError(f"Kani compiles no proof harnesses from {source}")
            names = list(dict.fromkeys(selected)) if selected else sorted(bounds)
            unknown = set(names) - set(bounds)
            if unknown:
                raise CheckError("unknown harnesses: " + ", ".join(sorted(unknown)))
            reject_should_panic(bounds, names)
            swaps = swapped_code(work)
            for swap in swaps:
                file = bounds[names[0]].relative(swap.path)
                evidence.setdefault("differs_under_kani", []).append(
                    {"file": file, "line": swap.line, "code": swap.shown}
                )
                print(f"DIFFERS {file}:{swap.line} under Kani: {swap.shown}")
            reject_swapped_code(swaps, bounds, names, kani)
        except CheckError as error:
            evidence["reason"] = str(error)
            print(f"FAIL {error}")
            return 1
        passed = 0
        for name in names:
            outcome = verify(
                crate, work, kani, name, bounds[name].unwind, playback=True
            )
            harness = {
                "name": name,
                "status": outcome.verdict.name.lower(),
                "unwind": bounds[name].unwind,
            }
            if outcome.checks:
                harness["checks"] = outcome.checks
            if outcome.covers is not None:
                harness["covers"] = [
                    {"status": status.lower(), "description": description}
                    for status, description in outcome.covers
                ]
            if outcome.failures:
                harness["reasons"] = outcome.failures
            evidence["harnesses"].append(harness)
            ok = outcome.verdict is Verdict.PASS
            passed += ok
            print(
                f"{'PASS' if ok else 'FAIL'} {name} unwind={bounds[name].unwind} checks={outcome.checks}"
                + (": " + "; ".join(outcome.failures) if outcome.failures else "")
            )
            if not ok:
                print(outcome.output.rstrip())
        print(f"SUMMARY {passed} of {len(names)} harnesses passed")
        if passed != len(names):
            evidence["reason"] = "one or more Kani harnesses did not pass"
        return 0 if passed == len(names) else 1


if __name__ == "__main__":
    # The readiness check runs Kani too, so the signal handling covers all of main.
    runner.run(main)
