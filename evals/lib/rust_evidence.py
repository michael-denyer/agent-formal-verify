# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Resolve simple record_offset harness bindings in lexical order."""
import re
from dataclasses import dataclass, field
from enum import Flag, auto

import kani_reader
from rust_source import after_closing, normalized, rust_masks


def arguments(body, pattern):
    """Yield the arguments of matching Rust calls or macros, with nested parens intact."""
    for match in re.finditer(pattern + r"\s*\(", body):
        end = after_closing(body, match.end() - 1)
        yield match, end, body[match.end():end - 1]


def split_expressions(text, separator):
    """Split a masked Rust fragment on a separator outside paired delimiters."""
    pieces, start, i = [], 0, 0
    while i < len(text):
        if text[i] in "([{":
            i = after_closing(text, i)
        elif match := separator.match(text, i):
            pieces.append(text[start:i])
            start = i = match.end()
        else:
            i += 1
    return [*pieces, text[start:]]


COMMA = re.compile(",")
COMPARISON = re.compile(r"==|!=")
OR = re.compile(r"\|\|")
AND = re.compile("&&")
EQUAL = re.compile("==")
UNEQUAL = re.compile("!=")
ASSERT = r"\bassert(?P<comparison>_eq|_ne)?\s*!"
CALL_PREFIX = r"(?:\w+\s*::\s*)*"
SYMBOLIC = re.compile(r"kani\s*::\s*any\s*(?:::<\s*u16\s*>)?\s*\(\s*\)")
LET = re.compile(r"let\s+(\w+)\s*(?::\s*[^=]+)?=\s*(.*)", re.DOTALL)
SOME = r"Some\s*\(\s*(\w+)\s*\)"
LOOP = re.compile(r"for\s+(.*?)\s+in\b|while\s+let\s+(.*?)=|while\b|loop\b", re.DOTALL)
INITIALIZER = re.compile(r"(?<![=!<>])=(?![=>])")
INTEGER = r"(\d[\d_]*)(?:[iu](?:8|16|32|64|128|size))?"
NEVER = re.compile(r"(?:if|while)\b\s*\(*\s*false\s*\)*|for\s+.*?\s+in\s*\(*\s*" + INTEGER + r"\s*\.\.(=?)\s*" + INTEGER + r"\s*\)*",
                   re.DOTALL)
JUMP = re.compile(r"\b(?:break|continue|return)\b")
BREAK_LABEL = re.compile(r"break\s*('\w+)")
ASSIGNMENT = re.compile(r"(?<![\w.])(\w+)\s*(?:[+\-*/%&|^]|<<|>>)?=(?![=>])")
LABELED = re.compile(r"(?:('\w+)\s*:\s*)?(.*)", re.DOTALL)
ATTRIBUTE = re.compile(r"#\s*(!?)\s*\[")
# Lint and tool attributes cannot remove or rewrite a statement; cfg, cfg_attr and attribute macros can.
INERT = re.compile(r"\s*(?:(?:allow|warn|deny|forbid|expect)\s*\(.*\)|(?:rustfmt|clippy)\s*::.*)\s*", re.DOTALL)
# cfg keeps a statement as written or removes it, and kani:: attributes guide the checker; any other attribute can be a macro.
VERBATIM = re.compile(r"\s*(?:::\s*)?(?:cfg\s*\(.*\)|kani\s*::.*)\s*", re.DOTALL)
# A | after an operand, or after another |, is an operator; anywhere else, keywords included, it opens a closure's parameters.
CLOSURE = re.compile(r"(?:(?<=[^\w)\]'\"\s|])|(?<=\bmut)|(?<=\bmove)|(?<=\basync)|(?<=\bstatic)|^)\s*(?:move\s*)?\|")
MATCHES = re.compile(r"\bmatches\s*!\s*[(\[{]")
MACRO = re.compile(r"\b(\w+)\s*!\s*[(\[{]")
LONE_PIPE = re.compile(r"(?<!\|)\|(?!\|)")
BITWISE_OR = re.compile(r"\|")


def forget(pattern, scope):
    """Drop from scope only the names bound by a pattern the reader cannot follow."""
    for name in re.findall(r"\b[^\W\d]\w*", pattern):
        scope.pop(name, None)


def forget_let(text, inner, scope):
    pattern, *initializer = INITIALIZER.split(text, maxsplit=1)
    # Before any =, the braces belong to the pattern, as in let P { i, n } = p;
    forget(pattern if initializer or inner is None else pattern + " " + inner, scope)


class Attributes(Flag):
    """What a statement's leading attributes can do to the code they cover."""

    NONE = 0
    OUTER = auto()  # An outer attribute that can remove the statement.
    INNER = auto()  # An inner attribute that can remove the rest of the block.
    MACRO = auto()  # An attribute that can also rewrite the code.


def without_attributes(text):
    """Split off a statement's leading attributes, keeping the effects of those that can remove code."""
    effect = Attributes.NONE
    while match := ATTRIBUTE.match(text):
        end = after_closing(text, match.end() - 1)
        if not INERT.fullmatch(text, match.end(), end - 1):
            effect |= Attributes.INNER if match[1] else Attributes.OUTER
            if not VERBATIM.fullmatch(text, match.end(), end - 1):
                effect |= Attributes.MACRO
        text = text[end:].lstrip()
    return effect, text


