# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Resolve simple record_offset harness bindings in lexical order."""
import re
from dataclasses import dataclass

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
JUMP = re.compile(r"(?:break|continue|return)\b")


def forget(pattern, scope):
    """Drop from scope only the names bound by a pattern the reader cannot follow."""
    for name in re.findall(r"\b[^\W\d]\w*", pattern):
        scope.pop(name, None)


def forget_let(text, inner, scope):
    pattern, *initializer = INITIALIZER.split(text, maxsplit=1)
    # Before any =, the braces belong to the pattern, as in let P { i, n } = p;
    forget(pattern if initializer or inner is None else pattern + " " + inner, scope)


def without_attributes(text):
    while match := re.match(r"#\s*!?\s*\[", text):
        text = text[after_closing(text, match.end() - 1):].lstrip()
    return text


def never_runs(header):
    """Recognize an if or loop header with a literal false condition or an empty literal range."""
    if not (match := NEVER.fullmatch(header)):
        return False
    if match[1] is None:
        return True
    start, inclusive, end = int(match[1].replace("_", "")), match[2], int(match[3].replace("_", ""))
    return start > end if inclusive else start >= end


def always_true(expression):
    """Recognize literal true and the ||, &&, == and != expressions that literal true operands decide."""
    expression = normalized_operand(expression)
    if len(parts := split_expressions(expression, OR)) > 1:
        return any(map(always_true, parts))
    if len(parts := split_expressions(expression, AND)) > 1 or len(parts := split_expressions(expression, EQUAL)) == 2:
        return all(map(always_true, parts))
    if len(parts := split_expressions(expression, UNEQUAL)) == 2:
        return any(always_true(a) and normalized_operand(b) == "false" for a, b in (parts, parts[::-1]))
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
    for expression in assertions(text):
        # Do not infer uses across a binding introduced inside an assertion.
        if re.search(r"[{}|]|\blet\b", expression.replace("||", "")):
            continue
        for match, end, _ in arguments(expression, r"\brecord_offset"):
            if call := offset(expression[match.start():end], scope):
                yield call
        for name in re.findall(r"(?<![\w.#:])\w+\b", re.sub(r"\s+", "", expression)):
            if isinstance(scope.get(name), Offset):
                yield scope[name]


def qualifies(body, boundary):
    checked, covers = set(), []

    def walk(block, scope):
        for text, inner in statements(block):
            attributed = text.startswith("#")
            text = without_attributes(text)
            if JUMP.match(text):
                return True
            if attributed:
                # An attribute such as cfg can remove the statement, so follow none of it, but a let still hides its names.
                if text.startswith("let "):
                    forget_let(text, inner, scope)
                continue
            if inner is not None:
                text = re.sub(r"^else\s+(?=if\b)", "", text)
                if never_runs(text):
                    continue
                if binding := re.fullmatch(r"if\s+let\s+" + SOME + r"\s*=\s*(.*)", text, re.DOTALL):
                    walk(inner, {**scope, binding[1]: offset(binding[2], scope)})
                elif binding := re.fullmatch(r"let\s+" + SOME + r"\s*=\s*(.*?)\s+else", text, re.DOTALL):
                    scope[binding[1]] = offset(binding[2], scope)
                elif text.startswith("match "):
                    result = offset(text[6:].strip(), scope)
                    for arm in split_expressions(inner, COMMA):
                        if binding := re.fullmatch(r"\s*" + SOME + r"\s*=>\s*(.*)", arm, re.DOTALL):
                            walk(binding[2], {**scope, binding[1]: result})
                elif not text or text == "else" or re.match(r"if\b(?!.*\blet\b)", text, re.DOTALL):
                    # A jump inside a bare block also ends the block around it.
                    if walk(inner, scope.copy()) and not text:
                        return True
                elif loop := LOOP.match(text):
                    inside = scope.copy()
                    forget(loop[1] or loop[2] or "", inside)
                    walk(inner, inside)
                elif text.startswith("let "):
                    forget_let(text, inner, scope)
                continue
            if binding := LET.fullmatch(text):
                name, value = binding.groups()
                scope[name] = Symbol() if SYMBOLIC.fullmatch(value) else offset(value, scope)
            elif text.startswith("let "):
                forget_let(text, inner, scope)
            elif assignment := re.match(r"(\w+)\s*(?:[+\-*/%&|^]|<<|>>)?=(?!=)", text):
                scope.pop(assignment[1], None)
            elif re.match(ASSERT, text):
                checked.update(checked_calls(text, scope))
            elif re.match(r"kani\s*::\s*cover\s*!", text):
                for _, _, expression in arguments(text, r"\bkani\s*::\s*cover\s*!"):
                    covers.append((expression, scope.copy()))

    walk(body, {})
    if not boundary:
        return bool(checked and covers)
    return any(scope.get(call.index) is call.inputs[0] and scope.get(call.count) is call.inputs[1]
               and offset_boundary(expression, call.index, call.count)
               for call in checked for expression, scope in covers)


def record_harnesses(text, boundary):
    source = rust_masks(text)
    functions, _, _ = kani_reader.rust_functions(source)
    mask = source.without_comments_or_strings
    return {f.name for f in functions if not f.method and kani_reader.PROOF.search(mask, f.start, f.keyword)
            and qualifies(mask[f.body + 1:f.end - 1], boundary)}
