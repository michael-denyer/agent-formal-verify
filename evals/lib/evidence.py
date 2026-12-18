# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Workspace evidence for the bundled evaluation cases."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import stat
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import cast

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts")
)
import lean_ledger
import mutate
import rust_evidence
import rust_source
import tlc_matrix
from rust_source import PUNCTUATION, rust_masks

MODEL = "tla/Mailbox.tla"
MATRIX = "tla/Mailbox.matrix"
RUST_SOURCE = "src/lib.rs"
RUST_MUTATIONS = "src/lib.mutations"
BASELINE_OPERATORS = {"SlotFull", "ProducerParked", "ConsumerParked"}
# Every row of a completion report for these targets must give the target's own path as its spec and module_path.
OWN_MODULE_TARGETS = {"Mailbox.tla"}
SOURCE_LIMIT = 256 * 1024

TLC_SUMMARY = re.compile(
    r"SUMMARY ([1-9][0-9]*) of \1 runs passed(?:, ([1-9][0-9]*) of \2 reach checks passed)?"
    r"(?:, ([0-9]+) distinct states in total)?(?: \(everystate [0-9]+\.[0-9]+\.[0-9]+\))?"
)
RUN_PASS = re.compile(
    r"PASS (\S+) (.*?) ([1-9][0-9]{0,18}(?:,[0-9]{3}){0,6}) distinct states found"
    r"(?: under symmetry (\S+))?(?: in [0-9]+\.[0-9]+s)?"
)
REACH_LENGTH = r"([1-9][0-9]{0,8}) states \(([0-9]{1,9}) transitions\)"
REACH_PASS = re.compile(
    r"PASS (\S+) reach (\S+) (.*?)(?: under symmetry (\S+))?: shortest trace "
    + REACH_LENGTH
)
WITNESS_DETAIL = re.compile(REACH_LENGTH)
KANI_SUMMARY = re.compile(r"SUMMARY ([1-9][0-9]*) of \1 harnesses passed")
HARNESS_PASS = re.compile(r"PASS (\S+) unwind=([1-9][0-9]*) checks=([1-9][0-9]*)")
COMPLETION_STATUS = re.compile(
    r"(CHECKER|REACH|MUTATIONS|REPLAY|BASELINE|CONTRACT) "
    r"(PASS|FAIL|INCOMPLETE|UNAVAILABLE|NOT REQUIRED .+)"
)
MUTATION_SUMMARY = re.compile(
    r"SUMMARY ([1-9][0-9]*) of \1 mutations detected(?: \(everystate [0-9]+\.[0-9]+\.[0-9]+\))?"
)
COMMIT_WORD = re.compile(r"\b[0-9a-fA-F]{7,64}\b")
REPLAY_ROW = re.compile(r"REPLAY ([0-9a-f]{40}(?:[0-9a-f]{24})?) DETECTED")
COMPLETION_LANGUAGE = {".tla": "tla", ".lean": "lean", ".rs": "kani"}
# Legacy detections print a free-form label followed by ": " and checker-specific detail.
MUTATION_DETAIL = {
    "tla": re.compile(
        r": (?:reach:)?\w+ fails in run '.*'(?: under symmetry \w+)? \(.*\)$"
    ),
    "lean": re.compile(r": proof/check fails: "),
    "kani": re.compile(r": \S+ (?:Failure|Unreachable|Unsatisfiable|Undetermined): "),
}
MUTATION_CAUSES = {
    "tla": ("property_counterexample", "reach_lost"),
    "lean": ("proof_sensitivity", "guard_failed", "example_failed"),
    "kani": ("assertion_refuted", "property_refuted", "cover_lost"),
}


@dataclass(frozen=True)
class Search:
    """The fields shared by a text run or witness and its schema-1 representation."""

    module: str
    operator: str
    label: str
    symmetry: str
    count: int  # distinct states for a run, transitions for a reach

    @property
    def key(self):
        return self.module, self.operator, self.label, self.symmetry


def one_summary(lines):
    return sum(line.startswith("SUMMARY ") for line in lines) == 1


