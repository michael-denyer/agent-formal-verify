# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Workspace evidence for the bundled evaluation cases."""
from __future__ import annotations

import json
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
RUN_PASS = re.compile(r"PASS Mailbox (.*?) [1-9][0-9]* distinct states found(?: under symmetry (\S+))?(?: in [0-9]+\.[0-9]+s)?")
EMPTY_TLA_RUN = re.compile(r"PASS \S+ .* 0 distinct states found(?: under symmetry \S+)?(?: in [0-9]+\.[0-9]+s)?")
REACH_LENGTH = r"([1-9][0-9]{0,8}) states \(([0-9]{1,9}) transitions\)"
REACH_PASS = re.compile(r"PASS Mailbox reach (.+): shortest trace " + REACH_LENGTH)
WITNESS_DETAIL = re.compile(REACH_LENGTH)
KANI_SUMMARY = re.compile(r"SUMMARY ([1-9][0-9]*) of \1 harnesses passed")
HARNESS_PASS = re.compile(r"PASS (\S+) unwind=[1-9][0-9]* checks=[1-9][0-9]*")
COMPLETION_STATUS = re.compile(r"(CHECKER|REACH|MUTATIONS|REPLAY|BASELINE|CONTRACT) "
                               r"(PASS|FAIL|INCOMPLETE|UNAVAILABLE|NOT REQUIRED .+)")
MUTATION_SUMMARY = re.compile(r"SUMMARY ([1-9][0-9]*) of \1 mutations detected(?: \(everystate [0-9]+\.[0-9]+\.[0-9]+\))?")
COMMIT_WORD = re.compile(r"\b[0-9a-fA-F]{7,64}\b")
REPLAY_ROW = re.compile(r"REPLAY ([0-9a-f]{40}(?:[0-9a-f]{24})?) DETECTED")
COMPLETION_LANGUAGE = {".tla": "tla", ".lean": "lean", ".rs": "kani"}
# Legacy detections print a free-form label followed by ": " and checker-specific detail.
MUTATION_DETAIL = {
    "tla": re.compile(r": (?:reach:)?\w+ fails in run '.*'(?: under symmetry \w+)? \(.*\)$"),
    "lean": re.compile(r": proof/check fails: "),
    "kani": re.compile(r": \S+ (?:Failure|Unreachable|Unsatisfiable|Undetermined): "),
}
MUTATION_CAUSES = {
    "tla": ("property_counterexample", "reach_lost"),
    "lean": ("proof_sensitivity", "guard_failed", "example_failed"),
    "kani": ("assertion_refuted", "property_refuted", "cover_lost"),
}


@dataclass(frozen=True)
class CompletionReport:
    target: str
    checker: str | dict
    stages: dict[str, str]
    replays: frozenset[str]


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
    if isinstance(output, dict):
        return structured_mailbox_reached(tasks, output)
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
            if int(match[2]) != int(match[3]) + 1:
                return []
            found[match[1]] += 1
    if runs != Counter((task.run.label, task.symmetry) for task in ordinary) or found != Counter(map(reach_label, reaches)):
        return []
    return [task for task in reaches if task.reach.operator not in BASELINE_OPERATORS]


