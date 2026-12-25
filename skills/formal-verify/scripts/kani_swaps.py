# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Find where Kani compiles other code from a crate's sources than the crate ships."""

import re
import sys
from pathlib import Path
from typing import NamedTuple

from rust_source import (
    ATTRIBUTE,
    after_closing,
    arguments,
    normalized,
    rust_functions,
    rust_masks,
    unsuffixed,
)

# How far a build holds a piece of code: not at all, depending on a setting that is not in SETTINGS, or always.
NEVER, MAYBE, ALWAYS = range(3)
# What is on in Kani's build, in a debug build with the same panic strategy, and in a release build as Cargo makes it.
KANI = frozenset({"true", "kani", "debug_assertions", "panic=abort"})
DEBUG = KANI - {"kani"}
RELEASE = frozenset({"true", "panic=unwind"})
SETTINGS = KANI | RELEASE | {"false", "test"}
# The first word of an item. A block that starts with the same word is a statement.
ITEM = re.compile(
    r"(?:pub|fn|mod|impl|trait|struct|enum|union\s+\w|use|static|type|extern|macro_rules"
    r"|const(?!\s*\{)|unsafe(?!\s*\{)|async(?!\s*(?:move\b|\{)))(?!\w)"
)
DECLARATION = re.compile(r"\b(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+((?:r#)?\w+)\s*;")
CONDITION = re.compile(r"\bcfg(_select|_match)?\s*!\s*[(\[{]")
PANIC = re.compile(r'\bpanic\s*=\s*"(?:abort|unwind)"')
LEAVES = re.compile(r"\b(?:return|break|continue)\b|\?")


def holds(predicate, build):
    """Say how far a compact cfg predicate holds in a build."""
    name, _, rest = predicate.partition("(")
    if rest and name in ("all", "any", "not"):
        values = [holds(part, build) for part in arguments(rest[:-1])]
        if name == "not":
            return ALWAYS - values[0]
        if name == "all":
            return min(values, default=ALWAYS)
        return max(values, default=NEVER)
    if predicate not in SETTINGS:
        return MAYBE
    return ALWAYS if predicate in build else NEVER


def differs(predicate, shipped):
    return holds(predicate, KANI) != holds(predicate, shipped)


def admits(attribute, build):
    """Say how far a compact attribute lets the code that carries it into a build."""
    name, _, rest = attribute.partition("(")
    if name == "cfg":
        return holds(rest[:-1].rstrip(","), build)
    if name == "cfg_attr":
        condition, *applied = arguments(rest[:-1])
        return max(
            ALWAYS - holds(condition, build),
            min((admits(each, build) for each in applied), default=ALWAYS),
        )
    return ALWAYS


def end_of(mask, i, stops):
    """Return where the code at i ends: after a stop character or a braced group, or at the end of its own block."""
    while i < len(mask) and mask[i] not in ")]}":
        if mask[i] in "([{":
            braced, i = mask[i] == "{", after_closing(mask, i)
            if braced and stops:
                return i
        elif mask[i] in stops:
            return i + 1
        else:
            i += 1
    return i


class Guard(NamedTuple):
    """A condition on a piece of code, and how far each build holds that code."""

    start: int
    code: int
    end: int
    held: dict
    # Whether the crate ships other code here than Kani compiles. An item of Kani's own is no difference.
    differs: bool
    shown: str


class Declaration(NamedTuple):
    """A `mod <name>;` and the files that it can load in Kani's build and in the shipped ones."""

    name: str
    line: int
    kani: set
    shipped: set


class Version(NamedTuple):
    """Code that Kani compiles in place of the code that ships."""

    name: str
    path: Path
    lines: range

    def includes(self, path, line):
        return path == self.path and line in self.lines


class Swap(NamedTuple):
    path: Path
    line: int
    shown: str
    versions: list