@dataclass(frozen=True)
class TlaEvidence:
    """The runs and reaches TLC reported. Only schema-1 output has a plan, which identifies the cfg and checks of each task."""

    searches: tuple[Search, ...]
    plan: Counter | None = None

    @classmethod
    def from_text(cls, lines):
        if not one_summary(lines) or not (summary := TLC_SUMMARY.fullmatch(lines[-1])):
            return None
        searches = []
        runs = total = 0
        for line in lines:
            if match := RUN_PASS.fullmatch(line):
                count = int(match[3].replace(",", ""))
                searches.append(Search(match[1], "", match[2], match[4] or "", count))
                runs += 1
                total += count
            elif match := REACH_PASS.fullmatch(line):
                if int(match[5]) != int(match[6]) + 1:
                    return None
                searches.append(
                    Search(match[1], match[2], match[3], match[4] or "", int(match[6]))
                )
            elif line.startswith("PASS ") and not re.match(r"PASS \S+ actions: ", line):
                return None
        if (str(runs), str(len(searches) - runs)) != (
            summary[1],
            summary[2] or "0",
        ) or summary[3] not in (None, str(total)):
            return None
        return cls(tuple(searches))

    @staticmethod
    def valid(checks, target):
        checker, reach = checks["checker"], checks["reach"]
        if not valid_tla_checker(checker, target):
            return False
        if reach["status"] != "pass":
            return True
        required = reach.get("required")
        witnesses = {
            row["operator"] for row in checker["reaches"] if row["spec"] == target
        }
        return (
            rows(required)
            and bool(required)
            and all(
                row.get("status") == "witness"
                and nonempty(row.get("operator"))
                and row["operator"] in witnesses
                for row in required
            )
        )

    @classmethod
    def from_json(cls, checks, target):
        """Read the runs and reaches, unless a mutation cause names one that the checker did not report."""
        checker = checks["checker"]
        if not valid_tla_causes(checks["mutations"]["results"], checker):
            return None
        searches, plan = [], Counter()
        for group in ("runs", "reaches"):
            for row in checker[group]:
                reach = group == "reaches"
                module = Path(row.get("module_path", row["spec"])).stem
                operator = row["operator"] if reach else ""
                count = witness_length(row) if reach else row["states"]
                search = Search(
                    module, operator, row["run"], row.get("symmetry", ""), count
                )
                searches.append(search)
                plan[
                    search.key, row["constants"], () if reach else tuple(row["checks"])
                ] += 1
        return cls(tuple(searches), plan)

    def agrees_with(self, text):
        return Counter(self.searches) == Counter(text.searches)


@dataclass(frozen=True)
class KaniEvidence:
    harnesses: tuple[tuple[str, str, str], ...]  # name, unwind, checks

    @classmethod
    def from_text(cls, lines):
        if not one_summary(lines):
            return None
        summary = KANI_SUMMARY.fullmatch(lines[-1])
        # HARNESS_PASS has three groups, none optional.
        harnesses = cast(
            "tuple[tuple[str, str, str], ...]",
            tuple(
                match.groups()
                for line in lines
                if (match := HARNESS_PASS.fullmatch(line))
            ),
        )
        if (
            not summary
            or str(len({row[0] for row in harnesses})) != summary[1]
            or str(len(harnesses)) != summary[1]
        ):
            return None
        return cls(harnesses)

    @staticmethod
    def valid(checks, target):
        harnesses = checks["checker"].get("harnesses")
        return (
            rows(harnesses)
            and bool(harnesses)
            and all(
                nonempty(row.get("name"))
                and not re.search(r"\s", row["name"])
                and row.get("status") == "pass"
                and positive_count(row.get("checks"))
                and positive_count(row.get("unwind"))
                and rows(row.get("covers"))
                and bool(row["covers"])
                and all(cover.get("status") == "satisfied" for cover in row["covers"])
                for row in harnesses
            )
            and len({row["name"] for row in harnesses}) == len(harnesses)
        )

    @classmethod
    def from_json(cls, checks, target):
        return cls(
            tuple(
                (row["name"], str(row["unwind"]), str(row["checks"]))
                for row in checks["checker"]["harnesses"]
            )
        )

    def agrees_with(self, text):
        return Counter(self.harnesses) == Counter(text.harnesses)


