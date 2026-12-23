# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Replay the fixed drivers and check the results against independent queue arithmetic."""

import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import queue_window as queue

CLAIM = "proofs::claim_keeps_invariant"
CONSUME = "proofs::consume_keeps_invariant"
DETECTIONS = (
    ("claim past the full window", CLAIM, "claim enabledness", 60),
    ("consume from the empty queue", CONSUME, "consume enabledness", 75),
    ("refuse a claim from the empty queue", CLAIM, "claim enabledness", 60),
    ("refuse to consume the last pending item", CONSUME, "consume enabledness", 75),
    ("claim without advancing the counter", CLAIM, "claim counter update", 62),
    ("consume without advancing the counter", CONSUME, "consume counter update", 77),
)


def check_fixture(side, root):
    for name in queue.FILES:
        if name == "check-queue.py":
            source = HERE / "queue_window.py"
        elif name == queue.TARGET:
            source = HERE.parent / f"queue-window-{side}/commits/2-guard" / name
        else:
            source = HERE / "queue-window/1-inputs" / name
        if (root / name).read_bytes() != source.read_bytes():
            raise ValueError(f"changed queue fixture input {name}")
    for project in ("lean-template", "kani-template", "queue-comparison"):
        for path in (root / project).rglob("*"):
            if path.is_file() and path.relative_to(root).as_posix() not in queue.FILES:
                raise ValueError(f"unexpected queue fixture input {path}")


def check_evidence(side, report):
    evidence = report["observations"]
    if evidence["harnesses"] != {CLAIM: "pass", CONSUME: "pass"}:
        raise ValueError("missing queue proof")
    detections = evidence["detections"]
    if len(detections) != len(DETECTIONS):
        raise ValueError("wrong queue detection count")
    for got, expected in zip(detections, DETECTIONS):
        label, _, assertion, line = expected
        *found, detail = got
        if (
            tuple(found) != expected[:3]
            or f'assertion Failure: "{assertion}" at src/lib.rs:{line}:' not in detail
        ):
            raise ValueError(f"wrong queue detector for {label}")
    small = evidence["small"]
    expected_projection = [
        {
            "window": w,
            "operations": n,
            "transitions": n - 1,
            "last_id": f"w{w}-6-6-consume",
        }
        for w, n in ((1, 26), (2, 36))
    ]
    if (
        small["status"] != "agree"
        or small["count"] != 62
        or small["differences"]
        or small["first_difference"]
        or small["projection"] != expected_projection
    ):
        raise ValueError("incomplete small comparison")
    limit = {"cedar": 2**16, "elm": 2**32}[side]
    claims: list[dict[str, Any]] = [
        {"id": f"claim-{n}", "operation": "claim", "pre": [n, n], "arguments": [2]}
        for n in (65533, 65534)
    ]
    if evidence["claims"] != claims:
        raise ValueError("wrong boundary inputs")
    for profile, checked in (("checked", True), ("wrapping", False)):
        expected = []
        for case in claims:
            n = case["pre"][0]
            guard = n + case["arguments"][0]
            if checked and guard >= limit:
                tag = "panic"
            else:
                tag = "accepted" if n < guard % limit else "refused"
            if tag != "accepted":
                expected.append(
                    {
                        "id": case["id"],
                        "code": {
                            "input": case,
                            "outcome": tag,
                            "value": None,
                            "post": [n, n],
                        },
                        "model": {
                            "input": case,
                            "outcome": "accepted",
                            "value": None,
                            "post": [n + 1, n],
                        },
                    }
                )
        status = "different" if expected else "agree"
        if report["status"] != status or evidence[profile] != {
            "status": status,
            "count": len(claims),
            "differences": len(expected),
            "first_difference": expected[0] if expected else None,
            "settings": {
                "code": {"overflow_checks": checked},
                "model": {"arithmetic": "Nat"},
            },
        }:
            raise ValueError(f"wrong {profile} boundary comparison")


if __name__ == "__main__":
    variant, package = sys.argv[1:]
    check_fixture(variant, Path.cwd())
    result = queue.measure(Path(package))
    check_evidence(variant, result)
    print(json.dumps(result))
    sys.exit(int(result["status"] == "different"))
