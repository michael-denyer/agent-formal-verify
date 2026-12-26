# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Find where Kani compiles other code from a crate's sources than the crate ships."""

import re
import sys
from functools import cache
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


def settings(*, kani, debug, abort):
    """Return the values of the settings that tell Kani's build and the ones that ship apart.

    Any other setting, such as a feature or a target, can have any value, but it has the same one in each build.
    """
    return {
        "_": True,
        "true": True,
        "false": False,
        "test": False,
        "kani": kani,
        "debug_assertions": debug,
        "panic=abort": abort,
        "panic=unwind": not abort,
    }


KANI = settings(kani=True, debug=True, abort=True)
# The debug builds that Cargo can make, then all its builds. The first of each is Kani's build without `kani`.
DEBUG = [settings(kani=False, debug=True, abort=abort) for abort in (True, False)]
SHIPPED = [
    *DEBUG,
    *(settings(kani=False, debug=False, abort=abort) for abort in (True, False)),
]

PUBLIC = r"(?:pub\b\s*(?:\([^)]*\)\s*)?)?"
# The first words of an item. `const`, `unsafe` and `async` can also open a block, which is a statement.
ITEM = re.compile(
    PUBLIC
    + r"(?:fn|mod|impl|trait|struct|enum|union(?=\s+\w)|use|static|type|extern|macro_rules"
    r"|const(?!\s*\{)|unsafe(?!\s*\{)|async(?!\s*(?:move\b|\{)))(?!\w)"
)
# The word that says what kind an item is, after those that qualify it. A block of foreign functions has none.
KIND = re.compile(
    PUBLIC + r'(?:(?:const|async|unsafe|extern)\b\s*(?:"[^"]*"\s*)?)*(\w*)'
)
# Code that ends at its `;`, whatever braced groups it holds.
TO_SEMICOLON = re.compile(
    PUBLIC
    + r"(?:let|use|static|type|const(?!\s*\{|\s+(?:unsafe|async|extern|fn)\b))(?!\w)"
)
# Code that ends with a braced group: a header and its body, a block or a macro call.
BLOCK = re.compile(
    r"(?:'\w+\s*:\s*)?(?:(if|while|for|match)\b"
    r"|(?:(?:unsafe|const|loop|async(?:\s+move)?)\s*|(?:::\s*)?(?:\$?\w+\s*::\s*)*\$?\w+\s*!\s*)?\{)"
)
IN_HEADER = re.compile(r"[()\[\]{};]|=>|\b(?:if|while|for(?!\s*<)|match)\b")
# A braced group in a header is an operand after one of these, and part of a pattern before one of the others.
BEFORE_OPERAND = re.compile(
    r"(?:\b(?:unsafe|const|async|move|loop|else|in|if|while|match)|[=&|!<+*/%^(,-])\s*$"
)
AFTER_PATTERN = re.compile(r"\s*(?:=(?!=)|\|(?!\|)|in\b)")
# Braces before one of these belong to a pattern or a type, and end no statement.
SAME_STATEMENT = re.compile(r"\s*(?:[=|>]|:(?!:))")
NAME = r"((?:r#|\$)?\w+)"
# The last name of a path.
LAST = rf"(?:(?:\$?\w+\s*)?::\s*)*{NAME}"
DESTRUCTOR = re.compile(rf"\bDrop\s+for\s+{LAST}")
MEMBER = re.compile(rf"[^(){{}}<>;,=:]*?\b(?:fn|const|type)\s+{NAME}")
# The name of a trait, or of the one that an `impl` is for, in a header without generics.
TRAIT = re.compile(rf"\btrait\s+{NAME}|\bimpl\s+{LAST}\s+for\b")
ELSE = re.compile(r"\s*else\b\s*")
AT_AN_END = re.compile(r"[()\[\]{};,]|=>")
DECLARATION = re.compile(r"\b(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+((?:r#)?\w+)\s*;")
CONDITION = re.compile(r"\bcfg(_select|_match|_aliases)?\s*!\s*[(\[{]")
# Only debug builds run the arguments of such a macro.
DEBUG_ASSERTION = re.compile(r"\bdebug_assert(?:_eq|_ne|_matches)?\s*!\s*[(\[{]")
# With this variable Cargo tells a build script that the crate is built with `--cfg kani`.
KANI_VARIABLE = re.compile(r"(?<!rerun-if-env-changed=)\bCARGO_CFG_KANI\b")
PANIC = r'\bpanic\s*=\s*"(?:abort|unwind)"'
PATH = re.compile(r'\bpath\s*=\s*(?:r#*)?"([^"]*)"')
CFG_ATTR = re.compile(r"\bcfg_attr\s*$")
# A `?` at the start of an operand, as in `trace!(?x)`, belongs to a macro.
LEAVES = re.compile(
    r"\b(return|break|continue)\b(?:\s*'(\w+))?|(?<![(,=\s])\s*\?(?!\s*Sized\b)"
)
ASSIGNMENT = re.compile(r"(?<![=!<>.])(?:[-+*/%&|^]|<<|>>)?=(?![=>])")
# The text before the brackets of a macro call, or before brackets in an attribute. They can hold `name = value`.
TAKES_NAMES = re.compile(r"(?:\w\s*!\s*|#\s*(?:!\s*)?\[[^\]]*)$")
LOOP = re.compile(r"\b(?:loop|while|for(?!\s*<))\b")
# A function, or the arguments of a closure where an operand can start.
FUNCTION = re.compile(
    r"\bfn\s+\w|(?:[(\[{,;=&:]|=>|\b(?:move|mut|return|else|in)\b)\s*\|[^|;{}]*\|\s*"
)