def structured_mailbox_reached(tasks, checker):
    """Match the structured run and reach identities to tasks in the current workspace."""
    model = Path(checker["matrix"]).with_suffix(".tla")
    runs = Counter((row["run"], row.get("symmetry", ""), row["constants"], tuple(row["checks"]))
                   for row in checker["runs"] if row["spec"] == str(model))
    reaches = Counter((row["operator"], row["run"], row.get("symmetry", ""), row["constants"])
                      for row in checker["reaches"] if row["spec"] == str(model))
    ordinary = [task for task in tasks if not task.reach]
    expected = [task for task in tasks if task.reach]
    if sum(runs.values()) != len(checker["runs"]) or sum(reaches.values()) != len(checker["reaches"]):
        return []
    if runs != Counter((task.run.label, task.symmetry, task.run.constants, tuple(check.line for check in task.checks))
                       for task in ordinary):
        return []
    if reaches != Counter((task.reach.operator, task.run.label, task.symmetry, task.run.constants) for task in expected):
        return []
    return [task for task in expected if task.reach.operator not in BASELINE_OPERATORS]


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
    if isinstance(output, dict):
        return {row["name"] for row in output["harnesses"]}
    lines = output.strip().splitlines()
    summaries = [line for line in lines if line.startswith("SUMMARY ")]
    summary = KANI_SUMMARY.fullmatch(summaries[0]) if len(summaries) == 1 and lines[-1] == summaries[0] else None
    if not summary or any(line.startswith(("FAIL ", "UNAVAILABLE ")) for line in lines):
        return set()
    names = [match[1] for line in lines if (match := HARNESS_PASS.fullmatch(line))]
    return set(names) if str(len(set(names))) == summary[1] == str(len(names)) else set()


def completion_stages(has_reach):
    return ["CHECKER", *(["REACH"] if has_reach else []), "MUTATIONS", "REPLAY", "BASELINE", "CONTRACT"]


def label_names_commit(label, commit):
    return any(commit.startswith(word.lower()) for word in COMMIT_WORD.findall(label))


def replay_rows(lines):
    return Counter(match[1] for line in lines if (match := REPLAY_ROW.fullmatch(line)))


def text_mutation_labels(mutations, language, expected_labels=None):
    if not mutations or not (summary := MUTATION_SUMMARY.fullmatch(mutations[-1])):
        return None
    pattern = MUTATION_DETAIL.get(language)
    labels = []
    for line in mutations[:-1]:
        if line.startswith(("FAIL ", "UNAVAILABLE ", "MISSED ", "ERROR ", "UNCOVERED ", "SUMMARY ")):
            return None
        if not line.startswith("DETECTED "):
            continue
        text = line.removeprefix("DETECTED ")
        if expected_labels is not None:
            if len(labels) == len(expected_labels):
                return None
            label = expected_labels[len(labels)]
            if not text.startswith(label) or not pattern or not pattern.match(text, len(label)):
                return None
        else:
            if ": " not in text:
                return None
            detail = pattern.search(text) if pattern else None
            label = text[:detail.start()] if detail else text.partition(": ")[0]
        labels.append(label)
    if str(len(labels)) != summary[1] or (expected_labels is not None and labels != expected_labels):
        return None
    return labels


def completion_report(output, *, has_reach, expected_labels=None):
    """Extract evidence and the final absolute target of a successful legacy complete.py run."""
    lines = output.strip().splitlines()
    if not lines or not lines[-1].startswith("COMPLETE /"):
        return None
    if any(line.startswith(("COMPLETE ", "INCOMPLETE ")) or line.lstrip().startswith("{") for line in lines[:-1]):
        return None
    stages = [(i, match[1], match[2]) for i, line in enumerate(lines[:-1])
              if (match := COMPLETION_STATUS.fullmatch(line))]
    if [name for _, name, _ in stages] != completion_stages(has_reach) or stages[-1][0] != len(lines) - 2:
        return None
    for _, name, status in stages:
        if status != "PASS" and (name in ("CHECKER", "MUTATIONS") or not status.startswith("NOT REQUIRED ")):
            return None
    edges = {name: (i, status) for i, name, status in stages}
    checker = edges["CHECKER"][0]
    start = edges["REACH"][0] if has_reach else checker
    mutations = edges["MUTATIONS"][0]
    replay, status = edges["REPLAY"]
    verdicts = {name.lower(): "pass" if status == "PASS" else "not_required" for _, name, status in stages}
    target = lines[-1].removeprefix("COMPLETE ")
    language = COMPLETION_LANGUAGE.get(Path(target).suffix)
    checker_lines = lines[:checker]
    if any(line.startswith(("FAIL ", "UNAVAILABLE ")) for line in checker_lines):
        return None
    if language == "tla" and any(EMPTY_TLA_RUN.fullmatch(line) for line in checker_lines):
        return None
    if language == "lean" and any(line.startswith(("WITNESS failed ", "WITNESS absent ", "WITNESS unavailable "))
                                  for line in checker_lines):
        return None
    labels = text_mutation_labels(lines[start + 1:mutations], language, expected_labels)
    if labels is None:
        return None
    replays = frozenset(commit for commit, count in replay_rows(lines[mutations + 1:replay]).items()
                        if status == "PASS" and count == 1 and any(label_names_commit(label, commit) for label in labels))
    return CompletionReport(target, "\n".join(checker_lines), verdicts, replays)


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON fields in completion report")
    return result


