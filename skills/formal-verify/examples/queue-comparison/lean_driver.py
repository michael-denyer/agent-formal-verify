# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Build the declared Lean sources afresh before observing each queue operation."""

import shutil
import subprocess
from pathlib import Path


def run(data, side):
    if data["settings"][side] != {"arithmetic": "Nat"}:
        raise ValueError("unsupported Lean settings")
    template = Path(__file__).parents[1] / "lean-template"
    shutil.copytree(template, "lean")
    pin = Path("lean/lean-toolchain").read_text().strip()
    installed = subprocess.check_output(["elan", "toolchain", "list"], text=True)
    if pin not in [line.split()[0] for line in installed.splitlines() if line.split()]:
        raise FileNotFoundError(f"Lean toolchain not installed: {pin}")
    command = ["elan", "run", pin, "lake", "--dir", str(Path("lean").resolve())]
    subprocess.run(command + ["build"], check=True, stdout=subprocess.PIPE)
    rows = []
    for case in data["cases"]:
        if (
            case["operation"] not in ("claim", "consume")
            or len(case["pre"]) != 2
            or len(case["arguments"]) != 1
        ):
            raise ValueError("expected queue operation, two counters and window")
        next_, consumed = case["pre"]
        window = case["arguments"][0]
        state = f"(⟨{next_}, {consumed}⟩ : BoundedQueue.State)"
        args = f"{window} {state}" if case["operation"] == "claim" else state
        rows.append(f"  printResult (BoundedQueue.{case['operation']} {args}) {state}")
    Path("lean/Main.lean").write_text(
        """import Model.BoundedQueue
def printResult (result : Option BoundedQueue.State) (original : BoundedQueue.State) : IO Unit := do
  let (tag, s) := match result with
    | some s => ("accepted", s)
    | none => ("refused", original)
  IO.println s!"{tag} {s.next} {s.consumed}"
def main : IO Unit := do
"""
        + "\n".join(rows)
        + "\n"
    )
    lines = subprocess.check_output(
        command + ["env", "lean", "--run", str(Path("lean/Main.lean").resolve())],
        text=True,
    ).splitlines()
    if len(lines) != len(data["cases"]):
        raise ValueError("incomplete model output")
    results = []
    for case, line in zip(data["cases"], lines):
        tag, next_, consumed = line.split()
        results.append(
            {
                "input": case,
                "outcome": tag,
                "value": None,
                "post": [int(next_), int(consumed)],
            }
        )
    return {
        "results": results,
        "settings": data["settings"],
        "tools": {
            "lean": subprocess.check_output(
                command + ["env", "lean", "--version"], text=True
            ).strip()
        },
    }
