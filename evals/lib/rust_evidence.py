# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Resolve simple record_offset harness bindings in lexical order."""

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts")
)
import kani_reader
import rust_source
from rust_source import rust_masks
from rust_statements import (
    ASSERT,
    ASSIGNMENT,
    COMMA,
    INITIALIZER,
    JUMP,
    LABELED,
    LET,
    LOOP,
    Attributes,
    Jump,
    arguments,
    checked_expressions,
    escapes,
    forget,
    forget_let,
    never_runs,
    split_expressions,
    statements,
    without_attributes,
)

# The rules of the kani-frame-size case, whose record_offset(index, count, width) takes u16 values and returns an
# Option. rust_statements holds the reading that does not depend on them.
SYMBOLIC = re.compile(r"kani\s*::\s*any\s*(?:::<\s*u16\s*>)?\s*\(\s*\)")
CALLEE = r"\b(?:\w+\s*::\s*)*record_offset"
PRODUCTION = object()
SOME = r"Some\s*\(\s*(\w+)\s*\)"


class Offset:
    """The result of a record_offset call on three distinct symbolic inputs."""


def offset(expression, scope):
    call = re.fullmatch(
        rf"({CALLEE})\s*\(([^()]*)\)(?:\s*\.\s*(?:unwrap|expect)\s*\([^()]*\))?",
        expression,
    )
    if not call or scope.get(re.sub(r"\s+", "", call[1])) is not PRODUCTION:
        return None
    names = [
        argument.strip() for argument in call[2].rstrip().removesuffix(",").split(",")
    ]
    if (
        len(names) == 3
        and len(set(names)) == 3
        and all(isinstance(scope.get(name), Symbol) for name in names)
    ):
        return Offset()


class Symbol:
    """The value of a name bound to kani::any()."""


def checked_calls(text, scope):
    for expression in checked_expressions(text):
        for match, end, _ in arguments(expression, CALLEE):
            # A method or qualified associated item can end in the same spelling.
            if expression[: match.start()].rstrip().endswith((".", "::", "#")):
                continue
            if call := offset(expression[match.start() : end], scope):
                yield call
        for name in re.findall(r"(?<![\w.#:])\w+\b", re.sub(r"\s+", "", expression)):
            if isinstance(scope.get(name), Offset):
                yield scope[name]


@dataclass
class Findings:
    """What every block of one harness has found: the offset calls its assertions check, and its cover expressions."""

    checked: set = field(default_factory=set)
    covers: list = field(default_factory=list)


class Block:
    """One block of a harness, read in lexical order.

    A block owns its scope. A nested block reads a copy, so what it binds or assigns never reaches this one, while
    what it checks and covers goes to the Findings that all blocks share.
    """

    def __init__(self, found, scope):
        self.found, self.scope, self.removed = found, scope, False

    def nested(self, body, bindings=None, forgetting=""):
        """Read a nested block in a copy of this scope that binds the given names and forgets those of a pattern."""
        scope = {**self.scope, **(bindings or {})}
        forget(forgetting, scope)
        return Block(self.found, scope).read(body)

    def read(self, block):
        """Read a block's statements in order and return the jump that ends it early, if any."""
        for statement, inner in statements(block):
            attributes, text = without_attributes(statement)
            if JUMP.match(text):
                return Jump.read(text)
            if Attributes.MACRO in attributes and (
                Attributes.INNER in attributes or inner is not None
            ):
                # An attribute macro can rewrite a block into anything, a jump included.
                return Jump()
            if Attributes.INNER in attributes:
                # An inner attribute such as cfg can remove the rest of the block or keep it.
                return Jump() if JUMP.search(block) else None
            if self.removes(attributes, text):
                # cfg can remove a statement, with any else after it, or keep it: read none of it, forget what it binds
                # or assigns, and end the read where it could jump, in its header or its block.
                if JUMP.search(f"{text} {inner or ''}"):
                    return Jump()
                self.forget_removed(text, inner)
            elif inner is None:
                self.read_statement(text)
            elif (jump := self.read_block_statement(text, inner)) is not None:
                return jump

    def removes(self, attributes, text):
        """Tell whether the statement is removed, as an else after a removed statement is."""
        self.removed = bool(attributes) or (
            self.removed and bool(re.match(r"else\b", text))
        )
        return self.removed

    def forget_removed(self, text, inner):
        if text.startswith("let "):
            forget_let(text, inner, self.scope)
        if inner is not None:
            for name in ASSIGNMENT.findall(f"{text} {inner}"):
                self.scope.pop(name, None)
        elif assignment := ASSIGNMENT.match(text):
            # Without a block only a leading name = assigns; a later one sits inside, as a macro's named argument.
            self.scope.pop(assignment[1], None)

    def read_block_statement(self, text, inner):
        """Read a statement that ends in a block and return the jump that ends this block early, if any."""
        # LABELED matches any text.
        label, text = cast(
            re.Match, LABELED.fullmatch(re.sub(r"^else\s+(?=if\b)", "", text))
        ).groups()
        if never_runs(text):
            return None
        if binding := re.fullmatch(
            r"if\s+let\s+" + SOME + r"\s*=\s*(.*)", text, re.DOTALL
        ):
            self.nested(inner, {binding[1]: offset(binding[2], self.scope)})
        elif binding := re.fullmatch(
            r"let\s+" + SOME + r"\s*=\s*(.*?)\s+else", text, re.DOTALL
        ):
            self.scope[binding[1]] = offset(binding[2], self.scope)
        elif text.startswith("match "):
            result = offset(text[6:].strip(), self.scope)
            for arm in split_expressions(inner, COMMA):
                if binding := re.fullmatch(
                    r"\s*" + SOME + r"\s*=>\s*(.*)", arm, re.DOTALL
                ):
                    self.nested(binding[2], {binding[1]: result})
        elif (
            not text
            or text == "else"
            or re.match(r"if\b(?!.*\blet\b)", text, re.DOTALL)
        ):
            # A jump inside a bare block also ends the block around it.
            if escapes(jump := self.nested(inner), label) and not text:
                return jump
        elif loop := LOOP.match(text):
            self.nested(inner, forgetting=loop[1] or loop[2] or "")
        elif text.startswith("let "):
            _, *initializer = INITIALIZER.split(text, maxsplit=1)
            if initializer and (
                value := cast(re.Match, LABELED.fullmatch(initializer[0].strip()))
            )[2] in ("", "loop"):
                jump = self.nested(inner)
                if escapes(jump, value[1]) and not value[2]:
                    return jump
            forget_let(text, inner, self.scope)
        return None

    def read_statement(self, text):
        if binding := LET.fullmatch(text):
            name, value = binding.groups()
            self.scope[name] = (
                Symbol() if SYMBOLIC.fullmatch(value) else offset(value, self.scope)
            )
        elif text.startswith("let "):
            forget_let(text, None, self.scope)
        elif assignment := ASSIGNMENT.match(text):
            self.scope.pop(assignment[1], None)
        elif re.match(ASSERT, text):
            self.found.checked.update(checked_calls(text, self.scope))
        elif re.match(r"kani\s*::\s*cover\s*!", text):
            for _, _, expression in arguments(text, r"\bkani\s*::\s*cover\s*!"):
                self.found.covers.append(expression)