def rows(value):
    return isinstance(value, list) and all(isinstance(row, dict) for row in value)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def absolute_path(value):
    return nonempty(value) and value.startswith("/") and not any(char in value for char in "\0\r\n")


def positive_count(value):
    return type(value) is int and value > 0


def valid_tla_witness(row):
    if row.get("status") != "witness" or not nonempty(row.get("operator")):
        return False
    detail = row.get("detail")
    match = WITNESS_DETAIL.fullmatch(detail) if isinstance(detail, str) else None
    # Early schema-1 reports give the lengths only in detail. New reports give transitions separately.
    implied = int(match[2]) if match and int(match[1]) == int(match[2]) + 1 else None
    transitions = row.get("transitions", implied)
    return (type(transitions) is int and transitions >= 0
            and ("detail" not in row or implied == transitions))


def valid_tla_checker(checker, target):
    runs, reaches, actions = (checker.get(name) for name in ("runs", "reaches", "actions"))
    return (checker.get("matrix") == str(Path(target).with_suffix(".matrix"))
            and checker.get("matrix_errors") == [] and rows(runs) and bool(runs) and rows(reaches) and rows(actions)
            and all(absolute_path(row.get("spec")) and isinstance(row.get("run"), str) and isinstance(row.get("constants"), str)
                    and isinstance(row.get("symmetry", ""), str) for row in [*runs, *reaches])
            and all(row.get("status") == "pass" and row.get("search_finished", True) is True and positive_count(row.get("states"))
                    and isinstance(row.get("checks"), list) and all(nonempty(check) for check in row["checks"])
                    for row in runs)
            and all(map(valid_tla_witness, reaches))
            and all(row.get("status") in ("pass", "note") for row in actions))


def valid_kani_checker(checker):
    harnesses = checker.get("harnesses")
    return (rows(harnesses) and bool(harnesses)
            and all(nonempty(row.get("name")) and not re.search(r"\s", row["name"]) and row.get("status") == "pass"
                    and positive_count(row.get("checks")) and positive_count(row.get("unwind"))
                    and rows(row.get("covers")) and bool(row["covers"])
                    and all(cover.get("status") == "satisfied" for cover in row["covers"])
                    for row in harnesses)
            and len({row["name"] for row in harnesses}) == len(harnesses))


def valid_lean_checker(checker):
    proof, witnesses = checker.get("proof"), checker.get("witnesses")
    return (isinstance(proof, dict) and proof.get("status") == "pass" and checker.get("kernel_replay") == "pass"
            and checker.get("statements") == "pass" and rows(witnesses) and bool(witnesses)
            and all(nonempty(row.get("theorem")) and row.get("status") in ("checked", "no-hypotheses") for row in witnesses))


def valid_mutation(row, language):
    if not isinstance(row.get("label"), str) or row.get("outcome") != "detected":
        return False
    if "causes" not in row:
        # The first schema-1 writer recorded the covered detectors without classifying their causes.
        covers = row.get("covers")
        return isinstance(covers, list) and bool(covers) and all(map(nonempty, covers))
    causes = row["causes"]
    return (rows(causes) and bool(causes)
            and all(cause.get("kind") in MUTATION_CAUSES[language] and nonempty(cause.get("check")) for cause in causes))


