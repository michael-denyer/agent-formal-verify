#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Compare published crates from the local Cargo registry, and print how many functions differ after each noise rule.

The table also has the lines that the comparison lists, those that the text reader lists, and those that both do.
"""

import argparse
import os
import re
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import compare
import kani_only
import mir

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "skills/formal-verify/scripts"))
import kani_swaps

PROJECT = """[package]
name = "pool"
version = "0.1.0"
edition = "2021"
[workspace]
[dependencies]
it = {{ package = "{name}", version = "={version}" }}
"""
# The build that `cargo build --release` makes.
RELEASE = next(
    build.name for build in compare.SHIPPED if not build.debug and not build.abort
)


def sources(call):
    """Return the files that a call compiles, from the list that the compiler writes beside its output."""
    arguments = call["arguments"]
    name = arguments[arguments.index("--crate-name") + 1]
    extra = next(
        (
            each.partition("=")[2]
            for each in arguments
            if each.startswith("extra-filename=")
        ),
        "",
    )
    listed = Path(
        arguments[arguments.index("--out-dir") + 1], f"{name}{extra}.d"
    ).read_text(encoding="utf-8")
    files = re.split(r"(?<!\\) ", listed.partition("\n")[0].partition(": ")[2])
    return [
        Path(call["folder"], file.replace("\\ ", " "))
        for file in files
        if file.endswith(".rs")
    ]


def covers(place, file, line):
    """Say whether a place of the comparison is about a line of the reader, which starts at most at its attributes."""
    where = [
        *place.lines,
        (place.file, place.line),
        *([place.version] if place.version else []),
    ]
    here = [each for name, each in where if name == file]
    return bool(here) and min(here) - 3 <= line <= max(here) + 1


def row(crate):
    """Return the cells of the table for a crate, and the lines that only one of the two lists."""
    name, version = re.fullmatch(r"(.+?)-(\d+\.\d+\.\d+.*)", crate).groups()
    with tempfile.TemporaryDirectory(prefix="kani-mir-") as temporary:
        project = Path(temporary).resolve()
        (project / "src").mkdir()
        (project / "src/lib.rs").touch()
        (project / "Cargo.toml").write_text(
            PROJECT.format(name=name, version=version), encoding="utf-8"
        )

        def wanted(environment):
            return (
                environment["CARGO_PKG_NAME"],
                environment["CARGO_PKG_VERSION"],
            ) == (name, version)

        ((_, call),) = compare.recorded(project, "check", project / "run", wanted)[
            compare.KANI
        ].items()
        texts, errors = compare.printed(
            dict.fromkeys(compare.BUILDS, call), project / "mir"
        )
        if errors:
            sys.exit(f"{crate} does not compile: {errors}")
        files, folder = sources(call), call["folder"]
        read = {
            (os.path.relpath(swap.path, folder), swap.line)
            for swap in kani_swaps.find(files)
        }
        # The compiler gets the whole path of a file from the registry.
        texts = {build: text.replace(f"{folder}/", "") for build, text in texts.items()}
        both = compare.Crate(Path(folder), texts)
        counts = {}
        places = compare.compare(both, counts, ladder=True)
        shown = {(place.file, place.line) for place in places}
        small = {
            (file, line)
            for _, file, line in kani_only.changes(
                both, *(texts[build] for build in kani_only.TWO)
            )
        }
        covered = {
            line for line in read if any(covers(place, *line) for place in places)
        }
        alone = {
            (place.file, place.line)
            for place in places
            if not any(covers(place, *line) for line in read)
        } - {
            (place.file, place.line)
            for place in places
            if any(covers(place, *line) for line in read)
        }
        release, debug = counts[RELEASE], counts["debug-abort"]
        cells = [
            crate,
            sum(file.read_bytes().count(b"\n") for file in files),
            release["functions"],
            *(release.get(step, 0) for step in mir.STEPS.values()),
            debug.get(mir.STEPS[mir.RAW], 0),
            len(shown),
            len(read),
            len(covered),
            len(small),
        ]
        return cells, sorted(alone), sorted(read - covered)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "crates", nargs="*", help="NAME-VERSION, by default those in `pool.txt`"
    )
    parser.add_argument("--jobs", type=int, default=6)
    arguments = parser.parse_args()
    crates = arguments.crates or (HERE / "pool.txt").read_text(encoding="utf-8").split()
    rows = []
    with ProcessPoolExecutor(arguments.jobs) as pool:
        for crate, job in [(crate, pool.submit(row, crate)) for crate in crates]:
            try:
                rows.append(job.result())
            except SystemExit as error:
                print(f"NOT COMPARED {crate}: {error}", file=sys.stderr)
    steps = [f"release: {step}" for step in mir.STEPS.values()]
    titles = [
        "crate",
        "lines",
        "functions",
        *steps,
        "debug: text",
        "compare.py",
        "reader",
        "both",
        "kani_only.py",
    ]
    total = ["total", *map(sum, zip(*(cells[1:] for cells, *_ in rows)))]
    for cells in (titles, ["---"] * len(titles), *(cells for cells, *_ in rows), total):
        print(
            "|",
            " | ".join(
                f"{cell:,}" if isinstance(cell, int) else cell for cell in cells
            ),
            "|",
        )
    for title, column in ("only the comparison", 1), ("only the reader", 2):
        for each in rows:
            for file, line in each[column]:
                print(f"{title}: {each[0][0]} {file}:{line}")


if __name__ == "__main__":
    main()
