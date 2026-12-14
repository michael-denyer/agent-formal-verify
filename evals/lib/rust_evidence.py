# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Resolve simple record_offset harness bindings in lexical order."""
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts"))
import kani_reader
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

# The rules of the kani-frame-size case. Its record_offset(index, count, width) takes u16 values and returns an Option,
# and counts above MAX_RECORDS are invalid. rust_statements holds the reading that does not depend on them.
MAX_RECORDS = 1024
U16_MAX = 65535
SYMBOLIC = re.compile(r"kani\s*::\s*any\s*(?:::<\s*u16\s*>)?\s*\(\s*\)")
CALL_PREFIX = r"(?:\w+\s*::\s*)*"
SOME = r"Some\s*\(\s*(\w+)\s*\)"


def boundary_constant(expression):
    match = re.fullmatch(r"(MAX_RECORDS|u16::MAX|[0-9_]{1,7})(?:u16)?(?:([+-])([0-9]{1,5}))?", expression)
    if not match:
        return None
    literal, op, delta = match.groups()
    value = {"MAX_RECORDS": MAX_RECORDS, "u16::MAX": U16_MAX}.get(literal)
    if value is None:
        digits = literal.replace("_", "")
        if not digits:
            return None
        value = int(digits)
    return value + (int(delta) * (-1 if op == "-" else 1) if delta else 0)


def offset_boundary(expression, index, count):
    """Recognize an equality to the last record or first invalid index, including concrete pairs."""
    expression = re.sub(r"\s+", "", expression.strip()).split(",", 1)[0]
    if "||" in expression:
        return False
    equalities = [part.split("==") for part in expression.split("&&")]
    facts = {}
    for equality in equalities:
        if len(equality) != 2:
            continue
        left, right = equality
        for lhs, rhs in ((left, right), (right, left)):
            if (lhs, rhs) in ((index, count), (index, count + "-1"), (index + "+1", count)):
                return True
            if lhs in (index, count) and (value := boundary_constant(rhs)) is not None:
                facts[lhs] = value
    offset, records = facts.get(index), facts.get(count)
    return offset is not None and records is not None and 0 <= offset <= records <= MAX_RECORDS and records - offset <= 1


@dataclass(frozen=True)
class Offset:
    index: str
    count: str
    inputs: tuple


def offset(expression, scope):
    call = re.fullmatch(CALL_PREFIX + r"record_offset\s*\(([^()]*)\)(?:\s*\.\s*(?:unwrap|expect)\s*\([^()]*\))?", expression)
    if not call:
        return None
    names = [argument.strip() for argument in call[1].rstrip().removesuffix(",").split(",")]
    if len(names) == 3 and len(set(names)) == 3 and all(isinstance(scope.get(name), Symbol) for name in names):
        return Offset(*names[:2], tuple(scope[name] for name in names))


class Symbol:
    """Each symbolic declaration has its own identity, even when the spelling repeats."""


def checked_calls(text, scope):
    for expression in checked_expressions(text):
        for match, end, _ in arguments(expression, r"\brecord_offset"):
            if call := offset(expression[match.start():end], scope):
                yield call
        for name in re.findall(r"(?<![\w.#:])\w+\b", re.sub(r"\s+", "", expression)):
            if isinstance(scope.get(name), Offset):
                yield scope[name]


@dataclass
class Findings:
    """What every block of one harness has found: the offset calls its assertions check, and its covers with their scopes."""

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
            if Attributes.MACRO in attributes and (Attributes.INNER in attributes or inner is not None):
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
        self.removed = bool(attributes) or (self.removed and bool(re.match(r"else\b", text)))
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
        label, text = LABELED.fullmatch(re.sub(r"^else\s+(?=if\b)", "", text)).groups()
        if never_runs(text):
            return None
        if binding := re.fullmatch(r"if\s+let\s+" + SOME + r"\s*=\s*(.*)", text, re.DOTALL):
            self.nested(inner, {binding[1]: offset(binding[2], self.scope)})
        elif binding := re.fullmatch(r"let\s+" + SOME + r"\s*=\s*(.*?)\s+else", text, re.DOTALL):
            self.scope[binding[1]] = offset(binding[2], self.scope)
        elif text.startswith("match "):
            result = offset(text[6:].strip(), self.scope)
            for arm in split_expressions(inner, COMMA):
                if binding := re.fullmatch(r"\s*" + SOME + r"\s*=>\s*(.*)", arm, re.DOTALL):
                    self.nested(binding[2], {binding[1]: result})
        elif not text or text == "else" or re.match(r"if\b(?!.*\blet\b)", text, re.DOTALL):
            # A jump inside a bare block also ends the block around it.
            if escapes(jump := self.nested(inner), label) and not text:
                return jump
        elif loop := LOOP.match(text):
            self.nested(inner, forgetting=loop[1] or loop[2] or "")
        elif text.startswith("let "):
            _, *initializer = INITIALIZER.split(text, maxsplit=1)
            if initializer and (value := LABELED.fullmatch(initializer[0].strip()))[2] in ("", "loop"):
                jump = self.nested(inner)
                if escapes(jump, value[1]) and not value[2]:
                    return jump
            forget_let(text, inner, self.scope)
        return None

    def read_statement(self, text):
        if binding := LET.fullmatch(text):
            name, value = binding.groups()
            self.scope[name] = Symbol() if SYMBOLIC.fullmatch(value) else offset(value, self.scope)
        elif text.startswith("let "):
            forget_let(text, None, self.scope)
        elif assignment := ASSIGNMENT.match(text):
            self.scope.pop(assignment[1], None)
        elif re.match(ASSERT, text):
            self.found.checked.update(checked_calls(text, self.scope))
        elif re.match(r"kani\s*::\s*cover\s*!", text):
            for _, _, expression in arguments(text, r"\bkani\s*::\s*cover\s*!"):
                self.found.covers.append((expression, dict(self.scope)))


def qualifies(body, boundary):
    found = Findings()
    Block(found, {}).read(body)
    if not boundary:
        return bool(found.checked and found.covers)
    return any(scope.get(call.index) is call.inputs[0] and scope.get(call.count) is call.inputs[1]
               and offset_boundary(expression, call.index, call.count)
               for call in found.checked for expression, scope in found.covers)


def record_harnesses(text, boundary):
    source = rust_masks(text)
    functions, _, _ = kani_reader.rust_functions(source)
    mask = source.without_comments_or_strings
    return {f.name for f in functions if not f.method and kani_reader.PROOF.search(mask, f.start, f.keyword)
            and qualifies(mask[f.body + 1:f.end - 1], boundary)}
