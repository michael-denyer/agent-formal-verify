# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Observe the target's declared Lean function without using cached objects."""

import subprocess
from pathlib import Path


def run(data, side):
    if data["settings"][side] != {"arithmetic": "Nat"}:
        raise ValueError("unsupported Lean settings")
    source = Path(__file__).parent
    pin = (source / "lean-toolchain").read_text().strip()
    installed = subprocess.check_output(["elan", "toolchain", "list"], text=True)
    if pin not in [line.split()[0] for line in installed.splitlines() if line.split()]:
        raise FileNotFoundError(f"Lean toolchain not installed: {pin}")
    rows = []
    for case in data["cases"]:
        if (
            case["operation"] != "in_flight"
            or len(case["pre"]) != 2
            or case["arguments"]
        ):
            raise ValueError("expected two counters")
        next_, consumed = case["pre"]
        rows.append(f"({next_}, {consumed})")
    Path("Observe.lean").write_text(
        (source / "Model/InFlight.lean").read_text()
        + "\nset_option maxRecDepth 4096\n"
        + "def inputs : List (Nat × Nat) := ["
        + ",".join(rows)
        + "]\n"
        + "def main : IO Unit := do\n  for (n, c) in inputs do\n"
        + '    IO.println s!"RESULT {InFlight.inFlight n c}"\n'
    )
    command = ["elan", "run", pin, "lean"]
    output = subprocess.check_output(command + ["--run", "Observe.lean"], text=True)
    values = [
        int(line.removeprefix("RESULT "))
        for line in output.splitlines()
        if line.startswith("RESULT ")
    ]
    if len(values) != len(data["cases"]):
        raise ValueError("incomplete model output")
    return {
        "results": [
            {"input": case, "outcome": "returned", "post": case["pre"], "value": value}
            for case, value in zip(data["cases"], values)
        ],
        "settings": data["settings"],
        "tools": {
            "lean": subprocess.check_output(command + ["--version"], text=True).strip()
        },
    }
