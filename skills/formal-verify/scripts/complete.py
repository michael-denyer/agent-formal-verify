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
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass
from enum import Enum
from os.path import realpath
from pathlib import Path

# An installed skill may be read-only.
sys.dont_write_bytecode = True

import baseline
import contract
import kani
import lean
import lean_mutations
import mutate
import processes
import runner
import storage
import tlc
from tlc_matrix import MatrixError, MatrixPlan, Unresolved
from tlc_results import ActionResult, ProblemResult, RunResult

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
        return {0: StageStatus.PASS, 3: StageStatus.UNAVAILABLE}.get(code, StageStatus.FAIL)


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
        return {CompletionStatus.COMPLETE: 0, CompletionStatus.INCOMPLETE: 1,
                CompletionStatus.UNAVAILABLE: 3}[self]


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
    summary = {StageStatus.PASS: "PASS", StageStatus.FAIL: "INCOMPLETE", StageStatus.UNAVAILABLE: "UNAVAILABLE"}
    print(f"{name} {summary[verdict]}", flush=True)
    return StageOutcome(verdict, evidence)


def record_tla(evidence, result: RunResult | ProblemResult | ActionResult):
    record = {"status": result.outcome.value.replace(" ", "_")}
    if result.detail:
        record["detail"] = result.detail
    if isinstance(result, RunResult):
        record.update(result.task.identity)
        if result.task.reach:
            record["operator"] = result.task.reach.operator
        else:
            record["checks"] = tuple(check.line for check in result.task.checks)
        for field in ("states", "transitions", "search_finished"):
            value = getattr(result, field)
            if value is not None:
                record[field] = value
        if result.violation is not None:
            record["violation"] = asdict(result.violation)
    elif isinstance(result, ActionResult):
        record.update(kind=result.kind, spec=str(result.module.resolve()), module_path=str(result.module))
        if result.operator:
            record["operator"] = result.operator
    elif isinstance(result.problem, Unresolved):
        module = result.problem.module
        record.update(spec=str(module.resolve()), module_path=str(module), operator=result.problem.reach.operator)
    evidence[result.category.section].append(record)


@dataclass
class Preparation:
    matrix: MatrixPlan | None = None
    original: lean.Original | None = None

    def planned(self, plan):
        self.matrix = plan


def check_target(model, evidence, preparation):
    if model.suffix == ".tla":
        matrix = model.with_suffix(".matrix")
        if evidence is None:
            return tlc.check_matrix(matrix, planned=preparation.planned)
        evidence.update(matrix=str(matrix), runs=[], reaches=[], actions=[], matrix_errors=[])
        return tlc.check_matrix(matrix, planned=preparation.planned, evidence=evidence,
                                observed=lambda result: record_tla(evidence, result))
    if model.suffix == ".lean":
        project = mutate.project_root(model, "lakefile.toml", "lakefile.lean")
        if project is None:
            return fail(f"{model} is in no Lake project", evidence)
        status, preparation.original = lean.verify_original(project, model, print, evidence)
        return status
    crate = mutate.project_root(model, "Cargo.toml")
    if crate is None:
        return fail(f"{model} is in no Rust crate", evidence)
    return kani.check_crate(crate, source=model, evidence=evidence)


def check_reach(model, matrix_plan, required, checker_status, checker, evidence):
    if evidence is not None:
        evidence["required"] = [{"operator": name, "status": "not_checked"} for name in required]
    plan = (matrix_plan or MatrixPlan(model.with_suffix(".matrix"))).mutations_for(model)
    missing = False
    for index, name in enumerate(required):
        result = evidence["required"][index] if evidence is not None else None
        try:
            tasks = plan.selected(f"reach:{name}", "")
        except ValueError as error:
            fail(f"required reach {name} for {model}: {error}")
            missing = True
            if result is not None:
                result.update(status="missing", reason=str(error))
        else:
            if result is not None:
                outcomes = [run["status"] for run in checker.get("reaches", ())
                            if run.get("spec") == str(model) and run["operator"] == name]
                if any(outcome != "witness" for outcome in outcomes):
                    result["status"] = "failed"
                elif len(outcomes) == len(tasks):
                    result["status"] = "witness"
                elif checker_status is StageStatus.UNAVAILABLE:
                    result["status"] = "unavailable"
            print(f"REACH {name} " + ("CHECKED" if checker_status is StageStatus.PASS else "NOT CONFIRMED"))
    if evidence is not None and (missing or checker_status is not StageStatus.PASS):
        evidence["reason"] = "required reach is missing from the target matrix" if missing else "the matrix checker did not pass"
    if missing or checker_status is StageStatus.FAIL:
        return 1
    return 3 if checker_status is StageStatus.UNAVAILABLE else 0