class SourceFile:
    def __init__(self, path, loaded, text):
        # path is a real path. loaded maps each file's real path to the one that Rust loaded, which can be a link.
        self.path, self.loaded, self.text = path, loaded, text
        self.source = rust_masks(text)
        self.mask = self.source.without_comments_or_strings
        for name in PANIC.finditer(self.source.uncommented):
            bare = name[0].replace('"', " ")
            self.mask = self.mask[: name.start()] + bare + self.mask[name.end() :]
        self.functions, self.modules, _ = rust_functions(self.source)
        self.guards, paths = [], {}
        for attribute in ATTRIBUTE.finditer(self.mask):
            self._read_attribute(attribute, paths)
        for condition in CONDITION.finditer(self.mask):
            self._read_condition(condition)
        self.declared = [
            Declaration(
                self._qualified(declaration),
                self._line(declaration.start()),
                kani=self._files(declaration, paths, KANI),
                shipped=self._files(declaration, paths, DEBUG)
                | self._files(declaration, paths, RELEASE),
            )
            for declaration in DECLARATION.finditer(self.mask)
        ]

    def _read_attribute(self, attribute, paths):
        """Keep the guard that an attribute puts on its code, and the file that it names for a declared module."""
        mask, start, opener = self.mask, attribute.start(), attribute.end() - 1
        close = after_closing(mask, opener)
        compact = re.sub(r"\s+", "", mask[opener + 1 : close - 1])
        if not compact.startswith(("cfg(", "cfg_attr(", "path=")):
            return
        inner = attribute[1]
        code = close if inner else self._after_attributes(close)
        item = ITEM.match(mask, code)
        held = {build: admits(compact, build) for build in (KANI, DEBUG, RELEASE)}
        different = held[KANI] < max(held[DEBUG], held[RELEASE])
        file = re.search(
            r'\bpath\s*=\s*"([^"]*)"', self.source.uncommented[opener:close]
        )
        if file and (module := DECLARATION.match(mask, code)):
            condition = arguments(compact.partition("(")[2][:-1] or "true")[0]
            paths.setdefault(module.start(), []).append((condition, file[1]))
            different |= any(held[b] and differs(condition, b) for b in held)
        if (
            held[KANI] > min(held[DEBUG], held[RELEASE])
            and not item
            and (
                self._follows_if(start)
                or any(f.body < code < f.end for f in self.functions)
            )
        ):
            # A statement or a branch of cfg_if! that is Kani's own changes what ships.
            different |= held[KANI] > held[DEBUG] or not self._only_adds(start, code)
        if not different and min(held.values()) == ALWAYS:
            return
        if inner:
            stops = ""
        elif item:
            # The generics of an item can hold commas. Other code, such as a field, can end at one.
            stops = ";"
        else:
            stops = ";,"
        end = end_of(mask, code, stops)
        shown = f"{self.text[start:close]} {self._rest_of_line(code)}"
        self.guards.append(Guard(start, code, end, held, different, shown))

    def _read_condition(self, condition):
        """Keep a `cfg!` that differs under Kani, or a `cfg_select!` with an arm for one of the builds."""
        start, close = condition.start(), after_closing(self.mask, condition.end() - 1)
        compact = re.sub(r"\s+", "", self.mask[condition.end() : close - 1])
        if condition[1]:
            different = re.search(
                r"\b(?:kani|debug_assertions|panic=(?:abort|unwind))\b(?!::)", compact
            )
        else:
            predicate = compact.rstrip(",")
            added = (
                holds(predicate, KANI) > holds(predicate, RELEASE)
                and self._follows_if(start)
                and self._only_adds(start, close)
            )
            different = differs(predicate, DEBUG) or (
                differs(predicate, RELEASE) and not added
            )
        if different:
            shown = self._rest_of_line(self.text.rfind("\n", 0, start) + 1)
            held = dict.fromkeys((KANI, DEBUG, RELEASE), MAYBE)
            self.guards.append(Guard(start, start, close, held, True, shown))

    def _follows_if(self, start):
        return self.mask[:start].rstrip().endswith("if")

    def _only_adds(self, start, code):
        """Say whether code for debug builds is an extra check: it has no `else` and does not leave what it is in."""
        end = end_of(self.mask, code, ";,")
        if self._follows_if(start) and re.compile(r"\s*else\b").match(self.mask, end):
            return False
        return not LEAVES.search(self.mask, code, end)

    def _after_attributes(self, i):
        while attribute := re.compile(r"\s*#\s*\[").match(self.mask, i):
            i = after_closing(self.mask, attribute.end() - 1)
        while self.mask[i : i + 1].isspace():
            i += 1
        return i

    def _rest_of_line(self, position):
        return self.text[position:].partition("\n")[0]

    def _line(self, position):
        return self.mask.count("\n", 0, position) + 1

    def _qualified(self, declaration):
        """Return the path of a declared module, as rust_functions gives it for an inline one."""
        around = [m for m in self.modules if m.body < declaration.start() < m.end]
        outer = max(around, key=lambda module: module.start, default=None)
        return f"{outer.name}::{declaration[1]}" if outer else declaration[1]

    def _held(self, position, build):
        """Say how far a build holds the code at a position."""
        around = (g.held[build] for g in self.guards if g.start <= position < g.end)
        return min(around, default=ALWAYS)

    def _files(self, declaration, paths, build):
        """Return the files that a declaration can load in a build."""
        if self._held(declaration.start(), build) == NEVER:
            return set()
        *outer, name = self._qualified(declaration).replace("r#", "").split("::")
        files = []
        for condition, path in paths.get(declaration.start(), ()):
            applies = holds(condition, build)
            if applies != NEVER:
                files.append(path)
            if applies == ALWAYS:
                break
        else:
            files += [f"{name}.rs", f"{name}/mod.rs"]
        here = self.loaded.get(self.path, self.path)
        folders = [here.with_suffix("").joinpath(*outer), here.parent.joinpath(*outer)]
        if here.name in ("lib.rs", "main.rs", "mod.rs"):
            folders.reverse()
        for folder in folders:
            found = {(folder / file).resolve() for file in files}
            # Kani does not load the file of a module that it replaces.
            found = {
                p for p in found if p in self.loaded or build != KANI and p.is_file()
            }
            if found:
                return found
        return set()

    def _versions(self, guard):
        """Return what Kani compiles in place of the guarded functions, methods and modules, matched by name.

        A version that ships in a debug build is none. It is mostly the release version with a check added.
        """
        # Where the guarded code is in every debug build that has its module, no other version ships in one.
        always = all(
            each.held[DEBUG] == ALWAYS
            for each in self.guards
            if each.code == guard.code
        )
        items = [
            (unsuffixed(item.name), item) for item in (*self.functions, *self.modules)
        ]
        guarded = [
            (name, item)
            for name, item in items
            if guard.code <= item.keyword < guard.end
        ]
        names = {name for name, _ in guarded}
        if module := DECLARATION.match(self.mask, guard.code):
            names.add(self._qualified(module))

        def code(item):
            return normalized(self.source.uncommented[item.keyword : item.end])

        # Versions with the same code differ in their attributes or visibility only.
        shipped = {(name, code(item)) for name, item in guarded}
        versions = [
            Version(
                name,
                self.path,
                range(self._line(item.keyword), self._line(item.end) + 1),
            )
            for name, item in items
            if name in names
            and (
                always
                or self._held(item.keyword, KANI) > self._held(item.keyword, DEBUG)
            )
            and (name, code(item)) not in shipped
        ]
        for name in sorted(names):
            same = [module for module in self.declared if module.name == name]
            only_kani = set().union(*(module.kani for module in same))
            only_kani.difference_update(*(module.shipped for module in same))
            versions += [
                Version(name, path, range(1, sys.maxsize)) for path in sorted(only_kani)
            ]
        return versions

    def swaps(self):
        for guard in self.guards:
            if not guard.differs:
                continue
            around = [
                other
                for other in self.guards
                if other is not guard and other.start <= guard.code < other.end
            ]
            ships = any(
                all(other.held[build] for other in around) for build in (DEBUG, RELEASE)
            )
            outer = any(other.differs and other.start < guard.start for other in around)
            if ships and not outer:
                yield Swap(
                    self.path,
                    self._line(guard.code),
                    " ".join(guard.shown.split()),
                    self._versions(guard),
                )


