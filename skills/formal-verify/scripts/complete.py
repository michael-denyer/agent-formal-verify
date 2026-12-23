#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Rerun the checks required before reporting one formal verification target complete."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable
from contextlib import nullcontext, redirect_stdout
from dataclasses import dataclass, field
from enum import Enum
from io import TextIOWrapper
from os.path import realpath
from pathlib import Path

# An installed skill may be read-only.
sys.dont_write_bytecode = True

import runner  # isort: skip -- first, since it stops a Python that cannot load the others
import baseline
import contract
import kani
import lean
import lean_mutations
import mutate
import processes
import storage
import tlc
from tlc_matrix import MatrixError, MatrixPlan
from tlc_results import Outcome, RunResult

HASH = re.compile(r"[0-9a-fA-F]{7,64}")
HASH_IN_LABEL = re.compile(r"\b[0-9a-fA-F]{7,64}\b")
BASELINE_SUFFIX = {".tla": ".matrix", ".lean": ".statements", ".rs": ".rs"}
LANGUAGE = {".tla": "tla", ".lean": "lean", ".rs": "kani"}
STAGES = ("checker", "mutations", "replay", "baseline", "contract", "reach")


class StageStatus(Enum):
    PASS = "pass"
    FAIL = "fail"
    UNAVAILABLE = "unavailable"
    NOT_REQUIRED = "not_required"
    NOT_CHECKED = "not_checked"

    @staticmethod
    def from_exit_code(code):
        return {0: StageStatus.PASS, 3: StageStatus.UNAVAILABLE}.get(
            code, StageStatus.FAIL
        )


@dataclass(frozen=True)
class StageOutcome:
    status: StageStatus
    evidence: dict | None = None

    def report(self):
        report = dict(self.evidence or {})
        recorded_status = report.setdefault("status", self.status.value)
        if recorded_status != self.status.value:
            # A probe that could not start was reported as unavailable in schema 1, but blocks as a failure.
            report["completion_status"] = self.status.value
        return report