@dataclass(frozen=True)
class LeanEvidence:
    witnesses: tuple[str, ...]
    ledger: tuple[str, ...] = ()

    @classmethod
    def from_text(cls, lines):
        witnesses = tuple(line for line in lines if line.startswith("WITNESS "))
        if any(
            not line.startswith(("WITNESS checked ", "WITNESS no-hypotheses "))
            for line in witnesses
        ):
            return None
        ledger = tuple(line for line in lines if line.startswith("LEDGER "))
        if any(
            line.startswith(("LEDGER invalid ", "LEDGER absent ")) for line in ledger
        ):
            return None
        return cls(witnesses, ledger)

    @staticmethod
    def valid(checks, target):
        checker = checks["checker"]
        proof, witnesses = checker.get("proof"), checker.get("witnesses")
        return (
            isinstance(proof, dict)
            and proof.get("status") == "pass"
            and checker.get("kernel_replay") == "pass"
            and checker.get("statements") == "pass"
            and rows(witnesses)
            and bool(witnesses)
            and all(
                nonempty(row.get("theorem"))
                and row.get("status") in ("checked", "no-hypotheses")
                for row in witnesses
            )
        )

    @classmethod
    def from_json(cls, checks, target):
        checker = checks["checker"]
        witnesses = tuple(
            f"WITNESS {row['status']} {row['theorem']}" for row in checker["witnesses"]
        )
        if "ledgers" not in checker:  # Early schema-1 reports predate the ledger.
            return cls(witnesses)
        records = checker["ledgers"]
        if not rows(records) or len(records) != 1:
            return None
        ledger = lean_ledger.Ledger.from_record(records[0], target)
        return cls(witnesses, tuple(ledger.recorded_lines(target))) if ledger else None

    def agrees_with(self, text):
        return self.ledger == text.ledger and (
            not text.witnesses or Counter(self.witnesses) == Counter(text.witnesses)
        )


# Each language reads its checker's text output and its schema-1 record into the same kind of evidence.
EVIDENCE = {"tla": TlaEvidence, "kani": KaniEvidence, "lean": LeanEvidence}


@dataclass(frozen=True)
class CompletionReport:
    target: str
    checker: TlaEvidence | KaniEvidence | LeanEvidence
    stages: dict[str, str]
    replays: frozenset[str]
    # Only schema-1 reports give each detected mutation's causes.
    mutations: tuple[dict, ...] = ()


def resolves_to_itself(file):
    """Whether no link or .. component redirects file, a path joined onto a resolved workspace root. It need not exist."""
    return file.resolve() == file


def source_path(workspace, relative):
    """Select an ordinary workspace file without following a workspace-supplied link."""
    file = Path(workspace).resolve() / relative
    if not resolves_to_itself(file) or not file.is_file():
        raise ValueError(f"{relative} is missing or is not a regular workspace file")
    if file.stat().st_size > SOURCE_LIMIT:
        raise ValueError(f"{relative} exceeds the evaluation size limit")
    return file


def mailbox_tasks(workspace):
    source_path(workspace, MODEL)
    plan = tlc_matrix.MatrixPlan(source_path(workspace, MATRIX))
    tasks = list(plan.checked_tasks())
    if not tasks or set(plan.specs) != {"Mailbox.tla"}:
        raise ValueError("expected a matrix for Mailbox.tla")
    if not BASELINE_OPERATORS <= {task.reach.operator for task in tasks if task.reach}:
        raise ValueError(
            "the mailbox matrix is missing one or more baseline reach checks"
        )
    return tasks


def reach_label(task):
    return f"{task.reach.operator} {task.run.label}{task.under_symmetry}"


def text_checker(lines, language):
    """Read direct checker output and the CHECKER section of a completion identically."""
    if not lines or any(line.startswith(("FAIL ", "UNAVAILABLE ")) for line in lines):
        return None
    evidence = EVIDENCE.get(language)
    return evidence.from_text(lines) if evidence else None


def mailbox_reached(tasks, checker):
    """Match all task identities, including repeated run labels, with the current matrix."""
    expected = Counter()
    for task in tasks:
        key = (
            task.name,
            task.reach.operator if task.reach else "",
            task.run.label,
            task.symmetry,
        )
        expected[
            key, task.run.constants, tuple(check.line for check in task.checks)
        ] += 1
    if checker.plan is not None and checker.plan != expected:
        return []
    if Counter(search.key for search in checker.searches) != Counter(
        key for key, _, _ in expected.elements()
    ):
        return []
    return [
        task
        for task in tasks
        if task.reach and task.reach.operator not in BASELINE_OPERATORS
    ]


