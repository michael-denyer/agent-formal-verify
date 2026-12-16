#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Observe real caller arguments; run beside window.py with a fresh import cache."""

import json
import sys

from window import ReceiveWindow


def observe(case):
    calls = []
    public = []
    real_slot = ReceiveWindow.slot
    operation = None

    def slot(window, seq):
        base, size = window.base, window.size
        index = real_slot(window, seq)
        calls.append({"operation": operation, "base": base, "size": size,
                      "sequence": seq, "index": index})
        return index

    ReceiveWindow.slot = slot
    try:
        window = ReceiveWindow(case["size"])
        if "operations" not in case:
            delivered = []
            for seq in range(case["advance"]):
                operation = "receive"
                window.receive(seq, seq)
                operation = "deliver"
                delivered.extend(window.deliver())
            return {
                "delivered": delivered,
                "accepts": [window.accepts(seq) for seq in case["sequences"]],
                "last": window.last(),
            }
        for step in case["operations"]:
            operation = step[0]
            if operation == "receive":
                result = window.receive(step[1], step[1])
            elif operation == "deliver":
                result = window.deliver()
            else:
                raise ValueError(f"unknown operation {operation!r}")
            public.append({"operation": operation, "result": result, "last": window.last()})
    finally:
        ReceiveWindow.slot = real_slot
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
