#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Build a Lean 4 model with Lake, audit its declarations, check its frozen statements and witnesses, and replay it.

Fails when the build fails, a source disables unfinished-proof warnings, the model declares an axiom, a
declaration uses sorry or rests on an axiom beyond propext, Classical.choice and Quot.sound, an attribute makes
Lean run code that the proofs do not cover for a definition of the model or of a project module it imports, no
Lake library owns a .lean file in the project, a check of the whole project leaves out a module that an audited
one imports from its libraries, a theorem named <Property>.witness does not state that the hypotheses of
<Property> hold together, a header's approximation ledger is malformed or names a declaration the model lacks,
or the kernel replay with the pin's leanchecker rejects a built module or does not finish.
Otherwise prints the build output, a WITNESS line for each property, the LEDGER lines of each model and PASS. A
property without a witness passes, so does a model without a ledger, and so does a pin that ships no leanchecker;
the PASS line counts the first and reports the replay as unavailable for the third. Named files limit the check to
those sources, so agents that share a project can each check their own model; a run without them checks the whole
project. Needs a pin of Lean 4.20.0 or later, the first whose Lake builds a module by its source path.

Usage: lean.py check <lake-project-dir> [--freeze] [<file.lean> ...]
  The Lean checker; lean-check.sh runs it.
Usage: lean.py ready <lake-project-dir>
  Installs the project's pinned toolchain unless it already runs, then reports it and the temporary directory's free
  space as storage.py report does. setup.sh lean runs it.
"""

from __future__ import annotations

import signal

if __name__ == "__main__":
    # Python's SIGINT handler raises KeyboardInterrupt, which prints a traceback when it arrives during the imports.
    # Until runner.run installs its own handlers, the default action ends the process by the signal instead.
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signal.signal(signal.SIGINT, signal.SIG_DFL)

import functools
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True
import lean_ledger
import processes
import runner
import storage
from lean_records import FORMAT, LEGACY_FORMAT, publish, read_record

HERE = Path(__file__).parent
USAGE = "usage: lean-check.sh <lake-project-dir> [--freeze] [<file.lean> ...]"
# Lean quotes sorry with backticks or straight quotes depending on the version.
SORRY = re.compile(r"(warning|error): .*: declaration uses .sorry.")
AUDITED = re.compile(r"AUDITED [0-9]+ declarations")
WITNESS_STATUSES = {"checked", "absent", "unavailable", "failed", "no-hypotheses"}
BLANK = re.compile(r"[ \t\n\r\f\v]*")
# A Lake log line that starts a message or a build job; the lines up to the next one continue the message. Lean's
# info and warning messages start with their position, so a message's own text, such as the info: [1, 2, 3] that a
# failed #guard_msgs quotes, continues it.
LOG_ENTRY = re.compile(
    r"(?:info|warning): .*:[0-9]+:[0-9]+: |error: |\S+ \[[0-9]+/[0-9]+\] "
)
OLD_LAKE = re.compile(r"error: (unknown command 'query'|invalid script spec)")
ANALYSIS = HERE / "lean-analysis.lean"
# The pin's own compiler builds lean-analysis.lean into a program, as Lake builds an executable that supports the
# interpreter: -rdynamic lets the interpreter find the native code of the modules that the analysis imports.
NATIVE_BUILD = (
    ("{lean}", "--stdin", "-c", "{work}/LeanAnalysis.c"),
    (
        "{leanc}",
        "-c",
        "-o",
        "{work}/LeanAnalysis.o",
        "{work}/LeanAnalysis.c",
        "-O3",
        "-DNDEBUG",
    ),
    ("{leanc}", "-o", "{work}/lean-analysis", "{work}/LeanAnalysis.o", "-rdynamic"),
)
# A build that no check has used for this long, or a build directory left by a killed build, is deleted.
STALE_SECONDS = 7 * 24 * 3600
CACHE_BUILD_NAME = re.compile(r"lean-analysis-(?:[0-9a-f]{16}|build\.[a-z0-9_]{8})")
CACHE_MARKER = ".agent-formal-verify-analysis"
CACHE_ARTIFACTS = {
    CACHE_MARKER,
    "LeanAnalysis.lean",
    "LeanAnalysis.c",
    "LeanAnalysis.o",
    "lean-analysis",
}
# Lean, clang and the linker create temporary siblings of their output during a build.
COMPILER_TEMP = re.compile(
    r"(?:LeanAnalysis\.c\.tmp[0-9]+|LeanAnalysis-[0-9a-f]+\.o\.tmp|lean-analysis\.tmp[0-9a-f]+)"
)
# Both released versions with unmarked native builds (0.4.21 and 0.4.22) copied this exact source.
LEGACY_ANALYSIS_SHA256 = (
    "7379ce2b155d8e151f095fd6456cabd32953a8af44e8f6d42bba1139001fd707"
)


class CheckError(Exception):
    """The project cannot be checked as given; the message is the FAIL line to print."""


class BuildError(Exception):
    """The native build of lean-analysis.lean failed; the message says which step and why."""


def lines(text):
    """Split output into the lines a shell reads, without the empty piece after a final newline."""
    parts = text.split("\n")
    if parts[-1] == "":
        parts.pop()
    return parts


def logical_path(path):
    """Make a path absolute as the shell's cd and pwd do, keeping symbolic links in it."""
    if not os.path.isabs(path):
        cwd = os.environ.get("PWD", "")
        if (
            not os.path.isabs(cwd)
            or not os.path.isdir(cwd)
            or not os.path.samefile(cwd, ".")
        ):
            cwd = os.getcwd()
        path = os.path.join(cwd, path)
    return os.path.normpath(path)


# Release names that elan resolves to a release online, as a channel or as the release a repository's
# lean-toolchain file names.
CHANNELS = {"stable", "beta", "nightly", "lean-toolchain"}


