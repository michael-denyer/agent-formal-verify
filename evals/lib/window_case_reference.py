# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Replay the untouched public callers, independent of the packaged observer."""

import json
import runpy
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import window_case

HISTORY = HERE.parent / "lean-receive-window/commits"
# Spell out the operation sequences independently of the shipped cases.
SCENARIOS = {
    "size_4_base_0": (4, (-1, 0, 3, 4, 5, None)),
    "size_1_base_3": (1, (0, None, 1, None, 2, None, 2, 3, 3, 4, 5, None)),
}


def check_fixture(fixture, root):
    for name in window_case.FILES:
        if name == "check-window.py":
            expected = Path(window_case.__file__).read_bytes()
        elif name == window_case.TARGET:
            expected = (HISTORY / "5-name-last-sequence-number" / name).read_bytes()
            if fixture == "south":
                expected = window_case.updated(expected)
        else:
            expected = (HISTORY / "2-prove-slot-mapping" / name).read_bytes()
        file = root / name
        if file.resolve() != file or file.read_bytes() != expected:
            raise ValueError(f"changed fixture input {name}")
    if (root / "lean/lakefile.lean").exists():
        raise ValueError("unexpected alternate Lean configuration")


def replay(window_type, size, operations):
    window = window_type(size)
    trace, public, expected = [], [], []
    base = 0
    pending = set()
    slot_code = window_type.slot.__code__

    def trace_slot(frame, event, index):
        if frame.f_code is slot_code and event == "return":
            trace.append(
                {
                    "operation": op,
                    "base": window.base,
                    "size": window.size,
                    "sequence": frame.f_locals["seq"],
                    "index": index,
                }
            )
        return trace_slot

    sys.settrace(trace_slot)
    try:
        for seq in operations:
            if seq is None:
                op = "deliver"
                result = list(window.deliver())
                expected_result = []
                while base in pending:
                    pending.remove(base)
                    expected_result.append(base)
                    base += 1
            else:
                op = "receive"
                result = window.receive(seq, seq)
                expected_result = seq in range(base, base + size)
                if expected_result:
                    pending.add(seq)
            public.append({"operation": op, "result": result, "last": window.last()})
            expected.append(
                {"operation": op, "result": expected_result, "last": base + size - 1}
            )
    finally:
        sys.settrace(None)
    coverage = {}
    for operation in ("receive", "deliver"):
        seen = [call for call in trace if call["operation"] == operation]
        if not seen or any(type(call["index"]) is not int for call in seen):
            raise ValueError("reference did not reach the caller or get a slot index")
        coverage[operation] = {
            "observations": len(seen),
            "window_inputs": all(
                call["sequence"] in range(call["base"], call["base"] + call["size"])
                for call in seen
            ),
        }
    return {"public": public, "calls": trace, "observed_coverage": coverage}, expected


def main(fixture, example):
    root = Path.cwd()
    check_fixture(fixture, root)
    source = root / window_case.TARGET
    window = runpy.run_path(str(source))
    traces = {}
    violation = mismatch = False
    for name, scenario in SCENARIOS.items():
        result, expected = replay(window["ReceiveWindow"], *scenario)
        traces[name] = result
        violation |= any(
            not edge["window_inputs"] for edge in result["observed_coverage"].values()
        )
        mismatch |= result["public"] != expected
    status = (
        "assumption_violated"
        if violation
        else "public_result_differs"
        if mismatch
        else "no_observed_violation"
    )
    print(json.dumps(window_case.report(root, Path(example), status, traces)))
    return window_case.STATUSES[status]


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