def commit_id(model, abbreviation):
    """Resolve a required fix in the target repository's history."""
    git = ["git", "-C", str(model.parent)]
    abbreviation = abbreviation.lower()
    resolved = processes.run_captured([*git, "rev-parse", "--verify", "--end-of-options", f"{abbreviation}^{{commit}}"])
    if resolved.returncode or not resolved.stdout.strip().startswith(abbreviation):
        raise ValueError(f"cannot resolve fix commit {abbreviation} in the target repository")
    commit = resolved.stdout.strip()
    ancestor = processes.run_captured([*git, "merge-base", "--is-ancestor", commit, "HEAD"])
    if ancestor.returncode:
        raise ValueError(f"cannot find fix commit {abbreviation} in the target repository's HEAD history")
    return commit


def check_replay(model, fixes, verdicts, mutation_status, suite_finished, evidence):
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
    for label, verdict in verdicts:
        if verdict is not mutate.Verdict.DETECTED:
            continue
        matches = set()
        for token in HASH_IN_LABEL.findall(label.lower()):
            if token not in aliases and any(commit.startswith(token) for commit in required):
                try:
                    aliases[token] = commit_id(model, token)
                except ValueError:
                    continue
            if token in aliases:
                matches.add(aliases[token])
        if len(matches) > 1:
            incomplete = fail(f"replay mutation '{label}' names multiple required fixes; use one mutation per fix")
            ambiguous.append(label)
        elif matches:
            detected.setdefault(matches.pop(), []).append(label)
    for commit in sorted(required):
        if commit in detected:
            print(f"REPLAY {commit} DETECTED")
            results.append({"commit": commit, "status": "detected", "mutations": detected[commit]})
        elif mutation_status is StageStatus.UNAVAILABLE:
            print(f"REPLAY {commit} NOT CHECKED: mutation checker is unavailable")
            incomplete = incomplete or 3
            results.append({"commit": commit, "status": "unavailable"})
        else:
            incomplete = fail(f"replay {commit}: no detected mutation names this commit")
            results.append({"commit": commit, "status": "missing" if suite_finished else "not_checked"})
    if evidence is not None:
        evidence["fixes"] = results
        if ambiguous:
            evidence["ambiguous_mutations"] = ambiguous
        if incomplete:
            evidence["reason"] = "one or more required commit replays have no unambiguous detection"
    return incomplete


def check_baseline(model, record_path, expected_digest, evidence):
    file = model.with_suffix(BASELINE_SUFFIX[model.suffix])
    surface = str(file.resolve())
    kinds = baseline.model_kinds()
    entry = baseline.read_record(record_path, kinds).get(surface)
    if entry is None:
        return fail(f"baseline record {record_path} has no entry for {surface}", evidence)
    if kinds[entry["kind"]].suffix != file.suffix:
        return fail(f"baseline entry for {surface} has the wrong model kind", evidence)
    if entry["digest"] != expected_digest:
        return fail(f"baseline digest for {surface} differs from the target inventory ({expected_digest})", evidence)

    def observe(outcome, issues):
        evidence.update(outcome=outcome, surface=surface)
        if issues:
            evidence["reason"] = "baseline surface changed" if outcome == "changed" else "baseline surface could not be compared"
            evidence["issues"] = issues

    return baseline.compare_models(kinds, {surface: entry}, require_checked=True,
                                   observed=observe if evidence is not None else None)


def not_required(name, reason, evidence):
    print(f"{name} NOT REQUIRED {reason}")
    if evidence is not None:
        evidence["reason"] = reason
    return StageOutcome(StageStatus.NOT_REQUIRED, evidence)


def check_all(args, model, probe, checks):
    stages = {name: StageOutcome(StageStatus.NOT_CHECKED, checks.get(name)) for name in STAGES}
    if model.suffix != ".tla":
        stages["reach"] = StageOutcome(StageStatus.NOT_REQUIRED)
    checker = checks.get("checker")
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
    stages["checker"] = requirement("CHECKER", checker, lambda: check_target(model, checker, preparation))
    reach = checks.get("reach")
    if args.reach:
        stages["reach"] = requirement("REACH", reach, lambda: check_reach(
            model, preparation.matrix, args.reach, stages["checker"].status, checker, reach))
    elif args.no_reach:
        stages["reach"] = not_required("REACH", args.no_reach, reach)
    verdicts = []
    mutations = checks.get("mutations")
    if mutations is not None:
        mutations["results"] = []

    def observed(mutation, result):
        verdicts.append((mutation.label, result.verdict))
        if mutations is not None:
            record = {"label": mutation.label, "outcome": result.verdict.value.lower()}
            if mutation.detects:
                record["detector"] = mutation.detects
            if result.detail:
                record["detail"] = result.detail.strip().partition("\n")[0]
            if result.verdict is mutate.Verdict.DETECTED:
                if result.covers:
                    record["covers"] = sorted(result.covers)
                record["causes"] = result.causes
            mutations["results"].append(record)

    stages["mutations"] = requirement("MUTATIONS", mutations, lambda: mutate.check(
        model.with_suffix(".mutations").resolve(), expected_model=model, evidence=mutations,
        observed=observed if args.fix or mutations is not None else None,
        matrix_plan=preparation.matrix, original=preparation.original))
    replay = checks.get("replay")
    if args.fix:
        suite_finished = mutations is not None and "uncovered" in mutations
        stages["replay"] = requirement("REPLAY", replay, lambda: check_replay(
            model, args.fix, verdicts, stages["mutations"].status, suite_finished, replay))
    else:
        stages["replay"] = not_required("REPLAY", "no fix commits in the target inventory", replay)
    saved = checks.get("baseline")
    if args.baseline:
        path, digest = args.baseline
        if saved is not None:
            saved.update(record=realpath(path), digest=digest)
        stages["baseline"] = requirement("BASELINE", saved, lambda: check_baseline(model, Path(path), digest, saved))
    else:
        stages["baseline"] = not_required("BASELINE", "new target", saved)
    caller = checks.get("contract")
    if args.contract:
        path, digest = args.contract[0]
        if caller is not None:
            caller.update(record=realpath(path), digest=digest)
        # Any nonzero probe verdict leaves the completion requirement unsatisfied.
        stages["contract"] = requirement("CONTRACT", caller, lambda: int(contract.check_record(path, digest, probe, evidence=caller) != 0))
    else:
        stages["contract"] = not_required("CONTRACT", args.no_contract, caller)
    return stages


