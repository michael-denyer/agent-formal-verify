#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run the cases of `forms.txt` through the text reader and through the comparison of MIR, and print both lists."""

import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import compare
import kani_only

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "skills/formal-verify/scripts"))
import kani_swaps

CFG_IF = """
mod cfg_if {
    macro_rules! cfg_if {
        (if #[cfg($yes:meta)] { $($one:tt)* } $(else { $($other:tt)* })?) => {
            #[cfg($yes)]
            cfg_if::items! { $($one)* }
            $(#[cfg(not($yes))]
            cfg_if::items! { $($other)* })?
        };
    }
    macro_rules! items { ($($item:item)*) => { $($item)* }; }
    pub(crate) use {cfg_if, items};
}
"""


class Case(NamedTuple):
    name: str
    # The lines of the reader's table, each with the letter that says why the comparison does not list it, or "".
    expected: dict
    # The lines that only the comparison lists.
    extra: set
    files: dict


def cases():
    """Read the cases of `forms.txt`."""
    text = (HERE / "forms.txt").read_text(encoding="utf-8").replace("CFG_IF\n", CFG_IF)
    for case in re.split(r"^==== ", text, flags=re.MULTILINE)[1:]:
        title, _, code = case.partition("\n")
        found = re.fullmatch(
            r"(.*?)(?:: ((?:\+?(?:[\w/]+\.rs:)?\d+[a-z]? ?)+))?", title
        )
        first, *others = re.split(r"^---- (.*)\n", code, flags=re.MULTILINE)
        expected, extra = {}, set()
        for sign, file, line, why in re.findall(
            r"(\+?)([\w/]+\.rs:)?(\d+)([a-z]?)", found[2] or ""
        ):
            where = (file or "lib.rs:") + line
            if sign:
                extra.add(where)
            else:
                expected[where] = why
        yield Case(
            found[1],
            expected,
            extra,
            {"lib.rs": first, **dict(zip(others[::2], others[1::2]))},
        )


def places(folder, name):
    """Compare the MIR of the builds of a folder of source files.

    Return the lines that the comparison lists, each with those that it covers, and how `kani_only.py` agrees with it.
    """
    texts = {}
    for build in compare.BUILDS:
        alias = ["--cfg=model"] if build.kani and "alias" in name else []
        path = folder / f"{build.name}.mir"
        done = subprocess.run(
            [
                str(compare.RUSTC),
                "--crate-type=lib",
                "--crate-name=case",
                "--edition=2021",
                "lib.rs",
                *compare.kani_flags(build),
                *alias,
                *compare.PRINT,
                "-o",
                str(path),
            ],
            cwd=folder,
            env=os.environ | {"RUSTUP_TOOLCHAIN": str(compare.KANI_HOME / "toolchain")},
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode:
            sys.exit(f"{name} does not compile as {build.name}:\n{done.stderr}")
        texts[build] = path.read_text(encoding="utf-8")
    shown, by_kani = defaultdict(set), defaultdict(set)
    crate = compare.Crate(folder, texts)
    for place, builds in compare.compare(crate).items():
        if compare.SHIPPED[0].name in builds:
            by_kani[place.function].add((place.file, place.line))
        covered = {
            (place.file, place.line),
            *place.lines,
            *([place.version] if place.version else []),
        }
        shown[f"{place.file}:{place.line}"] |= {
            f"{file}:{line}" for file, line in covered
        }
    small = {
        function: (file, line)
        for function, file, line in kani_only.changes(
            crate, texts[compare.KANI], texts[compare.SHIPPED[0]]
        )
    }
    both = by_kani.keys() & small.keys()
    agreement = Counter(
        {
            "functions that both list": len(both),
            "at the same line": sum(small[each] in by_kani[each] for each in both),
            "only this one": len(by_kani.keys() - small.keys()),
            "only kani_only.py": len(small.keys() - by_kani.keys()),
        }
    )
    return shown, agreement


def in_order(lines):
    return sorted(
        lines, key=lambda line: (line.partition(":")[0], int(line.rpartition(":")[2]))
    )


def run(case):
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary).resolve()
        for file, text in case.files.items():
            path = folder / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        read = {
            f"{swap.path.relative_to(folder)}:{swap.line}"
            for swap in kani_swaps.find([folder / file for file in case.files])
        }
        return case, read, *places(folder, case.name)


def main():
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(run, cases()))
    totals, agreed, wrong = Counter(), Counter(), 0
    for case, read, shown, agreement in results:
        agreed.update(agreement)
        covered = {line for lines in shown.values() for line in lines}
        found = {
            line: "listed" if line in shown else "part" if line in covered else ""
            for line in case.expected
        }
        for line, why in case.expected.items():
            totals[found[line] or why] += 1
        unexplained = {
            line for line, lines in shown.items() if not lines & set(case.expected)
        }
        if "m" in case.expected.values():
            unexplained = set()
        if (
            read != set(case.expected)
            or any(
                bool(found[line]) == bool(why) for line, why in case.expected.items()
            )
            or unexplained != case.extra
        ):
            wrong += 1
            print(f"{case.name}\n    expected {case.expected} and {case.extra}")
            print(
                f"    the reader {in_order(read)}\n    the comparison {in_order(shown)}"
            )
    print(
        f"{len(results)} cases, {wrong} of them wrong; {totals.total()} lines: {dict(totals)}"
    )
    print(f"cfg(kani) alone: {dict(agreed)}")
    sys.exit(wrong > 0)


if __name__ == "__main__":
    main()
