#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Copy beside the target's window.py and run from the target repository."""

import json
import sys

from window import ReceiveWindow


def observe(case):
    window = ReceiveWindow(case["size"])
    delivered = []
    for seq in range(case["advance"]):
        window.receive(seq, seq)
        delivered.extend(window.deliver())
    return {
        "delivered": delivered,
        "accepts": [window.accepts(seq) for seq in case["sequences"]],
        "last": window.last(),
    }


if __name__ == "__main__":
    inputs = json.load(sys.stdin)
    json.dump({name: observe(case) for name, case in inputs.items()}, sys.stdout)