def find(paths):
    """Return each place in the crate's compiled source files where Kani compiles other code than the crate ships.

    A file that only test or Kani builds load ships nothing, so it holds none.
    """
    loaded = {path.resolve(): path for path in paths}
    files = {}

    def read(paths, pattern):
        for path in paths - files.keys():
            try:
                text = path.read_text(encoding="utf-8")
                if pattern.search(text):
                    files[path] = SourceFile(path, loaded, text)
            except ValueError as error:
                raise ValueError(f"{path}: {error}") from error

    read(loaded.keys(), re.compile(rf"\b(?:kani|debug_assertions)\b|{PANIC.pattern}"))
    swaps = [swap for file in files.values() for swap in file.swaps()]
    if not swaps:
        return []
    read(loaded.keys(), DECLARATION)
    declared = [module for file in files.values() for module in file.declared]
    pending = set(loaded).difference(*(m.kani | m.shipped for m in declared))
    shipped = set()
    while pending:
        path = pending.pop()
        shipped.add(path)
        read({path} - loaded.keys(), DECLARATION)
        if path in files:
            pending.update(*(m.shipped - shipped for m in files[path].declared))
    for swap in swaps:
        # A replaced module brings the files of its own modules along, so the list grows while it is read.
        for version in swap.versions:
            seen = {each.path for each in swap.versions}
            inner = files[version.path].declared if version.path in files else ()
            swap.versions.extend(
                Version(version.name, path, range(1, sys.maxsize))
                for module in inner
                if module.line in version.lines
                for path in sorted(module.kani - shipped - seen)
            )
    return sorted(
        (swap for swap in swaps if swap.path in shipped),
        key=lambda swap: (swap.path, swap.line),
    )
