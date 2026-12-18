# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Print the 62 deterministic queue operations and their declared source inventory."""

import json
from pathlib import Path

root = Path(__file__).resolve().parents[1]
lean = [
    "lean-template/" + str(path.relative_to(root / "lean-template"))
    for path in (root / "lean-template").rglob("*.lean")
    if ".lake" not in path.parts
]
lean += [
    "lean-template/lean-toolchain",
    "lean-template/lakefile.toml",
    "queue-comparison/lean_driver.py",
]
cases = []
for window in (1, 2):
    for next_ in range(7):
        for consumed in range(next_ + 1):
            if next_ - consumed <= window:
                for operation in ("claim", "consume"):
                    cases.append(
                        {
                            "id": f"w{window}-{next_}-{consumed}-{operation}",
                            "operation": operation,
                            "pre": [next_, consumed],
                            "arguments": [window],
                        }
                    )
print(
    json.dumps(
        {
            "version": 1,
            "widths": {"input": 16, "output": 64},
            "constants": {},
            "sources": {
                "code": {
                    "root": str(root),
                    "files": [
                        "queue-comparison/rust_driver.py",
                        "kani-template/src/lib.rs",
                    ],
                },
                "model": {"root": str(root), "files": sorted(lean)},
            },
            "settings": {
                "code": {"overflow_checks": True},
                "model": {"arithmetic": "Nat"},
            },
            "cases": cases,
        }
    )
)