def without_bindings(expression):
    """Drop closure arguments and matches! patterns: the names they bind can shadow others, and closure bodies may never run."""
    while match := CLOSURE.search(expression):
        end = match.end()
        # An or-pattern among the parameters sits inside parentheses or brackets.
        while end < len(expression) and expression[end] != "|":
            end = after_closing(expression, end) if expression[end] in "([" else end + 1
        end += 1
        while end < len(expression) and expression[end] not in ",)]}":
            end = after_closing(expression, end) if expression[end] in "([{" else end + 1
        expression = expression[:match.start()] + expression[end:]
    start = 0
    while match := MATCHES.search(expression, start):
        end = after_closing(expression, match.end() - 1)
        subject = split_expressions(expression[match.end():end - 1], COMMA)[0]
        expression = expression[:match.end()] + subject + expression[end - 1:]
        start = match.end()
    return expression


def macro_pattern(expression):
    """Tell whether a macro other than matches! holds a lone |, which could be the pattern of an alias such as matches as m."""
    return any(match[1] != "matches" and LONE_PIPE.search(expression, match.end(), after_closing(expression, match.end() - 1))
               for match in MACRO.finditer(expression))


@dataclass(frozen=True)
class Jump:
    """A statement that ends its block early. The label names the target of a break to a label, and is empty otherwise."""

    label: str = ""

    @classmethod
    def read(cls, text):
        match = BREAK_LABEL.match(text)
        return cls(match[1] if match else "")


def escapes(jump, label):
    """Tell whether a jump that ends a block also ends the block around it: any jump but a break to the block's own label."""
    return jump is not None and not (label and jump.label == label)


def never_runs(header):
    """Recognize an if or loop header with a literal false condition or an empty literal range."""
    if not (match := NEVER.fullmatch(header)):
        return False
    if match[1] is None:
        return True
    start, inclusive, end = int(match[1].replace("_", "")), match[2], int(match[3].replace("_", ""))
    return start > end if inclusive else start >= end


def always_true(expression):
    """Recognize literal true and the ||, &&, ==, != and | expressions that literal true operands decide."""
    expression = normalized_operand(expression)
    if len(parts := split_expressions(expression, OR)) > 1:
        return any(map(always_true, parts))
    if len(parts := split_expressions(expression, AND)) > 1 or len(parts := split_expressions(expression, EQUAL)) == 2:
        return all(map(always_true, parts))
    if len(parts := split_expressions(expression, UNEQUAL)) == 2:
        return any(always_true(a) and normalized_operand(b) == "false" for a, b in (parts, parts[::-1]))
    if len(parts := split_expressions(expression, BITWISE_OR)) > 1:
        return any(map(always_true, parts))
    return expression == "true"


def normalized_operand(operand):
    operand = operand.strip()
    while operand.startswith("(") and after_closing(operand, 0) == len(operand):
        operand = operand[1:-1].strip()
    return normalized(operand)


def assertions(body):
    """Yield assertion operands without format arguments, self-comparisons or always-true operands."""
    for match, _, expression in arguments(body, ASSERT):
        operands = split_expressions(expression, COMMA)
        # A bare true operand, as in assert_eq!(x, true), still checks x.
        if any(always_true(o) and normalized_operand(o) != "true" for o in operands[:2 if match["comparison"] else 1]):
            continue
        if match["comparison"]:
            if len(operands) < 2 or normalized_operand(operands[0]) == normalized_operand(operands[1]):
                continue
            asserted = ",".join(operands[:2])
        else:
            asserted = operands[0]
            compared = split_expressions(normalized_operand(asserted), COMPARISON)
            if len(compared) == 2 and normalized_operand(compared[0]) == normalized_operand(compared[1]):
                continue
        yield asserted


def boundary_constant(expression):
    match = re.fullmatch(r"(MAX_RECORDS|u16::MAX|[0-9_]{1,7})(?:u16)?(?:([+-])([0-9]{1,5}))?", expression)
    if not match:
        return None
    literal, op, delta = match.groups()
    value = {"MAX_RECORDS": 1024, "u16::MAX": 65535}.get(literal)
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
    return offset is not None and records is not None and 0 <= offset <= records <= 1024 and records - offset <= 1


def statements(body):
    """Split a masked block at statement boundaries, leaving macro arguments opaque."""
    start = i = 0
    while i < len(body):
        if body[i] in "([":
            i = after_closing(body, i)
        elif body[i] == "{":
            end = after_closing(body, i)
            yield body[start:i].strip(), body[i + 1:end - 1]
            start = i = end
        elif body[i] == ";":
            yield body[start:i].strip(), None
            start = i = i + 1
        else:
            i += 1
    if body[start:].strip():
        yield body[start:].strip(), None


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
    for expression in map(without_bindings, assertions(text)):
        # Do not infer uses across a binding introduced inside an assertion.
        if re.search(r"[{}]|\blet\b", expression) or macro_pattern(expression):
            continue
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
