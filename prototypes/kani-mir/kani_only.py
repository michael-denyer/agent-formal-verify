#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""List where `cfg(kani)` changes the functions of a crate, by the text of the MIR of two builds.

The small comparison of `report.md`. It compares Kani's build with the debug build that aborts on a panic. Both have debug
assertions, and neither cleans up after a panic, so that only `cfg(kani)` can change the text of a function.
"""

import re
import sys
import tempfile
from pathlib import Path

import compare
import mir

TWO = compare.BUILDS[:2]
# Kani's build turns the standard library on, and then the compiler prints its names for what `core` and `alloc` hold.
LIBRARY = re.compile(r"\b(?:core|alloc)::")
# An item that only one build has moves the numbers of those after it.
NUMBER = re.compile(
    r"DefId\(\d+:\d+ ~|promoted\[\d+\]|\balloc\d+|\{(?:closure|impl|constant)#\d+\}"
)
AT = re.compile(
    r"// (?:return place )?(?:in )?scope \d+ at (.*?):(\d+):(\d+): (\d+):(\d+)"
)
LOCAL = re.compile(r"\b(?:_|bb)\d+\b")
NOT_A_STATEMENT = re.compile(r"\s*(?:let|debug|goto|return|Storage(?:Live|Dead))\b")


def plain(text):
    """Return the text of a function without what differs between two builds of the same source."""
    text = NUMBER.sub("N", LIBRARY.sub("std::", text))
    return re.sub(" +", " ", text)


def statements(texts):
    """Return the statements at each position of the source."""
    found = {}
    for line in "\n".join(texts).split("\n"):
        code, at = line.partition("//")[0], AT.search(line)
        if at and not NOT_A_STATEMENT.match(code):
            where = at[1], int(at[2]), int(at[3])
            found.setdefault(where, set()).add(LOCAL.sub("_", code).strip())
    return found


def loop_invariants(texts):
    """Return the first and the last position of each loop invariant in Kani's versions of a function."""
    found = []
    for line in "\n".join(texts).split("\n"):
        if "::kani_register_loop_contract" in line and (at := AT.search(line)):
            first, last = at.group(2, 3), at.group(4, 5)
            found.append([(at[1], *map(int, each)) for each in (first, last)])
    return found


def change(shipped, kani):
    """Return the file and line at which Kani's versions of a function have other code than the shipped one, or None."""
    here, there = statements([shipped]), statements(kani)
    file, line = AT.search(shipped).group(1, 2)
    body = [at for at in here if at[0] == file]
    other = [at for at in here if not here[at] <= there.get(at, set())]
    # Kani's contracts add code outside the body, and copies of the body. A loop invariant adds code inside it.
    invariants = loop_invariants(kani)
    other += [
        at
        for at in there
        if body and at not in here and min(body) <= at <= max(body)
        if not any(first <= at <= last for first, last in invariants)
    ]
    if not other and (invariants or any("kani_contract_mode" in each for each in kani)):
        return None
    # Code of a macro can stand in another file. Then the line is that of the function.
    return min((at[:2] for at in other if at[0] == file), default=(file, int(line)))


def changes(crate, kani, shipped):
    """Return the name, file and line of each function or constant of the shipped MIR that is not the same in Kani's."""
    ours, theirs = mir.Printed(kani).bodies, mir.Printed(shipped).bodies
    found = []
    for name, bodies in theirs.items():
        # Most functions have the same text, and `plain` takes most of the time.
        if {each.text for each in bodies} <= {each.text for each in ours.get(name, ())}:
            continue
        versions = [plain(each.text) for each in ours.get(name, ())]
        for body in bodies:
            text = plain(body.text)
            # A length that is written in a function has a name of its own, and the function changes with it.
            if text in versions or "::{constant#" in name:
                continue
            if AT.search(text):
                at = change(text, versions)
            else:
                # The compiler prints a constant without a position when it prints the value.
                at = crate.constant(body) or ("?", 0)
            if at:
                found.append((name, *at))
    return found


def main():
    crate, how = Path(sys.argv[1]).resolve(), (sys.argv[2:] or ["kani"])[0]
    folders = compare.local_packages(crate)
    with tempfile.TemporaryDirectory(prefix="kani-mir-") as temporary:
        work = Path(temporary).resolve()
        of_build = compare.recorded(
            crate, how, work, lambda each: each["CARGO_MANIFEST_DIR"] in folders
        )
        complete = True
        for unit in of_build[compare.KANI]:
            calls = {each: of_build[each].get(unit) for each in TWO}
            texts, errors = compare.printed(
                {each: call for each, call in calls.items() if call}, work / "mir"
            )
            for build in TWO:
                if build in errors:
                    complete = False
                    print(f"NOT COMPARED {unit[1]} as {build.name}: {errors[build]}")
            if all(build in texts for build in TWO):
                source = compare.Crate(Path(calls[compare.KANI]["folder"]), {})
                found = changes(source, *(texts[each] for each in TWO))
                for (file, line), name in sorted(
                    {each[1:]: each[0] for each in found}.items()
                ):
                    code = source.shown(file, line) or name
                    print(f"DIFFERS {file}:{line} under Kani: {code}")
    sys.exit(not complete)


if __name__ == "__main__":
    main()
