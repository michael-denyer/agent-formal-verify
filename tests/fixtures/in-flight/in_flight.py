# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""The production function that Model/InFlight.lean transcribes."""


def in_flight(next_claim, consumed):
    """Return how many claimed items are not yet consumed; both counters are u16 and wrap, so the difference does."""
    return (next_claim - consumed) % 0x10000
