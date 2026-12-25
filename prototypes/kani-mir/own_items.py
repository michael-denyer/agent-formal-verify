#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""List the items of Kani's own that can change what shipped code does, from the source text alone.

A trial of one more rule for the text reader, which takes such an item for harmless. This script lists an item that only
Kani's build has when the item

- is part of a shipped `impl` of a trait, `trait` or `enum`,
- is a destructor,
- or has a name that shipped code uses.

It also lists a `repr` that only Kani's build has. The reader lists an item already that stands beside a shipped one of
the same name.
"""

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "skills/formal-verify/scripts"))
import kani_swaps as reader

VISIBLE = r"(?:pub(?:\s*\([^)]*\))?\s+)?"
MACRO = re.compile(r"macro_rules\s*!\s*(\w+)")
NAMED = re.compile(
    VISIBLE + r"(?:(?:default|const|async|unsafe|extern)\s+)*"
    r"(?:fn|const|static|type|struct|enum|union|mod|trait)\s+(?:mut\s+)?((?:r#)?\w+)"
)
USE = re.compile(VISIBLE + r"use\s+([^;]*);")
DROP = re.compile(r"(?:unsafe\s+)?impl\b[^{;]*\bDrop\s+for\b")
TRAIT_IMPL = re.compile(r"(?:unsafe\s+)?impl\b[^{;]*\bfor\b")
METHOD = re.compile(r"\bfn\s+(\w+)")
LAYOUT = re.compile(r"cfg_attr\((.*),repr\(")
ATTRIBUTE = re.compile(r"#!?\[[^\]]*\]")


def absent(needs):
    """Say whether no build that ships has the code that needs something."""
    return all(reader.given(needs, build) is False for build in reader.SHIPPED)


def names_of(mask, code):
    """Return the names that the item at some place defines or imports."""
    if use := USE.match(mask, code):
        leaves = [
            re.split(r"\bas\b|::", each)[-1] for each in re.split("[{},]", use[1])
        ]
        return [each.strip() for each in leaves if each.strip() not in ("", "*", "_")]
    item = MACRO.match(mask, code) or NAMED.match(mask, code)
    return [item[1]] if item else []


def block_of(mask, code):
    """Return the start and the end of the block that holds an item."""
    opener = reader.opener_of(mask, code)
    return (opener, reader.after_closing(mask, opener)) if opener >= 0 else (0, None)


def without(text, spans):
    """Return a text with spaces in place of some spans."""
    for start, end in spans:
        text = text[:start] + re.sub(r"[^\n]", " ", text[start:end]) + text[end:]
    return text


def reason(mask, shipped, guard):
    """Say why an item of Kani's own can change shipped code, or return None."""
    code, holder = guard.code, reader.holder_of(mask, guard.code)
    kind = reader.kind_of(mask, holder) if holder is not None else ""
    if kind in ("trait", "enum") or kind == "impl" and TRAIT_IMPL.match(mask, holder):
        return f"it is part of a shipped `{kind}`"
    if DROP.match(mask, code):
        return "it is a destructor"
    if kind == "impl" or reader.kind_of(mask, code) == "impl":
        methods = (
            []
            if TRAIT_IMPL.match(mask, code)
            else METHOD.findall(mask, code, guard.end)
        )
        used = [
            each for each in methods if re.search(rf"(?:\.|::)\s*{each}\b", shipped)
        ]
    elif MACRO.match(mask, code):
        used = [
            each
            for each in names_of(mask, code)
            if re.search(rf"\b{each}\s*!", shipped)
        ]
    elif kind in ("", "mod", "fn"):
        block = shipped[slice(*block_of(mask, code))]
        # A name after a dot is a method, and one before a single colon is a field or a variable.
        used = [
            each
            for each in names_of(mask, code)
            if re.search(rf"(?<![\w.:']){each}\b(?!\s*:(?!:))", block)
        ]
    else:
        return None
    return f"shipped code uses the name `{used[0]}`" if used else None


def find(paths):
    """Yield the path and line of each item, why it can change shipped code, and its text."""
    sources = {}
    for path in paths:
        text = path.read_text(encoding="utf-8")
        if "kani" in text:
            sources[path] = reader.SourceFile(path, {}, text)
    declared = [module for source in sources.values() for module in source.declared]
    ships = set().union(*(module.shipped for module in declared))
    only_kani = set().union(*(module.kani for module in declared)) - ships
    for path in sources.keys() - only_kani:
        source, mask = sources[path], sources[path].mask
        gone = [guard for guard in source.guards if absent(guard.needs)]
        shipped = without(mask, [(guard.code, guard.end) for guard in gone])
        shipped = without(
            shipped, [each.span() for each in ATTRIBUTE.finditer(shipped)]
        )
        twins = {
            (block_of(mask, guard.code), name)
            for guard in source.guards
            if reader.given(guard.needs, reader.KANI) is False
            for name in names_of(mask, guard.code)
        }
        for guard in gone:
            code, block = guard.code, block_of(mask, guard.code)
            if (
                reader.given(guard.needs, reader.KANI) is False
                or any(each.code < code and guard.end <= each.end for each in gone)
                or any((block, name) in twins for name in names_of(mask, code))
            ):
                continue
            if why := reason(mask, shipped, guard):
                yield path, guard.line, why, guard.shown
        for attribute in reader.ATTRIBUTE.finditer(mask):
            close = reader.after_closing(mask, attribute.end() - 1)
            layout = LAYOUT.match(source._compact(attribute.end(), close - 1))
            if layout and absent(reader.parsed(layout[1])):
                line = source._line(attribute.start())
                yield (
                    path,
                    line,
                    "it changes a layout",
                    source.text[attribute.start() : close],
                )


def main():
    for each in map(Path, sys.argv[1:]):
        files = sorted(each.rglob("*.rs")) if each.is_dir() else [each]
        found = sorted(find(files))
        for path, line, why, shown in found:
            print(f"{path}:{line}: {why}: {shown}")
        print(f"{each}: {len(found)} lines, {len(files)} files")


if __name__ == "__main__":
    main()