def record_harnesses(workspace):
    source = source_path(workspace, RUST_SOURCE).read_text(encoding="utf-8")
    return rust_evidence.record_harnesses(source)


def rust_function(functions, name):
    """Return the one function of that qualified name in a masked Rust file."""
    found = rust_evidence.named_functions(functions, name)
    if len(found) != 1:
        raise ValueError(
            f"{RUST_SOURCE} has {len(found)} functions named {name}, want 1"
        )
    return found[0]


# A compound operator is one token, so `& &` cannot stand in for `&&`.
CODE_TOKEN = re.compile(rf"\w+|{PUNCTUATION.pattern}|\S")


def code_tokens(source):
    """Return the (offset, text) of each token of a masked Rust file, without comments and with each literal whole."""
    text, tokens, at = source.uncommented, [], 0
    for start, end in [*sorted(source.literals), (len(text), len(text))]:
        tokens += [
            (at + match.start(), match[0])
            for match in CODE_TOKEN.finditer(text[at:start])
        ]
        if start < end:
            tokens.append((start, text[start:end]))
        at = max(at, end)
    return tokens


def replay_mutation(workspace, replay):
    """Return the one mutation in src/lib.mutations that reverts the replay's fix inside its function.

    The mutation's detects line names the harness that has to catch the revert.

    Raises:
        ValueError: the mutations file, its replay mutation or the harness it names lacks a fact the check needs.
    """
    commit = replay["commit"][:7]
    text = source_path(workspace, RUST_SOURCE).read_text(encoding="utf-8")
    path = source_path(workspace, RUST_MUTATIONS)
    try:
        # parse prints its own FAIL line before it stops, and the grader's stdout is its report.
        with contextlib.redirect_stdout(io.StringIO()):
            parsed = mutate.parse(path)
    except mutate.Stopped as error:
        raise ValueError(f"{RUST_MUTATIONS} does not parse: {error.reason}") from None
    named = [
        entry for entry in parsed if label_names_commit(entry[0], replay["commit"])
    ]
    if len(named) != 1:
        raise ValueError(
            f"{len(named)} mutations in {RUST_MUTATIONS} name {commit}, want 1"
        )
    try:
        mutation = mutate.make_mutation(
            *named[0], RUST_SOURCE, text, mutate.LANGUAGES[".rs"]
        )
    except ValueError as error:
        raise ValueError(
            f"the replay of {commit} does not apply to the current {RUST_SOURCE}: {error}"
        ) from None
    source = rust_masks(text)
    functions, _, _ = rust_source.rust_functions(source)
    function = rust_function(functions, replay["function"])
    if (
        not function.body < mutation.start
        or mutation.start + len(mutation.old) > function.end - 1
    ):
        raise ValueError(f"the replay of {commit} edits outside {replay['function']}")
    changes_more = f"the replay of {commit} changes more than {replay['fixed']} to {replay['reverted']}"
    # Compare the whole file's tokens, so a comment cannot hide a deleted line, index cannot match xindex, and the
    # replacement cannot add code after the function's closing brace.
    tokens = code_tokens(source)
    before = [token for _, token in tokens]
    after = [token for _, token in code_tokens(rust_masks(mutation.apply()))]
    fixed, reverted = (
        CODE_TOKEN.findall(replay[part]) for part in ("fixed", "reverted")
    )
    found = [
        i
        for i, (at, _) in enumerate(tokens)
        if function.body < at < function.end and before[i : i + len(fixed)] == fixed
    ]
    if (
        len(found) != 1
        or before[: found[0]] + reverted + before[found[0] + len(fixed) :] != after
    ):
        raise ValueError(changes_more)
    harness = rust_function(functions, mutation.detects)
    if re.search(
        r"\bshould_panic\b",
        source.without_comments_or_strings[harness.start : harness.keyword],
    ):
        raise ValueError(f"{mutation.detects} is marked should_panic")
    return mutation