def pin(project):
    """Return the toolchain pin of the Lake project, or raise when it has none or elan is missing."""
    path = Path(project) / "lean-toolchain"
    if not path.is_file():
        raise CheckError(f"FAIL {project} has no lean-toolchain pin")
    if shutil.which("elan") is None:
        raise runner.Unavailable(
            "UNAVAILABLE elan is not on PATH; install elan from https://github.com/leanprover/elan"
        )
    try:
        toolchain = path.read_text(encoding="utf-8").replace("\r", "").replace("\n", "")
    except (OSError, UnicodeDecodeError) as error:
        raise CheckError(f"FAIL cannot read {path}: {error}") from error
    if toolchain.rpartition(":")[2] in CHANNELS:
        raise CheckError(
            f"FAIL {path} pins {toolchain}, which elan resolves to a release online; pin a release, "
            "such as leanprover/lean4:v<version>"
        )
    return toolchain


def elan_output(*arguments):
    """Return what an elan command prints, or raise ChildProcessError with its status and output when it fails."""
    done = processes.run_captured(["elan", *arguments])
    if done.returncode:
        raise ChildProcessError(
            f"elan {' '.join(arguments)} exited {done.returncode}\n{done.stdout}{done.stderr}".rstrip()
        )
    return done.stdout


def installed(toolchain):
    """Whether elan lists the toolchain, under the name elan gives a pin, so that no elan run downloads it.

    A pin that is an absolute path names a toolchain directory, which elan runs without installing anything.
    """
    if os.path.isabs(toolchain):
        return os.path.isdir(toolchain)
    origin, _, channel = toolchain.rpartition(":")
    origin = origin or "leanprover/lean4"
    if channel[:1].isdigit():
        channel = "v" + channel
    if channel.startswith("nightly-") and not origin.endswith("-nightly"):
        origin += "-nightly"
    listed = elan_output("toolchain", "list")
    names = {line.split()[0] for line in listed.splitlines() if line.strip()}
    return bool(names & {toolchain, f"{origin}:{channel}"})


def pin_ready(toolchain):
    """Return whether the toolchain is installed and runs Lake, and the error of an elan command that failed.

    elan run installs a missing toolchain, so check first.
    """
    try:
        found = installed(toolchain)
        if found:
            elan_output("run", toolchain, "lake", "--version")
    except OSError as error:
        return False, f"\n{error}"
    return found, ""


def ready_pin(project):
    """Return the project's pin when its toolchain runs, or raise with the remedy."""
    toolchain = pin(project)
    runs, error = pin_ready(toolchain)
    if not runs:
        raise runner.Unavailable(
            f"UNAVAILABLE {toolchain} is not ready; run bash {HERE}/setup.sh lean {project}{error}"
        )
    return toolchain


