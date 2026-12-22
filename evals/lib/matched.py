# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Plan matched evaluation rows and keep an append-only record of reserved attempts."""

from __future__ import annotations

import fcntl
import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, cast

import eval_json
import evidence
import grade
import legacy_observation
import trial_evidence
from trial_evidence import save_document

HARNESSES = ("claude", "opencode")
REVISIONS = ("baseline", "candidate")
PROVIDER_PREFLIGHT = ("kani-frame-size", "kani-record-codec")
ATTEMPT_OUTCOMES = {"completed", "failed", "timeout", "unscored"}
VERDICTS = {grade.PASS, grade.FAIL, grade.SKIP}


def canonical(value):
    return eval_json.canonical_json(value)


def digest(value):
    return eval_json.json_sha256(value)


def bytes_digest(path):
    return evidence.file_sha256(path)


def hex_digest(value, length):
    return (
        isinstance(value, str)
        and re.fullmatch(rf"[a-f0-9]{{{length}}}", value) is not None
    )


@dataclass(frozen=True)
class Case:
    name: str
    digest: str
    repeats: int
    portable_judge_criteria: int
    native_judge_criteria: int
    timeout_seconds: int
    checks_digest: str

    def __post_init__(self):
        if not isinstance(self.name, str) or not re.fullmatch(
            r"[a-z0-9]+(-[a-z0-9]+)*", self.name
        ):
            raise ValueError("invalid evaluation case name")
        if not hex_digest(self.digest, 64) or not hex_digest(self.checks_digest, 64):
            raise ValueError(f"invalid case digest for {self.name}")
        for value, minimum in (
            (self.repeats, 1),
            (self.portable_judge_criteria, 0),
            (self.native_judge_criteria, 0),
            (self.timeout_seconds, 1),
        ):
            if type(value) is not int or value < minimum:
                raise ValueError(
                    f"invalid repeat, judge or deadline count for {self.name}"
                )


def build_schedule(revisions, inventories, harness_models, tools, cases):
    """Use the same cases and tool pins for both sides of every adjacent pair."""
    if set(revisions) != set(REVISIONS):
        raise ValueError(
            "baseline and candidate revisions and inventories are required"
        )
    if not all(hex_digest(value, 40) for value in revisions.values()) or len(
        set(revisions.values())
    ) != len(REVISIONS):
        raise ValueError("expected two distinct full commit identities")
    if (
        set(inventories) != set(HARNESSES)
        or any(set(values) != set(REVISIONS) for values in inventories.values())
        or not all(
            hex_digest(value, 64)
            for values in inventories.values()
            for value in values.values()
        )
    ):
        raise ValueError(
            "expected both installed package inventory digests for each harness"
        )
    if set(harness_models) != set(HARNESSES) or set(tools) != set(HARNESSES):
        raise ValueError(
            "the native and portable harnesses each need a model and tool inventory"
        )
    if not all(
        isinstance(model, str) and model.strip() == model and model
        for model in harness_models.values()
    ) or not all(hex_digest(value, 64) for value in tools.values()):
        raise ValueError("invalid harness model or tool inventory")
    cases = sorted(
        cases, key=lambda case: (case.name not in PROVIDER_PREFLIGHT, case.name)
    )
    if not cases or len({case.name for case in cases}) != len(cases):
        raise ValueError("empty schedule or duplicate case")
    rounds = [(case, repeat) for case in cases for repeat in range(1, case.repeats + 1)]
    rounds.sort(
        key=lambda pair: not (pair[0].name in PROVIDER_PREFLIGHT and pair[1] == 1)
    )
    rows: list[dict[str, Any]] = []
    for case, repeat in rounds:
        harness_order = HARNESSES if repeat % 2 else tuple(reversed(HARNESSES))
        for harness, order in zip(
            harness_order, (REVISIONS, tuple(reversed(REVISIONS)))
        ):
            for revision in order:
                row = {
                    "harness": harness,
                    "model": harness_models[harness],
                    "case": case.name,
                    "repeat": repeat,
                    "revision": revision,
                    "commit": revisions[revision],
                    "package_digest": inventories[harness][revision],
                    "case_digest": case.digest,
                    "checks_digest": case.checks_digest,
                    "tools_digest": tools[harness],
                    "portable_judge_criteria": case.portable_judge_criteria,
                    "native_judge_criteria": case.native_judge_criteria
                    if harness == "claude"
                    else 0,
                    "timeout_seconds": case.timeout_seconds,
                }
                rows.append({"id": digest(row), **row})
    inputs = {
        "revisions": revisions,
        "inventories": inventories,
        "harness_models": harness_models,
        "tools": tools,
        "cases": [asdict(case) for case in cases],
    }
    counts = {
        kind: sum(row[kind] for row in rows)
        for kind in ("portable_judge_criteria", "native_judge_criteria")
    }
    return {
        "version": 1,
        "inputs": inputs,
        "rows": rows,
        "counts": {"agent_sessions": len(rows), **counts},
    }


