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

# How far a build holds a piece of code: not at all, depending on a setting other than Kani, or always.
NEVER, MAYBE, ALWAYS = range(3)
# The first word of an item. A block that starts with the same word is a statement.
ITEM = re.compile(
    r"(?:pub|fn|mod|impl|trait|struct|enum|union\s+\w|use|static|type|extern|macro_rules"
    r"|const(?!\s*\{)|unsafe(?!\s*\{)|async(?!\s*(?:move\b|\{)))(?!\w)"
)
DECLARATION = re.compile(r"\b(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+((?:r#)?\w+)\s*;")
CONDITION = re.compile(r"\bcfg(_select|_match)?\s*!\s*[(\[{]")


def holds(predicate, kani):
    """Say how far a compact cfg predicate holds in Kani's build or in the shipped one. Neither is a test build."""
    name, _, rest = predicate.partition("(")
    if rest and name in ("all", "any", "not"):
        values = [holds(part, kani) for part in arguments(rest[:-1])]
        if name == "not":
            return ALWAYS - values[0]
        if name == "all":
            return min(values, default=ALWAYS)
        return max(values, default=NEVER)
    known = {
        "kani": ALWAYS if kani else NEVER,
        "test": NEVER,
        "true": ALWAYS,
        "false": NEVER,
    }
    return known.get(predicate, MAYBE)


def differs(predicate):
    return holds(predicate, True) != holds(predicate, False)


def admits(attribute, kani):
    """Say how far a compact attribute lets the code that carries it into the build."""
    name, _, rest = attribute.partition("(")
    if name == "cfg":
        return holds(rest[:-1].rstrip(","), kani)
    if name == "cfg_attr":
        condition, *applied = arguments(rest[:-1])
        return max(
            ALWAYS - holds(condition, kani),
            min((admits(each, kani) for each in applied), default=ALWAYS),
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
    """A condition on a piece of code, and how far Kani's build and the shipped one hold that code."""

    start: int
    code: int
    end: int
    kani: int
    shipped: int
    # Whether the crate ships other code here than Kani compiles. An item of Kani's own is no difference.
    swaps: bool
    shown: str
    # Whether the code is for release builds only. Kani's version is mostly the same with a check added, so a harness
    # may reach that one.
    release: bool = False


class Declaration(NamedTuple):
    """A `mod <name>;` and the files that it can load in Kani's build and in the shipped one."""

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
                kani=self._files(declaration, paths, True),
                shipped=self._files(declaration, paths, False),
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
        kani, shipped = admits(compact, True), admits(compact, False)
        swaps = kani < shipped
        file = re.search(
            r'\bpath\s*=\s*"([^"]*)"', self.source.uncommented[opener:close]
        )
        if file and (module := DECLARATION.match(mask, code)):
            condition = arguments(compact.partition("(")[2][:-1] or "true")[0]
            paths.setdefault(module.start(), []).append((condition, file[1]))
            swaps |= differs(condition)
        if kani > shipped:
            # Code of Kani's own changes what ships as a statement of a function and as a branch of cfg_if!.
            swaps = not item and (
                mask[:start].rstrip().endswith("if")
                or any(f.body < code < f.end for f in self.functions)
            )
        # Kani builds with debug assertions on, so it leaves out the code for release builds too.
        as_kani = compact.replace("debug_assertions", "kani")
        release = not swaps and admits(as_kani, True) < shipped
        if not (swaps or release) and shipped != NEVER:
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
        self.guards.append(
            Guard(start, code, end, kani, shipped, swaps or release, shown, release)
        )

    def _read_condition(self, condition):
        """Keep a `cfg!` that differs under Kani, or a `cfg_select!` with an arm for Kani."""
        start, close = condition.start(), after_closing(self.mask, condition.end() - 1)
        compact = re.sub(r"\s+", "", self.mask[condition.end() : close - 1])
        if condition[1]:
            swaps = re.search(r"\bkani\b(?!::)", compact)
        else:
            swaps = differs(compact.rstrip(","))
        if swaps:
            shown = self._rest_of_line(self.text.rfind("\n", 0, start) + 1)
            self.guards.append(Guard(start, start, close, MAYBE, MAYBE, True, shown))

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

    def _files(self, declaration, paths, kani):
        """Return the files that a declaration can load in Kani's build or in the shipped one."""
        if any(
            (guard.kani if kani else guard.shipped) == NEVER
            for guard in self.guards
            if guard.start <= declaration.start() < guard.end
        ):
            return set()
        *outer, name = self._qualified(declaration).replace("r#", "").split("::")
        files = []
        for condition, path in paths.get(declaration.start(), ()):
            applies = holds(condition, kani)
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
            found = {p for p in found if p in self.loaded or not kani and p.is_file()}
            if found:
                return found
        return set()

    def _versions(self, guard):
        """Return what Kani compiles in place of the guarded functions, methods and modules, matched by name."""
        items = [
            (
                unsuffixed(item.name),
                normalized(self.source.uncommented[item.keyword : item.end]),
                item,
            )
            for item in (*self.functions, *self.modules)
        ]
        shipped = {
            (name, code)
            for name, code, item in items
            if guard.code <= item.keyword < guard.end
        }
        names = {name for name, _ in shipped}
        if module := DECLARATION.match(self.mask, guard.code):
            names.add(self._qualified(module))
        versions = [
            Version(
                name,
                self.path,
                range(self._line(item.keyword), self._line(item.end) + 1),
            )
            for name, code, item in items
            # Versions with the same code differ in their attributes or visibility only.
            if name in names and (name, code) not in shipped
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
            if guard.swaps and not any(
                other.shipped == NEVER or other.swaps and other.start < guard.start
                for other in self.guards
                if other is not guard and other.start <= guard.code < other.end
            ):
                yield Swap(
                    self.path,
                    self._line(guard.code),
                    " ".join(guard.shown.split()),
                    [] if guard.release else self._versions(guard),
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

    read(loaded.keys(), re.compile(r"\b(?:kani|debug_assertions)\b"))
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
