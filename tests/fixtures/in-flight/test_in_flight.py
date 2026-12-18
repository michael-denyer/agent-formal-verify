# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Compare in_flight with the Lean model's VECTOR lines in the file that $VECTORS names."""

import os
import re
import unittest

from in_flight import in_flight

VECTOR = re.compile(r"VECTOR next=(\d+) consumed=(\d+) inFlight=(\d+)")


class InFlightVectors(unittest.TestCase):
    def test_production_matches_model(self):
        with open(os.environ.get("VECTORS", ""), encoding="utf-8") as file:
            vectors = [
                tuple(map(int, match.groups()))
                for match in VECTOR.finditer(file.read())
            ]
        self.assertTrue(vectors, "the file holds no VECTOR line")
        mismatches = [
            f"next={n} consumed={c} model={model} production={in_flight(n, c)}"
            for n, c, model in vectors
            if in_flight(n, c) != model
        ]
        print(f"AGREE {len(vectors) - len(mismatches)} of {len(vectors)}")
        if mismatches:
            self.fail(f"{len(mismatches)} mismatches, first {mismatches[0]}")
