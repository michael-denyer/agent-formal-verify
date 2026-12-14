# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read a JSON list of Rust sources on stdin and print, for each, whether the record_offset grader credits its `proofs::bounds`
harness without and with the boundary requirement. A source the reader cannot parse reports the error text instead."""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "evals/lib"))
import rust_evidence


def credited(source, boundary):
    try:
        return "proofs::bounds" in rust_evidence.record_harnesses(source, boundary)
    except ValueError as error:
        return str(error)


print(json.dumps([[credited(source, boundary) for boundary in (False, True)] for source in json.load(sys.stdin)]))
