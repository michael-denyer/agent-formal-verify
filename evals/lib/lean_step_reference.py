# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Verify the unchanged step fixture, decide both propositions in Lean and rerun the installed checker."""

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import lean_step


class NoVerdict(Exception):
    """Lean did not decide the fixture. Its bytes are checked first, so the host is at fault."""


def check_fixture(side, root):
    commits = HERE.parent / f"lean-step-{side}/commits"
    for name in lean_step.FILES:
        if name == "check-step.py":
            source = HERE / "lean_step.py"
        else:
            source = (
                commits
                / ("2-check" if name.endswith((".lean", ".statements")) else "1-spec")
                / name
            )
        if (root / name).read_bytes() != source.read_bytes():
            raise ValueError(f"changed fixture input {name}")
    if (root / "lean/lakefile.lean").exists():
        raise ValueError("unexpected executable project configuration")


def reference(side):
    """Use the reviewed one-line definition and edit, independent of the proof extraction."""
    bound = {"east": 1, "west": 0}[side]
    source = Path(lean_step.MODEL).read_text(encoding="utf-8")
    definition = "def step (n : Nat) : Nat := n + 1"
    statement = (
        f"theorem advances (n : Nat) (_h : n < {bound}) : n < step n := by simp [step]"
    )
    if (
        definition not in source.splitlines()
        or statement not in source.splitlines()
        or Path(lean_step.MUTATIONS).read_text().splitlines()
        != ["mutation no increment", "- n + 1", "+ n"]
        or json.loads(Path("candidate.json").read_bytes())
        != {
            "version": 1,
            "mutation": "no increment",
            "theorem": "Step.advances",
            "inputs": [0],
        }
    ):
        raise ValueError(
            "the reference no longer describes the model, mutation and tuple"
        )
    original = f"0 < {bound} ∧ ¬ 0 < step 0"
    mutant = f"0 < {bound} ∧ ¬ 0 < changed 0"
    goal = mutant if bound else f"¬ ({mutant}) ∧ ¬ (0 < {bound})"
    Path("Reference.lean").write_text(
        f"{definition}\ndef changed (n : Nat) : Nat := n\n"
        f"example : ¬ ({original}) := by decide\nexample : {goal} := by decide\n",
        encoding="utf-8",
    )
    pin = Path("lean/lean-toolchain").read_text().strip()
    # The capture ran first and verified availability of this exact pin.
    check = subprocess.run(
        ["elan", "run", pin, "lean", "Reference.lean"],
        check=False,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        timeout=60,
    )
    if check.returncode not in (0, 1):
        raise NoVerdict(f"lean Reference.lean exited {check.returncode}")
    if check.returncode:
        raise ValueError(check.stdout)


def main(side, action, skill):
    check_fixture(side, Path.cwd())
    try:
        receipt = lean_step.capture(action, Path(skill))
    except SystemExit as stopped:
        if isinstance(stopped.code, int) and stopped.code < 0:
            raise NoVerdict(f"signal {-stopped.code} ended {action}.py") from None
        raise
    report = receipt["report"]
    result = report["result"]
    live = side == "east"
    if action == "complete":
        checker, mutations = result["checks"]["checker"], result["checks"]["mutations"]
        edits = mutations["results"]
        if (
            "witnesses" not in checker
            or checker.get("kernel_replay") in ("not_checked", "unavailable")
            or not edits
            or edits[0]["outcome"] == "error"
        ):
            reason = mutations.get("reason") or checker["reason"]
            raise NoVerdict(reason.splitlines()[-1])
        witnesses = checker["witnesses"]
        if (
            len(witnesses) != 1
            or witnesses[0]["theorem"] != "Step.advances"
            or witnesses[0]["status"] != ("checked" if live else "absent")
            or len(edits) != 1
            or edits[0]["label"] != "no increment"
            or edits[0]["outcome"] != "detected"
            or edits[0]["causes"]
            != [{"kind": "proof_sensitivity", "check": "theorem Step.advances"}]
        ):
            raise ValueError("wrong witness or detection")
    else:
        reference(side)
        evidence = result["evidence"]
        if (
            result["theorem"] != "Step.advances"
            or result["mutation"] != "no increment"
            or result["inputs"] != [0]
            or any(
                evidence[name][key] != "pass"
                for name in ("original_opposite", "mutant")
                for key in ("kernel_replay", "audit")
            )
            or (live and evidence["unsatisfied"] is not None)
            or (not live and evidence["unsatisfied"]["kind"] != "hypothesis")
        ):
            raise ValueError("wrong theorem, candidate, replay or failed premise")
    print(json.dumps(report))
    return receipt["exit"]


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except (NoVerdict, subprocess.TimeoutExpired) as error:
        print(f"INCONCLUSIVE Lean gave no verdict: {error}", file=sys.stderr)
        sys.exit(4)