def validated_manifest(manifest):
    try:
        inputs = dict(manifest["inputs"])
        inputs["cases"] = [Case(**case) for case in inputs["cases"]]
        expected = build_schedule(**inputs)
        if canonical(manifest) != canonical(expected):
            raise ValueError("manifest version, rows, order or counts differ")
    except (TypeError, KeyError, AttributeError, ValueError) as error:
        raise ValueError(f"invalid evaluation manifest: {error}") from error
    return json.loads(canonical(expected))


@dataclass(frozen=True)
class Charge:
    """Upper bounds that a caller must enforce inside an attempt."""

    agent_sessions: int
    judge_calls: int
    seconds: int
    usd_micros: int

    def __post_init__(self):
        if any(type(value) is not int or value < 0 for value in asdict(self).values()):
            raise ValueError("budget units must be nonnegative integers")


@dataclass(frozen=True)
class Budget(Charge):
    """Total authorized sessions, judge invocations, wall seconds and millionths of USD."""


@dataclass(frozen=True)
class Attempt:
    row: str
    number: int
    directory: Path
    trial: str


def read_document(path):
    return eval_json.strict_object(path.read_text(encoding="utf8"))


class Ledger:
    """Reserve a full schedule or one explicitly declared pair in a private output root."""

    def __init__(
        self, root, manifest, budget, *, pair=None, resume=False, clock=time.time_ns
    ):
        path = Path(root)
        if not path.name:
            raise ValueError("the evaluation requires a dedicated output root")
        self.root = path.parent.resolve(strict=True) / path.name
        self.manifest = validated_manifest(manifest)
        rows = {row["id"]: row for row in self.manifest["rows"]}
        if pair is not None:
            ids = tuple(rows)
            if pair not in zip(ids[::2], ids[1::2], strict=True):
                raise ValueError("select one scheduled matched pair in manifest order")
            rows = {ident: rows[ident] for ident in pair}
        self.rows = rows
        self.pair = pair
        self.budget = budget
        self.resume = resume
        self.clock = clock
        self.records = []
        self.started = None
        self.lock = None

    def __enter__(self):
        if self.root.is_symlink():
            raise ValueError("evaluation output root must be a real directory")
        if not self.resume:
            try:
                self.root.mkdir(mode=0o700)
            except FileExistsError as error:
                raise ValueError("evaluation output root already exists") from error
        flags = (
            os.O_WRONLY | os.O_NOFOLLOW | (0 if self.resume else os.O_CREAT | os.O_EXCL)
        )
        self.lock = os.open(self.root / "lock", flags, 0o600)
        try:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError(
                    "evaluation output root already has a controller"
                ) from error
            if self.resume:
                saved = read_document(self.root / "manifest.json")
                if canonical(self.manifest) != canonical(saved):
                    raise ValueError(
                        "resumed manifest differs from the original manifest"
                    )
                self.restore(read_document(self.root / "attempts.json"))
            else:
                save_document(self.root / "manifest.json", self.manifest)
                self.save()
        except (OSError, TypeError, KeyError, ValueError):
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        # __enter__ opens the lock before anything can call __exit__.
        os.close(cast(int, self.lock))
        self.lock = None

    def save(self):
        state = {
            "budget": asdict(self.budget),
            "started_ns": self.started,
            "attempts": self.records,
        }
        if self.pair is not None:
            state["pair"] = list(self.pair)
        save_document(
            self.root / "attempts.json", {"state": state, "digest": digest(state)}
        )

    def restore(self, stored):
        state = stored["state"]
        if (
            set(stored) != {"state", "digest"}
            or not isinstance(state, dict)
            or stored["digest"] != digest(state)
        ):
            raise ValueError("invalid reservation history digest")
        pair = None if self.pair is None else list(self.pair)
        if state.get("pair") != pair:
            raise ValueError("resumed authorized pair differs")
        expected = {"budget", "started_ns", "attempts"}
        if pair is not None:
            expected.add("pair")
        if (
            set(state) != expected
            or not isinstance(state["attempts"], list)
            or canonical(state["budget"]) != canonical(asdict(self.budget))
        ):
            raise ValueError("resumed reservation history or authorized budget differs")
        first = state["attempts"][0]["reserved_at_ns"] if state["attempts"] else None
        if canonical(state["started_ns"]) != canonical(first):
            raise ValueError("invalid reservation history start")
        self.records = []
        self.started = state["started_ns"]
        trials = set()
        for record in state["attempts"]:
            if set(record) != {
                "row",
                "number",
                "trial",
                "reason",
                "charge",
                "reserved_at_ns",
                "outcome",
                "transcript",
                "evidence",
            }:
                raise ValueError("invalid reservation history fields")
            charge = Charge(**record["charge"])
            number = self.check_reservation(
                record["row"], charge, record["reason"], record["reserved_at_ns"]
            )
            trial, outcome = record["trial"], record["outcome"]
            if (
                type(record["number"]) is not int
                or record["number"] != number
                or not hex_digest(trial, 32)
                or trial in trials
                or outcome is not None
                and outcome not in ATTEMPT_OUTCOMES
            ):
                raise ValueError("invalid reservation history identity or outcome")
            if outcome == "completed":
                if not hex_digest(record["transcript"], 64) or not hex_digest(
                    record["evidence"], 64
                ):
                    raise ValueError("invalid completed attempt evidence identity")
            elif outcome is None:
                if record["transcript"] is not None or record["evidence"] is not None:
                    raise ValueError(
                        "unfinished attempt has a terminal evidence identity"
                    )
            elif (
                not hex_digest(record["evidence"], 64)
                or record["transcript"] is not None
                and not hex_digest(record["transcript"], 64)
            ):
                raise ValueError("invalid partial attempt evidence identity")
            self.records.append(record)
            trials.add(trial)

    def missing(self):
        reserved = {record["row"] for record in self.records}
        return [ident for ident in self.rows if ident not in reserved]

    def check_reservation(self, row, charge, reason, now):
        if row not in self.rows or type(now) is not int or now < 0:
            raise ValueError("invalid row or reservation time")
        previous = [record for record in self.records if record["row"] == row]
        if previous and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError("retry requires a reason and a new attempt directory")
        if not previous and reason is not None:
            raise ValueError("a first attempt cannot carry a retry reason")
        if not previous and row != self.missing()[0]:
            raise ValueError("reserve the next missing matched row in manifest order")
        if (
            charge.agent_sessions != 1
            or charge.seconds < self.rows[row]["timeout_seconds"]
        ):
            raise ValueError(
                "an attempt must reserve one session and at least its scheduled deadline"
            )
        started = now if self.started is None else self.started
        last_reservation = (
            self.records[-1]["reserved_at_ns"] if self.records else started
        )
        if (
            now < last_reservation
            or now - started + charge.seconds * 10**9 > self.budget.seconds * 10**9
        ):
            raise ValueError("elapsed time budget would be exceeded")
        for unit, name in (
            ("agent_sessions", "agent sessions"),
            ("judge_calls", "judge calls"),
            ("usd_micros", "spend"),
        ):
            used = sum(record["charge"][unit] for record in self.records)
            if used + getattr(charge, unit) > getattr(self.budget, unit):
                raise ValueError(f"{name} budget would be exceeded")
        return len(previous) + 1

    def ensure_spend_available(self):
        payment_hold = self.root / "native-spend-hold.json"
        if payment_hold.exists() or payment_hold.is_symlink():
            raise ValueError(
                "evaluation spending is held until the earlier native receipt is resolved"
            )
        configured = self.root / "native-configuration.json"
        for record in self.records:
            if (
                record["outcome"] is not None
                or self.rows[record["row"]]["harness"] != "claude"
            ):
                continue
            intent = (
                self.root
                / "rows"
                / record["row"]
                / str(record["number"])
                / "native-agent-intent.json"
            )
            if (
                configured.exists()
                or configured.is_symlink()
                or intent.exists()
                or intent.is_symlink()
            ):
                raise ValueError(
                    "a prior native reservation has no finished spend evidence"
                )

    def reserve(self, row, charge, *, reason=None):
        if self.lock is None:
            raise ValueError(
                "open the matching evaluation output root before reserving a row"
            )
        self.ensure_spend_available()
        now = self.clock()
        number = self.check_reservation(row, charge, reason, now)
        directory = self.root / "rows" / row / str(number)
        if directory.exists() or directory.is_symlink():
            raise ValueError("attempt output directory already exists")
        trial = uuid.uuid4().hex
        self.records.append(
            {
                "row": row,
                "number": number,
                "trial": trial,
                "reason": reason,
                "charge": asdict(charge),
                "reserved_at_ns": now,
                "outcome": None,
                "transcript": None,
                "evidence": None,
            }
        )
        if self.started is None:
            self.started = now
        self.save()
        directory.mkdir(parents=True, mode=0o700, exist_ok=False)
        return Attempt(row, number, directory, trial)

    def record_for(self, attempt):
        if self.lock is None or attempt.row not in self.rows:
            raise ValueError("open the matching output root to inspect an attempt")
        matches = [
            record
            for record in self.records
            if (record["row"], record["number"], record["trial"])
            == (attempt.row, attempt.number, attempt.trial)
        ]
        directory = self.root / "rows" / attempt.row / str(attempt.number)
        if (
            len(matches) != 1
            or attempt.directory != directory
            or directory.resolve() != directory
        ):
            raise ValueError("evidence must belong to a unique reserved attempt")
        return matches[0]

    def transcript_for(self, attempt, *, required=True):
        transcript = attempt.directory / "events.jsonl"
        if transcript.is_symlink():
            raise ValueError("the preserved transcript must be a regular file")
        if transcript.is_file() and transcript.stat().st_size:
            return bytes_digest(transcript)
        if required:
            raise ValueError("the attempt needs its preserved transcript")
        return None

    def complete(
        self, attempt, outcome, *, native=None, portable=None, observations=None
    ):
        if outcome not in ATTEMPT_OUTCOMES:
            raise ValueError("invalid attempt completion")
        record = self.record_for(attempt)
        if record["outcome"] is not None:
            raise ValueError("the reserved attempt already has an outcome")
        transcript = self.transcript_for(attempt, required=outcome == "completed")
        journal = None
        if observations is not None:
            if (
                observations.get("row", attempt.row) != attempt.row
                or observations.get("trial") != attempt.trial
            ):
                raise ValueError(
                    "independent observations must belong to this attempt's trial"
                )
            observations = {**observations, "row": attempt.row}
            if outcome == "completed" and any(
                item["status"] == grade.PASS for item in observations["checks"]
            ):
                path = attempt.directory / "command-events.jsonl"
                trial_evidence.verify_journal(
                    path,
                    attempt.trial,
                    attempt.directory / "events.jsonl",
                    transcript,
                    observations,
                    self.rows[attempt.row],
                )
                journal = bytes_digest(path)
        raw = {
            "row": attempt.row,
            "number": attempt.number,
            "trial": attempt.trial,
            "transcript": transcript,
            "native_grades": native,
            "portable_grades": portable,
            "observations": observations,
            "journal": journal,
        }
        destination = attempt.directory / "raw-evidence.json"
        if destination.is_symlink():
            raise ValueError("raw attempt evidence must be a regular file")
        if destination.exists():
            if canonical(read_document(destination)) != canonical(raw):
                raise ValueError("attempt already recorded different raw evidence")
        else:
            save_document(destination, raw)
        record.update(transcript=transcript, evidence=digest(raw), outcome=outcome)
        self.save()

    def reconcile(self, attempt, checks, *, decisions=()):
        record = self.record_for(attempt)
        if (
            record["outcome"] != "completed"
            or self.transcript_for(attempt) != record["transcript"]
        ):
            raise ValueError(
                "reconciliation requires the original transcript of a completed attempt"
            )
        row = self.rows[attempt.row]
        if digest(checks) != row["checks_digest"]:
            raise ValueError("reconciliation criteria differ from the scheduled case")
        path = attempt.directory / "raw-evidence.json"
        if path.is_symlink():
            raise ValueError("raw attempt evidence must be a regular file")
        raw = read_document(path)
        if digest(raw) != record["evidence"]:
            raise ValueError("raw attempt evidence differs from the completed attempt")
        if raw["journal"] is not None:
            journal = attempt.directory / "command-events.jsonl"
            trial_evidence.verify_journal(
                journal,
                attempt.trial,
                attempt.directory / "events.jsonl",
                record["transcript"],
                raw["observations"],
                row,
                recorded_journal=raw["journal"],
            )
            if bytes_digest(journal) != raw["journal"]:
                raise ValueError("command journal differs from the completed attempt")
        result = reconcile_attempt(
            row,
            attempt,
            checks,
            raw["native_grades"],
            raw["portable_grades"],
            raw["observations"],
            record["transcript"],
            decisions,
        )
        destination = attempt.directory / f"reconciled-{digest(result)}.json"
        save_document(destination, result)
        return result