def parsed(compact):
    """Return a compact cfg predicate as the name of a setting, or as a tuple of `all`, `any` or `not` and its parts."""
    name, _, rest = compact.partition("(")
    if rest and name in ("all", "any", "not"):
        return (name, *map(parsed, arguments(rest[:-1])))
    return compact


def given(predicate, values):
    """Put the values of settings into a predicate, and return True, False or what is left of it.

    The value of a setting can be a predicate itself.
    """
    if isinstance(predicate, bool):
        return predicate
    if isinstance(predicate, str):
        return given(values[predicate], values) if predicate in values else predicate
    name, *parts = predicate
    parts = [given(part, values) for part in parts]
    if name == "not":
        return not parts[0] if isinstance(parts[0], bool) else ("not", parts[0])
    decisive = name == "any"
    if decisive in parts:
        return decisive
    parts = [part for part in parts if not isinstance(part, bool)]
    return (name, *parts) if parts else not decisive


@cache
def possible(*predicates):
    """Say whether some values of the settings make all of the predicates true."""
    left = given(("all", *predicates), {})
    if isinstance(left, bool):
        return left
    name = left
    while isinstance(name, tuple):
        name = name[1]
    return any(possible(given(left, {name: value})) for value in (True, False))


def varies(predicate):
    """Say whether a predicate can have another value in a build that ships than in Kani's."""
    return any(given(predicate, build) != given(predicate, KANI) for build in SHIPPED)


def requires(attribute):
    """Return the predicate under which a compact attribute lets the code that carries it into a build."""
    name, _, rest = attribute.partition("(")
    if name == "cfg":
        return parsed(rest[:-1].rstrip(","))
    if name == "cfg_attr":
        condition, *applied = arguments(rest[:-1])
        applied = ("all", *map(requires, applied))
        return ("any", ("not", parsed(condition)), applied)
    return True


def lays_out(attribute):
    """Return the predicate under which a compact attribute sets the layout of the type that carries it."""
    name, _, rest = attribute.partition("(")
    if name != "cfg_attr":
        return name == "repr"
    condition, *applied = arguments(rest[:-1])
    return ("all", parsed(condition), ("any", *map(lays_out, applied)))


def type_named(name):
    """Return the pattern of a type's declaration."""
    return re.compile(rf"\b(?:struct|enum|union)\s+{re.escape(name)}\b")


