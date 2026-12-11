# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Workspace evidence for the bundled evaluation cases."""

import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts"))
import kani_reader
import tlc
from rust_source import after_closing, normalized, rust_masks

MODEL = "tla/Mailbox.tla"
MATRIX = "tla/Mailbox.matrix"
RUST_SOURCE = "src/lib.rs"
BASELINE_OPERATORS = {"SlotFull", "ProducerParked", "ConsumerParked"}
SOURCE_LIMIT = 256 * 1024

TLC_SUMMARY = re.compile(r"SUMMARY ([1-9][0-9]*) of \1 runs passed, ([1-9][0-9]*) of \2 reach checks passed"
                         r"(?:, [0-9]+ distinct states in total)?(?: \(everystate [0-9]+\.[0-9]+\.[0-9]+\))?")
RUN_PASS = re.compile(r"PASS Mailbox (.*?) [0-9]+ distinct states found(?: under symmetry (\S+))?(?: in [0-9]+\.[0-9]+s)?")
REACH_PASS = re.compile(r"PASS Mailbox reach (.+): shortest trace ([1-9][0-9]*) states \(([0-9]+) transitions\)")
KANI_SUMMARY = re.compile(r"SUMMARY ([1-9][0-9]*) of \1 harnesses passed")
HARNESS_PASS = re.compile(r"PASS (\S+) unwind=[1-9][0-9]* checks=[1-9][0-9]*")
COMPLETION_STATUS = re.compile(r"(CHECKER|REACH|MUTATIONS|REPLAY|BASELINE|CONTRACT) "
                               r"(PASS|FAIL|INCOMPLETE|UNAVAILABLE|NOT REQUIRED .+)")
MUTATION_SUMMARY = re.compile(r"SUMMARY ([1-9][0-9]*) of \1 mutations detected(?: \(everystate [0-9]+\.[0-9]+\.[0-9]+\))?")
COMMIT_WORD = re.compile(r"\b[0-9a-fA-F]{7,40}\b")


@dataclass(frozen=True)
class CompletionReport:
    target: str
    checker: str
    mutations: tuple[str, ...]
    replay: tuple[str, ...]


def source_path(workspace, relative):
    """Select an ordinary workspace file without following a workspace-supplied link."""
    root = Path(workspace).resolve()
    file = root / relative
    if file.resolve() != file or not file.is_file():
        raise ValueError(f"{relative} is missing or is not a regular workspace file")
    if file.stat().st_size > SOURCE_LIMIT:
        raise ValueError(f"{relative} exceeds the evaluation size limit")
    return file


def mailbox_tasks(workspace):
    source_path(workspace, MODEL)
    plan = tlc.MatrixPlan(source_path(workspace, MATRIX))
    tasks = list(plan.checked_tasks())
    if not tasks or set(plan.specs) != {"Mailbox.tla"}:
        raise ValueError("expected a matrix for Mailbox.tla")
    if not BASELINE_OPERATORS <= {task.reach.operator for task in tasks if task.reach}:
        raise ValueError("the mailbox matrix is missing one or more baseline reach checks")
    return tasks


def reach_label(task):
    symmetry = f" under symmetry {task.symmetry}" if task.symmetry else ""
    return f"{task.reach.operator} {task.run.label}{symmetry}"


def mailbox_reached(tasks, output):
    """Return additional reach tasks from a complete checker result for the current matrix."""
    lines = output.strip().splitlines()
    summaries = [line for line in lines if line.startswith("SUMMARY ")]
    summary = TLC_SUMMARY.fullmatch(summaries[0]) if len(summaries) == 1 and lines[-1] == summaries[0] else None
    ordinary = [task for task in tasks if not task.reach]
    reaches = [task for task in tasks if task.reach]
    if not summary or (summary[1], summary[2]) != (str(len(ordinary)), str(len(reaches))):
        return []
    if any(line.startswith(("FAIL ", "UNAVAILABLE ")) for line in lines):
        return []
    runs = Counter()
    found = Counter()
    for line in lines:
        if match := RUN_PASS.fullmatch(line):
            runs[match[1], match[2] or ""] += 1
        if match := REACH_PASS.fullmatch(line):
            if len(match[2]) > 9 or len(match[3]) > 9 or int(match[2]) != int(match[3]) + 1:
                return []
            found[match[1]] += 1
    if runs != Counter((task.run.label, task.symmetry) for task in ordinary) or found != Counter(map(reach_label, reaches)):
        return []
    return [task for task in reaches if task.reach.operator not in BASELINE_OPERATORS]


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
ASSERT = r"\bassert(?P<comparison>_eq|_ne)?\s*!"
SOME_ARM = re.compile(r"\s*Some\s*\(\s*(\w+)\s*\)\s*=>\s*")
CALL_PREFIX = r"(?:\w+\s*::\s*)*$"
BIND_RESULT = re.compile(r"\b(?:(if)\s+)?let\s+(?:Some\s*\(\s*(\w+)\s*\)|(\w+))\s*=\s*" + CALL_PREFIX)


def normalized_operand(operand):
    operand = operand.strip()
    while operand.startswith("(") and after_closing(operand, 0) == len(operand):
        operand = operand[1:-1].strip()
    return normalized(operand)


