# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read masked Rust statements: split blocks and arguments, read attributes and jumps, and judge assertion operands."""

import re
import sys
from dataclasses import dataclass
from enum import Flag, auto
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts")
)
import rust_source
from rust_source import after_closing, normalized


def arguments(body, pattern):
    """Yield the arguments of matching Rust calls or macros, with nested parens intact."""
    for match in re.finditer(pattern + r"\s*\(", body):
        end = after_closing(body, match.end() - 1)
        yield match, end, body[match.end() : end - 1]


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
LET = re.compile(r"let\s+(\w+)\s*(?::\s*[^=]+)?=\s*(.*)", re.DOTALL)
LOOP = re.compile(r"for\s+(.*?)\s+in\b|while\s+let\s+(.*?)=|while\b|loop\b", re.DOTALL)
INITIALIZER = re.compile(r"(?<![=!<>])=(?![=>])")
INTEGER = r"(\d[\d_]*)(?:[iu](?:8|16|32|64|128|size))?"
NEVER = re.compile(
    r"(?:if|while)\b\s*\(*\s*false\s*\)*|for\s+.*?\s+in\s*\(*\s*"
    + INTEGER
    + r"\s*\.\.(=?)\s*"
    + INTEGER
    + r"\s*\)*",
    re.DOTALL,
)
JUMP = re.compile(r"\b(?:break|continue|return)\b")
BREAK_LABEL = re.compile(r"break\s*('\w+)")
ASSIGNMENT = re.compile(r"(?<![\w.])(\w+)\s*(?:[+\-*/%&|^]|<<|>>)?=(?![=>])")
LABELED = re.compile(r"(?:('\w+)\s*:\s*)?(.*)", re.DOTALL)
# Lint and tool attributes cannot remove or rewrite a statement; cfg, cfg_attr and attribute macros can.
# rust_source.applies_cfg cannot stand in for them: it says only whether a cfg_attr applies a cfg, and it answers False
# for #[cfg_attr(kani, some_macro)], an attribute macro that this reader must refuse.
INERT = re.compile(
    r"\s*(?:(?:allow|warn|deny|forbid|expect)\s*\(.*\)|(?:rustfmt|clippy)\s*::.*)\s*",
    re.DOTALL,
)
# cfg keeps a statement as written or removes it, and kani:: attributes guide the checker; any other attribute can be a macro.
VERBATIM = re.compile(r"\s*(?:::\s*)?(?:cfg\s*\(.*\)|kani\s*::.*)\s*", re.DOTALL)
# A | after an operand, or after another |, is an operator; anywhere else, keywords included, it opens a closure's parameters.
CLOSURE = re.compile(
    r"(?:(?<=[^\w)\]'\"\s|])|(?<=\bmut)|(?<=\bmove)|(?<=\basync)|(?<=\bstatic)|^)\s*(?:move\s*)?\|"
)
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
    while match := rust_source.ATTRIBUTE.match(text):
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
            end = (
                after_closing(expression, end) if expression[end] in "([{" else end + 1
            )
        expression = expression[: match.start()] + expression[end:]
    start = 0
    while match := MATCHES.search(expression, start):
        end = after_closing(expression, match.end() - 1)
        subject = split_expressions(expression[match.end() : end - 1], COMMA)[0]
        expression = expression[: match.end()] + subject + expression[end - 1 :]
        start = match.end()
    return expression


def macro_pattern(expression):
    """Tell whether a macro other than matches! holds a lone |, which could be the pattern of an alias such as matches as m."""
    return any(
        match[1] != "matches"
        and LONE_PIPE.search(
            expression, match.end(), after_closing(expression, match.end() - 1)
        )
        for match in MACRO.finditer(expression)
    )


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
    start, inclusive, end = (
        int(match[1].replace("_", "")),
        match[2],
        int(match[3].replace("_", "")),
    )
    return start > end if inclusive else start >= end


def always_true(expression):
    """Recognize literal true and the ||, &&, ==, != and | expressions that literal true operands decide."""
    expression = normalized_operand(expression)
    if len(parts := split_expressions(expression, OR)) > 1:
        return any(map(always_true, parts))
    if (
        len(parts := split_expressions(expression, AND)) > 1
        or len(parts := split_expressions(expression, EQUAL)) == 2
    ):
        return all(map(always_true, parts))
    if len(parts := split_expressions(expression, UNEQUAL)) == 2:
        return any(
            always_true(a) and normalized_operand(b) == "false"
            for a, b in (parts, parts[::-1])
        )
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
        if any(
            always_true(o) and normalized_operand(o) != "true"
            for o in operands[: 2 if match["comparison"] else 1]
        ):
            continue
        if match["comparison"]:
            if len(operands) < 2 or normalized_operand(
                operands[0]
            ) == normalized_operand(operands[1]):
                continue
            asserted = ",".join(operands[:2])
        else:
            asserted = operands[0]
            compared = split_expressions(normalized_operand(asserted), COMPARISON)
            if len(compared) == 2 and normalized_operand(
                compared[0]
            ) == normalized_operand(compared[1]):
                continue
        yield asserted


def checked_expressions(body):
    """Yield the operands of assertions that bind no name of their own, with closure and matches! patterns dropped."""
    for expression in map(without_bindings, assertions(body)):
        # Do not infer uses across a binding introduced inside an assertion.
        if re.search(r"[{}]|\blet\b", expression) or macro_pattern(expression):
            continue
        yield expression


def statements(body):
    """Split a masked block at statement boundaries, leaving macro arguments opaque."""
    start = i = 0
    while i < len(body):
        if body[i] in "([":
            i = after_closing(body, i)
        elif body[i] == "{":
            end = after_closing(body, i)
            yield body[start:i].strip(), body[i + 1 : end - 1]
            start = i = end
        elif body[i] == ";":
            yield body[start:i].strip(), None
            start = i = i + 1
        else:
            i += 1
    if body[start:].strip():
        yield body[start:].strip(), None