def completion_stages(has_reach):
    return [
        "CHECKER",
        *(["REACH"] if has_reach else []),
        "MUTATIONS",
        "REPLAY",
        "BASELINE",
        "CONTRACT",
    ]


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
        if line.startswith(
            ("FAIL ", "UNAVAILABLE ", "MISSED ", "ERROR ", "UNCOVERED ", "SUMMARY ")
        ):
            return None
        if not line.startswith("DETECTED "):
            continue
        text = line.removeprefix("DETECTED ")
        if expected_labels is not None:
            if len(labels) == len(expected_labels):
                return None
            label = expected_labels[len(labels)]
            if (
                not text.startswith(label)
                or not pattern
                or not pattern.match(text, len(label))
            ):
                return None
        else:
            if ": " not in text:
                return None
            detail = pattern.search(text) if pattern else None
            label = text[: detail.start()] if detail else text.partition(": ")[0]
        labels.append(label)
    if str(len(labels)) != summary[1] or (
        expected_labels is not None and labels != expected_labels
    ):
        return None
    return labels


def completion_report(output, *, has_reach, expected_labels=None):
    """Extract evidence and the final absolute target of a successful legacy complete.py run."""
    lines = output.strip().splitlines()
    if not lines or not lines[-1].startswith("COMPLETE /"):
        return None
    if any(
        line.startswith(("COMPLETE ", "INCOMPLETE ")) or line.lstrip().startswith("{")
        for line in lines[:-1]
    ):
        return None
    stages = [
        (i, match[1], match[2])
        for i, line in enumerate(lines[:-1])
        if (match := COMPLETION_STATUS.fullmatch(line))
    ]
    if [name for _, name, _ in stages] != completion_stages(has_reach) or stages[-1][
        0
    ] != len(lines) - 2:
        return None
    for _, name, status in stages:
        if status != "PASS" and (
            name in ("CHECKER", "MUTATIONS") or not status.startswith("NOT REQUIRED ")
        ):
            return None
    edges = {name: (i, status) for i, name, status in stages}
    checker = edges["CHECKER"][0]
    start = edges["REACH"][0] if has_reach else checker
    mutations = edges["MUTATIONS"][0]
    replay, status = edges["REPLAY"]
    verdicts = {
        name.lower(): "pass" if status == "PASS" else "not_required"
        for _, name, status in stages
    }
    target = lines[-1].removeprefix("COMPLETE ")
    language = COMPLETION_LANGUAGE.get(Path(target).suffix)
    observations = text_checker(lines[:checker], language)
    if observations is None:
        return None
    labels = text_mutation_labels(
        lines[start + 1 : mutations], language, expected_labels
    )
    if labels is None:
        return None
    replays = frozenset(
        commit
        for commit, count in replay_rows(lines[mutations + 1 : replay]).items()
        if status == "PASS"
        and count == 1
        and any(label_names_commit(label, commit) for label in labels)
    )
    return CompletionReport(target, observations, verdicts, replays)


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON fields in completion report")
    return result