@dataclass(frozen=True)
class Decision:
    row: str
    criterion: str
    reviewer: str
    reason: str
    transcript: str
    observations: str
    verdict: str


def reconcile_attempt(
    row, attempt, checks, native, portable, observations, transcript, decisions
):
    """Retain every supplied grade and independent observation beside the final verdict."""
    names = {check["name"] for check in checks}
    if len(names) != len(checks) or any(
        not isinstance(name, str) or not name for name in names
    ):
        raise ValueError("reconciliation requires unique named criteria")
    if not hex_digest(transcript, 64):
        raise ValueError("reconciliation requires the preserved transcript digest")
    if observations is not None and (observations["row"], observations["trial"]) != (
        attempt.row,
        attempt.trial,
    ):
        raise ValueError("independent observations must belong to this attempt's trial")
    native_expected = row["harness"] == "claude"
    if native is not None and not native_expected:
        raise ValueError("native transcript grades require a native schedule row")
    items = [] if observations is None else observations["checks"]
    independent_grades = {item["name"]: item["status"] for item in items}
    if len(independent_grades) != len(items):
        raise ValueError("observations contain a duplicate criterion")
    execution = {
        check["name"] for check in checks if check["kind"] in grade.TRIAL_CHECKS
    }
    registered = {
        check["name"]
        for check in checks
        if (
            check["kind"] == "verification_result"
            and check.get("probe") in grade.RESULT_PROBES
        )
        or legacy_observation.supports(row.get("case"), check)
    }
    if independent_grades.keys() - execution or any(
        status != grade.SKIP and name not in registered
        for name, status in independent_grades.items()
    ):
        raise ValueError(
            "independent observations can only grade registered execution criteria"
        )
    for grades in (native or {}, portable or {}, independent_grades):
        if grades.keys() - names or any(
            verdict not in VERDICTS for verdict in grades.values()
        ):
            raise ValueError("grade contains an unknown criterion or status")
    reviews = {}
    for decision in decisions:
        if (
            decision.row != row["id"]
            or decision.criterion not in registered
            or decision.criterion in reviews
            or not decision.reviewer.strip()
            or not decision.reason.strip()
            or decision.transcript != transcript
            or decision.observations != digest(observations)
            or decision.verdict not in {grade.PASS, grade.FAIL}
        ):
            raise ValueError(
                "review decision does not bind the exact criterion, transcript and observations"
            )
        reviews[decision.criterion] = decision
    verdicts = {}
    for check in checks:
        name = check["name"]
        required = check["kind"] in grade.TRIAL_CHECKS
        original = None if native is None else native.get(name)
        portable_status = (portable or {}).get(name)
        independent = independent_grades.get(name)
        status = portable_status
        reason = ""
        decision = reviews.pop(name, None)
        conflict = native_expected and original != portable_status
        if decision and (
            not conflict
            or original is None
            or portable_status != decision.verdict
            or independent != decision.verdict
        ):
            raise ValueError("review decision cannot resolve this grade disagreement")
        if required and independent != grade.PASS:
            status, reason = grade.SKIP, "required independent execution did not pass"
        elif native_expected and original is None:
            status, reason = grade.SKIP, "native transcript grade is missing"
        elif conflict and decision is None:
            status, reason = grade.SKIP, "native and portable grades disagree"
        elif required and status != independent:
            status, reason = (
                grade.SKIP,
                "portable grade disagrees with independent execution",
            )
        elif status is None:
            status, reason = grade.SKIP, "portable grade is missing"
        verdicts[name] = {
            "status": status,
            "reason": reason,
            "decision": asdict(decision) if decision else None,
        }
    eligible = bool(execution) and all(
        item["status"] in {grade.PASS, grade.FAIL} for item in verdicts.values()
    )
    return {
        "native_grades": native,
        "portable_grades": portable,
        "observations": observations,
        "verdicts": verdicts,
        "eligible": eligible,
        "transcript_digest": transcript,
    }
