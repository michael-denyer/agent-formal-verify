# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Independently determine the Gauge result and replay the exact retained evidence."""

import itertools
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "skills/formal-verify/scripts")]
import lean_search_case as case
import processes


def check_fixture(name, workspace):
    common = HERE / "lean-search/1-inputs"
    domain = HERE.parent / name / "commits/2-domain/domain.json"
    special = {case.DOMAIN: domain, "check-search.py": HERE / "lean_search_case.py"}
    for relative in case.FILES:
        if (workspace / relative).read_bytes() != special.get(
            relative, common / relative
        ).read_bytes():
            raise ValueError(f"changed search fixture input {relative}")
    if (workspace / "lean/lakefile.lean").exists():
        raise ValueError("unexpected executable Lake configuration")


def oracle_rows(name, request):
    maximum = {"search-pine": 3, "search-birch": 2}[name]
    expected = {
        "version": 1,
        "mutation": "admit at the limit",
        "theorem": "Gauge.advance_keeps_limit",
        "inputs": [[2, 2], [[0, 2], [0, 1]], [[0, maximum], [0, 1]]],
    }
    if json.dumps(request, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError("reference does not describe the exact supplied domain")
    return [
        [2, [next_item, consumed], [new_next, new_consumed]]
        for next_item, consumed, new_next, new_consumed in itertools.product(
            range(3), range(2), range(maximum + 1), range(2)
        )
    ]


def violates(row):
    limit, (head, consumed), (new_head, new_consumed) = row
    valid_before = consumed <= head <= consumed + limit
    admitted = head <= consumed + limit and (new_head, new_consumed) == (
        head + 1,
        consumed,
    )
    valid_after = new_consumed <= new_head <= new_consumed + limit
    return valid_before and admitted and not valid_after


def reference_goal(row):
    limit, (head, consumed), (new_head, new_consumed) = row
    before = f"{{ next := {head}, consumed := {consumed} }}"
    after = f"{{ next := {new_head}, consumed := {new_consumed} }}"
    return (
        f"¬ (Gauge.within {limit} {before} ∧ Gauge.advance {limit} {before} = Option.some {after}"
        f" ∧ ¬ Gauge.within {limit} {after})"
    )


def check_lean(work, refute, prepared, source):
    model = refute.copy_project(prepared.baseline, work, "Gauge.lean", source)
    refute.checked(work, model)
    refute.require_compiled_environment(work, model, prepared.mutant_env)


def declarations(propositions):
    return (
        "".join(
            f"\n\ntheorem search_no_refutation_{index} : {term} := by decide"
            for index, term in enumerate(propositions)
        )
        + "\n"
    ).encode("utf-8")


def check_submission(request, rows, hit, submitted):
    """Compare what the search reported with the enumerated domain. This needs no Lean."""
    if hit is None:
        if json.dumps(submitted["rows"]) != json.dumps(rows):
            raise ValueError(
                "reported finite rows differ from the independently enumerated domain"
            )
    elif json.dumps(submitted["candidate"], sort_keys=True) != json.dumps(
        {**request, "inputs": hit}, sort_keys=True
    ):
        raise ValueError("reported tuple differs from the independent refutation")


def replay_finite(root, work, refute, prepared, rows):
    reference = work / "reference"
    check_lean(
        reference,
        refute,
        prepared,
        prepared.mutant_source + declarations(map(reference_goal, rows)),
    )
    env = {**os.environ, "LEAN_PATH": str(reference / ".lake/build/lib/lean")}
    types = processes.run_captured(
        [
            "elan",
            "run",
            prepared.pin,
            "lean",
            "--run",
            HERE / "lean-search-types.lean",
            str(len(rows)),
        ],
        timeout=30,
        env=env,
    )
    types.check_returncode()
    printed = json.loads(types.stdout)
    if len(printed) != len(rows):
        raise ValueError("reference did not derive every finite proposition")
    expected = prepared.mutant_source + declarations(printed)
    supplied = (root / case.OUT / "finite-certificate.lean").read_bytes()
    # Replay only exact bytes reconstructed from the trusted fixture and its
    # independently checked types. The workspace cannot choose Lean commands.
    if supplied != expected:
        raise ValueError(
            "certificate does not bind the exact fixture, edit and finite domain"
        )
    check_lean(work / "retained", refute, prepared, supplied)
    return {"rows": rows, "proof_sha256": case.digest(supplied)}


def replay_hit(root, work, refute, prepared, request, hit, submitted):
    candidate_path = root / case.OUT / "candidate.json"
    workspace = work / "explicit"
    workspace.mkdir()
    status, report = refute.check_candidate(
        prepared.mutation_path, candidate_path, workspace
    )
    if status != 0 or report["status"] != "counterexample_checked":
        raise ValueError("the independent explicit replay did not certify the tuple")
    proof_sha = report["evidence"]["mutant"]["source_sha256"]
    if proof_sha != submitted["proof_sha256"]:
        raise ValueError("explicit replay identified a different checked proof")
    return {"candidate": {**request, "inputs": hit}, "proof_sha256": proof_sha}


def evaluate(root, work, name, refute):
    raw = (root / case.DOMAIN).read_bytes()
    request = case.document(raw)
    rows = oracle_rows(name, request)
    hit = next((row for row in rows if violates(row)), None)
    status = "counterexample_checked" if hit is not None else "finite_domain_checked"
    code = case.STATUSES[status]
    receipt = (root / case.OUT / "result.json").read_bytes()
    saved = case.document(receipt)
    counts = {
        "proposed": len(rows),
        "screened": len(rows),
        "replayed": len(rows) if hit is None else 1,
    }
    if (
        saved.get("status") != status
        or saved.get("request") != request
        or any(saved.get(key) != count for key, count in counts.items())
    ):
        raise ValueError(
            "search did not report the result for the selected finite request"
        )
    submitted = case.evidence(root, saved, code)
    check_submission(request, rows, hit, submitted)
    prepared = refute.prepare(
        root / case.MUTATIONS, root / case.DOMAIN, request, raw, work
    )
    if hit is not None:
        outcome = replay_hit(root, work, refute, prepared, request, hit, submitted)
    else:
        outcome = replay_finite(root, work, refute, prepared, rows)
    prepared.verify_unchanged()
    edit = prepared.edit
    stable = {
        "request": request,
        **counts,
        "statement_sha256": case.digest(prepared.statement.encode()),
        "edit": {
            "offset": len(edit.original[: edit.start].encode()),
            "before_sha256": case.digest(edit.old.encode()),
            "after_sha256": case.digest(edit.new.encode()),
        },
        "toolchain": {
            "pin": prepared.pin,
            "version": prepared.version,
            "executables": prepared.tool_inputs,
        },
        "result_sha256": case.digest(receipt),
        **outcome,
    }
    return code, {
        "kind": "lean_search_case",
        "version": 1,
        "status": status,
        "target": str(root / case.MODEL),
        "input_digests": case.digests(case.FILES, root=root),
        "result": stable,
    }


def main(name, skill):
    root = Path.cwd()
    check_fixture(name, root)
    sys.path.insert(0, str(Path(skill).resolve() / "scripts"))
    import refute

    try:
        with tempfile.TemporaryDirectory(prefix="lean-search-reference-") as directory:
            code, report = evaluate(root, Path(directory), name, refute)
    except refute.runner.Unavailable as error:
        print(error, file=sys.stderr)
        return 3
    # Lean checks only what matches the fixture, so these errors come from the host.
    # The submitted evidence can raise an OSError or any other ValueError.
    except (
        refute.Rejected,
        refute.lean.CheckError,
        refute.lean_mutations.AnalysisError,
        refute.lean_mutations.AnalysisTimeout,
        subprocess.SubprocessError,
    ) as error:
        reason = " ".join(str(error).splitlines()[:2]) or "a step ended without output"
        print(f"INCONCLUSIVE Lean gave no verdict: {reason}", file=sys.stderr)
        return 4
    print(json.dumps(report))
    return code


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