def step(command, *, merge=True, env=None, label=None):
    """Run one build step and return its status as a shell reports it, its stdout and its stderr.

    With merge, stderr joins stdout in the order the step wrote them, and the returned stderr is empty. Lean and Lake
    write UTF-8 whatever the locale, and the frozen records hash that text, so it is read as UTF-8. With a label, the
    step reports its elapsed time on stderr as '[lean] <label>: <N>s elapsed'.
    """

    def collect(process):
        stdout, stderr = processes.communicate(
            process, f"[lean] {label}" if label else None
        )
        status = process.returncode
        return (128 - status if status < 0 else status), stdout, stderr or ""

    try:
        return processes.guarded(
            command,
            collect,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge else subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except OSError as error:
        return 127, "", f"cannot run {command[0]}: {error}\n"


@functools.cache
def toolchain_prefix(toolchain):
    """Return the status, output and errors of the pin's lean --print-prefix, which runs once per process."""
    return step(["elan", "run", toolchain, "lean", "--print-prefix"], merge=False)


@functools.cache
def analysis(toolchain):
    """Return the command that runs lean-analysis.lean in lake env: its native build, or lean --run.

    lean --run elaborates the analysis and imports Lean for it on every call, and the analysis then imports Lean
    again for the model. The native build does neither. A pin without lean and leanc in its prefix runs the source,
    and so does a failed build, which says why on stderr.
    """
    source = ["lean", "--run", str(ANALYSIS)]
    status, prefix, _ = toolchain_prefix(toolchain)
    prefix = Path(prefix.rstrip("\n"))
    tools = {name: prefix / "bin" / name for name in ("lean", "leanc")}
    if (
        status
        or not prefix.is_absolute()
        or not all(os.access(tool, os.X_OK) for tool in tools.values())
    ):
        return source
    try:
        return [str(native_analysis(tools))]
    except (BuildError, OSError) as error:
        processes.report_progress(
            f"[lean] running lean-analysis.lean from source: {error}"
        )
        return source


def analysis_cache():
    """Return LEAN_ANALYSIS_CACHE, or the directory for native analysis builds under ~/.cache."""
    configured = os.environ.get("LEAN_ANALYSIS_CACHE")
    if configured:
        return Path(configured).absolute()
    # expanduser returns ~ unchanged when it cannot find the home directory.
    home = os.path.expanduser("~")
    if not os.path.isabs(home):
        raise OSError(
            "set LEAN_ANALYSIS_CACHE or HOME to cache the native analysis build"
        )
    return Path(home, ".cache/agent-formal-verify/lean-analysis")


def toolchain_files(prefix):
    """Return the path, size and mtime of the toolchain's lean, of each library in lib/lean and of each .olean in it.

    The native build links Lean's libraries into the program, and the program reads the toolchain's .olean files. On
    macOS, bin/lean is a launcher that a rebuild of Lean can leave as it was.
    """
    library = os.path.join(prefix, "lib", "lean")
    files = [os.path.join(prefix, "bin", "lean")]
    # os.walk takes less than half the time of Path.rglob over the 15,282 files in Lean 4.35.0's lib/lean.
    for directory, _, names in os.walk(library):
        files.extend(
            os.path.join(directory, name)
            for name in names
            if name.endswith(".olean")
            or directory == library
            and name.startswith("lib")
        )
    return sorted(
        (path, (status := os.stat(path)).st_size, status.st_mtime_ns) for path in files
    )


def legacy_analysis_copy(path, *, dir_fd=None):
    """Recognize the helper source left in an unmarked build by 0.4.21 and 0.4.22."""

    def open_source(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)

    with suppress(OSError), open(path, "rb", opener=open_source) as source:
        status = os.fstat(source.fileno())
        if stat.S_ISREG(status.st_mode) and status.st_size == 22152:
            return (
                hashlib.sha256(source.read(22153)).hexdigest() == LEGACY_ANALYSIS_SHA256
            )
    return False


def prune_analysis_build(entry, cutoff):
    """Remove recognized artifacts from the same directory we inspected, even if another build replaces its name."""
    directory = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        status = os.fstat(directory)
        if status.st_mtime >= cutoff:
            return
        staging = entry.name.startswith("lean-analysis-build.")
        with os.scandir(directory) as children:
            artifacts = set()
            for child in children:
                if child.name not in CACHE_ARTIFACTS and not (
                    staging and COMPILER_TEMP.fullmatch(child.name)
                ):
                    return
                if not child.is_file(follow_symlinks=False):
                    return
                artifacts.add(child.name)
        owner = CACHE_MARKER
        if owner not in artifacts:
            owner = "LeanAnalysis.lean"
            if owner not in artifacts or not legacy_analysis_copy(
                owner, dir_fd=directory
            ):
                return
        if os.fstat(directory).st_mtime_ns != status.st_mtime_ns:
            return
        # Keep the ownership evidence until the last unlink so an interrupted prune can finish next time.
        for artifact in artifacts - {owner}:
            os.unlink(artifact, dir_fd=directory)
        os.unlink(owner, dir_fd=directory)
        if os.path.samestat(status, entry.lstat()):
            entry.rmdir()
    finally:
        os.close(directory)


def compile_analysis(tools, work, text):
    """Compile the bytes named by the cache key without exposing a .lean source to project discovery."""
    names = tools | {"work": work}
    with tempfile.TemporaryFile(dir=work) as source:
        source.write(text)
        source.seek(0)
        for template in NATIVE_BUILD:
            command = [part.format(**names) for part in template]
            done = processes.run_captured(
                command,
                stdin=source,
                label="[lean] analysis build",
            )
            if done.returncode:
                log = lines(done.stdout + done.stderr)[-20:]
                raise BuildError(
                    "\n".join(
                        [
                            f"native build step {' '.join(command)} exited {done.returncode}",
                            *log,
                        ]
                    )
                )
    (work / "LeanAnalysis.c").unlink()
    (work / "LeanAnalysis.o").unlink()


def native_analysis(tools):
    """Return the native build of lean-analysis.lean for the toolchain of these tools, building it on first use.

    A build is named for the analysis source, the build steps and the toolchain's files, so a toolchain changed or
    rebuilt at the same path gets its own build. Each build directory lands whole by a rename, so parallel checks may
    build at once.
    """
    text = ANALYSIS.read_bytes()
    identity = repr((NATIVE_BUILD, toolchain_files(tools["lean"].parents[1]))).encode(
        "utf-8"
    )
    cache = analysis_cache()
    build = cache / f"lean-analysis-{hashlib.sha256(identity + text).hexdigest()[:16]}"
    program = build / "lean-analysis"
    if not program.is_file():
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="lean-analysis-build.", dir=cache))
        try:
            (work / CACHE_MARKER).touch()
            compile_analysis(tools, work, text)
            try:
                os.rename(work, build)
            except OSError:
                # A parallel check renamed its build first.
                if not program.is_file():
                    raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        cutoff = time.time() - STALE_SECONDS
        for entry in cache.glob("lean-analysis-*"):
            if entry != build and CACHE_BUILD_NAME.fullmatch(entry.name):
                with suppress(OSError):
                    prune_analysis_build(entry, cutoff)
    # A directory on a file system mounted noexec holds programs that cannot run.
    if not os.access(program, os.X_OK):
        raise BuildError(
            f"cannot run {program}; set LEAN_ANALYSIS_CACHE to a directory where programs can run"
        )
    # A build in use is never stale. Its directory carries the mark: on macOS, touching the program itself made its
    # next run about 0.8 s slower.
    with suppress(OSError):
        os.utime(build)
    return program


def folders(project):
    """Yield each folder of the project, then of each folder outside it that a link leads to, with the names in it.

    A folder that cannot be read raises an error, so that the check never leaves out a source without saying so.
    """

    def fail(error):
        raise error

    home, reached, starts = os.path.realpath(project), set(), [project]
    for start in starts:
        if os.path.realpath(start) in reached:
            continue
        for top, directories, names in os.walk(start, onerror=fail):
            reached.add(os.path.realpath(top))
            # Lake's build folder and configuration are not sources. A linked folder can hold whole packages, but below the
            # project's root a module can have either name.
            if top == project or start != project:
                for entries, name in (directories, ".lake"), (names, "lakefile.lean"):
                    if name in entries:
                        entries.remove(name)
            yield top, directories + names
            for name in directories:
                path = os.path.join(top, name)
                # nix-direnv links whole source trees into a hidden folder, and none of them is a model.
                if os.path.islink(path) and "/." not in path[len(project) :]:
                    target = os.path.realpath(path)
                    # The walk sees a folder inside the project anyway, and one that holds the project is not part of it.
                    if os.path.commonpath((home, target)) not in (home, target):
                        starts.append(path)


def project_files(project):
    """Find model sources and orphan records in the same walk."""
    sources, records = set(), []
    for top, names in folders(project):
        for name in names:
            # Emacs keeps such a dangling link as a lock beside a file with unsaved edits.
            if name.startswith(".#") and not os.path.exists(os.path.join(top, name)):
                continue
            # Old caches can remain in the project even after LEAN_ANALYSIS_CACHE moves. Ignore only the
            # exact helper those builds copied; a changed file or a neighboring model is still a Lake target.
            if (
                name == "LeanAnalysis.lean"
                and CACHE_BUILD_NAME.fullmatch(os.path.basename(top))
                and legacy_analysis_copy(Path(top, name))
            ):
                continue
            if name.endswith(".lean"):
                sources.add(os.path.join(top, name))
            elif name.endswith(".statements"):
                records.append(Path(top, name))
    return sorted(sources), sorted(
        path for path in records if str(path.with_suffix(".lean")) not in sources
    )


