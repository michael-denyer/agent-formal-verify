#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Rerun the checks required before reporting one formal verification target complete."""
import argparse
import re
import sys
from pathlib import Path

# An installed skill may be read-only.
sys.dont_write_bytecode = True

import baseline
import kani
import lean
import lean_mutations
import mutate
import processes
import runner
import storage
import tlc

HERE = Path(__file__).resolve().parent
HASH = re.compile(r"[0-9a-fA-F]{7,64}")
HASH_IN_LABEL = re.compile(r"\b[0-9a-fA-F]{7,64}\b")
BASELINE_SUFFIX = {".tla": ".matrix", ".lean": ".statements", ".rs": ".rs"}


def fail(message):
    print(f"FAIL {message}")
    return 1


def requirement(name, check):
    """Print an outcome for one requirement, keeping independent checks running after a failure."""
    try:
        status = check()
    except runner.Unavailable as error:
        print(error)
        status = 3
    except lean_mutations.AnalysisError as error:
        print(error)
        status = error.status
    except SystemExit as error:
        # mutate.check uses stop() to report an invalid or inconclusive mutation.
        status = error.code
    except tlc.MatrixError as error:
        status = fail("\n".join(error.problems))
    except (storage.TempDirError, OSError, ValueError, KeyError, TypeError) as error:
        status = fail(error)
    print(f"{name} " + ("PASS" if status == 0 else "UNAVAILABLE" if status == 3 else "INCOMPLETE"), flush=True)
    return 3 if status == 3 else int(status != 0)


def check_target(model):
    if model.suffix == ".tla":
        return processes.run_inherited([sys.executable, "-u", str(HERE / "tlc.py"), str(model.with_suffix(".matrix"))])
    if model.suffix == ".lean":
        project = mutate.project_root(model, "lakefile.toml", "lakefile.lean")
        if project is None:
            return fail(f"{model} is in no Lake project")
        return lean.check(str(project), [str(model)], False, print, require_witnesses=True)
    crate = mutate.project_root(model, "Cargo.toml")
    if crate is None:
        return fail(f"{model} is in no Rust crate")
    return kani.check_crate(crate, source=model)


def check_reach(model, required, checker_status):
    matrix = model.with_suffix(".matrix")
    plan = tlc.MatrixPlan(matrix).mutations_for(model)
    missing = False
    for name in required:
        try:
            plan.selected(f"reach:{name}", "")
        except ValueError as error:
            fail(f"required reach {name} for {model}: {error}")
            missing = True
        else:
            print(f"REACH {name} " + ("CHECKED" if checker_status == 0 else "NOT CONFIRMED"))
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


def check_replay(model, fixes, verdicts, mutation_status):
    aliases = {}
    incomplete = 0
    for fix in fixes:
        try:
            commit = commit_id(model, fix)
        except ValueError as error:
            incomplete = fail(error)
            continue
        aliases[fix.lower()] = aliases[commit] = commit
    required = set(aliases.values())
    detected = set()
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
        else:
            detected.update(matches)
    for commit in sorted(required):
        if commit in detected:
            print(f"REPLAY {commit} DETECTED")
        elif mutation_status == 3:
            print(f"REPLAY {commit} NOT CHECKED: mutation checker is unavailable")
            incomplete = incomplete or 3
        else:
            incomplete = fail(f"replay {commit}: no detected mutation names this commit")
    return incomplete


def check_baseline(model, record_path, expected_digest):
    file = model.with_suffix(BASELINE_SUFFIX[model.suffix])
    surface = str(file.resolve())
    kinds = baseline.model_kinds()
    entry = baseline.read_record(record_path, kinds).get(surface)
    if entry is None:
        return fail(f"baseline record {record_path} has no entry for {surface}")
    if kinds[entry["kind"]].suffix != file.suffix:
        return fail(f"baseline entry for {surface} has the wrong model kind")
    if entry.get("digest") != expected_digest or baseline.digest(entry["surface"]) != expected_digest:
        return fail(f"baseline digest for {surface} differs from the target inventory ({expected_digest})")
    return baseline.compare_models(kinds, {surface: entry}, require_checked=True)


def check_contract(record, probe):
    command = [sys.executable, "-u", str(HERE / "contract.py"), "check", *record, "--", *probe]
    # The caller checker reports its own status, including inconclusive probes.
    # Any nonzero exit leaves the completion requirement unsatisfied.
    return int(processes.run_inherited(command) != 0)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="surrogateescape", line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path, help="target .tla, .lean or .rs file")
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
    if not model.is_file():
        fail(f"target {model} is missing")
        print(f"INCOMPLETE {model}")
        return 1
    if model.suffix == ".tla":
        matrix = model.with_suffix(".matrix")
        if matrix.resolve().parent != model.parent:
            fail(f"{matrix} resolves outside the target's directory, which changes which specs TLC runs")
            print(f"INCOMPLETE {model}")
            return 1

    checker_status = requirement("CHECKER", lambda: check_target(model))
    checks = [checker_status]
    if args.reach:
        checks.append(requirement("REACH", lambda: check_reach(model, args.reach, checker_status)))
    elif args.no_reach:
        print(f"REACH NOT REQUIRED {args.no_reach}")
    verdicts = []
    mutation_status = requirement("MUTATIONS", lambda: mutate.check(
        model.with_suffix(".mutations").resolve(), expected_model=model, verdicts=verdicts))
    checks.append(mutation_status)
    if args.fix:
        checks.append(requirement("REPLAY", lambda: check_replay(model, args.fix, verdicts, mutation_status)))
    else:
        print("REPLAY NOT REQUIRED no fix commits in the target inventory")
    if args.baseline:
        checks.append(requirement("BASELINE", lambda: check_baseline(model, Path(args.baseline[0]), args.baseline[1])))
    else:
        print("BASELINE NOT REQUIRED new target")
    if args.contract:
        checks.append(requirement("CONTRACT", lambda: check_contract(args.contract[0], probe)))
    else:
        print(f"CONTRACT NOT REQUIRED {args.no_contract}")
    print(f"{'INCOMPLETE' if any(checks) else 'COMPLETE'} {model}")
    return 1 if 1 in checks else 3 if 3 in checks else 0


if __name__ == "__main__":
    runner.run(main)