def run_checks(args, model, probe, checks):
    stages = check_all(args, model, probe, checks)
    status = decide_completion(stage.status for stage in stages.values())
    print(f"{'COMPLETE' if status is CompletionStatus.COMPLETE else 'INCOMPLETE'} {model}")
    return status, stages


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="surrogateescape", line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path, help="target .tla, .lean or .rs file")
    parser.add_argument("--json", action="store_true", help="print the structured result to stdout and diagnostics to stderr")
    baseline_group = parser.add_mutually_exclusive_group(required=True)
    baseline_group.add_argument("--new", action="store_true", help="target had no previous model")
    baseline_group.add_argument("--baseline", nargs=2, metavar=("RECORD", "DIGEST"),
                                help="existing target's prior (or accepted) baseline and its recorded digest")
    fix_group = parser.add_mutually_exclusive_group(required=True)
    fix_group.add_argument("--fix", action="append", metavar="HASH", help="required historic fix from the target inventory")
    fix_group.add_argument("--no-fixes", action="store_true", help="the target inventory lists no fix commits")
    reach_group = parser.add_mutually_exclusive_group()
    reach_group.add_argument("--reach", action="append", metavar="OPERATOR", help="required TLA+ reach, repeat for each")
    reach_group.add_argument("--no-reach", metavar="REASON", help="the TLA+ target has no applicable reach requirement")
    contract_group = parser.add_mutually_exclusive_group(required=True)
    contract_group.add_argument("--contract", action="append", nargs=2, metavar=("CASES", "DIGEST"),
                                help="recorded caller cases and digest, followed by -- PROBE [ARGS ...]")
    contract_group.add_argument("--no-contract", metavar="REASON", help="the target has no applicable caller contract")
    argv = sys.argv[1:]
    probe = []
    if "--" in argv:
        end = argv.index("--")
        if "--contract" in argv[:end]:
            argv, probe = argv[:end], argv[end + 1:]
    args = parser.parse_args(argv)
    if args.contract and len(args.contract) != 1:
        parser.error("supply exactly one --contract for the target")
    if args.contract and (not probe or not probe[0]):
        parser.error("--contract needs -- followed by a probe command")
    if args.no_contract is not None and not args.no_contract.strip():
        parser.error("--no-contract needs a nonempty reason")
    model = args.model.resolve()
    if model.suffix not in BASELINE_SUFFIX:
        parser.error("target must be a .tla, .lean or .rs file")
    if (model.suffix == ".tla") != bool(args.reach or args.no_reach):
        parser.error("supply --reach or a nonempty --no-reach reason for TLA+ targets only")
    if args.no_reach is not None and not args.no_reach.strip():
        parser.error("--no-reach needs a nonempty reason")
    if any(not HASH.fullmatch(fix) for fix in args.fix or ()):
        parser.error("--fix requires a Git commit hash of 7 to 64 hexadecimal digits")
    if args.baseline and not re.fullmatch(r"[0-9a-f]{64}", args.baseline[1]):
        parser.error("--baseline requires the 64-digit digest printed by baseline.py record")
    if not args.json:
        status, _ = run_checks(args, model, probe, {})
        return status.exit_code
    checks = {name: {} for name in STAGES if name != "reach" or model.suffix == ".tla"}
    with redirect_stdout(sys.stderr):
        status, stages = run_checks(args, model, probe, checks)
    print(json.dumps({"schema_version": 1, "target": str(model), "language": LANGUAGE[model.suffix],
                      "status": status.value, "checks": {name: stages[name].report() for name in checks}},
                     separators=(",", ":")))
    return status.exit_code


if __name__ == "__main__":
    runner.run(main)
