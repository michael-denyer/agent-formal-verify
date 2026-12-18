# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the public refutation protocol against real Lean and adverse requests."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "skills/formal-verify/scripts"


def run(project, candidate, code, status, *, mutation="BoundedQueue", timeout="180"):
    request = project / "candidate.json"
    request.write_text(json.dumps(candidate), encoding="utf-8")
    done = subprocess.run(
        [
            sys.executable,
            "-B",
            SCRIPTS / "refute.py",
            project / f"Model/{mutation}.mutations",
            request,
            "--json",
            "--timeout",
            timeout,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == code, (done.returncode, done.stdout, done.stderr)
    report = json.loads(done.stdout)
    assert report["status"] == status, report
    print(
        f"PASS public {status}: {report.get('reason', candidate['theorem'])}",
        flush=True,
    )
    return report


def main():
    template, work = map(Path, sys.argv[1:])
    candidate = {
        "version": 1,
        "mutation": "claim one item past the window",
        "theorem": "BoundedQueue.claim_keeps_invariant",
        "inputs": [1, [1, 0], [2, 0]],
    }
    if (template / "lean-toolchain").read_text().strip() == "leanprover/lean4:v4.20.0":
        report = run(template, candidate, 3, "unavailable")
        assert "ships no leanchecker" in report["reason"], report
        return
    # The separate installed-copy test covers both positive and negative certificates.
    run(template, {**candidate, "theorem": "claim_keeps_invariant"}, 4, "inconclusive")
    run(
        template,
        {**candidate, "theorem": "BoundedQueue.claim_keeps_invariant.witness"},
        4,
        "inconclusive",
    )
    run(template, {**candidate, "inputs": [1, [1], [2, 0]]}, 4, "inconclusive")
    run(template, {**candidate, "inputs": [[1], [1, 0], [2, 0]]}, 4, "inconclusive")
    vacuous = {
        "version": 1,
        "mutation": "no increment",
        "theorem": "Step.vacuous",
        "inputs": [0],
    }
    report = run(
        work / "vacuous original", vacuous, 1, "candidate_rejected", mutation="Step"
    )
    assert report["evidence"]["unsatisfied"]["kind"] == "hypothesis", report

    project = work / "public nested"
    project.mkdir()
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json"):
        shutil.copyfile(template / name, project / name)
    (project / "Model").mkdir()
    model = project / "Model/Step.lean"
    model.write_text(
        "namespace Outer.Inner\ndef step (n : Nat) : Nat := n + 1\n"
        "theorem property (n : Nat) : n < step n := by simp [step]\nend Outer.Inner\n"
    )
    mutations = model.with_suffix(".mutations")
    mutations.write_text("mutation no increment\n- n + 1\n+ n\n")
    freeze = subprocess.run(
        [
            sys.executable,
            "-B",
            SCRIPTS / "lean.py",
            "check",
            project,
            "--freeze",
            model,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert freeze.returncode == 0, (freeze.stdout, freeze.stderr)
    request = {
        "version": 1,
        "mutation": "no increment",
        "theorem": "Outer.Inner.property",
        "inputs": [0],
    }
    report = run(project, request, 0, "counterexample_checked", mutation="Step")
    assert report["evidence"]["original_opposite"]["kernel_replay"] == "pass", report
    statements = model.with_suffix(".statements")
    frozen = statements.read_text()
    wrong_module = json.loads(frozen)
    wrong_module["module"] = "Model.Other"
    statements.write_text(json.dumps(wrong_module))
    run(project, request, 4, "inconclusive", mutation="Step")
    statements.write_text(frozen)
    # A changed source with a same-named declaration must fail the frozen identity audit.
    original = model.read_text()
    model.write_text(original.replace("n < step n", "n ≤ step n"))
    run(project, request, 4, "inconclusive", mutation="Step")
    model.write_text(original.replace("n + 1", "n + 2"))
    run(project, request, 4, "inconclusive", mutation="Step")
    model.write_text(original)
    mutations.write_text("mutation no increment\n- by simp [step]\n+ by decide\n")
    run(project, request, 4, "inconclusive", mutation="Step")
    mutations.write_text("mutation no increment\n- n + 1\n+ n\n")
    # Source imports cannot borrow unbound local build artifacts.
    model.write_text("import Init\n" + original)
    report = run(project, request, 4, "inconclusive", mutation="Step")
    assert "explicit imports" in report["reason"], report
    for declaration, inputs in (
        ("{n : Nat}", [0]),
        ("(flag : Bool) (n : Nat)", [0, 0]),
    ):
        model.write_text(
            original.replace("property (n : Nat)", "property " + declaration)
        )
        freeze = subprocess.run(
            [
                sys.executable,
                "-B",
                SCRIPTS / "lean.py",
                "check",
                project,
                "--freeze",
                model,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert freeze.returncode == 0, (freeze.stdout, freeze.stderr)
        run(project, {**request, "inputs": inputs}, 4, "inconclusive", mutation="Step")
    model.write_text(
        "namespace Outer.Inner\ndef step (n : Nat) : Nat := n + 1\n"
        "theorem property (n : Nat) : ∃ m : Nat, n < step n ∧ m = n := by\n"
        "  exact ⟨n, by simp [step], rfl⟩\nend Outer.Inner\n"
    )
    freeze = subprocess.run(
        [
            sys.executable,
            "-B",
            SCRIPTS / "lean.py",
            "check",
            project,
            "--freeze",
            model,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert freeze.returncode == 0, (freeze.stdout, freeze.stderr)
    report = run(project, request, 4, "inconclusive", mutation="Step")
    assert "Decidable" in report["reason"], report
    # Change the candidate only after the worker has captured its inputs and staged a model.
    pending = template / "candidate.json"
    pending.write_text(json.dumps(candidate))
    env = os.environ.copy()
    env["TMPDIR"] = str(work)
    with subprocess.Popen(
        [
            sys.executable,
            "-B",
            SCRIPTS / "refute.py",
            template / "Model/BoundedQueue.mutations",
            pending,
            "--json",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        deadline = time.monotonic() + 30
        while not list(work.glob("afv-refute-*/original/Model/BoundedQueue.lean")):
            assert process.poll() is None and time.monotonic() < deadline, (
                "worker never staged its input"
            )
            time.sleep(0.05)
        pending.write_text(pending.read_text() + "\n")
        stdout, stderr = process.communicate(timeout=180)
        assert process.returncode == 4, (stdout, stderr)
        assert "inputs changed" in json.loads(stdout)["reason"], stdout
    print("PASS public stale input: withheld verdict", flush=True)
    (template / "lean-toolchain").write_text("leanprover/lean4:v0.0.0\n")
    report = run(template, candidate, 3, "unavailable")
    assert "is not ready" in report["reason"], report


if __name__ == "__main__":
    main()