class CompletionStatus(Enum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    UNAVAILABLE = "unavailable"

    @property
    def exit_code(self):
        return {
            CompletionStatus.COMPLETE: 0,
            CompletionStatus.INCOMPLETE: 1,
            CompletionStatus.UNAVAILABLE: 3,
        }[self]


def decide_completion(stages: Iterable[StageStatus]) -> CompletionStatus:
    """A missing or failed obligation takes precedence over an unavailable tool."""
    stages = tuple(stages)
    allowed = (StageStatus.PASS, StageStatus.NOT_REQUIRED, StageStatus.UNAVAILABLE)
    if not stages or any(status not in allowed for status in stages):
        return CompletionStatus.INCOMPLETE
    if StageStatus.UNAVAILABLE in stages:
        return CompletionStatus.UNAVAILABLE
    return CompletionStatus.COMPLETE


def fail(message, evidence=None):
    if evidence is not None:
        evidence["reason"] = str(message)
    print(f"FAIL {message}")
    return 1


def requirement(name, evidence, check):
    """Print an outcome for one requirement, keeping independent checks running after a failure."""
    reason = None
    try:
        status = check()
    except runner.Unavailable as error:
        print(error)
        status, reason = 3, str(error)
    except lean_mutations.AnalysisError as error:
        print(error)
        status, reason = error.status, str(error)
    except mutate.Stopped as error:
        status, reason = error.code, error.reason
    except MatrixError as error:
        status = fail("\n".join(error.problems), evidence)
    except (storage.TempDirError, OSError, ValueError, KeyError, TypeError) as error:
        status = fail(error, evidence)
    verdict = StageStatus.from_exit_code(status)
    if evidence is not None and verdict is not StageStatus.PASS:
        evidence.setdefault("reason", reason or "required check did not pass")
    summary = {
        StageStatus.PASS: "PASS",
        StageStatus.FAIL: "INCOMPLETE",
        StageStatus.UNAVAILABLE: "UNAVAILABLE",
    }
    print(f"{name} {summary[verdict]}", flush=True)
    return StageOutcome(verdict, evidence)


@dataclass
class Preparation:
    # The unmutated model as the checker prepared it, for the mutation runner: the MatrixPlan TLC ran or the
    # lean.Original that Lean verified.
    original: MatrixPlan | lean.Original | None = None
    reaches: dict = field(default_factory=dict)

    def observe(self, result, evidence):
        if isinstance(result, RunResult) and result.task.reach:
            key = result.task.module.resolve(), result.task.reach.operator
            self.reaches.setdefault(key, []).append(result.outcome)
        evidence[result.category.section].append(result.record())

    def planned(self, plan):
        self.original = plan


def locate(path):
    """Follow a link to the model, unless the link has a matrix of its own or leads out of its crate's folder."""
    linked = path.parent.resolve() / path.name
    if linked.suffix == ".tla":
        matrix = linked.with_suffix(".matrix")
        if matrix.is_file() and matrix.resolve().parent == linked.parent:
            return linked
    return baseline.model_path(path)


def check_target(model, evidence, preparation):
    if model.suffix == ".tla":
        matrix = model.with_suffix(".matrix")
        evidence.update(
            matrix=str(matrix), runs=[], reaches=[], actions=[], matrix_errors=[]
        )
        return tlc.check_matrix(
            matrix,
            planned=preparation.planned,
            evidence=evidence,
            observed=lambda result: preparation.observe(result, evidence),
        )
    if model.suffix == ".lean":
        project = mutate.project_root(model, "lakefile.toml", "lakefile.lean")
        if project is None:
            return fail(f"{model} is in no Lake project", evidence)
        status, preparation.original = lean.verify_original(
            project, model, print, evidence
        )
        return status
    crate = mutate.project_root(model, "Cargo.toml")
    if crate is None:
        return fail(f"{model} is in no Rust crate", evidence)
    return kani.check_crate(crate, source=model.resolve(), evidence=evidence)


def check_reach(model, preparation, required, checker_status, evidence):
    evidence["required"] = [
        {"operator": name, "status": "not_checked"} for name in required
    ]
    plan = (
        preparation.original or MatrixPlan(model.with_suffix(".matrix"))
    ).mutations_for(model)
    missing = False
    for result in evidence["required"]:
        name = result["operator"]
        try:
            tasks = plan.selected(f"reach:{name}", "")
        except ValueError as error:
            fail(f"required reach {name} for {model}: {error}")
            missing = True
            result.update(status="missing", reason=str(error))
            continue
        outcomes = preparation.reaches.get((model.resolve(), name), ())
        if any(outcome is not Outcome.WITNESS for outcome in outcomes):
            result["status"] = "failed"
        elif len(outcomes) == len(tasks):
            result["status"] = "witness"
        elif checker_status is StageStatus.UNAVAILABLE:
            result["status"] = "unavailable"
        print(
            f"REACH {name} "
            + ("CHECKED" if checker_status is StageStatus.PASS else "NOT CONFIRMED")
        )
    if missing or checker_status is not StageStatus.PASS:
        evidence["reason"] = (
            "required reach is missing from the target matrix"
            if missing
            else "the matrix checker did not pass"
        )
    if missing or checker_status is StageStatus.FAIL:
        return 1
    return 3 if checker_status is StageStatus.UNAVAILABLE else 0


def shallow_advice(git):
    """Return what to add when the repository is a shallow clone, which can lack a fix or its link to HEAD."""
    shallow = processes.run_captured([*git, "rev-parse", "--is-shallow-repository"])
    if shallow.stdout.strip() != "true":
        return ""
    return "; the clone is shallow, and git fetch --unshallow gets the full history"


def commit_id(model, abbreviation):
    """Resolve a required fix in the target repository's history."""
    git = ["git", "-C", str(model.parent)]
    abbreviation = abbreviation.lower()
    resolved = processes.run_captured(
        [
            *git,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{abbreviation}^{{commit}}",
        ]
    )
    if resolved.returncode or not resolved.stdout.strip().startswith(abbreviation):
        reason = (
            resolved.stderr.strip()
            or f"it named {resolved.stdout.strip() or 'no commit'}"
        )
        raise ValueError(
            f"cannot resolve fix commit {abbreviation} in the target repository: "
            f"git rev-parse exited {resolved.returncode}: {reason}{shallow_advice(git)}"
        )
    commit = resolved.stdout.strip()
    ancestor = processes.run_captured(
        [*git, "merge-base", "--is-ancestor", commit, "HEAD"]
    )
    # Older versions of git, such as 2.39, exit 1 when they cannot read the history, as they do for "no".
    if ancestor.returncode == 1 and "Could not read" not in ancestor.stderr:
        raise ValueError(
            f"cannot find fix commit {abbreviation} in the target repository's HEAD history{shallow_advice(git)}"
        )
    if ancestor.returncode:
        raise ValueError(
            f"cannot search HEAD's history for fix commit {abbreviation}: "
            f"git merge-base exited {ancestor.returncode}: {ancestor.stderr.strip() or 'no message'}"
        )
    return commit


def check_replay(model, fixes, suite, mutation_status, evidence):
    aliases = {}
    incomplete = 0
    results = []
    for fix in fixes:
        try:
            commit = commit_id(model, fix)
        except ValueError as error:
            incomplete = fail(error)
            results.append({"commit": fix, "status": "invalid", "reason": str(error)})
            continue
        aliases[fix.lower()] = aliases[commit] = commit
    required = set(aliases.values())
    detected = {}
    ambiguous = []
    for result in suite.results:
        if result.verdict is not mutate.Verdict.DETECTED:
            continue
        label = result.label
        matches = set()
        for token in HASH_IN_LABEL.findall(label.lower()):
            if token not in aliases and any(
                commit.startswith(token) for commit in required
            ):
                try:
                    aliases[token] = commit_id(model, token)
                except ValueError:
                    continue
            if token in aliases:
                matches.add(aliases[token])
        if len(matches) > 1:
            incomplete = fail(
                f"replay mutation '{label}' names multiple required fixes; use one mutation per fix"
            )
            ambiguous.append(label)
        elif matches:
            detected.setdefault(matches.pop(), []).append(label)
    for commit in sorted(required):
        if commit in detected:
            print(f"REPLAY {commit} DETECTED")
            results.append(
                {"commit": commit, "status": "detected", "mutations": detected[commit]}
            )
        elif mutation_status is StageStatus.UNAVAILABLE:
            print(f"REPLAY {commit} NOT CHECKED: mutation checker is unavailable")
            incomplete = incomplete or 3
            results.append({"commit": commit, "status": "unavailable"})
        else:
            incomplete = fail(
                f"replay {commit}: no detected mutation names this commit"
            )
            results.append(
                {
                    "commit": commit,
                    "status": "missing" if suite.finished else "not_checked",
                }
            )
    if evidence is not None:
        evidence["fixes"] = results
        if ambiguous:
            evidence["ambiguous_mutations"] = ambiguous
        if incomplete:
            evidence["reason"] = (
                "one or more required commit replays have no unambiguous detection"
            )
    return incomplete


def check_baseline(model, record_path, expected_digest, evidence):
    file = model.with_suffix(BASELINE_SUFFIX[model.suffix])
    kinds = baseline.model_kinds()
    models = baseline.read_record(record_path, kinds)
    surface, real = str(baseline.model_path(file)), str(file.resolve())
    # The entry can name the file that a symlink leads to, when a crate there compiles it.
    if surface not in models and "compiled" in models.get(real, ()):
        surface = real
    entry = models.get(surface)
    if entry is None:
        advice = (
            f"; its entry for {real} was not checked against Kani, so record {surface} from the pre-edit inputs"
            if real in models
            else ""
        )
        return fail(
            f"baseline record {record_path} has no entry for {surface}{advice}",
            evidence,
        )
    if kinds[entry["kind"]].suffix != file.suffix:
        return fail(f"baseline entry for {surface} has the wrong model kind", evidence)
    if entry["digest"] != expected_digest:
        return fail(
            f"baseline digest for {surface} differs from the target inventory ({expected_digest})",
            evidence,
        )

    def observe(outcome, issues):
        evidence.update(outcome=outcome, surface=surface)
        if issues:
            evidence["reason"] = (
                "baseline surface changed"
                if outcome == "changed"
                else "baseline surface could not be compared"
            )
            evidence["issues"] = issues

    return baseline.compare_models(
        kinds,
        {surface: entry},
        require_checked=True,
        observed=observe if evidence is not None else None,
    )


def not_required(name, reason, evidence):
    print(f"{name} NOT REQUIRED {reason}")
    if evidence is not None:
        evidence["reason"] = reason
    return StageOutcome(StageStatus.NOT_REQUIRED, evidence)


def check_all(args, model, probe, checks):
    stages = {
        name: StageOutcome(StageStatus.NOT_CHECKED, checks.get(name)) for name in STAGES
    }
    if model.suffix != ".tla":
        stages["reach"] = StageOutcome(StageStatus.NOT_REQUIRED)
    checker = checks["checker"]
    matrix = model.with_suffix(".matrix")
    problem = None
    if not model.is_file():
        problem = f"target {model} is missing"
    elif model.suffix == ".tla" and matrix.resolve().parent != model.parent:
        problem = f"{matrix} resolves outside the target's directory, which changes which specs TLC runs"
    if problem:
        fail(problem, checker)
        return stages

    preparation = Preparation()
    stages["checker"] = requirement(
        "CHECKER", checker, lambda: check_target(model, checker, preparation)
    )
    reach = checks.get("reach")
    if args.reach:
        stages["reach"] = requirement(
            "REACH",
            reach,
            lambda: check_reach(
                model, preparation, args.reach, stages["checker"].status, reach
            ),
        )
    elif args.no_reach:
        stages["reach"] = not_required("REACH", args.no_reach, reach)
    suite = mutate.Suite()
    mutations = checks["mutations"]
    stages["mutations"] = requirement(
        "MUTATIONS",
        mutations,
        lambda: mutate.check(
            model.with_suffix(".mutations").resolve(),
            expected_model=model,
            suite=suite,
            original=preparation.original,
        ),
    )
    mutations.update(suite.report())
    replay = checks["replay"]
    if args.fix:
        stages["replay"] = requirement(
            "REPLAY",
            replay,
            lambda: check_replay(
                model, args.fix, suite, stages["mutations"].status, replay
            ),
        )
    else:
        stages["replay"] = not_required(
            "REPLAY", "no fix commits in the target inventory", replay
        )
    saved = checks["baseline"]
    if args.baseline:
        path, digest = args.baseline
        saved.update(record=realpath(path), digest=digest)
        stages["baseline"] = requirement(
            "BASELINE", saved, lambda: check_baseline(model, Path(path), digest, saved)
        )
    else:
        stages["baseline"] = not_required("BASELINE", "new target", saved)
    caller = checks["contract"]
    if args.contract:
        path, digest = args.contract[0]
        caller.update(record=realpath(path), digest=digest)
        # Any nonzero probe verdict leaves the completion requirement unsatisfied.
        stages["contract"] = requirement(
            "CONTRACT",
            caller,
            lambda: int(
                contract.check_record(path, digest, probe, evidence=caller) != 0
            ),
        )
    else:
        stages["contract"] = not_required("CONTRACT", args.no_contract, caller)
    return stages


def run_checks(args, model, probe, checks):
    stages = check_all(args, model, probe, checks)
    status = decide_completion(stage.status for stage in stages.values())
    print(
        f"{'COMPLETE' if status is CompletionStatus.COMPLETE else 'INCOMPLETE'} {model}"
    )
    return status, stages


def main():
    sys.stdout.reconfigure(  # ty: ignore[missing-union-attribute]  # a script's stdout is a TextIOWrapper
        encoding="utf-8", errors="surrogateescape", line_buffering=True
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path, help="target .tla, .lean or .rs file")
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the structured result to stdout and diagnostics to stderr",
    )
    baseline_group = parser.add_mutually_exclusive_group(required=True)
    baseline_group.add_argument(
        "--new", action="store_true", help="target had no previous model"
    )
    baseline_group.add_argument(
        "--baseline",
        nargs=2,
        metavar=("RECORD", "DIGEST"),
        help="existing target's prior (or accepted) baseline and its recorded digest",
    )
    fix_group = parser.add_mutually_exclusive_group(required=True)
    fix_group.add_argument(
        "--fix",
        action="append",
        metavar="HASH",
        help="required historic fix from the target inventory",
    )
    fix_group.add_argument(
        "--no-fixes",
        action="store_true",
        help="the target inventory lists no fix commits",
    )
    reach_group = parser.add_mutually_exclusive_group()
    reach_group.add_argument(
        "--reach",
        action="append",
        metavar="OPERATOR",
        help="required TLA+ reach, repeat for each",
    )
    reach_group.add_argument(
        "--no-reach",
        metavar="REASON",
        help="the TLA+ target has no applicable reach requirement",
    )
    contract_group = parser.add_mutually_exclusive_group(required=True)
    contract_group.add_argument(
        "--contract",
        action="append",
        nargs=2,
        metavar=("CASES", "DIGEST"),
        help="recorded caller cases and digest, followed by -- PROBE [ARGS ...]",
    )
    contract_group.add_argument(
        "--no-contract",
        metavar="REASON",
        help="the target has no applicable caller contract",
    )
    argv = sys.argv[1:]
    probe = []
    if "--" in argv:
        end = argv.index("--")
        if "--contract" in argv[:end]:
            argv, probe = argv[:end], argv[end + 1 :]
    args = parser.parse_args(argv)
    if args.contract and len(args.contract) != 1:
        parser.error("supply exactly one --contract for the target")
    if args.contract and (not probe or not probe[0]):
        parser.error("--contract needs -- followed by a probe command")
    if args.no_contract is not None and not args.no_contract.strip():
        parser.error("--no-contract needs a nonempty reason")
    model = locate(args.model)
    if model.suffix not in BASELINE_SUFFIX:
        parser.error("target must be a .tla, .lean or .rs file")
    if (model.suffix == ".tla") != bool(args.reach or args.no_reach):
        parser.error(
            "supply --reach or a nonempty --no-reach reason for TLA+ targets only"
        )
    if args.no_reach is not None and not args.no_reach.strip():
        parser.error("--no-reach needs a nonempty reason")
    if any(not HASH.fullmatch(fix) for fix in args.fix or ()):
        parser.error("--fix requires a Git commit hash of 7 to 64 hexadecimal digits")
    if args.baseline and not re.fullmatch(r"[0-9a-f]{64}", args.baseline[1]):
        parser.error(
            "--baseline requires the 64-digit digest printed by baseline.py record"
        )
    checks = {name: {} for name in STAGES if name != "reach" or model.suffix == ".tla"}
    if args.json and isinstance(sys.stderr, TextIOWrapper):
        sys.stderr.reconfigure(errors="backslashreplace")
    with redirect_stdout(sys.stderr) if args.json else nullcontext():
        status, stages = run_checks(args, model, probe, checks)
    if not args.json:
        return status.exit_code
    print(
        json.dumps(
            {
                "schema_version": 1,
                "target": str(model),
                "language": LANGUAGE[model.suffix],
                "status": status.value,
                "checks": {name: stages[name].report() for name in checks},
            },
            separators=(",", ":"),
        )
    )
    return status.exit_code


if __name__ == "__main__":
    runner.run(main)