def structured_replays(checks, language):
    """Validate observations, binding each resolved fix to the exact label of a detected mutation."""
    mutations = checks["mutations"]
    results = mutations.get("results")
    if mutations.get("uncovered") != [] or not rows(results) or not results:
        return None
    if not all(valid_mutation(row, language) for row in results):
        return None
    labels = {row["label"] for row in results}
    replay = checks["replay"]
    if replay["status"] == "not_required":
        return frozenset() if "fixes" not in replay else None
    fixes = replay.get("fixes")
    if not rows(fixes) or not fixes or replay.get("ambiguous_mutations"):
        return None
    commits = set()
    for fix in fixes:
        commit, detected = fix.get("commit"), fix.get("mutations")
        if (not isinstance(commit, str) or not REPLAY_ROW.fullmatch(f"REPLAY {commit} DETECTED")
                or commit in commits or fix.get("status") != "detected" or not isinstance(detected, list) or not detected
                or not all(isinstance(label, str) and label in labels and label_names_commit(label, commit)
                           for label in detected)):
            return None
        commits.add(commit)
    return frozenset(commits)


def structured_completion_report(output, *, language):
    """Read one schema-1 stdout record, optionally accompanied by the matching stderr block."""
    lines = output.strip().splitlines()
    documents = [i for i, line in enumerate(lines) if line.lstrip().startswith("{")]
    if len(documents) != 1 or documents[0] not in (0, len(lines) - 1):
        return None
    index = documents[0]
    try:
        document = json.loads(lines[index], object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return None
    if (type(document.get("schema_version")) is not int or document["schema_version"] != 1
            or document.get("status") != "complete" or document.get("language") != language):
        return None
    target, checks = document.get("target"), document.get("checks")
    if not absolute_path(target) or COMPLETION_LANGUAGE.get(Path(target).suffix) != language or not isinstance(checks, dict):
        return None
    wanted = {name.lower() for name in completion_stages(language == "tla")}
    if set(checks) != wanted or not all(isinstance(stage, dict) for stage in checks.values()):
        return None
    stages = {name: stage.get("status") for name, stage in checks.items()}
    if any(status not in (("pass",) if name in ("checker", "mutations") else ("pass", "not_required"))
           or checks[name].get("completion_status", status) != status for name, status in stages.items()):
        return None
    for name, outcome in (("baseline", "unchanged"), ("contract", "matched")):
        expected = outcome if stages[name] == "pass" else None
        if checks[name].get("outcome") != expected:
            return None
    checker = checks["checker"]
    if language == "tla":
        if not valid_tla_checker(checker, target):
            return None
        reach = checks["reach"]
        if reach["status"] == "pass":
            required = reach.get("required")
            witnesses = {row["operator"] for row in checker["reaches"] if row["spec"] == target}
            if not rows(required) or not required or not all(
                    row.get("status") == "witness" and nonempty(row.get("operator")) and row["operator"] in witnesses
                    for row in required):
                return None
    elif language == "kani":
        if not valid_kani_checker(checker):
            return None
    elif not valid_lean_checker(checker):
        return None
    replays = structured_replays(checks, language)
    if replays is None:
        return None
    diagnostics = lines[:index] + lines[index + 1:]
    if any(line.strip() for line in diagnostics):
        labels = [row["label"] for row in checks["mutations"]["results"]]
        text = completion_report("\n".join(diagnostics), has_reach=language == "tla", expected_labels=labels)
        if (text is None or (text.target, text.stages) != (target, stages)
                or replay_rows(diagnostics) != Counter(replays)):
            return None
        if language == "kani" and kani_passed(text.checker) != kani_passed(checker):
            return None
    return CompletionReport(target, checker, stages, replays)


def replayed_commit(report, commit):
    """Check that the same completion detected a mutation labelled with the requested commit."""
    return commit in report.replays
