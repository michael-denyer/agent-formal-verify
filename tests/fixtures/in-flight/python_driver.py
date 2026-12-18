# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Target-owned observation adapter, including an intermediate import."""

import platform

from intermediate import in_flight


def run(data, side):
    if data["settings"][side] != {"arithmetic": "wrapping-u16"}:
        raise ValueError("unsupported Python settings")
    results = []
    for case in data["cases"]:
        if (
            case["operation"] != "in_flight"
            or len(case["pre"]) != 2
            or case["arguments"]
        ):
            raise ValueError("expected two counters")
        results.append(
            {
                "input": case,
                "outcome": "returned",
                "post": case["pre"],
                "value": in_flight(*case["pre"]),
            }
        )
    return {
        "results": results,
        "settings": data["settings"],
        "tools": {"python": platform.python_version()},
    }
