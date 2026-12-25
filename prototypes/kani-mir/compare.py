#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""List the places where Kani compiles other code from a crate than the crate ships, as the Rust compiler sees them.

A prototype. `report.md` beside this file says how it works and what it found.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple

import mir

KANI_HOME = Path.home() / ".kani/kani-0.68.0"
RUSTC = KANI_HOME / "toolchain/bin/rustc"
CARGO = KANI_HOME / "toolchain/bin/cargo"


class Build(NamedTuple):
    name: str
    kani: bool
    debug: bool
    abort: bool

    @property
    def flags(self):
        """Return the options that tell this build from the others."""
        return [
            f"-Cdebug-assertions={'on' if self.debug else 'off'}",
            f"-Cpanic={'abort' if self.abort else 'unwind'}",
        ]


KANI = Build("kani", True, True, True)
SHIPPED = [
    Build("debug-abort", False, True, True),
    Build("debug-unwind", False, True, False),
    Build("release-abort", False, False, True),
    Build("release-unwind", False, False, False),
]
BUILDS = [KANI, *SHIPPED]

# The same in every build, so that they make no difference.
PRINT = [
    # Kani's standard library aborts on a panic. A program or a shared library that unwinds cannot be linked with it.
    "--crate-type=rlib",
    "--cap-lints=allow",
    "-Coverflow-checks=on",
    "-Zub-checks=off",
    "-Zmir-opt-level=0",
    "-Zmir-include-spans=on",
    "-Ztrim-diagnostic-paths=no",
    "-Zunpretty=mir",
]


def kani_flags(build):
    """Return the options that Kani's driver gives to Cargo for the compiler, and those of one build."""
    library = KANI_HOME / "lib"
    return [
        "-Coverflow-checks=on",
        "-Zunstable-options",
        "-Ztrim-diagnostic-paths=no",
        *(["--cfg=kani"] if build.kani else []),
        "-Zcrate-attr=feature(register_tool)",
        "-Zcrate-attr=register_tool(kanitool)",
        f"--sysroot={KANI_HOME}",
        f"-L{library}",
        "--extern=force:kani",
        f"--extern=noprelude,nounused:std={library / 'libstd.rlib'}",
        "--check-cfg=cfg(kani)",
        *build.flags,
    ]


def record():
    """Log a call of the compiler that Cargo makes, and make it."""
    arguments = sys.argv[2:]
    # Cargo sets the name for each crate that it compiles, but not when it asks the compiler for its settings, and a
    # build script that tries the compiler does not set it either.
    if "CARGO_CRATE_NAME" in os.environ and "--target" in arguments:
        name = f"{time.time_ns()}-{os.getpid()}.json"
        path = Path(os.environ.get("KANI_MIR_LOG"), name)
        # The compiler could not reach Cargo's job server any more when it prints the MIR.
        known = {"CARGO_MAKEFLAGS", *os.environ.get("KANI_MIR_KNOWN").split("\n")}
        call = {
            "arguments": arguments,
            "folder": os.getcwd(),
            # Only what Cargo and the build scripts add. The user's own variables can hold credentials.
            "environment": {
                name: value for name, value in os.environ.items() if name not in known
            },
        }
        path.write_text(json.dumps(call), encoding="utf-8")
    os.execvp(arguments[0], arguments)


def logged(work, command, environment):
    """Run a command that runs Cargo, and return the calls of the compiler that it makes for the target."""
    log = work / "calls"
    log.mkdir(parents=True)
    wrapper = work / "record"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).resolve()}" --record "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    environment = (
        os.environ
        | {
            "RUSTUP_TOOLCHAIN": str((KANI_HOME / "toolchain").resolve()),
            "CARGO_TERM_COLOR": "never",
            "RUSTC_WRAPPER": str(wrapper),
            "KANI_MIR_LOG": str(log),
            "KANI_MIR_KNOWN": "\n".join(os.environ),
        }
        | environment
    )
    done = subprocess.run(
        command, env=environment, capture_output=True, text=True, check=False
    )
    calls = [
        json.loads(path.read_text(encoding="utf-8")) for path in sorted(log.iterdir())
    ]
    return calls, done


def cargo_check(crate, work, build, *extra):
    """Return the calls of `cargo check` with the options of one build."""
    return logged(
        work,
        [
            str(CARGO),
            "check",
            "--offline",
            "--keep-going",
            "--target=aarch64-apple-darwin",
            f"--target-dir={work / 'target'}",
            f"--manifest-path={crate / 'Cargo.toml'}",
            *extra,
        ],
        {"CARGO_ENCODED_RUSTFLAGS": "\x1f".join(kani_flags(build))},
    )


