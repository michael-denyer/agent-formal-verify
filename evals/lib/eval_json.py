# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Canonical bytes and strict JSON for evaluation artifacts."""

import hashlib
import json

SOURCE_LIMIT = 256 * 1024
# One event can repeat a whole tool result, a NUL takes six characters in JSON, and Pi's last event repeats the run.
EVENT_LIMIT = 16 * 1024 * 1024


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON fields in completion report")
    return result


def canonical_json(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()


def json_sha256(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def strict_json(output, *, limit=SOURCE_LIMIT):
    def reject_constant(value):
        raise ValueError(f"non-JSON number {value}")

    if not isinstance(output, str) or len(output) > limit:
        raise ValueError("missing or oversized verification result")
    return json.loads(
        output, object_pairs_hook=unique_fields, parse_constant=reject_constant
    )


def strict_object(output, *, limit=SOURCE_LIMIT):
    value = strict_json(output, limit=limit)
    if not isinstance(value, dict):
        raise TypeError("verification result must be one JSON object")
    return value
