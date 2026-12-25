#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""List the items of Kani's own that can change what shipped code does, from the source text alone.

A trial of one more rule for the text reader, which takes such an item for harmless. This script lists an item that only
Kani's build has when the item

- replaces a default in a shipped `impl` of a trait,
- is a destructor of a type that shipped code names,
- moves the numbers of the variants after it in a shipped `enum`,
- or has a name that shipped code uses and has from elsewhere.

Shipped code compiles without the item. So it has the name from the prelude, a macro of the standard library, an import
of everything in a module, a trait, an outer block or a dependency. Without such a source the name means something else.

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
    r"(fn|const|static|type|struct|enum|union|mod|trait)\s+(?:mut\s+)?((?:r#)?\w+)"
)
USE = re.compile(VISIBLE + r"use\s+([^;]*);")
DROP = re.compile(r"(?:unsafe\s+)?impl\b[^{;]*\bDrop\s+for\s+(?:\w+\s*::\s*)*(\w+)")
HEADER = re.compile(VISIBLE + r"(?:unsafe\s+)?(?:impl|trait)\b\s*")
TRAIT_IMPL = re.compile(r"(?:unsafe\s+)?impl\b[^{;]*\bfor\b(?!\s*<)")
METHOD = re.compile(
    r"\bfn\s+(\w+)\s*(?:<(?:[^()]|\([^()]*\))*?>)?\s*"
    r"(\(\s*(?:&\s*(?:'\w+\s+)?)?(?:mut\s+)?self\b)?"
)
LAYOUT = re.compile(r"cfg_attr\((.*),repr\(")
ORDERED = re.compile(r"\bderive\s*\([^)]*\b(?:PartialOrd|Ord|Hash)\b")
ATTRIBUTE = re.compile(r"#!?\[[^\]]*\]")
GLOB = re.compile(r"\buse\s[^;]*\*[^;]*;")
PRELUDE = re.compile(
    r"Copy|Send|Sync|Sized|Drop|Fn|FnMut|FnOnce|AsyncFn|AsyncFnMut|AsyncFnOnce|drop|align_of|align_of_val|"
    r"size_of|size_of_val|Box|ToOwned|Clone|PartialEq|PartialOrd|Eq|Ord|AsRef|AsMut|Into|From|Default|Iterator|"
    r"Extend|IntoIterator|DoubleEndedIterator|ExactSizeIterator|Option|Some|None|Result|Ok|Err|String|ToString|"
    r"Vec|TryFrom|TryInto|FromIterator|Future|IntoFuture|std|core|alloc"
)
MACROS = re.compile(
    r"assert|assert_eq|assert_ne|cfg|column|compile_error|concat|dbg|debug_assert|debug_assert_eq|"
    r"debug_assert_ne|env|eprint|eprintln|file|format|format_args|include|include_bytes|include_str|line|"
    r"matches|module_path|option_env|panic|print|println|stringify|thread_local|todo|unimplemented|unreachable|"
    r"vec|write|writeln"
)
# A name after one of these words is a new one, one after a dot is a method, and one before a single colon is a field or
# a variable.
USED = (
    r"(?<![\w.:'])(?<!\btype )(?<!\bfn )(?<!\bmod )(?<!\blet )(?<!\bmut )(?<!\bconst )"
    r"{}\b(?!\s*:(?!:))"
)


def absent(needs):
    """Say whether no build that ships has the code that needs something."""
    return all(reader.given(needs, build) is False for build in reader.SHIPPED)


def imported(tree, parent=""):
    """Yield the names that the tree of a `use` imports."""
    path, brace, rest = tree.partition("{")
    if not brace:
        path, _, alias = re.sub(r"\s+", " ", tree).strip().partition(" as ")
        last = path.rpartition("::")[2].strip()
        name = alias.strip() or (parent if last == "self" else last)
        if name not in ("", "*", "_"):
            yield name
        return
    parent = path.rstrip(": \n").rpartition("::")[2].strip() or parent
    start = depth = 0
    inner = rest[: rest.rfind("}")]
    for i, character in enumerate(inner + ","):
        depth += (character == "{") - (character == "}")
        if character == "," and not depth:
            yield from imported(inner[start:i], parent)
            start = i + 1