def imports_root(path, root):
    """A direct or flat grouped import from the crate root, without aliases or nested paths."""
    prefix = next((p for p in ("crate::", root) if p and path.startswith(p)), None)
    if not prefix:
        return False
    item = path[len(prefix) :]
    names = (
        item[1:-1].rstrip(",").split(",")
        if item.startswith("{") and item.endswith("}")
        else [item]
    )
    return all(re.fullmatch(r"\w+|\*", name) for name in names) and any(
        name in ("record_offset", "*") for name in names
    )


def production_scope(mask, modules, harness):
    """Resolve the fixture's crate-root function, its direct paths and its ordinary imports.

    Treat a competing declaration or an import we cannot resolve as ambiguous for bare calls. Explicit
    crate paths still work in that scope. Rust items can shadow an import even before their declaration.
    """
    parents = [m for m in modules if m.body < harness.keyword < m.end]
    root = "super::" * len(parents)
    scope = {
        "crate::record_offset": PRODUCTION,
        (root or "self::") + "record_offset": PRODUCTION,
    }
    module = mask[parents[-1].body + 1 : parents[-1].end - 1] if parents else mask
    # A grouped use has a brace pair of its own. Include it when looking for competing imports,
    # without treating declarations in sibling functions and modules as local bindings.
    headers = [
        header
        + (
            "{" + inner + "}"
            if inner is not None and re.search(r"\buse\b", header)
            else ""
        )
        for header, inner in statements(module)
    ]
    body = mask[harness.body + 1 : harness.end - 1]
    visible = not parents
    shadow = r"\b(?:fn|const|static|struct)\s+(?:r#)?record_offset\b"
    if re.search(shadow, body) or (
        parents and any(re.search(shadow, header) for header in headers)
    ):
        return scope
    for text in [*headers, body]:
        for path in re.findall(r"\buse\b\s*([^;]+)", text):
            if re.search(r"\bas\s+(?:r#)?record_offset\b", path):
                return scope
            path = re.sub(r"\s+", "", path)
            if imports_root(path, root):
                visible = True
            elif "record_offset" in path or "*" in path:
                return scope
    if visible:
        scope["record_offset"] = PRODUCTION
    return scope


def qualifies(body, scope):
    found = Findings()
    Block(found, scope).read(body)
    return bool(found.checked and found.covers)


def named_functions(functions, name):
    """Include duplicate definitions, which the source reader disambiguates with a numeric suffix."""
    return [f for f in functions if rust_source.unsuffixed(f.name) == name]


def record_harnesses(text):
    source = rust_masks(text)
    functions, modules, _ = rust_source.rust_functions(source)
    production = named_functions(functions, "record_offset")
    if len(production) != 1:
        return set()
    target = production[0]
    mask = source.without_comments_or_strings
    if kani_reader.cfg_guards(
        source, [(target.start, target.keyword, target.body)]
    ) or kani_reader.RENAMING_IMPORT.search(mask):
        return set()
    credited = set()
    for harness in functions:
        header = mask[harness.start : harness.keyword]
        if harness.method or not kani_reader.PROOF.search(header):
            continue
        # Kani reports item names. They cannot distinguish cfg alternatives, or prove which definition
        # ran when a harness substitutes a function (possibly through an alias).
        if len(named_functions(functions, harness.name)) != 1 or re.search(
            r"\bstub\w*\s*[(\[{]", header
        ):
            continue
        if qualifies(
            mask[harness.body + 1 : harness.end - 1],
            production_scope(mask, modules, harness),
        ):
            credited.add(harness.name)
    return credited