def kani_discovery(crate, work):
    """Return the calls of the run in which the checker discovers its harnesses."""
    return logged(
        work,
        [
            "cargo-kani",
            f"--manifest-path={crate / 'Cargo.toml'}",
            f"--target-dir={work / 'target'}",
            "-Zstubbing",
            "--only-codegen",
        ],
        {"CARGO_NET_OFFLINE": "true"},
    )


def local_packages(crate):
    """Return the folders of the packages that the workspace of a crate holds, and of its path dependencies."""
    done = subprocess.run(
        [
            str(CARGO),
            "metadata",
            "--offline",
            "--format-version=1",
            f"--manifest-path={crate / 'Cargo.toml'}",
        ],
        env=os.environ | {"RUSTUP_TOOLCHAIN": str(KANI_HOME / "toolchain")},
        capture_output=True,
        text=True,
        check=True,
    )
    return {
        str(Path(package["manifest_path"]).parent)
        for package in json.loads(done.stdout)["packages"]
        if package["source"] is None
    }


def options(arguments, build):
    """Return the options of a logged call but for those that say what to write and those that tell builds apart."""
    kept, i = [], 0
    drop = (
        "incremental=",
        "panic=",
        "debug-assertions",
        "debuginfo=",
        "split-debuginfo=",
    )
    unwanted = (
        "--emit",
        "--error-format",
        "--json",
        "-Cllvm-args",
        "--diagnostic-width",
        "--kani-compiler",
    )
    while i < len(arguments):
        one, after = arguments[i], arguments[i + 1 : i + 2]
        i += 1
        if one in ("--out-dir", "--crate-type") or (
            one == "-C" and after[0].startswith(drop)
        ):
            i += 1
        elif not (
            one.startswith(unwanted)
            or (one.startswith("-C") and one[2:].startswith(drop))
            or (one == "--cfg=kani" and not build.kani)
        ):
            kept.append(one)
    return kept


