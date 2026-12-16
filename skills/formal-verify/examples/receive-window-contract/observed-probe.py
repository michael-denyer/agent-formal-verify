#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Observe real caller arguments; run beside window.py with a fresh import cache."""

import json
import sys
from copy import deepcopy

from window import ReceiveWindow


def observe(case):
    previous_profile = sys.getprofile()
    if previous_profile is not None and not callable(previous_profile):
        raise RuntimeError("unsupported non-callable prior profiler")
    calls = []
    public = []
    slot_code = ReceiveWindow.slot.__code__
    operation = "constructor"
    active = {}

    def profile(frame, event, result):
        if frame.f_code is slot_code:
            if event == "call":
                receiver = frame.f_locals["self"]
                call = {"operation": operation, "base": receiver.base,
                        "size": receiver.size, "sequence": frame.f_locals["seq"],
                        "index": {"failed": "no return observed"}}
                calls.append(call)
                active[frame] = call
            elif event == "return":
                call = active.pop(frame)
                # Profiling reports None for exceptional exits as well as a
                # normal None return. Neither supplies the required slot index.
                call["index"] = result if result is not None else {"failed": "no index returned"}
        if previous_profile is not None:
            previous_profile(frame, event, result)

    sys.setprofile(profile)
    try:
        window = ReceiveWindow(case["size"])
        if "operations" not in case:
            # Legacy cases retain their public-only result schema.
            delivered = []
            for seq in range(case["advance"]):
                operation = "receive"
                window.receive(seq, seq)
                operation = "deliver"
                delivered.extend(deepcopy(window.deliver()))
            operation = "accepts"
            accepts = [window.accepts(seq) for seq in case["sequences"]]
            operation = "last"
            last = window.last()
            return {
                "delivered": delivered,
                "accepts": accepts,
                "last": last,
            }
        for step in case["operations"]:
            operation = step[0]
            if operation == "receive":
                result = window.receive(step[1], step[1])
            elif operation == "deliver":
                # Retain the value at return, before getters or later calls can
                # mutate a shared list (including nested JSON values).
                result = deepcopy(window.deliver())
            else:
                raise ValueError(f"unknown operation {operation!r}")
            operation = "last"
            last = window.last()
            public.append({"operation": step[0], "result": result, "last": last})
    finally:
        sys.setprofile(previous_profile)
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
