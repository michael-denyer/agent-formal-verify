#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Rerun the checks required before reporting one formal verification target complete."""
import argparse
import json
import re
import sys
from contextlib import redirect_stdout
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

HASH = re.compile(r"[0-9a-fA-F]{7,64}")
HASH_IN_LABEL = re.compile(r"\b[0-9a-fA-F]{7,64}\b")
BASELINE_SUFFIX = {".tla": ".matrix", ".lean": ".statements", ".rs": ".rs"}
LANGUAGE = {".tla": "tla", ".lean": "lean", ".rs": "kani"}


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
    except tlc.MatrixError as error:
        status = fail("\n".join(error.problems), evidence)
    except (storage.TempDirError, OSError, ValueError, KeyError, TypeError) as error:
        status = fail(error, evidence)
    if evidence is not None:
        evidence.setdefault("status", "pass" if status == 0 else "unavailable" if status == 3 else "fail")
        if status:
            evidence.setdefault("reason", reason or "required check did not pass")
    print(f"{name} " + ("PASS" if status == 0 else "UNAVAILABLE" if status == 3 else "INCOMPLETE"), flush=True)
    return 3 if status == 3 else int(status != 0)


def record_tla(evidence, result):
    record = {"status": result.outcome.value.replace(" ", "_")}
    if result.spec:
        record["spec"] = result.spec
        record["module_path"] = result.module_path
    if result.label:
        record["run"] = result.label
        record["constants"] = result.constants
    if result.detail:
        record["detail"] = result.detail
    if result.operator:
        record["operator"] = result.operator
    if result.symmetry:
        record["symmetry"] = result.symmetry
    if result.states is not None:
        record["states"] = result.states
    if result.transitions is not None:
        record["transitions"] = result.transitions
    if result.violation is not None:
        violation = result.violation
        record["violation"] = {"kind": violation.kind, "name": violation.name, "initial": violation.initial}
    if result.kind:
        record["kind"] = result.kind
        evidence["actions"].append(record)
    elif result.outcome is tlc.Outcome.MALFORMED:
        evidence["matrix_errors"].append(record)
    elif result.operator:
        evidence["reaches"].append(record)
    else:
        record["checks"] = result.checks
        evidence["runs"].append(record)


def check_target(model, evidence, planned):
    if model.suffix == ".tla":
        matrix = model.with_suffix(".matrix")
        if evidence is None:
            return tlc.check_matrix(matrix, planned=planned)
        evidence.update(matrix=str(matrix), runs=[], reaches=[], actions=[], matrix_errors=[])
        return tlc.check_matrix(matrix, planned=planned, evidence=evidence,
                                observed=lambda result: record_tla(evidence, result))
    if model.suffix == ".lean":
        project = mutate.project_root(model, "lakefile.toml", "lakefile.lean")
        if project is None:
            return fail(f"{model} is in no Lake project", evidence)
        return lean.check(str(project), [str(model)], False, print,
                          require_witnesses=True, require_replay=True, evidence=evidence)
    crate = mutate.project_root(model, "Cargo.toml")
    if crate is None:
        return fail(f"{model} is in no Rust crate", evidence)
    return kani.check_crate(crate, source=model, evidence=evidence)


def check_reach(model, matrix_plan, required, checker_status, checker, evidence):
    if evidence is not None:
        evidence["required"] = [{"operator": name, "status": "not_checked"} for name in required]
    plan = (matrix_plan or tlc.MatrixPlan(model.with_suffix(".matrix"))).mutations_for(model)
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
                elif checker_status == 3:
                    result["status"] = "unavailable"
            print(f"REACH {name} " + ("CHECKED" if checker_status == 0 else "NOT CONFIRMED"))
    if evidence is not None and (missing or checker_status):
        evidence["reason"] = "required reach is missing from the target matrix" if missing else "the matrix checker did not pass"
    return 1 if missing else checker_status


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
        elif mutation_status == 3:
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
        evidence.update(status="not_required", reason=reason)


def check_all(args, model, probe, checks):
    checker = checks.get("checker")
    matrix = model.with_suffix(".matrix")
    problem = None
    if not model.is_file():
        problem = f"target {model} is missing"
    elif model.suffix == ".tla" and matrix.resolve().parent != model.parent:
        problem = f"{matrix} resolves outside the target's directory, which changes which specs TLC runs"
    if problem:
        fail(problem, checker)
        print(f"INCOMPLETE {model}")
        return 1

    matrix_plan = None

    def planned(plan):
        nonlocal matrix_plan
        matrix_plan = plan

    checker_status = requirement("CHECKER", checker, lambda: check_target(model, checker, planned))
    statuses = [checker_status]
    reach = checks.get("reach")
    if args.reach:
        statuses.append(requirement("REACH", reach, lambda: check_reach(
            model, matrix_plan, args.reach, checker_status, checker, reach)))
    elif args.no_reach:
        not_required("REACH", args.no_reach, reach)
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
            if result.verdict is mutate.Verdict.DETECTED and result.covers:
                record["covers"] = sorted(result.covers)
            mutations["results"].append(record)

    mutation_status = requirement("MUTATIONS", mutations, lambda: mutate.check(
        model.with_suffix(".mutations").resolve(), expected_model=model, evidence=mutations,
        observed=observed if args.fix or mutations is not None else None, matrix_plan=matrix_plan))
    statuses.append(mutation_status)
    replay = checks.get("replay")
    if args.fix:
        suite_finished = mutations is not None and "uncovered" in mutations
        statuses.append(requirement("REPLAY", replay, lambda: check_replay(
            model, args.fix, verdicts, mutation_status, suite_finished, replay)))
    else:
        not_required("REPLAY", "no fix commits in the target inventory", replay)
    saved = checks.get("baseline")
    if args.baseline:
        path, digest = args.baseline
        if saved is not None:
            saved.update(record=realpath(path), digest=digest)
        statuses.append(requirement("BASELINE", saved, lambda: check_baseline(model, Path(path), digest, saved)))
    else:
        not_required("BASELINE", "new target", saved)
    caller = checks.get("contract")
    if args.contract:
        path, digest = args.contract[0]
        if caller is not None:
            caller.update(record=realpath(path), digest=digest)
        # Any nonzero probe verdict leaves the completion requirement unsatisfied.
        statuses.append(requirement("CONTRACT", caller, lambda: int(contract.check_record(path, digest, probe, evidence=caller) != 0)))
    else:
        not_required("CONTRACT", args.no_contract, caller)
    print(f"{'INCOMPLETE' if any(statuses) else 'COMPLETE'} {model}")
    return 1 if 1 in statuses else 3 if 3 in statuses else 0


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
        return check_all(args, model, probe, {})
    checks = {name: {} for name in ("checker", "mutations", "replay", "baseline", "contract")}
    if model.suffix == ".tla":
        checks["reach"] = {}
    with redirect_stdout(sys.stderr):
        status = check_all(args, model, probe, checks)
    for evidence in checks.values():
        evidence.setdefault("status", "not_checked")
    print(json.dumps({"schema_version": 1, "target": str(model), "language": LANGUAGE[model.suffix],
                      "status": {0: "complete", 1: "incomplete", 3: "unavailable"}[status], "checks": checks},
                     separators=(",", ":")))
    return status


if __name__ == "__main__":
    runner.run(main)