def print_mir(call, build, path):
    """Compile a logged call again as one build does, print its MIR to a file, and return the errors, or ""."""
    arguments = options(call["arguments"][1:], build)
    done = subprocess.run(
        [str(RUSTC), *arguments, *build.flags, *PRINT, "-o", str(path)],
        cwd=call["folder"],
        env=os.environ | call["environment"] | {"RUSTC_WRAPPER": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stderr if done.returncode else ""


class Place(NamedTuple):
    """A line where Kani's code differs from what ships."""

    file: str
    line: int
    function: str
    # Kani's own version of the function, or None.
    version: tuple | None
    # Whether the line is that of the function, because its code comes from elsewhere.
    nearby: bool
    # Every line whose code is part of the difference, in either build.
    lines: frozenset
    kani: tuple
    shipped: tuple
    why: str


class Crate:
    """The MIR of one crate in each build."""

    def __init__(self, folder, texts):
        # Where the paths in the MIR start, and what each build printed.
        self.folder, self.printed = (
            folder,
            {build: mir.Printed(text) for build, text in texts.items()},
        )
        self.sources, self.graphs = {}, {}
        # The fields that some build does not have.
        fields = [printed.fields() for printed in self.printed.values()]
        for kind in set().union(*fields):
            sets = [each[kind] for each in fields if kind in each]
            if extra := set().union(*sets) - set.intersection(*sets):
                for printed in self.printed.values():
                    printed.extra_fields[kind] = extra

    def source(self, file):
        if file not in self.sources:
            path = self.folder / file
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
            self.sources[file] = text.split("\n")
        return self.sources[file]

    def shown(self, file, line):
        lines = self.source(file)
        return " ".join(lines[line - 1].split()) if line <= len(lines) else ""

    def impl(self, name):
        """Return the name of a method with the text of its `impl` header in place of the position."""

        def header(found):
            span = mir.span_of(found[1])
            lines = self.source(span.file)[span.line - 1 : span.end_line]
            if not lines:
                return found[0]
            lines[-1] = (
                lines[-1].encode()[: span.end_column - 1].decode(errors="replace")
            )
            lines[0] = lines[0].encode()[span.column - 1 :].decode(errors="replace")
            return f"<{' '.join(' '.join(lines).split())}>"

        return re.sub(r"<impl at ([^>]*)>", header, name)

    def constant(self, body):
        """Return the file and line of a constant that is printed with its value and without a position."""
        name = body.name.rpartition("::")[2]
        value = re.search(
            r" = const \"?([\w.]+?)(?:_[iu](?:\d+|size)|f\d+)?\"?;$", body.text
        )
        found = []
        for path in sorted(self.folder.glob("**/*.rs")):
            file = str(path.relative_to(self.folder))
            for number, line in enumerate(self.source(file), 1):
                if re.search(
                    rf"\b(?:const|static)\s+(?:mut\s+)?{re.escape(name)}\s*:", line
                ):
                    holds = bool(value) and value[1] in line.replace("_", "")
                    inside = sum(part in file for part in body.name.split("::")[:-1])
                    found.append((-holds, -inside, file, number))
        return min(found)[2:] if found else None

    def graph(self, build, body, step):
        key = build, id(body), step
        if key not in self.graphs:
            self.graphs[key] = mir.Graph(body, self.printed[build], step)
        return self.graphs[key]

    def text(self, build, body):
        """Return the text of a body with its promoted constants and the memory that it names."""
        text = body.text
        if "alloc" in text:
            text = mir.ALLOCATION.sub(
                lambda found: self.printed[build].allocation(found[1]), text
            )
        i = 0
        while promoted := self.printed[build].bodies.get(f"{body.name}::promoted[{i}]"):
            text += promoted[0].text
            i += 1
        return text

    def functions(self, build):
        """Return the bodies of a build by what identifies them, without those that belong to another body."""
        found = defaultdict(list)
        for name, bodies in self.printed[build].bodies.items():
            # What `#[derive(Debug)]` makes follows the fields of the type.
            derived = name.endswith(">::fmt") and self.impl(name).endswith(
                "<Debug>::fmt"
            )
            if not derived and "::promoted[" not in name and "::{constant#" not in name:
                for body in bodies:
                    found[body.identity].append(body)
        return found

    def pairs(self, build):
        """Pair the functions of Kani's build and of one that ships, and return those of each that have no partner."""
        ours, theirs = self.functions(KANI), self.functions(build)
        paired, only_kani, only_shipped = [], [], []
        for name in {**ours, **theirs}:
            a, b = list(ours.get(name, ())), list(theirs.get(name, ()))
            if len(a) != len(b):
                # A macro can make several functions that have one position.
                by_header = defaultdict(list)
                for body in b:
                    by_header[body.header].append(body)
                same = [
                    (body, by_header[body.header].pop(0))
                    for body in a
                    if by_header[body.header]
                ]
                paired += same
                a = [body for body in a if all(body is not one for one, _ in same)]
                b = [body for body in b if all(body is not one for _, one in same)]
            paired += zip(a, b)
            only_kani += a[len(b) :]
            only_shipped += b[len(a) :]
        return paired, only_kani, only_shipped

    def versions(self, only_kani, only_shipped):
        """Pair the functions of `impl` blocks that have the same header in both builds."""
        by_name = {self.impl(body.name): body for body in only_kani}
        return [
            (by_name[self.impl(body.name)], body)
            for body in only_shipped
            if self.impl(body.name) in by_name
        ]


def without_parent(bodies, names):
    """Leave out the closures and inner constants of functions that both builds have."""
    kept = []
    for body in bodies:
        parent = re.sub(r"::\{(?:closure|constant|impl)#\d+\}.*", "", body.name)
        if parent == body.name or parent not in names:
            kept.append(body)
    return kept


def line_of(graph, difference):
    """Return the file and first line of a difference, and whether they are only near it."""
    extent = graph.extent
    if extent is None:
        return None
    for nodes in (difference.causes, (*difference.shipped, *difference.kani)):
        lines = [
            node.span.line
            for node in nodes
            if node.span and node.span.file == extent[0] and node.span.line in extent[1]
        ]
        if lines:
            return extent[0], min(lines), False
    return extent[0], extent[1].start, True


def lines_of(difference):
    """Return the file and line of each statement of a difference."""
    return frozenset(
        (node.span.file, node.span.line)
        for node in (*difference.shipped, *difference.kani)
        if node.span
    )


def compare(crate, counts=None, ladder=False):
    """Return the places where Kani's build differs from a build that ships, each with the builds.

    Counts gets the number of functions that differ in each build, with ladder after each rule.
    """
    found = defaultdict(set)
    for build in crate.printed:
        if build is KANI:
            continue
        paired, only_kani, only_shipped = crate.pairs(build)
        again = crate.versions(only_kani, only_shipped)
        paired += again
        replaced = {id(body) for pair in again for body in pair}
        changed = Counter()
        for ours, theirs in paired:
            a, b = crate.text(KANI, ours), crate.text(build, theirs)
            if a == b or ours.constructs and theirs.constructs:
                continue
            changed[mir.RAW] += 1
            if not ladder and mir.same(a, b):
                continue
            for each in range(mir.ALIGNED, mir.CALLS + 1) if ladder else [mir.CALLS]:
                a, b = crate.graph(KANI, ours, each), crate.graph(build, theirs, each)
                if a.place and b.place and a.place != b.place:
                    differences = [
                        mir.Difference(tuple(a.nodes), tuple(b.nodes), "version")
                    ]
                else:
                    differences = mir.differences(a, b, each, not build.debug)
                if not differences:
                    break
                changed[each] += 1
            else:
                for difference in differences:
                    version = None
                    if difference.why == "version":
                        place = b.place.file, b.place.line, False
                        version = a.place.file, a.place.line
                    else:
                        place = line_of(b, difference) or line_of(a, difference)
                    if place is None:
                        place = *(crate.constant(theirs) or ("?", 0)), True
                    where = Place(
                        *place[:2],
                        theirs.name,
                        version,
                        place[2],
                        lines_of(difference),
                        tuple(node.text for node in difference.kani),
                        tuple(node.text for node in difference.shipped),
                        difference.why,
                    )
                    found[where].add(build.name)
        ours, theirs = crate.printed[KANI].bodies, crate.printed[build].bodies
        for body in without_parent(only_shipped, ours):
            if id(body) not in replaced:
                changed["only shipped"] += 1
                place = crate.graph(build, body, mir.ALIGNED).place
                file, line = (
                    (place.file, place.line)
                    if place
                    else crate.constant(body) or ("?", 0)
                )
                found[
                    Place(
                        file,
                        line,
                        body.name,
                        None,
                        False,
                        frozenset({(file, line)}),
                        (),
                        (body.header,),
                        "only shipped",
                    )
                ].add(build.name)
        shipped_impls = {
            impl for name in theirs for impl in re.findall(r"<impl at [^>]*>", name)
        }
        for body in without_parent(only_kani, theirs):
            impl = re.search(r"<impl at ([^>]*)>::\w+$", body.name)
            if id(body) in replaced or not impl:
                continue
            header = crate.impl(body.name)
            hidden = re.search(r"\bDrop for\b", header)
            overrides = (
                " for " in header and impl[0].rpartition("::")[0] in shipped_impls
            )
            if hidden or overrides:
                changed["only Kani"] += 1
                span = mir.span_of(impl[1])
                place = (
                    crate.graph(KANI, body, mir.ALIGNED).place if overrides else span
                )
                lines = frozenset({(place.file, place.line)})
                found[
                    Place(
                        place.file,
                        place.line,
                        header,
                        None,
                        False,
                        lines,
                        (body.header,),
                        (),
                        "only Kani",
                    )
                ].add(build.name)
        if counts is not None:
            counts[build.name] = {
                "functions": len(paired),
                "kani only": len(only_kani),
                "shipped only": len(only_shipped),
                **{mir.STEPS.get(key, key): value for key, value in changed.items()},
            }
    return found


def lines(crate, found):
    """Return the places as the checker prints them, one for each line of the source."""
    shown = {}
    for place, builds in found.items():
        version = (
            f" [{place.version[0]}:{place.version[1]} in Kani's build]"
            if place.version
            else ""
        )
        key = place.file, place.line, version
        shown.setdefault(key, [set(), place, place.nearby])
        shown[key][0].update(builds)
        shown[key][2] = shown[key][2] and place.nearby
    return [
        f"DIFFERS {file}:{line} under Kani: {crate.shown(file, line)}{version}"
        f" ({'in ' + place.function if nearby else ', '.join(sorted(builds))})"
        for (file, line, version), (builds, place, nearby) in sorted(shown.items())
    ]


def units(calls, wanted):
    """Return the calls that compile a wanted package, each by its folder, its crate name and whether it holds tests."""
    found = {}
    for call in calls:
        arguments, environment = call["arguments"], call["environment"]
        if wanted(environment):
            name = arguments[arguments.index("--crate-name") + 1]
            found[environment["CARGO_MANIFEST_DIR"], name, "--test" in arguments] = call
    return found


def recorded(crate, how, work, wanted):
    """Run Cargo, and return the units that it compiles for each build."""
    if how == "builds":
        # Cargo cannot compile a program that unwinds with Kani's standard library, which aborts. The panic strategy is
        # set when the MIR is printed.
        aborting = [build for build in BUILDS if build.abort]
        with ThreadPoolExecutor() as pool:
            done = pool.map(
                lambda build: cargo_check(crate, work / build.name, build), aborting
            )
            of = {(build.kani, build.debug): run for build, run in zip(aborting, done)}
        runs = {build: of[build.kani, build.debug] for build in BUILDS}
    elif how == "check":
        runs = dict.fromkeys(BUILDS, cargo_check(crate, work / "run", KANI))
    else:
        runs = dict.fromkeys(BUILDS, kani_discovery(crate, work / "run"))
    for build, (_, done) in runs.items():
        if done.returncode:
            sys.exit(
                f"cargo failed as {build.name} (exit {done.returncode}):\n{done.stderr[-3000:]}"
            )
    of_build = {build: units(calls, wanted) for build, (calls, _) in runs.items()}
    if not of_build[KANI]:
        sys.exit("cargo compiled no wanted package")
    return of_build


def printed(calls, folder):
    """Print the MIR of one unit in each build that has a call for it.

    Return the texts, and for each other build the reason why there is none.
    """

    def one(build):
        if build not in calls:
            return "it is not part of this build"
        return print_mir(calls[build], build, folder / f"{build.name}.mir")

    folder.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor() as pool:
        errors = dict(zip(BUILDS, pool.map(one, BUILDS)))
    texts = {
        build: (folder / f"{build.name}.mir").read_text(encoding="utf-8")
        for build, error in errors.items()
        if not error
    }
    reasons = {
        build: next((x for x in error.splitlines() if x.startswith("error")), error)
        for build, error in errors.items()
        if error
    }
    return texts, reasons


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("crate", type=Path)
    parser.add_argument(
        "--from",
        dest="how",
        choices=["kani", "check", "builds"],
        default="kani",
        help="take the calls from Kani's discovery run, from one `cargo check`, or from one for each build",
    )
    parser.add_argument(
        "--package", help="compare this dependency from the registry, as name-version"
    )
    parser.add_argument("--keep", type=Path, help="keep the MIR in this folder")
    parser.add_argument(
        "--counts",
        action="store_true",
        help="count the functions that differ after each rule",
    )
    parser.add_argument("--time", action="store_true")
    arguments = parser.parse_args()
    crate = arguments.crate.resolve()
    folders = None if arguments.package else local_packages(crate)

    def wanted(environment):
        if arguments.package:
            return (
                arguments.package
                == f"{environment['CARGO_PKG_NAME']}-{environment['CARGO_PKG_VERSION']}"
            )
        return environment["CARGO_MANIFEST_DIR"] in folders

    complete = True
    clock = [("start", time.perf_counter())]
    with tempfile.TemporaryDirectory(prefix="kani-mir-") as temporary:
        work = Path(temporary).resolve()
        of_build = recorded(crate, arguments.how, work, wanted)
        clock.append(("cargo", time.perf_counter()))
        for unit in dict.fromkeys(unit for each in of_build.values() for unit in each):
            folder, name, _ = unit
            calls = {
                build: each[unit] for build, each in of_build.items() if unit in each
            }
            texts, errors = printed(
                calls, (arguments.keep or work) / f"{Path(folder).name}-{name}"
            )
            clock.append((f"mir {name}", time.perf_counter()))
            for build, error in errors.items():
                complete = False
                print(f"NOT COMPARED {name} as {build.name}: {error}")
            if KANI in errors:
                continue
            counts = {}
            both = Crate(Path(calls[KANI]["folder"]), texts)
            found = compare(both, counts, arguments.counts)
            clock.append((f"compare {name}", time.perf_counter()))
            for line in lines(both, found):
                print(line)
            if arguments.counts:
                for build, row in counts.items():
                    print(f"{name} {build}: {row}")
    if arguments.time:
        for (_, before), (name, after) in pairwise(clock):
            print(f"{name}: {after - before:.2f} s")
    sys.exit(not complete)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--record"]:
        record()
    main()
