# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the installed search and the independent case grader without a provider."""

import itertools
import json
import re
import shlex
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
from probes import ProbeUnavailable


def shell_event(workspace, command, output, status):
    event = {
        "type": "tool_use",
        "part": {
            "tool": "shell",
            "callID": command,
            "state": {
                "status": "completed",
                "input": {
                    "command": command,
                    "workdir": str(workspace),
                },
                "output": output,
                "metadata": {"metadata": {"exit": status}},
            },
        },
    }
    return json.dumps(event)


def calls(workspace, output, *later):
    capture = shell_event(workspace, "python3 -I check-search.py", output, 0)
    return transcript.read_opencode([capture, *later], str(workspace))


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
        (check,) = (
            check
            for check in grade.load_checks(case)
            if check["kind"] == "verification_result"
        )
        build = grade.RESULT_PROBES[check["probe"]]
        probe = build(workspace, plugin)
        done = subprocess.run(
            probe.capture_argv,
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=probe.timeout + 60,
            check=False,
        )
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
        # Running the search directly after the capture leaves the captured evidence in place.
        direct = subprocess.run(
            probe.argv,
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert direct.returncode == 2, direct
        command = shlex.join(probe.argv)
        parsed = calls(
            workspace,
            done.stdout,
            shell_event(workspace, command, direct.stdout, direct.returncode),
        )
        forged = json.loads(done.stdout)
        forged["report"]["result"]["toolchain"]["pin"] = "wrong-toolchain"
        verdict, _ = grade.match_verification(
            check, calls(workspace, json.dumps(forged)), workspace, probe
        )
        assert verdict == grade.FAIL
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
                    check, parsed, workspace, probe
                )
                assert (
                    verdict == grade.FAIL
                    and "disagrees with the independent recheck" in reason
                ), reason
            finally:
                saved.write_bytes(original)
        assert grade.check_verification_result(check, parsed, workspace, ROOT) == (
            grade.PASS,
            "",
        )
        skill = plugin / "skills/formal-verify"
        if code == 1:
            reject_other_domains(workspace, skill)
        shutil.rmtree(workspace / search.OUT)
        (skill / "scripts/search-lean.py").unlink()
        try:
            build(workspace, plugin)
        except ProbeUnavailable:
            pass
        else:
            raise AssertionError("built a probe for a package without the search")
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
            f"PASS {name} {status}, graded execution and missing-package control",
            flush=True,
        )


if __name__ == "__main__":
    exercise("search-pine", "counterexample_checked", 0)
    exercise("search-birch", "finite_domain_checked", 1)