def layout(objects, search_path):
    """Name the module of each queried object, and every module built in the library roots that own them."""
    roots = sorted(
        {Path(entry).resolve() for entry in search_path.split(os.pathsep) if entry},
        key=lambda path: len(path.parts),
        reverse=True,
    )
    names, owners = [], set()
    for line in objects.splitlines():
        path = Path(line)
        # The object itself may link into an artifact cache. Its location in the library names the module.
        path = path.parent.resolve() / path.name
        owner = next((root for root in roots if root in path.parents), None)
        if owner is None or path.suffix != ".olean":
            raise ValueError(f"cannot identify the module of {line}")
        names.append(".".join(path.relative_to(owner).with_suffix("").parts))
        owners.add(owner)
    built = {
        ".".join(olean.relative_to(owner).with_suffix("").parts)
        for owner in owners
        for olean in owner.rglob("*.olean")
    }
    return names, sorted(built.union(names))


def fingerprint(expression):
    return hashlib.sha256(expression.encode("utf-8")).hexdigest()


def declarations(audit):
    """Group declaration fingerprints and legacy compatibility evidence by module."""
    modules = {}
    formerly_excluded = {}
    constructor_orders = {}
    for line in audit:
        if not line.startswith("STATEMENT "):
            continue
        raw = json.loads(line.removeprefix("STATEMENT "))
        record = {key: raw[key] for key in ("name", "kind", "type")}
        record["type"] = " ".join(record["type"].split())
        record["typeHash"] = fingerprint(raw["typeExpr"])
        record["valueHash"] = (
            None if raw["valueExpr"] is None else fingerprint(raw["valueExpr"])
        )
        if (constructors := raw.get("constructors")) is not None:
            if len(set(constructors)) != len(constructors):
                raise ValueError(
                    f"ambiguous constructor identity for {record['name']} in {raw['module']}"
                )
            record["valueHash"] = fingerprint(
                json.dumps(constructors, ensure_ascii=False, separators=(",", ":"))
            )
            constructor_orders[(raw["module"], record["name"])] = constructors
        modules.setdefault(raw["module"], []).append(record)
        if raw.get("formerlyExcluded"):
            formerly_excluded.setdefault(raw["module"], set()).add(raw["name"])
    return modules, formerly_excluded, constructor_orders


def records_by_name(modules, module):
    """Return the module's audited records by name, refusing two declarations with one name."""
    records = {}
    for record in modules.get(module, []):
        if record["name"] in records:
            raise ValueError(
                f"ambiguous declaration identity {record['name']} in {module}"
            )
        records[record["name"]] = record
    return records


def check_orphans(orphans, out):
    """Report every record without a model source in the project."""
    for path in orphans:
        record = read_record(path)
        out(f"FROZEN {path}: source file is missing")
        for declaration in record["declarations"]:
            out(f"FROZEN {declaration['name']}: statement changed (source deleted)")
    return int(bool(orphans))


def freeze_statements(toolchain, modules, sources, out):
    """Record every source's statements, writing none unless all of them can be recorded."""
    pending = []
    for module, source in sources:
        records = records_by_name(modules, module)
        if not records:
            raise ValueError(f"no declaration records for {source}")
        record = {
            "format": FORMAT,
            "toolchain": toolchain,
            "module": module,
            "declarations": [records[name] for name in sorted(records)],
        }
        pending.append(
            (
                source.with_suffix(".statements"),
                json.dumps(record, ensure_ascii=False, indent=2) + "\n",
            )
        )
    publish(pending)
    for path, _ in pending:
        out(f"FROZEN {path}: statements recorded; proofs not checked")
    return 0


def check_statements(
    toolchain,
    modules,
    sources,
    out,
    *,
    formerly_excluded,
    constructor_orders,
    observed=None,
):
    """Compare every recorded source's statements with the audit; a source without a record passes."""
    failed = False
    for module, source in sources:
        path = source.with_suffix(".statements")
        if not path.exists():
            continue
        if observed is not None:
            observed(path)
        records = records_by_name(modules, module)
        frozen = read_record(path)
        if frozen["toolchain"] != toolchain:
            out(
                f"FROZEN {path}: toolchain changed from {frozen['toolchain']} to {toolchain}; review and run --freeze"
            )
            failed = True
            continue
        if frozen["module"] != module:
            raise ValueError(
                f"{path}: expected module {module}, found {frozen['module']}"
            )
        legacy = frozen["format"] == LEGACY_FORMAT
        if legacy:
            missing = formerly_excluded.get(module, set()) - {
                old["name"] for old in frozen["declarations"]
            }
            for name in sorted(missing):
                out(
                    f"FROZEN {name}: legacy record did not freeze this declaration; review the original model and run --freeze"
                )
            failed |= bool(missing)
        frozen_constructors = {
            old["name"]
            for old in frozen["declarations"]
            if old["kind"] == "constructor"
        }
        changed = 0
        for old in frozen["declarations"]:
            if old["kind"] == "opaque" and old["valueHash"] is None:
                out(
                    f"FROZEN {old['name']}: opaque body was not recorded; review the definition and run --freeze"
                )
                failed = True
                continue
            new = records.get(old["name"])
            value_changed = new is not None and old["valueHash"] != new["valueHash"]
            if (
                value_changed
                and old["kind"] == "inductive"
                and old["valueHash"] is None
                and (order := constructor_orders.get((module, old["name"]))) is not None
            ):
                if not (
                    legacy and len(order) <= 1 and frozen_constructors.issuperset(order)
                ):
                    out(
                        f"FROZEN {old['name']}: constructors were not recorded; review the original model and run --freeze"
                    )
                    failed = True
                    continue
                value_changed = False
            if (
                new is not None
                and not value_changed
                and all(old[key] == new[key] for key in ("kind", "typeHash"))
            ):
                continue
            changed += 1
            out(f"FROZEN {old['name']}: statement changed")
            out(f"  old: {old['type']}")
            out(f"  new: {new['type'] if new else '(deleted)'}")
            if value_changed:
                out(
                    "  constructor order or membership changed"
                    if old["kind"] == "inductive"
                    else "  definition value changed"
                )
        if changed == len(frozen["declarations"]):
            out(
                f"FROZEN {path}: every recorded declaration changed; review the model and toolchain before --freeze"
            )
        failed |= changed > 0
    return int(failed)


