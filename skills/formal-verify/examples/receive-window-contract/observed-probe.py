#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Observe real caller arguments; run beside window.py with a fresh import cache."""

import json
import sys

from window import ReceiveWindow


def observe(case):
    window = ReceiveWindow(case["size"])
    calls = []
    public = []
    real_slot = window.slot
    operation = None

    def slot(seq):
        base, size = window.base, window.size
        index = real_slot(seq)
        calls.append({"operation": operation, "base": base, "size": size,
                      "sequence": seq, "index": index})
        return index

    window.slot = slot
    for step in case["operations"]:
        operation = step[0]
        if operation == "receive":
            result = window.receive(step[1], step[1])
        elif operation == "deliver":
            result = window.deliver()
        else:
            raise ValueError(f"unknown operation {operation!r}")
        public.append({"operation": operation, "result": result, "last": window.last()})
    coverage = {}
    for caller in ("receive", "deliver"):
        edge = [call for call in calls if call["operation"] == caller]
        coverage[caller] = {
            "observations": len(edge),
            "window_inputs": all(c["size"] > 0 and c["base"] <= c["sequence"] < c["base"] + c["size"] for c in edge)
            if edge else None,
        }
    return {"public": public, "calls": calls, "observed_coverage": coverage}


if __name__ == "__main__":
    inputs = json.load(sys.stdin)
    json.dump({name: observe(case) for name, case in inputs.items()}, sys.stdout)