def names_of(mask, code):
    """Return the names that the item at some place defines or imports."""
    if use := USE.match(mask, code):
        return list(imported(use[1]))
    if macro := MACRO.match(mask, code):
        return [macro[1]]
    item = NAMED.match(mask, code)
    return [item[2]] if item and item[2] != "_" else []


def block_of(mask, code):
    """Return the start and the end of the block that holds an item."""
    opener = reader.opener_of(mask, code)
    return (opener, reader.after_closing(mask, opener)) if opener >= 0 else (0, None)


def without(text, spans):
    """Return a text with spaces in place of some spans."""
    for start, end in spans:
        text = text[:start] + re.sub(r"[^\n]", " ", text[start:end]) + text[end:]
    return text


def subject_of(mask, start):
    """Return the name of the trait or the type that stands first in the header of an `impl` or a `trait`."""
    i, depth = HEADER.match(mask, start).end(), 0
    while mask[i] == "<" or depth:
        depth += (mask[i] == "<") - (mask[i] == ">" and mask[i - 1] != "-")
        i += 1
    name = re.compile(r"[\s&!?]*(?:\w+\s*::\s*)*(\w+)").match(mask, i)
    return name[1] if name else ""


def of_a_trait(mask, shipped, name):
    """Say whether a trait, or the `impl` of one, has a function of some name that ships."""
    for function in re.finditer(rf"\bfn\s+{name}\b", shipped):
        holder = reader.holder_of(mask, function.start())
        if holder is not None and (
            reader.kind_of(mask, holder) == "trait" or TRAIT_IMPL.match(mask, holder)
        ):
            return True
    return False


def called(mask, shipped, functions, owner):
    """Return the functions of a type or a trait that shipped code may call, and has from a trait."""
    return [
        name
        for name, takes_self in functions
        if (
            re.search(rf"(?:{owner})\s*::\s*{name}\b", shipped)
            or (takes_self and re.search(rf"\.\s*{name}\s*(?:\(|::)", shipped))
        )
        and of_a_trait(mask, shipped, name)
    ]


def from_elsewhere(mask, shipped, code, name):
    """Say whether shipped code can have a name without the item at some place that defines or imports it."""
    start, end = block_of(mask, code)
    end = len(mask) if end is None else end
    opener = reader.opener_of(mask, code)
    if PRELUDE.fullmatch(name):
        return True
    if MACROS.fullmatch(name) and re.search(rf"\b{name}\s*!", shipped):
        return True
    if any(
        reader.opener_of(mask, glob.start()) == opener
        for glob in GLOB.finditer(shipped, start, end)
    ):
        return True
    if re.search(rf"\bmacro_rules\s*!\s*{name}\b", shipped[:code]):
        return True
    if name.islower() and re.search(USED.format(name) + r"\s*::", shipped[start:end]):
        # It is the name of a dependency.
        return True
    holder = reader.holder_of(mask, code)
    if holder is None or reader.kind_of(mask, holder) == "mod":
        return False
    around = shipped[:start] + shipped[end:]
    words = r"(?:fn|const|static|type|struct|enum|union|mod|trait|use\s[^;]*)"
    return bool(re.search(rf"\b{words}\s*\b{name}\b", around))


def moves_a_number(mask, shipped, holder, guard):
    """Say whether a variant changes the number of a later one, and code can see it."""
    opener, close = block_of(mask, guard.code)
    plain = not re.search(r"[({]", shipped[opener + 1 : close - 1])
    derived = ORDERED.search(mask, reader.start_of(mask, opener), holder)
    return bool(re.search(r"\w", shipped[guard.end : close]) and (plain or derived))


