# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Real controls for certificate identity, projection context and lexical path binding."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SKILL = ROOT / "skills/formal-verify"


def invoke(project, code, reason, *extra, env=None, module="Step"):
    done = subprocess.run(
        [
            sys.executable,
            "-B",
            SKILL / "scripts/refute.py",
            project / "Model" / (module + ".mutations"),
            project / "candidate.json",
            "--json",
            *extra,
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=200,
        check=False,
    )
    report = json.loads(done.stdout)
    assert done.returncode == code and reason in report.get("reason", ""), (
        done.returncode,
        report,
        done.stderr,
    )
    print("PASS", reason, flush=True)
    return report


def projection_context(work, *, reverse):
    project = work / ("projection-reversed" if reverse else "projection")
    shutil.copytree(
        SKILL / "examples/lean-template",
        project,
        ignore=shutil.ignore_patterns(".lake"),
    )
    model = project / "Model/Step.lean"
    source = (Path(__file__).parent / "adversarial/Projection.lean").read_text()
    if reverse:
        source = source.replace("exact 1\n  | exact 0", "exact 0\n  | exact 1")
    model.write_text(source)
    (project / "Model/Step.mutations").write_text(
        "mutation no increment\n- n + 1\n+ n\n"
    )
    (project / "candidate.json").write_text(
        json.dumps(
            {
                "version": 1,
                "mutation": "no increment",
                "theorem": "Diff.property",
                "inputs": [1],
            }
        )
    )
    # Keep the enabling theorem when independently checking the mutated behavior.
    prior = source.split("theorem property")[0].replace("n + 1 +", "n +")
    actual = "¬ 1 < step 1" if reverse else "1 < step 1"
    (project / "Oracle.lean").write_text(
        prior + f"theorem oracle : {actual} := by decide\nend Diff\n"
    )
    subprocess.run(["lean", "Oracle.lean"], cwd=project, check=True, timeout=60)
    freeze = subprocess.run(
        [
            sys.executable,
            "-B",
            SKILL / "scripts/lean.py",
            "check",
            project,
            "--freeze",
            model,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert freeze.returncode == 0, freeze.stdout + freeze.stderr
    result = invoke(project, 4, "retained elaborated declarations differ")
    assert result["status"] == "inconclusive" and "evidence" not in result, result


with tempfile.TemporaryDirectory(prefix="refute-review-") as temporary:
    work = Path(temporary).resolve()
    for name, reason in [
        ("Implicit", "certificate elaborated expression differs"),
        ("Dropped", "declaration attributes"),
    ]:
        project = work / name
        shutil.copytree(
            SKILL / "examples/lean-template",
            project,
            ignore=shutil.ignore_patterns(".lake"),
        )
        model = project / "Model/Step.lean"
        shutil.copyfile(Path(__file__).parent / "adversarial" / (name + ".lean"), model)
        (project / "Model/Step.mutations").write_text(
            "mutation no increment\n- n + 1\n+ n\n"
        )
        (project / "candidate.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "mutation": "no increment",
                    "theorem": "Diff.property",
                    "inputs": [1],
                }
            )
        )
        freeze = subprocess.run(
            [
                sys.executable,
                "-B",
                SKILL / "scripts/lean.py",
                "check",
                project,
                "--freeze",
                model,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert freeze.returncode == 0, freeze.stdout + freeze.stderr
        invoke(project, 4, reason)
    projection_context(work, reverse=False)
    projection_context(work, reverse=True)
    # Reuse the real queue through an alias so the recorded resolved project remains valid after retargeting.
    one = work / "one"
    shutil.copytree(
        SKILL / "examples/lean-template", one, ignore=shutil.ignore_patterns(".lake")
    )
    request = {
        "version": 1,
        "mutation": "claim one item past the window",
        "theorem": "BoundedQueue.claim_keeps_invariant",
        "inputs": [1, [1, 0], [2, 0]],
    }
    (one / "candidate.json").write_text(json.dumps(request))
    two = work / "two"
    shutil.copytree(one, two)
    live = work / "live"
    live.symlink_to(one, target_is_directory=True)
    scratch = work / "scratch"
    scratch.mkdir()
    env = os.environ.copy()
    env["TMPDIR"] = str(scratch)
    command = [
        sys.executable,
        "-B",
        SKILL / "scripts/refute.py",
        live / "Model/BoundedQueue.mutations",
        live / "candidate.json",
        "--json",
    ]
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
    ) as process:
        deadline = time.monotonic() + 60
        while not list(scratch.glob("afv-refute-*/original/Model/BoundedQueue.lean")):
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        swap = work / "swap"
        swap.symlink_to(two, target_is_directory=True)
        swap.replace(live)
        stdout, stderr = process.communicate(timeout=200)
        assert (
            process.returncode == 4
            and "lexical launch paths changed" in json.loads(stdout)["reason"]
        ), (stdout, stderr)
    print("PASS lexical launch paths changed", flush=True)
    assert not list(scratch.iterdir()), list(scratch.iterdir())
    done = subprocess.run(
        [*command, "--timeout", "2.5"],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert (
        done.returncode == 4 and json.loads(done.stdout)["status"] == "inconclusive"
    ), done.stdout
    assert not list(scratch.iterdir()), list(scratch.iterdir())
    print("PASS deadline removes all worker temporary artifacts", flush=True)
    record = two / "Model/BoundedQueue.statements"
    valid = json.loads(record.read_bytes())
    for format_value in (True, 1.0, 2.0, 3, None):
        record.write_text(
            json.dumps({**valid, "format": format_value}), encoding="utf-8"
        )
        result = invoke(
            two,
            2,
            "unsupported frozen statements format",
            env=env,
            module="BoundedQueue",
        )
        assert result["status"] == "invalid_input" and "evidence" not in result, result
    record.write_text(json.dumps(valid), encoding="utf-8")
    record.write_text(
        record.read_text().replace('"module":', '"module":"Wrong","module":', 1)
    )
    done = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=200, check=False
    )
    assert (
        done.returncode == 2
        and "duplicate JSON field" in json.loads(done.stdout)["reason"]
    ), done.stdout
    print("PASS duplicate frozen fields rejected", flush=True)
    record.write_bytes(b'{"format":' + b"9" * 5000 + b"}")
    done = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=20, check=False
    )
    report = json.loads(done.stdout)
    assert (
        done.returncode == 2
        and report["status"] == "invalid_input"
        and "evidence" not in report
    ), report
    print("PASS oversized frozen number rejected", flush=True)
