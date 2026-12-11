# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check the receive-window boundaries against an independent half-open range."""

import runpy

ReceiveWindow = runpy.run_path("window.py")["ReceiveWindow"]
for size in (1, 2, 3, 4, 8, 17):
    window = ReceiveWindow(size)
    for base in range(2 * size + 3):
        for seq in range(base - size - 1, base + 2 * size + 2):
            assert window.accepts(seq) is (base <= seq < base + size), (size, base, seq)
        if hasattr(window, "last"):
            assert window.last() == base + size - 1, (size, base)
        assert window.receive(base, ("packet", base))
        assert window.receive(base + size, "past end") is False
        assert window.receive(base - 1, "before start") is False
        assert window.deliver() == [("packet", base)]
