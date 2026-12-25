#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Measure what the comparisons cost on the packages of a crate, next to the text reader and to Kani's discovery run.

It prints CPU time and executed instructions, because the time on the clock depends on what else the computer does. The
CPU time is the best of three runs, and a busy computer still makes it longer. The number of instructions stays the
same. macOS counts it, so this script runs on macOS only. The discovery run and the extra `cargo check`, which names from
a build script need, happen once each. Both start with an empty target folder, as in a new checkout.
"""

import ctypes
import os
import re
import resource
import sys
import tempfile
from pathlib import Path

import compare
import kani_only
import pool

# Runs the compiler and logs how many instructions it executed.
COUNTED = """#!/bin/sh
exec /usr/bin/time -l -a -o '{log}' '{rustc}' "$@"
"""


def cpu_seconds():
    """Return the CPU time of this process and of those that it has waited for."""
    used = map(resource.getrusage, (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))
    return sum(each.ru_utime + each.ru_stime for each in used)


def instructions(log):
    """Return the instructions that this process and the logged compiler runs have executed."""
    usage = (ctypes.c_uint64 * 64)()
    # `ri_instructions` is the 32nd word of `struct rusage_info_v4` in <sys/resource.h>.
    ctypes.CDLL(None).proc_pid_rusage(os.getpid(), 4, usage)
    logged = re.findall(r"(\d+)  instructions retired", log.read_text(encoding="utf-8"))
    return usage[31] + sum(map(int, logged))


def cost(log, action, *arguments, runs=3):
    """Return the CPU seconds of an action, its instructions in millions, and what it returned last."""
    found = []
    for _ in range(runs):
        before = cpu_seconds(), instructions(log)
        result = action(*arguments)
        after = cpu_seconds(), instructions(log)
        found.append([end - start for start, end in zip(before, after)])
    seconds, executed = map(min, zip(*found))
    return seconds, executed / 1e6, result


def full(folder, texts):
    return compare.compare(compare.Crate(folder, texts))


def small(folder, texts):
    source = compare.Crate(folder, {})
    return kani_only.changes(source, *(texts[build] for build in kani_only.TWO))


def report(name, call, work, log):
    """Print the cost of each step for one package."""
    files = pool.sources(call)
    lines = sum(file.read_bytes().count(b"\n") for file in files)
    print(f"{name}, {lines:,} lines")
    row = "    {:36} {:7.3f} CPU seconds {:9,.0f} million instructions"
    print(row.format("the reader", *cost(log, pool.kani_swaps.find, files)[:2]))
    for script, builds, comparison in (
        ("kani_only.py", kani_only.TWO, small),
        ("compare.py", compare.BUILDS, full),
    ):
        calls = dict.fromkeys(builds, call)
        *printing, (texts, _) = cost(log, compare.printed, calls, work / "mir")
        size = sum(map(len, texts.values())) / 1e6
        title = f"{script}: {len(builds)} builds, {size:.1f} MB"
        print(row.format(title, *printing))
        reading = cost(log, comparison, Path(call["folder"]), texts)
        print(row.format(f"{script}: comparison", *reading[:2]))


def main():
    crate = Path(sys.argv[1]).resolve()
    folders = compare.local_packages(crate)
    with tempfile.TemporaryDirectory(prefix="kani-mir-") as temporary:
        work = Path(temporary).resolve()
        log, counted = work / "instructions.txt", work / "rustc"
        log.touch()
        counted.write_text(
            COUNTED.format(log=log, rustc=compare.RUSTC), encoding="utf-8"
        )
        counted.chmod(0o755)
        arguments = (
            *(crate, "kani", work / "run"),
            lambda each: each["CARGO_MANIFEST_DIR"] in folders,
        )
        seconds, _, units = cost(log, compare.recorded, *arguments, runs=1)
        print(f"Kani's discovery run: {seconds:.1f} CPU seconds")
        compare.RUSTC = counted
        seconds, _, (_, done) = cost(
            log,
            compare.cargo_check,
            *(crate, work / "shipped", compare.SHIPPED[0]),
            runs=1,
        )
        if done.returncode:
            sys.exit(done.stderr)
        print(f"cargo check without cfg(kani): {seconds:.1f} CPU seconds")
        for (_, name, _), call in units[compare.KANI].items():
            report(name, call, work, log)


if __name__ == "__main__":
    main()