def failed_build(log, limit=40):
    """Return the lines of a failed build's log to print: up to limit lines of error messages, then its last lines.

    Lean writes #eval output and the messages of later declarations after an error, so the last lines alone can leave
    the error out. A line marks each run of two or more lines left out; a single line is printed instead.
    """
    log = [line for line in log if not BLANK.fullmatch(line)]
    shown = set(range(max(len(log) - limit, 0), len(log)))
    errors, in_error = [], False
    for index, line in enumerate(log):
        if LOG_ENTRY.match(line):
            in_error = line.startswith("error: ")
        if in_error:
            errors.append(index)
    shown.update(errors[:limit])
    selected, previous = [], None
    for index in sorted(shown):
        if previous is not None and index > previous + 1:
            gap = index - previous - 1
            selected.append(
                log[previous + 1] if gap == 1 else f"... {gap} lines left out"
            )
        selected.append(log[index])
        previous = index
    return selected


def statements(action):
    """Run a frozen-record step on a line sink and return its status and output; an unreadable record fails the step."""
    output = []
    try:
        status = action(output.append)
    except (OSError, ValueError, KeyError, TypeError) as error:
        output.append(f"FAIL statements: {error}")
        status = 1
    return status, output


@dataclass(frozen=True)
class Original:
    """Inputs to one successful, selected-file proof, witness and replay check. Never persisted."""

    project: Path
    model: Path
    inputs: tuple

    @classmethod
    def capture(cls, project, model):
        project, model = Path(project).resolve(), Path(model).resolve()
        paths = [
            model,
            model.with_suffix(".statements"),
            project / "lean-toolchain",
            project / "lakefile.toml",
            project / "lakefile.lean",
        ]
        return cls(
            project,
            model,
            tuple(
                (path.resolve(), hashlib.sha256(path.read_bytes()).digest())
                if path.is_file()
                else None
                for path in paths
            ),
        )


def verify_original(project, model, out, evidence):
    """Only a strict success with matched frozen statements may serve mutation preparation."""
    before = Original.capture(project, model)
    status = check(
        str(project),
        [str(model)],
        False,
        out,
        require_witnesses=True,
        require_replay=True,
        require_ledger=True,
        evidence=evidence,
    )
    if status:
        return status, None
    if Original.capture(project, model) != before:
        evidence["reason"] = "Lean inputs changed during verification"
        out(f"FAIL {model}: {evidence['reason']}")
        return 1, None
    return 0, before if evidence["statements"] == "pass" else None


def check(
    project,
    files,
    freeze,
    out,
    *,
    require_witnesses=False,
    require_replay=False,
    require_ledger=False,
    evidence=None,
):
    """Check a Lake project, or only the named sources in it, writing each output line to out; return the exit status.

    evidence, when given, receives the schema-1 report.
    """
    evidence = {} if evidence is None else evidence
    if (
        not (Path(project) / "lakefile.toml").is_file()
        and not (Path(project) / "lakefile.lean").is_file()
    ):
        out(f"FAIL {project} has no lakefile")
        return 1
    project = logical_path(project)
    try:
        toolchain = ready_pin(project)
    except CheckError as error:
        evidence["reason"] = str(error)
        out(str(error))
        return 1
    evidence.update(engine="Lean", toolchain=toolchain)
    with tempfile.TemporaryDirectory(
        prefix="lean-check.", dir=storage.ensure_temp_root()
    ) as temporary:
        storage.warn_runtime()
        return checked(
            project,
            toolchain,
            files,
            freeze,
            out,
            Path(temporary),
            require_witnesses=require_witnesses,
            require_replay=require_replay,
            require_ledger=require_ledger,
            evidence=evidence,
        )


@dataclass(frozen=True)
class LeanRun:
    """What the check stages of one run share; evidence is the schema-1 report they fill in."""

    lake: list
    toolchain: str
    scope: str
    sources: list
    work: Path
    freeze: bool
    out: Callable[[str], object]
    evidence: dict


class StageFailure(Exception):
    """A check stage failed: reason goes to the evidence, lines to the output, and the check exits with status."""

    def __init__(self, reason, lines, status=1):
        super().__init__(reason)
        self.reason, self.lines, self.status = reason, lines, status


@dataclass(frozen=True)
class Build:
    status: int
    log: list
    audit_exit: int | None
    audit_status: int
    audit: list
    modules: list
    project: list

    @functools.cached_property
    def declarations(self):
        """Share the decoded audit between frozen statements and the approximation ledger."""
        return declarations(self.audit)

    @functools.cached_property
    def unaudited(self):
        """The modules that the audited ones import from the same libraries and that the audit did not check."""
        imported = {
            line.removeprefix("IMPORTED ")
            for line in self.audit
            if line.startswith("IMPORTED ")
        }
        return sorted(imported.difference(self.modules).intersection(self.project))


