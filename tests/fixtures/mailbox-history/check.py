# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Validate the sequential mailbox capture and run its target-owned mapping."""
import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

RECORD = re.compile(r"(issued|observed) ([1-9][0-9]{0,9}) (put|take)(?: (-?[0-9]{1,10}))?")


def observations(capture, items):
    if not 1 <= items <= 2**31 - 1:
        raise ValueError("run Items must be a positive signed 32-bit integer")
    transcript = capture.read_text(encoding="ascii")
    if not transcript.endswith("\n"):
        raise ValueError("capture ends with an incomplete record")
    lines = transcript.split("\n")[:-1]
    if not lines or lines[0] != f"items {items}":
        raise ValueError(f"recorded Items does not match run Items={items}")
    if lines[-1] != f"done {2 * items}":
        raise ValueError("capture has no matching completion record")

    issued = {}
    returned = {}
    pending = None
    for line in lines[1:-1]:
        match = RECORD.fullmatch(line)
        if not match:
            raise ValueError(f"malformed record {line!r}")
        record, number, kind, raw = match.groups()
        operation_id = int(number)
        value = int(raw) if raw is not None else None
        records = issued if record == "issued" else returned
        if operation_id in records:
            raise ValueError(f"duplicate {record} identifier {operation_id}")
        if record == "issued":
            if pending is not None:
                raise ValueError(f"missing observation for issued operation {pending}")
            if operation_id != len(issued) + 1:
                raise ValueError(f"out-of-order issued identifier {operation_id}")
            pending = operation_id
        else:
            if operation_id != pending or issued[operation_id][0] != kind:
                raise ValueError(f"observation {operation_id} has no matching issued operation")
            if value is None or not -(2**31) <= value < 2**31:
                raise ValueError(f"observation {operation_id} needs a signed 32-bit value")
            if kind == "put" and value != issued[operation_id][1]:
                raise ValueError(f"observed put argument differs from issued argument for operation {operation_id}")
            pending = None
        records[operation_id] = (kind, value)
    if pending is not None:
        raise ValueError(f"missing observation for issued operation {pending}")
    if len(issued) != 2 * items:
        raise ValueError("issued operation count does not match the scenario")
    expected = [op for value in range(1, items + 1) for op in (("put", value), ("take", None))]
    if list(issued.values()) != expected:
        raise ValueError("issued operations do not match the scenario")
    return tuple(returned.values())


def observation_module(events):
    # The minimum C int needs an expression whose positive magnitude fits TLC.
    tuples = ", ".join(
        f'<<"{kind}", {value if value != -(2**31) else "(-2147483647 - 1)"}>>'
        for kind, value in events
    )
    return f"---- MODULE MailboxObservations ----\nEXTENDS Integers\nObservations == <<{tuples}>>\n====\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("adapter", type=Path)
    parser.add_argument("checker", type=Path)
    parser.add_argument("items", type=int)
    args = parser.parse_args()

    try:
        events = observations(args.capture, args.items)
    except (OSError, ValueError) as error:
        print(f"INVALID CAPTURE {error}")
        return 2

    for number, (kind, value) in enumerate(events, 1):
        call = f"put({value})" if kind == "put" else f"take() returned {value}"
        print(f"Operation {number} (id {number}): {call}", flush=True)

    try:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            for module in args.adapter.parent.glob("*.tla"):
                shutil.copyfile(module, work / module.name)
            (work / "MailboxObservations.tla").write_text(observation_module(events), encoding="ascii")
            command = [sys.executable, args.checker, work / args.adapter.name, str(len(events)), f"Items={args.items}"]
            return subprocess.run(command, check=False).returncode
    except OSError as error:
        print(f"INCONCLUSIVE {error}")
        return 4


if __name__ == "__main__":
    sys.exit(main())
