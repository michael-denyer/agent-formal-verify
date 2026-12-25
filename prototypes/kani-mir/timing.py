#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Time the comparison on the packages of a crate, next to the text reader and to Kani's discovery run.

Each number is the best of three runs. The discovery run starts with an empty target folder, as in a new checkout.
"""

import os
import sys
import tempfile
import time
from pathlib import Path

import compare
import pool


def best(action, *arguments, runs=3):
    """Return the shortest time of an action in seconds, and what it returned last."""
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        result = action(*arguments)
        times.append(time.perf_counter() - start)
    return min(times), result


def report(name, call, work):
    """Print the times for one package."""
    files = pool.sources(call)
    lines = sum(file.read_bytes().count(b"\n") for file in files)
    reader, _ = best(pool.kani_swaps.find, files)
    print(f"{name}, {lines:,} lines: the reader {reader:.3f} s")
    for title, builds in (
        ("five builds", compare.BUILDS),
        ("Kani and one debug build", compare.BUILDS[:2]),
    ):
        calls = dict.fromkeys(builds, call)
        printing, (texts, _) = best(compare.printed, calls, work / "mir")
        size = sum(map(len, texts.values())) / 1e6
        both = Path(call["folder"]), texts
        reading, _ = best(lambda each: compare.compare(compare.Crate(*each)), both)
        print(f"    {title}: MIR {printing:.2f} s, {size:.1f} MB; ", end="")
        print(f"comparison {reading:.2f} s")


def main():
    crate = Path(sys.argv[1]).resolve()
    folders = compare.local_packages(crate)
    print(f"load average {os.getloadavg()[0]:.0f} on {os.cpu_count()} cores")
    with tempfile.TemporaryDirectory(prefix="kani-mir-") as temporary:
        work = Path(temporary).resolve()
        runs = iter(work / f"run-{i}" for i in range(9))

        def discovery():
            found = compare.recorded(
                crate,
                "kani",
                next(runs),
                lambda each: each["CARGO_MANIFEST_DIR"] in folders,
            )
            return found[compare.KANI]

        seconds, units = best(discovery)
        print(f"Kani's discovery run: {seconds:.2f} s")
        for (_, name, _), call in units.items():
            report(name, call, work)


if __name__ == "__main__":
    main()