def replaces(new, old):
    """Say whether Kani compiles one definition of a name in place of another that ships, from what each one needs.

    A definition that ships in debug builds replaces none. It is mostly the release version with a check added.
    """
    in_debug, old_in_debug = given(new, DEBUG[0]), given(old, DEBUG[0])
    # No build can have two definitions of a name. Where a debug build could have the new one only together with the old
    # one, a build script sets a name for Kani that the new one needs.
    alias = not possible(in_debug, ("not", old_in_debug))
    of_kani = alias or ("not", in_debug)
    return any(
        possible(
            given(new, KANI), ("not", given(old, KANI)), given(old, build), of_kani
        )
        for build in SHIPPED
    )


def body_of(mask, header, i):
    """Return where the body opens whose header holds i, or None when there is none."""
    inner = 0
    while token := IN_HEADER.search(mask, i):
        i = token.end()
        if token[0].isalpha():
            inner += 1
        elif token[0] not in "([{":
            return None
        else:
            i = after_closing(mask, token.start())
            if (
                token[0] == "{"
                and not BEFORE_OPERAND.search(mask, header, token.start())
                and not AFTER_PATTERN.match(mask, i)
            ):
                if not inner:
                    return token.start()
                inner -= 1
    return None


def end_of_block(mask, i):
    """Return where the code at i ends if it ends with a braced group, or None."""
    end = None
    while block := BLOCK.match(mask, i):
        if block[1]:
            opener = body_of(mask, block.start(1), block.end())
        else:
            opener = block.end() - 1
        if opener is None:
            break
        end = after_closing(mask, opener)
        other = ELSE.match(mask, end)
        if block[1] != "if" or not other:
            break
        i = other.end()
    return end


def end_of(mask, start):
    """Return where the code at start ends: an item, a statement, an arm of a `match`, a field or an argument."""
    item, to_semicolon = ITEM.match(mask, start), TO_SEMICOLON.match(mask, start)
    i = start
    if not item and not to_semicolon and (end := end_of_block(mask, start)):
        if not re.compile(r"\s*[.?]").match(mask, end):
            return end
        i = end
    while token := AT_AN_END.search(mask, i):
        i = token.end()
        if token[0] in ")]}":
            return token.start()
        if token[0] == ";":
            return i
        if token[0] == "=>":
            return end_of(mask, after_spaces(mask, i))
        if token[0] == ",":
            if not item and not to_semicolon and not in_generics(mask, start, i):
                return i
        else:
            i = after_closing(mask, token.start())
            # A braced argument in the generics of an item stands before another argument or the closing angle.
            generic = re.compile(r"\s*[,>]").match(mask, i)
            if token[0] == "{" and item and not to_semicolon and not generic:
                return i
    return len(mask)


def after_spaces(mask, i):
    while mask[i : i + 1].isspace():
        i += 1
    return i


def in_generics(mask, start, i):
    """Say whether i stands between the angles of a call's generics, such as `f::<A, B>()`, in the code from start."""
    angles = mask[mask.find("::<", start, i) : i].replace("->", "")
    return "::<" in angles and angles.count("<") > angles.count(">")


def start_of(mask, i):
    """Return where the statement, or the header of a group, that holds i starts."""
    while i > 0 and mask[i - 1] not in ";{([":
        if mask[i - 1] == "}" and not SAME_STATEMENT.match(mask, i):
            break
        i = opener_of(mask, i - 1) if mask[i - 1] in ")]}" else i - 1
    return max(i, 0)


def opener_of(mask, i):
    """Return where the brackets around i open, or -1 when there are none."""
    i, depth = i - 1, 0
    while i >= 0 and (depth or mask[i] not in "([{"):
        depth += (mask[i] in ")]}") - (mask[i] in "([{")
        i -= 1
    return i


def after_attributes(mask, i):
    while attribute := re.compile(r"\s*#\s*!?\s*\[").match(mask, i):
        i = after_closing(mask, attribute.end() - 1)
    return after_spaces(mask, i)


def holder_of(mask, i):
    """Return where the code starts whose brackets hold i, or None when none do."""
    opener = opener_of(mask, i)
    return None if opener < 0 else after_attributes(mask, start_of(mask, opener))


