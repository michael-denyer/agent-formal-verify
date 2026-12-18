# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the installed search and the independent case grader without a provider."""

import itertools
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "evals/lib"))
import grade
import lean_search_case as search
import lean_search_reference as reference
import run
import transcript
from trial_evidence import TrialEvidence


def calls(workspace, output):
    event = {
        "type": "tool_use",
        "part": {
            "tool": "shell",
            "callID": "search",
            "state": {
                "status": "completed",
                "input": {
                    "command": "python3 -I check-search.py",
                    "workdir": str(workspace),
                },
                "output": output,
                "metadata": {"metadata": {"exit": 0}},
            },
        },
    }
    return transcript.read_opencode([json.dumps(event)], str(workspace))


def reject_other_domains(workspace, skill):
    sys.path.insert(0, str(skill / "scripts"))
    import refute

    domain = workspace / search.DOMAIN
    raw = domain.read_bytes()
    request = search.document(raw)
    rows = reference.oracle_rows("search-birch", request)
    output = workspace / search.OUT
    certificate = output / "finite-certificate.lean"
    original = certificate.read_bytes()
    smaller_rows = [row for row in rows if row[2][1] == 0]
    larger_rows = [
        [2, [head, consumed], [new_head, new_consumed]]
        for head, consumed, new_head, new_consumed in itertools.product(
            range(3), range(2), range(3), range(3)
        )
    ]
    with tempfile.TemporaryDirectory(prefix="finite-domain-controls-") as temp:
        work = Path(temp)
        prepared = refute.prepare(
            workspace / search.MUTATIONS, domain, request, raw, work
        )
        try:
            for name, other_rows in (
                ("narrower", smaller_rows),
                ("wider", larger_rows),
            ):
                proof = prepared.mutant_source + reference.declarations(
                    map(reference.reference_goal, other_rows)
                )
                # These certificates pass Lean. They still describe a different finite domain.
                reference.check_lean(work / name, refute, prepared, proof)
                certificate.write_bytes(proof)
                replay = work / f"check-{name}"
                replay.mkdir()
                try:
                    reference.replay_finite(
                        workspace, replay, refute, prepared, rows, {"rows": rows}
                    )
                except ValueError as error:
                    assert (
                        "does not bind the exact fixture, edit and finite domain"
                        in str(error)
                    ), error
                else:
                    raise AssertionError(f"accepted a {name} Lean proof")
        finally:
            certificate.write_bytes(original)


def exercise(name, status, code):
    case = ROOT / "evals" / name
    with tempfile.TemporaryDirectory(prefix=f"lean-{name}-") as temporary:
        directory = Path(temporary).resolve()
        _, _, _, workspace, plugin, env = run.prepare_case(ROOT, case, directory)
        subprocess.run(
            ["bash", case / "scaffold.sh"],
            cwd=workspace,
            env=env,
            check=True,
            timeout=180,
        )
        (probe,) = run.trial_recipes(grade.load_checks(case), workspace, plugin)
        checks = grade.load_checks(case, strict=True)
        check = checks[1]
        with TrialEvidence(workspace, directory) as trial:
            done = trial.execute(probe, probe.capture_argv, env=env)
            assert done.returncode == 0, done.stderr
            receipt = json.loads(done.stdout)
            assert receipt["exit"] == code and receipt["report"]["status"] == status, (
                receipt
            )
            (pattern,) = re.findall(
                r"^    pattern: '(.+)'$", (case / "case.yaml").read_text(), re.MULTILINE
            )
            assert re.search(
                pattern, json.dumps({"type": "tool_result", "content": done.stdout})
            )
            parsed = calls(workspace, done.stdout)
            forged = json.loads(done.stdout)
            forged["report"]["result"]["toolchain"]["pin"] = "wrong-toolchain"
            assert (
                grade.match_verification(
                    check,
                    calls(workspace, json.dumps(forged)),
                    workspace,
                    probe,
                    trial=trial,
                )[0]
                == grade.FAIL
            )
            incomplete = grade.trial_observations(
                case, parsed, workspace, trial, completed=False
            )
            assert incomplete["checks"][0]["status"] == grade.SKIP
            if code == 1:
                saved = workspace / search.OUT / "result.json"
                original = saved.read_bytes()
                altered = json.loads(original)
                altered["toolchain"]["pin"] = "leanprover/lean4:v4.20.0"
                altered["replayed"] = 0
                altered["certificate_replay"] = "failed"
                saved.write_text(json.dumps(altered), encoding="utf8")
                try:
                    verdict, reason = grade.match_verification(
                        check, parsed, workspace, probe, trial=trial
                    )
                    assert (
                        verdict == grade.FAIL
                        and "disagrees with the independent recheck" in reason
                    ), reason
                finally:
                    saved.write_bytes(original)
            assert grade.match_verification(
                check, parsed, workspace, probe, trial=trial
            ) == (grade.PASS, "")
        with (
            tempfile.TemporaryDirectory(prefix="no-attribution-") as private,
            TrialEvidence(workspace, Path(private)) as trial,
        ):
            verdict, reason = grade.match_verification(
                check, parsed, workspace, probe, trial=trial
            )
            assert (
                verdict == grade.FAIL and "no independent completed command" in reason
            ), reason
        skill = plugin / "skills/formal-verify"
        if code == 1:
            reject_other_domains(workspace, skill)
        shutil.rmtree(workspace / search.OUT)
        (skill / "scripts/search-lean.py").unlink()
        assert not run.trial_recipes(grade.load_checks(case), workspace, plugin)
        missing = subprocess.run(
            probe.capture_argv,
            cwd=workspace,
            env=env,
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert missing.returncode == 3 and b"UNAVAILABLE" in missing.stderr, missing
        print(
            f"PASS {name} {status}, attributed execution and missing-package control",
            flush=True,
        )


if __name__ == "__main__":
    exercise("search-pine", "counterexample_checked", 0)
    exercise("search-birch", "finite_domain_checked", 1)