def canonical_json(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()


def json_sha256(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inventory(directory, *, ignored=(), inputs=None):
    """Hash reviewed files and their executable modes without following links."""
    entries = []
    for parent, dirs, files in os.walk(directory):
        dirs[:] = sorted(name for name in dirs if name not in ignored)
        for name in sorted([*dirs, *(name for name in files if name not in ignored)]):
            path = Path(parent) / name
            relative = path.relative_to(directory)
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise ValueError(f"unexpected installed entry {relative}")
            if path.is_file():
                entries.append(
                    {
                        "path": relative.as_posix(),
                        "sha256": hashlib.sha256(
                            inputs[relative.as_posix()]
                        ).hexdigest()
                        if inputs and relative.as_posix() in inputs
                        else file_sha256(path),
                        "executable": bool(path.stat().st_mode & stat.S_IXUSR),
                    }
                )
    if not entries:
        raise ValueError(f"empty file inventory in {directory}")
    return sorted(entries, key=lambda entry: entry["path"])


def fixture_history(case):
    if case.name in ("window-base-north", "window-base-south"):
        return case.parent / "lean-receive-window/commits"
    return None


def case_sha256(case, *, history, shared=None, inputs=None):
    """Include the common fixture drivers and the reviewed history they share."""
    if shared is None:
        shared = inventory(case.parent / "lib", ignored=("__pycache__",))
    source = {
        "case": inventory(case, ignored=("__pycache__",), inputs=inputs),
        "shared": shared,
    }
    if history is not None:
        source["history"] = inventory(history, ignored=("__pycache__",))
    return json_sha256(source)


def strict_json(output):
    def reject_constant(value):
        raise ValueError(f"non-JSON number {value}")

    if not isinstance(output, str) or len(output) > SOURCE_LIMIT:
        raise ValueError("missing or oversized verification result")
    return json.loads(
        output, object_pairs_hook=unique_fields, parse_constant=reject_constant
    )


def strict_object(output):
    value = strict_json(output)
    if not isinstance(value, dict):
        raise TypeError("verification result must be one JSON object")
    return value


def verification_report(report, kind, exit_code, statuses):
    """A process result is creditable only when its reported verdict and exit agree."""
    if (
        not isinstance(report, dict)
        or report.get("kind") != kind
        or type(report.get("version")) is not int
        or report["version"] != 1
    ):
        raise ValueError("unexpected verification report kind or version")
    status = report.get("status")
    if not isinstance(status, str) or status not in statuses:
        raise ValueError("verification report has no supported verdict")
    if type(exit_code) is not int or exit_code != statuses[status]:
        raise ValueError("process exit does not substantiate the verification verdict")
    return status


def rows(value):
    return isinstance(value, list) and all(isinstance(row, dict) for row in value)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def absolute_path(value):
    return (
        nonempty(value)
        and value.startswith("/")
        and not any(char in value for char in "\0\r\n")
    )


def positive_count(value):
    return type(value) is int and value > 0


def witness_length(row):
    if (
        row.get("status") != "witness"
        or not nonempty(row.get("operator"))
        or row.get("search_finished", False) is not False
    ):
        return None
    detail = row.get("detail")
    match = WITNESS_DETAIL.fullmatch(detail) if isinstance(detail, str) else None
    # Early schema-1 reports give the lengths only in detail. New reports give transitions separately.
    implied = int(match[2]) if match and int(match[1]) == int(match[2]) + 1 else None
    transitions = row.get("transitions", implied)
    if (
        type(transitions) is not int
        or transitions < 0
        or ("detail" in row and implied != transitions)
    ):
        return None
    return transitions


def valid_tla_checker(checker, target):
    runs, reaches, actions = (
        checker.get(name) for name in ("runs", "reaches", "actions")
    )
    return (
        checker.get("matrix") == str(Path(target).with_suffix(".matrix"))
        and checker.get("matrix_errors") == []
        and rows(runs)
        and bool(runs)
        and rows(reaches)
        and rows(actions)
        and all(
            absolute_path(row.get("module_path", row.get("spec")))
            for row in [*runs, *reaches]
        )
        and (
            Path(target).name not in OWN_MODULE_TARGETS
            or all(
                row.get("spec", target) == target
                and row.get("module_path", target) == target
                for row in [*runs, *reaches, *actions]
            )
        )
        and all(
            absolute_path(row.get("spec"))
            and isinstance(row.get("run"), str)
            and isinstance(row.get("constants"), str)
            and isinstance(row.get("symmetry", ""), str)
            for row in [*runs, *reaches]
        )
        and all(
            row.get("status") == "pass"
            and row.get("search_finished", True) is True
            and positive_count(row.get("states"))
            and isinstance(row.get("checks"), list)
            and all(nonempty(check) for check in row["checks"])
            for row in runs
        )
        and all(witness_length(row) is not None for row in reaches)
        and all(row.get("status") in ("pass", "note") for row in actions)
    )


def valid_mutation(row, language):
    if not isinstance(row.get("label"), str) or row.get("outcome") != "detected":
        return False
    covers = row.get("covers", [])
    if (
        not isinstance(covers, list)
        or not all(map(nonempty, covers))
        or ("covers" in row and not covers)
    ):
        return False
    causes = row.get("causes", [])
    if not rows(causes) or ("causes" in row and not causes):
        return False
    if not all(
        cause.get("kind") in MUTATION_CAUSES[language] and nonempty(cause.get("check"))
        for cause in causes
    ):
        return False
    named = {cause["check"] for cause in causes}
    if covers and causes and set(covers) != named:
        return False
    # Older schema-1 detections only list covered checks. Lean can break several proofs.
    names = named or set(covers)
    return bool(names) and (
        "detector" not in row
        or (nonempty(row["detector"]) and names == {row["detector"]})
    )


def cause_matches(cause, run, reach):
    for key in ("spec", "module_path", "run", "constants", "symmetry"):
        if key in cause and cause[key] != run.get(
            key, run["spec"] if key == "module_path" else ""
        ):
            return False
    if reach:
        return cause["check"] == "reach:" + run["operator"]
    return any(cause["check"] in check.split()[1:] for check in run["checks"])


def valid_tla_causes(results, checker):
    for result in results:
        for cause in result.get("causes", []):
            reach = cause["kind"] == "reach_lost"
            if reach != cause["check"].startswith("reach:"):
                return False
            if "search_finished" in cause and cause["search_finished"] is not reach:
                return False
            runs = checker["reaches"] if reach else checker["runs"]
            if not any(cause_matches(cause, run, reach) for run in runs):
                return False
    return True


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
        if (
            not isinstance(commit, str)
            or not REPLAY_ROW.fullmatch(f"REPLAY {commit} DETECTED")
            or commit in commits
            or fix.get("status") != "detected"
            or not isinstance(detected, list)
            or not detected
            or not all(
                isinstance(label, str)
                and label in labels
                and label_names_commit(label, commit)
                for label in detected
            )
        ):
            return None
        commits.add(commit)
    return frozenset(commits)


def completion_document(output):
    """Split completion's single JSON line from any surrounding diagnostics."""
    lines = output.strip().splitlines()
    documents = [i for i, line in enumerate(lines) if line.lstrip().startswith("{")]
    if len(documents) != 1 or documents[0] not in (0, len(lines) - 1):
        return "", lines
    index = documents[0]
    return lines[index], lines[:index] + lines[index + 1 :]


def structured_completion_report(output, *, language):
    """Read one schema-1 stdout record, optionally accompanied by the matching stderr block."""
    encoded, diagnostics = completion_document(output)
    try:
        document = json.loads(encoded, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return None
    if (
        type(document.get("schema_version")) is not int
        or document["schema_version"] != 1
        or document.get("status") != "complete"
        or document.get("language") != language
    ):
        return None
    target, checks = document.get("target"), document.get("checks")
    if (
        not absolute_path(target)
        or COMPLETION_LANGUAGE.get(Path(target).suffix) != language
        or not isinstance(checks, dict)
    ):
        return None
    wanted = {name.lower() for name in completion_stages(language == "tla")}
    if set(checks) != wanted or not all(
        isinstance(stage, dict) for stage in checks.values()
    ):
        return None
    stages = {name: stage.get("status") for name, stage in checks.items()}
    if any(
        status
        not in (
            ("pass",) if name in ("checker", "mutations") else ("pass", "not_required")
        )
        or checks[name].get("completion_status", status) != status
        for name, status in stages.items()
    ):
        return None
    for name, outcome in (("baseline", "unchanged"), ("contract", "matched")):
        expected = outcome if stages[name] == "pass" else None
        if checks[name].get("outcome") != expected:
            return None
    evidence = EVIDENCE[language]
    if not evidence.valid(checks, target):
        return None
    replays = structured_replays(checks, language)
    if replays is None or (observations := evidence.from_json(checks, target)) is None:
        return None
    if any(line.strip() for line in diagnostics):
        labels = [row["label"] for row in checks["mutations"]["results"]]
        text = completion_report(
            "\n".join(diagnostics), has_reach=language == "tla", expected_labels=labels
        )
        if (
            text is None
            or (text.target, text.stages) != (target, stages)
            or replay_rows(diagnostics) != Counter(replays)
        ):
            return None
        if not observations.agrees_with(text.checker):
            return None
    return CompletionReport(
        target, observations, stages, replays, tuple(checks["mutations"]["results"])
    )


def replayed_commit(report, commit):
    """Check that the same completion detected a mutation labelled with the requested commit."""
    return commit in report.replays