def kind_of(mask, i):
    """Return the word that says what kind of item starts at i, or "" when none does."""
    found = KIND.match(mask, i)
    return found[1] if found else ""


def runs(mask, code):
    """Say whether some code is part of what a function runs or a macro makes, and not of a type or a module."""
    holder = holder_of(mask, code)
    if holder is None or ITEM.match(mask, code):
        return False
    if not ITEM.match(mask, holder):
        # A variant holds its fields in brackets of its own.
        holder = holder_of(mask, holder)
        return holder is None or kind_of(mask, holder) != "enum"
    types = ("struct", "enum", "union", "mod", "impl", "trait", "")
    return kind_of(mask, holder) not in types


def chooses(mask, code, end):
    """Say whether some code is an arm of a `match`, or a branch of `cfg_if!` before an `else`."""
    i = code
    while token := AT_AN_END.search(mask, i, end):
        if token[0] == "=>":
            return True
        i = token.end()
        if token[0] in "([{":
            i = after_closing(mask, token.start())
    return ELSE.match(mask, end)


def end_of_if(mask, start, close):
    """Return where the `if` ends whose body runs more often when the `cfg!` between start and close holds.

    Return None when the `cfg!` can do anything else, such as choose between the body and an `else`.
    """
    last, i = None, start_of(mask, start)
    while token := re.compile(r"[(\[]|\bif\b").search(mask, i, start):
        i = token.end()
        if token[0] == "if":
            last = i
        else:
            i = after_closing(mask, token.start())
    if last is None or not re.search(r"^\s*$|(?:&&|\|\|)\s*$", mask[last:start]):
        return None
    if not re.compile(r"\s*(?:&&|\|\||\{)").match(mask, close):
        return None
    opener = body_of(mask, close, close)
    if opener is None:
        return None
    end = after_closing(mask, opener)
    return None if ELSE.match(mask, end) else end


def leaves(mask, start, end):
    """Say whether the code between two positions leaves a function or a loop that it does not hold."""
    loops = [
        range(loop.start(), end_of_block(mask, loop.start()) or loop.end())
        for loop in LOOP.finditer(mask, start, end)
    ]
    functions = []
    for function in FUNCTION.finditer(mask, start, end):
        body, named = function.end(), function[0].startswith("fn")
        close = end_of(mask, function.start() if named else body)
        # A bar can also start the pattern of an arm, as in `| 0 | 1 => 2`.
        if named or not chooses(mask, body, close):
            functions.append(range(body, close))
    for leave in LEAVES.finditer(mask, start, end):
        before = leave.start() - 1
        # The `?` of `$( .. )?` in a macro says that the code in the brackets is optional.
        if mask[before] == ")" and mask[opener_of(mask, before) - 1] == "$":
            continue
        if leave[1] not in ("break", "continue"):
            held = any(leave.start() in function for function in functions)
        elif leave[2]:
            held = re.search(rf"'{leave[2]}\s*:", mask[start : leave.start()])
        else:
            held = any(leave.start() in loop for loop in loops)
        if not held:
            return True
    return False


def without_groups(code):
    """Return some code without its brackets and what is in them."""
    group = r"\([^()]*\)|\[[^][]*\]|\{[^{}]*\}"
    while (outside := re.sub(group, "", code)) != code:
        code = outside
    return code


def assigns(mask, start, end):
    """Say whether the code between two positions assigns to a variable that it does not declare."""
    for sign in ASSIGNMENT.finditer(mask, start, end):
        statement = start_of(mask, sign.start())
        before = without_groups(mask[statement : sign.start()])
        *earlier, target = re.split(r"\||=>", before)
        # In brackets, as in `trace!(a || b, size = 3)`, a name belongs to a macro or an attribute. A call such as
        # `f(a | b, size = 3)` assigns. Reading only the end of the text before them keeps a long file fast.
        named = not earlier or (
            sign[0] == "="
            and re.search(r',[\w\s.$#"]*$', target)
            and TAKES_NAMES.search(mask, max(statement - 200, 0), statement - 1)
        )
        if named and mask[statement - 1] in "([":
            continue
        # A bar can stand between two patterns, and not only before the body of a closure.
        pattern = re.split(rf"=>|{ASSIGNMENT.pattern}", before)[-1]
        declares = re.compile(r"(?<!#)\b(?:let|const|static|type)\b")
        if declares.search(target) or declares.search(pattern) or target.strip() == "_":
            continue
        name = re.match(r"\s*(\w+)", target)
        if not name or not re.search(
            rf"\blet\s+{name[1]}\b|(?<!&)\bmut\s+{name[1]}\b", mask[start:end]
        ):
            return True
    return False