def build_and_audit(run):
    lake, sources = run.lake, run.sources
    status, objects, log = step(
        [*lake, "query", *(f"{source}:olean" for source in sources)],
        merge=False,
        label="build",
    )
    log = lines(log)

    # lean-analysis.lean audit imports those modules, finds axioms declared in them and collects the axioms under
    # their other declarations, so it needs no #print axioms line in the model. It skips the compiler's auxiliary
    # declarations, which older pins store with opaque placeholders that would read as axioms.
    audit_exit, audit_status, audit, modules, project = None, 0, [], [], []
    if status == 0:
        # The module of each source, in source order, for the audit's imports and the frozen records.
        # Lake writes notices to stderr, such as one for a project with both lakefiles, so only stdout is the path.
        found, search_path, errors = step(
            [*lake, "env", "printenv", "LEAN_PATH"], merge=False
        )
        try:
            if found:
                raise ValueError(f"{search_path}{errors}lake env exit {found}")
            modules, project = layout(objects, search_path.rstrip("\n"))
        except (ValueError, OSError) as error:
            raise StageFailure(
                "cannot resolve Lake's module layout for the audit",
                [
                    f"FAIL {run.scope}: cannot resolve Lake's module layout",
                    *lines(f"{error}\n"),
                ],
            ) from error
        module_list, project_list = run.work / "modules", run.work / "project"
        for path, names in ((module_list, modules), (project_list, project)):
            path.write_text("".join(name + "\n" for name in names), encoding="utf-8")
        source_list = run.work / "sources"
        source_list.write_text(
            json.dumps(sources, ensure_ascii=False), encoding="utf-8"
        )
        audit_exit, output, _ = step(
            [
                *lake,
                "env",
                *analysis(run.toolchain),
                "audit",
                *(["--freeze"] if run.freeze else []),
                str(source_list),
                str(project_list),
                str(module_list),
            ],
            label="audit",
        )
        audit_status = audit_exit
        audit = lines(output)
        if not any(AUDITED.fullmatch(line) for line in audit):
            audit_status = 1
        if "AUDITED 0 declarations" in audit:
            frozen = any(
                os.path.isfile(source.removesuffix(".lean") + ".statements")
                for source in sources
            )
            if run.freeze or not frozen:
                audit_status = 1
    return Build(status, log, audit_exit, audit_status, audit, modules, project)


def check_proof(run, build):
    status, log = build.status, build.log
    audit, audit_status, audit_exit = build.audit, build.audit_status, build.audit_exit
    sorries = [line for line in log if SORRY.match(line)]
    axioms = [line for line in audit if line.startswith("AXIOMS ")]
    replaced = [line for line in audit if line.startswith("REPLACED ")]
    suppressions = [
        line.removeprefix("SORRY_OPTION ")
        for line in audit
        if line.startswith("SORRY_OPTION ")
    ]
    warning_scan_errors = [
        line.removeprefix("SORRY_SCAN ")
        for line in audit
        if line.startswith("SORRY_SCAN ")
    ]
    warning_failure = ""
    if suppressions:
        warning_failure = "unfinished-proof warnings disabled"
    elif warning_scan_errors:
        warning_failure = "could not check unfinished-proof warnings"
    proof_failed = bool(
        status
        or not run.freeze
        and sorries
        or axioms
        or replaced
        or warning_failure
        or audit_status
    )
    proof = {"status": "fail" if proof_failed else "pass", "lake_exit": status}
    run.evidence["proof"] = proof
    if not warning_failure and (not status or sorries):
        proof["unfinished_proofs"] = len(sorries)
    if not status:
        proof["audit_exit"] = audit_exit
        proof["audit_status"] = "fail" if audit_status else "pass"
        if not audit_status or axioms:
            proof["declarations_with_added_axioms"] = len(axioms)
    if replaced:
        proof["definitions_that_run_other_code"] = len(replaced)
    if not proof_failed:
        return
    sorry_status = warning_failure or f"{len(sorries)} unfinished proofs (sorry)"
    other_code = (
        f", {len(replaced)} definitions that run other code" if replaced else ""
    )
    shown = [
        f"FAIL {run.scope}: {sorry_status}, {len(axioms)} declarations on an added axiom{other_code}, lake exit {status}",
        *sorries,
        *axioms,
        *replaced,
        *suppressions,
        *warning_scan_errors,
    ]
    if replaced:
        shown.append(
            "a proof covers a definition, not the code that #eval and #guard run in its place; remove the attribute, or "
            "for implemented_by prove that the two are equal and mark that theorem @[csimp] instead"
        )
    if status:
        shown += failed_build(log)
    if any(line.startswith("error: unknown module source path") for line in log):
        shown.append(
            "no library owns that file; import it from a built module, move it out of the project, or if a link leads to "
            "it, replace the link with a copy"
        )
    if any(OLD_LAKE.match(line) for line in log):
        shown.append(
            f"{run.toolchain} cannot build a module by its source path; pin Lean 4.20.0 or later"
        )
    if audit_status:
        ending = f" (exit {audit_exit})" if audit_exit else ""
        shown.append(f"the axiom audit did not run or found no declarations{ending}:")
        shown += [
            line
            for line in audit
            if not BLANK.fullmatch(line) and not line.startswith("IMPORTED ")
        ][-40:]
        if any("environment already contains" in line for line in audit):
            shown.append(
                "two modules declare the same name; put each model in a namespace of its own"
            )
    raise StageFailure(
        warning_failure or "the Lake build or Lean declaration audit failed", shown
    )


def compare_records(run, build):
    """Compare the frozen statements, or freeze them; return the lines to print, or raise when they differ."""
    modules = build.modules
    compared = []

    def compare(sink):
        if len(modules) != len(run.sources):
            raise ValueError("Lake did not return one module per source")
        records, formerly_excluded, constructor_orders = build.declarations
        selected = zip(modules, map(Path, run.sources))
        if run.freeze:
            return freeze_statements(run.toolchain, records, selected, sink)
        return check_statements(
            run.toolchain,
            records,
            selected,
            sink,
            formerly_excluded=formerly_excluded,
            constructor_orders=constructor_orders,
            observed=compared.append,
        )

    status, output = statements(compare)
    run.evidence["statements"] = (
        "fail" if status else "pass" if compared else "not_checked"
    )
    if status:
        raise StageFailure(
            "frozen statements differ or could not be checked",
            [
                f"FAIL {run.scope}: frozen statements differ or could not be checked",
                *output,
            ],
            status,
        )
    return output