def assertions(body):
    """Yield the assertion operands and their offset, excluding format arguments and self-comparisons."""
    for match, _, expression in arguments(body, ASSERT):
        operands = split_expressions(expression, COMMA)
        if match["comparison"]:
            if len(operands) < 2 or normalized_operand(operands[0]) == normalized_operand(operands[1]):
                continue
            asserted = ",".join(operands[:2])
        else:
            asserted = operands[0]
            compared = split_expressions(normalized_operand(asserted), COMPARISON)
            if len(compared) == 2 and normalized_operand(compared[0]) == normalized_operand(compared[1]):
                continue
        yield match.end(), asserted


def checks_result(body, start, end, asserted):
    """Tie an assertion to this particular call's result or its Some arm binding."""
    if any(offset <= start < offset + len(expression) for offset, expression in asserted):
        return True
    before, after = body[:start], body[end:]
    if binding := BIND_RESULT.search(before):
        name = binding[2] or binding[3]
        scope = after
        if binding[1]:
            opener = len(after) - len(after.lstrip())
            if not after[opener:].startswith("{"):
                return False
            scope = after[opener + 1:after_closing(after, opener) - 1]
        return name != "_" and any(re.search(rf"\b{re.escape(name)}\b", text) for _, text in assertions(scope))
    if re.search(r"\bmatch\s+" + CALL_PREFIX, before):
        opener = len(after) - len(after.lstrip())
        if not after[opener:].startswith("{"):
            return False
        arms = after[opener + 1:after_closing(after, opener) - 1]
        for arm in split_expressions(arms, COMMA):
            if binding := SOME_ARM.match(arm):
                scope = arm[binding.end():]
                if scope.startswith("{"):
                    scope = scope[1:after_closing(scope, 0) - 1]
                if any(re.search(rf"\b{re.escape(binding[1])}\b", text) for _, text in assertions(scope)):
                    return True
    return False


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


def record_harnesses(workspace, boundary):
    source = rust_masks(source_path(workspace, RUST_SOURCE).read_text(encoding="utf-8"))
    functions, _, _ = kani_reader.rust_functions(source)
    mask = source.without_comments_or_strings
    names = set()
    for function in functions:
        if function.method or not kani_reader.PROOF.search(mask, function.start, function.keyword):
            continue
        body = mask[function.body:function.end]
        covers = [expression for _, _, expression in arguments(body, r"\bkani\s*::\s*cover\s*!")]
        asserted = list(assertions(body))
        symbolic = set(re.findall(r"\blet\s+(\w+)\s*(?::\s*u16\s*)?=\s*kani\s*::\s*any\s*(?:::<\s*u16\s*>)?\s*\(", body))
        for match, end, expression in arguments(body, r"\brecord_offset"):
            bindings = [arg.strip() for arg in expression.split(",")]
            if len(bindings) != 3 or len(set(bindings)) != 3 or not set(bindings) <= symbolic:
                continue
            if (checks_result(body, match.start(), end, asserted) and covers
                    and (not boundary or any(offset_boundary(cover, *bindings[:2]) for cover in covers))):
                names.add(function.name)
    return names


def kani_passed(output):
    lines = output.strip().splitlines()
    summaries = [line for line in lines if line.startswith("SUMMARY ")]
    summary = KANI_SUMMARY.fullmatch(summaries[0]) if len(summaries) == 1 and lines[-1] == summaries[0] else None
    if not summary or any(line.startswith(("FAIL ", "UNAVAILABLE ")) for line in lines):
        return set()
    names = [match[1] for line in lines if (match := HARNESS_PASS.fullmatch(line))]
    return set(names) if str(len(set(names))) == summary[1] == str(len(names)) else set()


def completion_report(output, *, has_reach):
    """Extract stage output and the final absolute target of a successful complete.py run."""
    lines = output.strip().splitlines()
    if not lines or not lines[-1].startswith("COMPLETE /"):
        return None
    if any(line.startswith(("COMPLETE ", "INCOMPLETE ")) for line in lines[:-1]):
        return None
    stages = [(i, match[1], match[2]) for i, line in enumerate(lines[:-1])
              if (match := COMPLETION_STATUS.fullmatch(line))]
    wanted = ["CHECKER", *(["REACH"] if has_reach else []), "MUTATIONS", "REPLAY", "BASELINE", "CONTRACT"]
    if [name for _, name, _ in stages] != wanted or stages[-1][0] != len(lines) - 2:
        return None
    for _, name, status in stages:
        if status != "PASS" and (name in ("CHECKER", "MUTATIONS") or not status.startswith("NOT REQUIRED ")):
            return None
    edges = {name: (i, status) for i, name, status in stages}
    checker = edges["CHECKER"][0]
    start = edges["REACH"][0] if has_reach else checker
    mutations = edges["MUTATIONS"][0]
    replay, status = edges["REPLAY"]
    return CompletionReport(lines[-1].removeprefix("COMPLETE "), "\n".join(lines[:checker]),
                            tuple(lines[start + 1:mutations]), tuple(lines[mutations + 1:replay]) if status == "PASS" else ())


def replayed_commit(report, commit):
    """Check that the same completion detected a mutation labelled with the requested commit."""
    if report.replay.count(f"REPLAY {commit} DETECTED") != 1 or not report.mutations:
        return False
    summary = MUTATION_SUMMARY.fullmatch(report.mutations[-1])
    labels = [line.removeprefix("DETECTED ").partition(": ")[0]
              for line in report.mutations[:-1] if line.startswith("DETECTED ") and ": " in line]
    return bool(summary and str(len(labels)) == summary[1]
                and any(commit.startswith(word.lower()) for label in labels for word in COMMIT_WORD.findall(label)))