class Member(NamedTuple):
    """A function, a constant or a type of a trait, or of an `impl` for one."""

    trait: str
    name: str
    # Where the block of the `impl` opens, or None for a member of the trait itself.
    block: object


class Guard(NamedTuple):
    """Code with a predicate that decides what a build compiles there."""

    code: int
    end: int
    # What a build needs to have the code at all.
    needs: object
    decides: object
    # The builds that ship other code than Kani compiles when the predicate holds for Kani alone.
    added: list
    line: int
    shown: str
    member: object = None


class Declaration(NamedTuple):
    """A `mod <name>;` in a source file."""

    start: int
    name: str
    line: int
    # For the default file and each one that an attribute names: what a build needs to load it, and the paths where Kani
    # and the builds that ship find it.
    files: list

    @property
    def kani(self):
        return set().union(*(kani for _, kani, _ in self.files))

    @property
    def shipped(self):
        return set().union(*(shipped for *_, shipped in self.files))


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
        # The code with nothing but the characters of names in its strings, so that no string looks like code.
        self.names, i = "", 0
        for start, end in self.source.literals:
            string = re.sub(r"[^\w.+-]", " ", self.source.uncommented[start:end])
            self.names += self.source.uncommented[i:start] + string
            i = end
        self.names += self.source.uncommented[i:]
        self.functions, self.modules, _ = rust_functions(self.source)
        self.guards, self.paths, marked = [], {}, {}
        for attribute in ATTRIBUTE.finditer(self.mask):
            close = after_closing(self.mask, attribute.end() - 1)
            compact = self._compact(attribute.end(), close - 1)
            if compact.startswith(("cfg(", "cfg_attr(", "path=")):
                inner = bool(attribute[1])
                code = close if inner else after_attributes(self.mask, close)
                attributes = marked.setdefault((code, inner), [])
                attributes.append((attribute.start(), close, compact))
        for (code, inner), attributes in marked.items():
            self._read_attributes(code, inner, attributes)
        for condition in CONDITION.finditer(self.mask):
            self._read_condition(condition)
        for assertion in DEBUG_ASSERTION.finditer(self.mask):
            start = assertion.start()
            close = after_closing(self.mask, assertion.end() - 1)
            if not self._checks(start, close):
                decides, place = "debug_assertions", self._place(start, close)
                self.guards.append(Guard(start, close, True, decides, SHIPPED, *place))
        for variable in KANI_VARIABLE.finditer(self.source.uncommented):
            start, end = variable.span()
            place = self._place(start, end)
            self.guards.append(Guard(start, end, True, "kani", SHIPPED, *place))
        self.declared = [
            self._read_declaration(each) for each in DECLARATION.finditer(self.mask)
        ]

    def _compact(self, start, end):
        return re.sub(r"\s+", "", self.names[start:end])

    def _read_attributes(self, code, inner, attributes):
        """Keep the guard that attributes put on their code, and the files that they name for a declared module."""
        needs, paths, shown = [], [], []
        for start, close, compact in attributes:
            if varies(layout := lays_out(compact)):
                text = f"{self.text[start:close]} {self._rest_of_line(code)}"
                place = self._line(code), text
                self.guards.append(Guard(code, code, True, layout, SHIPPED, *place))
            needs.append(given(requires(compact), {}))
            declares = DECLARATION.match(self.mask, code)
            found = self._paths(start, close) if declares else []
            paths += found
            if found or needs[-1] is not True:
                shown.append(self.text[start:close])
        if not shown:
            return
        self.paths[code] = paths
        needs = given(("all", *needs), {})
        if not inner:
            end = end_of(self.mask, code)
        elif (opener := opener_of(self.mask, code)) >= 0:
            end = after_closing(self.mask, opener)
        else:
            end = len(self.mask)
        added, member = [], None
        guarded = holder_of(self.mask, code) if inner else code
        varying = guarded is not None and varies(needs)
        if varying and runs(self.mask, guarded):
            only_checks = not chooses(self.mask, code, end) and self._checks(code, end)
            added = DEBUG if only_checks else SHIPPED
        # An item or a field of Kani's own changes nothing that ships, but for a member in place of a trait's default.
        elif varying and (member := self._member(guarded)):
            added = DEBUG
        place = self._line(code), " ".join([*shown, self._rest_of_line(code)])
        self.guards.append(Guard(code, end, needs, needs, added, *place, member))
        earlier = []
        for condition, _ in paths:
            # Rust uses the first path that a build has.
            decides = ("all", condition, *earlier)
            self.guards.append(Guard(code, end, True, decides, SHIPPED, *place))
            earlier.append(("not", condition))

    def _member(self, code):
        """Return the member of a trait, or of an `impl` for one, that starts at a position, or None."""
        member, block = MEMBER.match(self.mask, code), opener_of(self.mask, code)
        if not member or block < 0:
            return None
        header = self.mask[start_of(self.mask, block) : block].replace("->", "")
        # The generics can hold the word `for` too, and need no space after them.
        header = without_groups(header.translate(str.maketrans({"<": "[", ">": "] "})))
        found = TRAIT.search(header)
        if not found:
            return None
        return Member(found[1] or found[2], member[1], None if found[1] else block)

    def _paths(self, start, close):
        """Return the paths that an attribute gives a module, each after what a build needs to use it."""
        paths, outermost = [], self.mask.index("[", start)
        for path in PATH.finditer(self.source.uncommented, start, close):
            needs, inner = [], path.start()
            while (opener := opener_of(self.mask, inner)) > outermost:
                before = arguments(self._compact(opener + 1, inner))
                if not before or not CFG_ATTR.search(self.mask, start, opener):
                    # The path is a setting in the condition, or belongs to the attribute of a tool.
                    break
                needs.append(parsed(before[0]))
                inner = opener
            else:
                paths.append((("all", *needs), [path[1]]))
        return paths

    def _read_condition(self, condition):
        """Keep a `cfg!`, the arms of a `cfg_select!`, or the names that a `cfg_aliases!` sets."""
        start, close = condition.start(), after_closing(self.mask, condition.end() - 1)
        i = condition.end()
        place = self._place(start, start)
        if not condition[1]:
            predicate = parsed(self._compact(i, close - 1).rstrip(","))
            end = end_of_if(self.mask, start, close)
            added = DEBUG if end and self._checks(close, end) else SHIPPED
            self.guards.append(Guard(start, close, True, predicate, added, *place))
            return
        if condition[1] == "_aliases":
            names, blocks = {}, []
            while (brace := self.mask.find("{", i, close)) >= 0:
                name = self._compact(i, brace).strip(",:")
                i = after_closing(self.mask, brace)
                names[name] = parsed(self._compact(brace + 1, i - 1))
                blocks.append((brace, i, names[name]))
            for start, end, predicate in blocks:
                # A name can stand for the other names of its macro.
                decides, place = given(predicate, names), self._place(start, end)
                self.guards.append(Guard(start, end, True, decides, SHIPPED, *place))
            return
        earlier = []
        while (arrow := self.mask.find("=>", i, close)) >= 0:
            arm = self._compact(i, arrow).lstrip(",")
            arm = requires(arm if arm.startswith("cfg(") else f"cfg({arm})")
            needs, i = ("all", arm, *earlier), end_of(self.mask, arrow)
            self.guards.append(Guard(arrow, i, needs, needs, SHIPPED, *place))
            earlier.append(("not", arm))

    def _read_declaration(self, declaration):
        """Find the files that a declared module can load."""
        start = declaration.start()
        around = [m for m in self.modules if m.body < start < m.end]
        outer = max(around, key=lambda module: module.start, default=None)
        name = f"{outer.name}::{declaration[1]}" if outer else declaration[1]
        *folder, last = name.replace("r#", "").split("::")
        named = self.paths.get(start, [])
        needs, files = self._around(start), []
        for condition, names in (*named, (True, [f"{last}.rs", f"{last}/mod.rs"])):
            loads = ("all", needs, condition)
            kani, shipped = set(), set()
            if possible(given(loads, KANI)):
                # Kani does not load the file of a module that it replaces.
                kani = self._found(folder, names, self.loaded.__contains__)
            if any(possible(given(loads, build)) for build in SHIPPED):
                shipped = self._found(folder, names, Path.is_file)
            files.append((loads, kani, shipped))
            needs = ("all", needs, ("not", condition))
        return Declaration(start, name, self._line(start), files)

    def _found(self, folder, names, is_there):
        """Return the files with these names that are there, in the first folder of a module that has one."""
        here = self.loaded.get(self.path, self.path)
        folders = [
            here.with_suffix("").joinpath(*folder),
            here.parent.joinpath(*folder),
        ]
        if here.name in ("lib.rs", "main.rs", "mod.rs"):
            folders.reverse()
        for each in folders:
            if found := set(
                filter(is_there, ((each / name).resolve() for name in names))
            ):
                return found
        return set()

    def _checks(self, start, end):
        """Say whether some code can only stop the program or do nothing, as far as its text shows."""
        return not leaves(self.mask, start, end) and not assigns(self.mask, start, end)

    def _place(self, start, end):
        """Return the line number of start, and the text of the whole lines from start to end."""
        line_start = self.text.rfind("\n", 0, start) + 1
        return self._line(start), self.text[line_start:end] + self._rest_of_line(end)

    def _rest_of_line(self, position):
        return self.text[position:].partition("\n")[0]

    def _line(self, position):
        return self.mask.count("\n", 0, position) + 1

    def _around(self, position, but=None):
        """Return what a build needs to have the code at a position, but for what one guard asks."""
        around = (g for g in self.guards if g.code <= position < g.end and g is not but)
        return ("all", *(guard.needs for guard in around))

    def _differs(self, guard, traits):
        """Say whether a build that ships can have other code here than Kani's build with the same features and target."""
        if not varies(guard.decides):
            return False
        around = self._around(guard.code, guard)
        kani = given(guard.decides, KANI)
        falls_back = self._falls_back(guard, traits)
        for build in SHIPPED:
            ships = given(guard.decides, build)
            both = given(around, KANI), given(around, build)
            if possible(*both, ships, ("not", kani)):
                return True
            if build in guard.added and possible(
                *both, kani, ("not", ships), given(falls_back, build)
            ):
                return True
        return False

    def _falls_back(self, guard, traits):
        """Return what a build that lacks a member of Kani's needs to have the default of its trait instead."""
        if not guard.member:
            return True
        in_trait = traits.get(guard.member._replace(block=None), [True])
        versions = [each.needs for each in self.guards if each.member == guard.member]
        return ("all", ("any", *in_trait), ("not", ("any", *versions)))

    def matches(self, pattern, loads):
        """Return each match of a pattern with what a build needs to have it, where loads is what it needs for the file."""
        return [
            (each, ("all", loads, self._around(each.start())))
            for each in pattern.finditer(self.mask)
        ]

    def _beside(self, position, matches):
        """Return what a build needs to have each of some matches that stand in the same block as a position."""
        block = opener_of(self.mask, position)
        return [
            needs
            for each, needs in matches
            if opener_of(self.mask, each.start()) == block
        ]

    def destructors(self, loads, types):
        """Yield the destructors in Kani's build of types that a debug build has without a version of them.

        loads is what a build needs to load this file. types returns what it needs for each type of a name in any file.
        """
        destructors = self.matches(DESTRUCTOR, loads)
        for destructor, needs in destructors:
            if not varies(needs):
                continue
            name, start = destructor[1], destructor.start()
            # A name without a path is that of the type beside it, if there is one.
            beside = self._beside(start, self.matches(type_named(name), loads))
            declared = beside if "::" not in destructor[0] else []
            # No file declares a type that a macro call makes.
            declared = declared or types(name) or [True]
            # In another block or with another path, the same name can belong to another type.
            alike = [each for each in destructors if each[0][0] == destructor[0]]
            versions = self._beside(start, alike)
            lacks = ("all", ("any", *declared), ("not", ("any", *versions)))
            has = given(needs, KANI)
            if any(possible(has, given(lacks, build)) for build in DEBUG):
                line, shown = self._place(start, start)
                yield Swap(self.path, line, " ".join(shown.split()), [])

    def _versions(self, guard):
        """Return what Kani compiles in place of the guarded functions, methods and modules, matched by name."""
        items = [
            (unsuffixed(item.name), item, guard.code <= item.keyword < guard.end)
            for item in (*self.functions, *self.modules)
        ]
        shipped = {name: [] for name, _, guarded in items if guarded}
        for module in self.declared:
            if module.start == guard.code:
                shipped[module.name] = [
                    (needs, path)
                    for needs, _, files in module.files
                    for path in files or [None]
                ]
        versions = []
        for name, item, guarded in items:
            if name in shipped:
                needs = self._around(item.keyword)
                code = normalized(self.source.uncommented[item.keyword : item.end])
                if guarded:
                    shipped[name].append((needs, code))
                else:
                    lines = range(self._line(item.keyword), self._line(item.end) + 1)
                    versions.append((Version(name, self.path, lines), needs, code))
        versions += [
            (Version(module.name, path, range(1, sys.maxsize)), needs, path)
            for module in self.declared
            for needs, files, _ in module.files
            for path in sorted(files)
        ]
        # Versions with the same code differ in their attributes or visibility only.
        return [
            version
            for version, needs, code in versions
            if any(
                code != other and replaces(needs, others)
                for others, other in shipped.get(version.name, ())
            )
        ]

    def swaps(self, traits):
        """Return the places in this file where Kani compiles other code than the crate ships."""
        found = {}
        for guard in self.guards:
            shown = " ".join(guard.shown.split())
            place = guard.line, shown
            if place not in found and self._differs(guard, traits):
                found[place] = Swap(self.path, *place, self._versions(guard))
        return found.values()