def check_witnesses(run, audit, required):
    """One structured witness per property drives diagnostics, policy and the schema-1 report."""
    witnesses = []
    for line in audit:
        if not line.startswith("WITNESS "):
            continue
        try:
            record = json.loads(line.removeprefix("WITNESS "))
            kind, theorem, reason = (
                record["status"],
                record["theorem"],
                record["reason"],
            )
            if (
                kind not in WITNESS_STATUSES
                or not isinstance(theorem, str)
                or not theorem
                or not isinstance(reason, str)
            ):
                raise ValueError("invalid witness fields")
        except (ValueError, KeyError, TypeError) as error:
            raise StageFailure(
                "invalid witness record from Lean",
                [f"FAIL {run.scope}: invalid witness record from Lean"],
            ) from error
        witness = {"theorem": theorem, "status": kind}
        if reason:
            witness["reason"] = reason
        witnesses.append(witness)
    run.evidence["witnesses"] = witnesses
    counts = Counter(witness["status"] for witness in witnesses)
    shown = [
        f"WITNESS {witness['status']} {witness['theorem']}"
        + (": " + witness["reason"] if "reason" in witness else "")
        for witness in witnesses
    ]
    if failed := counts["failed"]:
        raise StageFailure(
            "witnesses do not state their property's hypotheses",
            [
                f"FAIL {run.scope}: {failed} witnesses do not state their property's hypotheses",
                *shown,
            ],
        )
    if required and (counts["absent"] or counts["unavailable"]):
        problem = "a required hypothesis witness is absent or could not be checked"
    elif required and not (counts["checked"] or counts["no-hypotheses"]):
        problem = "no public theorem with a witness verdict"
    else:
        for line in shown:
            run.out(line)
        return counts
    raise StageFailure(problem, [*shown, f"FAIL {run.scope}: {problem}"])


def check_ledgers(run, build, required):
    """Read each model's approximation ledger and resolve its declarations in the model's module.

    A source that declares nothing, such as a root that only imports the models, needs no ledger unless required.
    """
    records = build.declarations[0]
    ledgers, shown = [], []
    for module, source in zip(build.modules, run.sources):
        names = {record["name"] for record in records.get(module, [])}
        if not names and not required:
            continue
        try:
            text = Path(source).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise StageFailure(
                "cannot read a model's approximation ledger",
                [f"FAIL {run.scope}: cannot read {source}: {error}"],
            ) from error
        ledger = lean_ledger.resolve(lean_ledger.read(text), names)
        report = {"source": source, "status": ledger.status}
        if ledger.status == "recorded":
            report["entries"] = [entry.record() for entry in ledger.entries]
            shown.extend(ledger.recorded_lines(source))
        elif ledger.status == "absent":
            shown.append(
                f"LEDGER absent {source}: the header comment has no {lean_ledger.SECTION} section"
            )
        else:
            report["problems"] = [
                {"line": line, "problem": problem} for line, problem in ledger.problems
            ]
            shown += [
                f"LEDGER invalid {source}:{line}: {problem}"
                for line, problem in ledger.problems
            ]
        ledgers.append(report)
    run.evidence["ledgers"] = ledgers
    if invalid := sum(ledger["status"] == "invalid" for ledger in ledgers):
        counted = (
            "1 approximation ledger is malformed or names"
            if invalid == 1
            else f"{invalid} approximation ledgers are malformed or name"
        )
        raise StageFailure(
            "an approximation ledger is malformed or names a declaration the model lacks",
            [f"FAIL {run.scope}: {counted} a declaration the model lacks", *shown],
        )
    if required and any(ledger["status"] == "absent" for ledger in ledgers):
        problem = f"the model's header records no {lean_ledger.SECTION} section"
        advice = (
            f"Add one headed ## {lean_ledger.SECTION}, with an entry for each construct the model transcribes "
            f"written as {lean_ledger.FORM}; the Lean brief explains it."
        )
        raise StageFailure(problem, [*shown, f"FAIL {run.scope}: {problem}", advice])
    for line in shown:
        run.out(line)


def replay_modules(run, build, counts, require_replay):
    audit, toolchain, scope = build.audit, run.toolchain, run.scope
    # The build trusts a declaration that a command adds to the environment without a kernel check. leanchecker
    # replays every declaration of the built modules through the kernel and rejects it. Use its exact-module
    # replayer rather than its CLI's prefix search, which also finds deleted sources' cached objects. A named
    # module rests on the project modules it imports, so replay those too.
    status, prefix, errors = toolchain_prefix(toolchain)
    prefix = prefix.rstrip("\n")
    compiler = os.path.join(prefix, "bin", "lean")
    if (
        status
        or not os.path.isabs(prefix)
        or not os.path.isfile(compiler)
        or not os.access(compiler, os.X_OK)
    ):
        run.evidence["kernel_replay"] = "unavailable"
        raise StageFailure(
            f"cannot locate {toolchain} for kernel replay",
            [
                f"FAIL {scope}: cannot locate {toolchain} for kernel replay (lean --print-prefix exit {status})",
                *lines(errors),
                *lines(prefix),
            ],
        )
    replay = "unavailable"
    # The replayer imports LeanChecker. The installed CLI marks support even if its execute bit was lost.
    if os.path.lexists(f"{prefix}/bin/leanchecker"):
        replayed = {*build.modules, *build.unaudited}
        replay_list = run.work / "replay-modules"
        replay_list.write_text(
            "".join(module + "\n" for module in sorted(replayed)), encoding="utf-8"
        )
        replay_status, output, _ = step(
            [*run.lake, "env", "lean", str(HERE / "lean-replay.lean")],
            env=os.environ | {"AFV_REPLAY_MODULES": str(replay_list)},
            label="replay",
        )
        if replay_status:
            # lean-replay.lean prints this line for a module that the kernel rejects. A replay that is killed does not.
            if "leanchecker found a problem in " in output:
                run.evidence["kernel_replay"] = "fail"
                reason = "kernel replay rejected a built module"
            else:
                run.evidence["kernel_replay"] = "not_checked"
                reason = f"kernel replay did not finish (exit {replay_status})"
            raise StageFailure(reason, [f"FAIL {scope}: {reason}", *lines(output)])
        run.evidence["kernel_replay"] = "pass"
        replay = "passed"
        run.out(
            f"REPLAYED {sum(line.startswith('replaying ') for line in lines(output))} modules through the Lean kernel"
        )
    else:
        reason = f"{toolchain} ships no leanchecker"
        run.evidence["kernel_replay"] = "unavailable"
        run.out(f"UNAVAILABLE kernel replay: {reason}")
        if require_replay:
            advice = (
                "the build, declaration audit and witness checks passed without kernel replay; pin a toolchain that "
                "ships leanchecker, such as leanprover/lean4:v4.37.1, re-freeze and rerun the completion check"
            )
            raise StageFailure(reason, [advice], 3)
    declared = "\n".join(
        line.split(" ")[1] for line in audit if line.startswith("AUDITED ")
    )
    run.out(
        f"PASS {scope}: {declared} declarations checked, no unfinished proof (sorry), no added axiom, kernel replay "
        f"{replay}, {counts['checked']} witnesses checked, {counts['absent']} absent, "
        f"{counts['unavailable']} unavailable, {counts['no-hypotheses']} properties without hypotheses"
    )
    return 0


