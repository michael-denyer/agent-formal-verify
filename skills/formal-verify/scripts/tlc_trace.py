#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Reduce the error trace in a TLC log to what each step changed.

Reads a TLC log (a file argument or stdin), finds the behaviour TLC prints
for an invariant violation, a deadlock or a temporal counter-example, and
prints one block per state: its number and action, then only the variables
whose value differs from the previous state. The first state prints every
variable. A "Back to state" line (a liveness lasso) is printed as is.
Exits 1 when the log holds no trace, and 2 when it cannot be read.

Usage: tlc_trace.py [tlc.log]
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import cast

sys.dont_write_bytecode = True
import runner

START = ("The behavior up to this point is", "constitutes a counter-example")
INITIAL_MARKER = "is violated by the initial state:"
STATE = re.compile(r"^State (\d+): <?(.*?)>?$")
LASSO = re.compile(r"^Back to state (\d+)(?::\s*<?(.*?)>?)?$")
LOCATION = re.compile(r" line \d+, col \d+ to line \d+, col \d+ of module \w+$")
# TLC omits the leading conjunction when the spec has one variable.
VAR = re.compile(r"^(?:/\\ )?(\w+) = (.*)$")


@dataclass(frozen=True)
class VarDiff:
    name: str
    old: str | None
    new: str


@dataclass(frozen=True)
class Step:
    number: int
    action: str
    values: tuple[tuple[str, str], ...]
    changed: tuple[VarDiff, ...]


@dataclass(frozen=True)
class Lasso:
    target: int
    action: str


@dataclass(frozen=True)
class Trace:
    steps: tuple[Step, ...]
    lasso: Lasso | None = None


def _build_step(number, action, values, prev):
    # TLC prints a stuttering step, "State N: Stuttering", with no variables: it repeats the state before it.
    items = tuple((values or prev or {}).items())
    if prev is None:
        diffs = tuple(VarDiff(name, None, val) for name, val in items)
    else:
        diffs = tuple(
            VarDiff(name, prev.get(name), val)
            for name, val in items
            if prev.get(name) != val
        )
    return Step(number, action, items, diffs)


def _parse_initial(lines) -> Trace | None:
    values, var = {}, None
    for line in lines:
        if m := VAR.match(line):
            var = m[1]
            values[var] = m[2]
        elif var and line.startswith(" "):
            values[var] += "\n" + line
        else:
            break
    return (
        Trace((_build_step(1, "Initial predicate", values, None),)) if values else None
    )


@dataclass(frozen=True)
class _State:
    number: int
    action: str
    values: dict[str, str]


def _first_behavior(lines):
    """Return the states of the first behavior and the line that closes its lasso, or None when it has none."""
    # TLC reruns the spec's Print and PrintT calls while it rebuilds a trace and writes their output before the
    # first state or after the blank line that ends a state, so text there is skipped as long as the next header
    # continues the numbering.
    found, current, var = [], None, None
    after_blank = printed = False
    for line in lines:
        header = STATE.match(line)
        if header:
            if printed and int(header[1]) != (current.number if current else 0) + 1:
                break
            if current:
                found.append(current)
            current = _State(int(header[1]), LOCATION.sub("", header[2]), {})
            var = None
            after_blank = printed = False
        elif not printed and current and (assignment := VAR.match(line)):
            var = assignment[1]
            current.values[var] = assignment[2]
        elif not printed and current and var and line.startswith(" "):
            current.values[var] += "\n" + line
        elif not line.strip():
            var, after_blank = None, True
        elif (
            (not current or after_blank)
            and not line.startswith("Error:")
            and not LASSO.match(line)
        ):
            printed = True
        else:
            if current:
                found.append(current)
                if LASSO.match(line):
                    return found, line
            return found, None
    if current:
        found.append(current)
    return found, None


def _trace(found, back):
    """Return the trace of a behavior's states and the line that closes its lasso, or None without states."""
    steps, prev = [], None
    for state in found:
        steps.append(_build_step(state.number, state.action, state.values, prev))
        prev = state.values or prev
    lasso = None
    if back is not None:
        # _first_behavior returns only a line that LASSO matched.
        match = cast(re.Match, LASSO.match(back))
        lasso = Lasso(int(match[1]), LOCATION.sub("", match[2] or ""))
    return Trace(tuple(steps), lasso) if steps else None


def parse(lines) -> Trace | None:
    """Parse the first TLC error trace into a Trace, or return None when absent."""
    stripped = (line.rstrip("\r\n") for line in lines)
    for line in stripped:
        if any(marker in line for marker in START):
            return _trace(*_first_behavior(stripped))
        if INITIAL_MARKER in line:
            return _parse_initial(stripped)
    return None


def reach_witness(lines, invariant, *, keep):
    """Return the transition count and optional trace for this invariant's first violation."""
    lines = iter(lines)
    error = f"Error: Invariant {invariant} is violated"
    for line in lines:
        if line == error + " by the initial state:":
            return 0, _parse_initial(lines) if keep else None
        if line == error + ".":
            # The spec's printed output can come between the violation and the trace marker.
            marker = next((row for row in lines if row.startswith("Error:")), "")
            if START[0] in marker:
                found, back = _first_behavior(lines)
                # A witness is a path from an initial state: numbered from 1, every state printed, and no lasso.
                if (
                    back is None
                    and len(found) >= 2
                    and all(
                        state.number == number and state.values
                        for number, state in enumerate(found, 1)
                    )
                ):
                    return len(found) - 1, _trace(found, None) if keep else None
            break
        if line.startswith("Error:") or any(marker in line for marker in START):
            break
    return None, None


def states(lines):
    """Yield (title, {var: value}) per state of the first error trace."""
    stripped = (line.rstrip("\r\n") for line in lines)
    for line in stripped:
        if INITIAL_MARKER in line:
            return
        if any(marker in line for marker in START):
            found, back = _first_behavior(stripped)
            for state in found:
                yield f"state {state.number}: {state.action}", state.values
            if back is not None:
                yield back, {}
            return


def reduce(lines):
    """Return the printed lines of the first error trace, or None when the log holds no trace."""
    out, prev, found = [], {}, False
    for title, values in states(lines):
        found = True
        out.append(f"--- {title}")
        out += [
            f"    {var} = {value}"
            for var, value in values.items()
            if prev.get(var) != value
        ]
        prev = values or prev
    return "\n".join(out).split("\n") if found else None


def main():
    log, name = (sys.argv[1], sys.argv[1]) if len(sys.argv) > 1 else (0, "stdin")
    try:
        with open(log, encoding="utf-8", errors="replace") as src:
            reduced = reduce(src)
    except OSError as error:
        print(f"FAIL cannot read {name}: {error.strerror}")
        sys.exit(2)
    if reduced is None:
        sys.exit(1)
    print("\n".join(reduced))


if __name__ == "__main__":
    runner.run(main)