def find(paths):
    """Return each place in the crate's compiled source files where Kani compiles other code than the crate ships.

    A file that only test or Kani builds load ships nothing, so it holds none but destructors of types that ship.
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

    read(
        loaded.keys(),
        re.compile(rf"\b(?:kani|debug_assert\w*|CARGO_CFG_KANI)\b|{PANIC}"),
    )
    # What a build needs to have a member of a trait, for each one with a condition of its own.
    traits = {}
    for file in files.values():
        for guard in file.guards:
            if guard.member and guard.member.block is None:
                traits.setdefault(guard.member, []).append(guard.needs)
    swaps = [swap for file in files.values() for swap in file.swaps(traits)]
    declared = [module for file in files.values() for module in file.declared]
    destructors = [
        needs for file in files.values() for _, needs in file.matches(DESTRUCTOR, True)
    ]
    if not (
        swaps
        or any(module.kani - module.shipped for module in declared)
        or any(varies(needs) for needs in destructors)
    ):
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
    swaps = [swap for swap in swaps if swap.path in shipped]

    def types(name):
        declares = type_named(name)
        read(loaded.keys() | shipped, declares)
        return [
            needs
            for path, file in files.items()
            for _, needs in file.matches(declares, path in shipped or "kani")
        ]

    read(loaded.keys() - shipped, DESTRUCTOR)
    listed = {(swap.path, swap.line, swap.shown) for swap in swaps}
    swaps += [
        swap
        for path in loaded.keys() & files.keys()
        for swap in files[path].destructors(path in shipped or "kani", types)
        if (swap.path, swap.line, swap.shown) not in listed
    ]
    return sorted(swaps, key=lambda swap: (swap.path, swap.line))