def _failed(run, failure):
    """Record a stage's failure, print its lines and return its exit status."""
    run.evidence["reason"] = failure.reason
    for line in failure.lines:
        run.out(line)
    return failure.status


def checked(
    project,
    toolchain,
    files,
    freeze,
    out,
    work,
    *,
    require_witnesses=False,
    require_replay=False,
    require_ledger=False,
    evidence,
):
    """Build, audit, compare frozen statements, check witnesses and ledgers and replay, in that order, stopping at the
    first failure.

    An unfinished proof or an added axiom fails the audit but still lets the check compare the frozen statements.
    """
    lake = ["elan", "run", toolchain, "lake", "--dir", project]
    # Lake builds a module named by its source path and rejects a path that no library owns, so naming every
    # source leaves no file unchecked. Its query command prints the .olean of each, which names the modules to
    # audit without picking up a module left in the build directory by a deleted source.
    scope = project
    if files:
        scope = f"{project} ({' '.join(files)} only)"
        sources = [
            source if source.startswith("/") else f"{project}/{source}"
            for source in files
        ]
        for source in sources:
            if not os.path.isfile(source):
                out(f"FAIL {source} does not exist")
                return 1
    else:
        try:
            sources, orphans = project_files(project)
        except OSError as error:
            out(f"FAIL {project}: cannot read {error.filename}: {error.strerror}")
            return 1
        if not freeze:
            status, output = statements(lambda sink: check_orphans(orphans, sink))
            if status:
                out(
                    f"FAIL {scope}: frozen model sources are missing or their records are invalid"
                )
                for line in output:
                    out(line)
                return status
        if not sources:
            out(f"FAIL {project} has no .lean file to check")
            return 1
    run = LeanRun(lake, toolchain, scope, sources, work, freeze, out, evidence)
    try:
        build = build_and_audit(run)
        try:
            check_proof(run, build)
        except StageFailure as failure:
            _failed(run, failure)
            # A failed proof can still reveal a changed statement. Never freeze on failure.
            if not (build.status or build.audit_status or freeze):
                try:
                    compare_records(run, build)
                except StageFailure as differences:
                    for line in differences.lines:
                        out(line)
            return 1
        if not files and build.unaudited:
            raise StageFailure(
                "the audit left out modules of the project",
                [
                    f"FAIL {scope}: the audit left out {', '.join(build.unaudited)}",
                    "no source under the project folder belongs to them; move the sources there or name the files to check",
                ],
            )
        # #eval output arrives as info blocks that can span lines.
        for line in compare_records(run, build) + [
            line for line in build.log if not BLANK.fullmatch(line)
        ]:
            out(line)
        if freeze:
            return 0
        counts = check_witnesses(run, build.audit, require_witnesses)
        check_ledgers(run, build, require_ledger)
        return replay_modules(run, build, counts, require_replay)
    except StageFailure as failure:
        return _failed(run, failure)


def ready(project):
    """Install the project's pinned toolchain unless it already runs, then report it and the temporary storage."""
    try:
        toolchain = pin(project)
    except CheckError as error:
        print(error)
        return 1
    runs, error = pin_ready(toolchain)
    if not runs:
        status, log, _ = step(["elan", "toolchain", "install", toolchain])
        log = log.rstrip("\n")
        if status:
            raise runner.Unavailable(
                f"UNAVAILABLE cannot install {toolchain}; run elan toolchain install {toolchain}{error}\n{log}"
            )
        runs, error = pin_ready(toolchain)
        if not runs:
            raise runner.Unavailable(
                f"UNAVAILABLE {toolchain} does not run after installation; "
                f"check elan toolchain list and reinstall it{error}\n{log}"
            )
        if log:
            print(log)
    print(f"READY Lean {toolchain}")
    storage.report()
    return 0


def main():
    # Lean's output is UTF-8 whatever the locale; pass it through unchanged, as the shell checker did. Each line goes
    # out as it is written, so a killed or piped run keeps what it printed, and a path that the locale could not
    # decode goes out as its original bytes.
    sys.stdout.reconfigure(  # ty: ignore[missing-union-attribute]  # a script's stdout is a TextIOWrapper
        encoding="utf-8", errors="surrogateescape", line_buffering=True
    )
    command, *arguments = sys.argv[1:] or [""]
    if command == "ready" and len(arguments) == 1:
        return ready(arguments[0])
    if command != "check" or not arguments:
        print(USAGE)
        return 2
    project, *files = arguments
    freeze = files[:1] == ["--freeze"]
    files = files[freeze:]
    if any(name.startswith("--") for name in files):
        print("usage: --freeze must precede source files")
        return 2
    return check(project, files, freeze, print)


if __name__ == "__main__":
    runner.run(main)
