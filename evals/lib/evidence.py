# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Workspace evidence for the bundled evaluation cases."""

import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts"))
import kani_reader
import tlc
from rust_source import after_closing, rust_masks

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
REFLEXIVE = re.compile(r"\s*(\w+)\s*(?:,|==)\s*\1\s*,?\s*")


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
        yield match.start(), body[match.end():end - 1]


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
        covers = [expression for _, expression in arguments(body, r"\bkani\s*::\s*cover\s*!")]
        assertions = [expression for _, expression in arguments(body, r"\bassert(?:_eq|_ne)?\s*!")
                      if not REFLEXIVE.fullmatch(expression)]
        symbolic = set(re.findall(r"\blet\s+(\w+)\s*(?::\s*u16\s*)?=\s*kani\s*::\s*any\s*(?:::<\s*u16\s*>)?\s*\(", body))
        for start, expression in arguments(body, r"\brecord_offset"):
            bindings = [arg.strip() for arg in expression.split(",")]
            if len(bindings) != 3 or len(set(bindings)) != 3 or not set(bindings) <= symbolic:
                continue
            assigned = re.search(r"\blet\s+(?:Some\s*\(\s*(\w+)\s*\)|(\w+))\s*=\s*(?:\w+\s*::\s*)?$", body[:start])
            result = (assigned[1] or assigned[2]) if assigned else None
            asserted = bool(result) and any(re.search(rf"\b{re.escape(result)}\b", assertion) for assertion in assertions)
            asserted |= any(re.search(r"\brecord_offset\s*\(", assertion) for assertion in assertions)
            if asserted and covers and (not boundary or any(offset_boundary(cover, *bindings[:2]) for cover in covers)):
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