def reason(mask, shipped, guard, only_kani):
    """Say why an item of Kani's own can change shipped code, or return None.

    only_kani has the trait and the name of each member that a trait has for Kani alone.
    """
    code, holder = guard.code, reader.holder_of(mask, guard.code)
    kind = reader.kind_of(mask, holder) if holder is not None else ""
    names, used = names_of(mask, code), []
    if kind == "impl" and TRAIT_IMPL.match(mask, holder):
        trait = subject_of(mask, holder)
        if any((trait, name) not in only_kani for name in names):
            return "it replaces a default of the trait"
    elif kind == "enum":
        if moves_a_number(mask, shipped, holder, guard):
            return "it moves the numbers of the variants after it"
    elif drop := DROP.match(mask, code):
        if re.search(rf"\b{drop[1]}\b", shipped):
            return "it is a destructor"
    elif kind == "trait":
        functions = (
            [METHOD.match(mask, code).groups()] if METHOD.match(mask, code) else []
        )
        used = called(
            mask, shipped, functions or [(name, "") for name in names], r"\w|>"
        )
    elif kind == "impl" or reader.kind_of(mask, code) == "impl":
        if not TRAIT_IMPL.match(mask, code):
            owner = subject_of(mask, holder if kind == "impl" else code)
            functions = [
                each.groups() for each in METHOD.finditer(mask, code, guard.end)
            ]
            used = called(mask, shipped, functions, rf"\b{owner}|\bSelf")
    elif kind in ("", "mod", "fn"):
        start, end = block_of(mask, code)
        item = NAMED.match(mask, code)
        after = ""
        if MACRO.match(mask, code):
            # The macro is in scope from here to the end of the block.
            start, after = guard.end, r"\s*!(?!=)"
        elif item and item[1] == "fn":
            after = r"\s*(?:\(|::)"
        elif item:
            after = r"(?!\s*!(?!=))"
        block = shipped[start:end]
        used = [
            each
            for each in names
            if re.search(USED.format(each) + after, block)
            and from_elsewhere(mask, shipped, code, each)
        ]
    return f"shipped code uses the name `{used[0]}`" if used else None


def own_guards(source):
    """Return the guards whose code no build that ships has, and among them the outermost that Kani's build has."""
    gone = [guard for guard in source.guards if absent(guard.needs)]
    return gone, [
        guard
        for guard in gone
        if reader.given(guard.needs, reader.KANI) is not False
        and not any(each.code < guard.code and guard.end <= each.end for each in gone)
    ]


def read(paths):
    """Return the source files that mention Kani, without those that only Kani's build loads."""
    sources = {}
    for path in paths:
        text = path.read_text(encoding="utf-8")
        if "kani" in text:
            sources[path] = reader.SourceFile(path, {}, text)
    declared = [module for source in sources.values() for module in source.declared]
    ships = set().union(*(module.shipped for module in declared))
    for path in set().union(*(module.kani for module in declared)) - ships:
        sources.pop(path, None)
    return sources


def find(paths):
    """Yield the path and line of each item, why it can change shipped code, and its text."""
    yield from listed(read(paths))


def listed(sources):
    """Yield the same for source files that `read` returned."""
    guards = {path: own_guards(source) for path, source in sources.items()}
    only_kani = {
        (subject_of(source.mask, holder), name)
        for path, source in sources.items()
        for guard in guards[path][0]
        if reader.given(guard.needs, reader.KANI) is not False
        and (holder := reader.holder_of(source.mask, guard.code)) is not None
        and reader.kind_of(source.mask, holder) == "trait"
        for name in names_of(source.mask, guard.code)
    }
    for path, source in sources.items():
        mask, (gone, own) = source.mask, guards[path]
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
        for guard in own:
            block = block_of(mask, guard.code)
            if any((block, name) in twins for name in names_of(mask, guard.code)):
                continue
            if why := reason(mask, shipped, guard, only_kani):
                yield path, guard.line, why, guard.shown
        for attribute in reader.ATTRIBUTE.finditer(mask):
            close = reader.after_closing(mask, attribute.end() - 1)
            layout = LAYOUT.match(source._compact(attribute.end(), close - 1))
            if layout and absent(reader.parsed(layout[1])):
                line = source._line(attribute.start())
                shown = source.text[attribute.start() : close]
                yield path, line, "it changes a layout", shown


def main():
    for each in map(Path, sys.argv[1:]):
        files = sorted(each.rglob("*.rs")) if each.is_dir() else [each]
        found = sorted(find(files))
        for path, line, why, shown in found:
            print(f"{path}:{line}: {why}: {shown}")
        print(f"{each}: {len(found)} lines, {len(files)} files")


if __name__ == "__main__":
    main()
