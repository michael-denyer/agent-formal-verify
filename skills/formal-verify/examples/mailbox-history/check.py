# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Validate a mailbox capture and run its target-owned mapping."""

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

RECORD = re.compile(
    r"(issued|observed) ([1-9][0-9]{0,9}) (put|take)(?: (-?[0-9]{1,10}))?"
)
COMMIT = re.compile(r"committed ([1-9][0-9]{0,9}) ([1-9][0-9]{0,9})")
WAIT = re.compile(r"waiting ([1-9][0-9]{0,9})")


def capture_records(capture, items):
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
    return lines[1:-1]


def observations(capture, items, concurrent):
    issued = {}
    returned = {}
    committed = {}
    last_issued = {}
    waiting = set()
    for line in capture_records(capture, items):
        if concurrent and (commit := COMMIT.fullmatch(line)):
            sequence, operation_id = map(int, commit.groups())
            if sequence != len(committed) + 1:
                raise ValueError(
                    f"missing or out-of-order commit sequence at {sequence}"
                )
            if operation_id not in issued or operation_id in committed:
                raise ValueError(f"unexpected commit for operation {operation_id}")
            committed[operation_id] = sequence
            continue
        if concurrent and (wait := WAIT.fullmatch(line)):
            operation_id = int(wait[1])
            if operation_id in waiting:
                raise ValueError(f"duplicate wait for operation {operation_id}")
            if issued.get(operation_id) != ("take", None) or operation_id in committed:
                raise ValueError(f"unexpected wait for operation {operation_id}")
            waiting.add(operation_id)
            continue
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
            if concurrent:
                # Each kind belongs to one caller thread in this fixture.
                previous = last_issued.get(kind)
                if previous is not None and previous not in returned:
                    raise ValueError(
                        f"issued {kind} {operation_id} before {kind} {previous} returned"
                    )
                last_issued[kind] = operation_id
            elif len(issued) != len(returned):
                raise ValueError(
                    f"missing observation for issued operation {len(issued)}"
                )
            if operation_id != len(issued) + 1:
                raise ValueError(f"out-of-order issued identifier {operation_id}")
        else:
            if operation_id not in issued or issued[operation_id][0] != kind:
                raise ValueError(
                    f"observation {operation_id} has no matching issued operation"
                )
            if concurrent and operation_id not in committed:
                raise ValueError(f"missing commit order for operation {operation_id}")
            if value is None or not -(2**31) <= value < 2**31:
                raise ValueError(
                    f"observation {operation_id} needs a signed 32-bit value"
                )
            if kind == "put" and value != issued[operation_id][1]:
                raise ValueError(
                    f"observed put argument differs from issued argument for operation {operation_id}"
                )
        records[operation_id] = (kind, value)
    missing = min(issued.keys() - returned.keys(), default=None)
    if missing is not None:
        raise ValueError(f"missing observation for issued operation {missing}")
    if len(issued) != 2 * items:
        raise ValueError("issued operation count does not match the scenario")
    expected = []
    for value in range(1, items + 1):
        put, take = ("put", value), ("take", None)
        expected.extend((take, put) if concurrent else (put, take))
    if list(issued.values()) != expected:
        raise ValueError("issued operations do not match the scenario")
    order = committed if concurrent else issued
    return tuple((operation_id, *returned[operation_id]) for operation_id in order)


def observation_module(events):
    # The minimum C int needs an expression whose positive magnitude fits TLC.
    tuples = ", ".join(
        f'<<"{kind}", {value if value != -(2**31) else "(-2147483647 - 1)"}>>'
        for _, kind, value in events
    )
    return f"---- MODULE MailboxObservations ----\nEXTENDS Integers\nObservations == <<{tuples}>>\n====\n"


def main():
    # Keep diagnostic output from changing the capture verdict on ASCII stdout.
    if sys.stdout:  # None when the caller closed it
        sys.stdout.reconfigure(errors="backslashreplace")  # ty: ignore[missing-union-attribute]  # a script's stdout is a TextIOWrapper
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("adapter", type=Path)
    parser.add_argument("checker", type=Path)
    parser.add_argument("items", type=int)
    parser.add_argument(
        "--concurrent",
        action="store_true",
        help="require each operation's commit sequence",
    )
    args = parser.parse_args()

    try:
        events = observations(args.capture, args.items, args.concurrent)
    except (OSError, ValueError) as error:
        print(f"INVALID CAPTURE {error}")
        return 2

    for number, (operation_id, kind, value) in enumerate(events, 1):
        call = f"put({value})" if kind == "put" else f"take() returned {value}"
        print(f"Operation {number} (id {operation_id}): {call}", flush=True)

    try:
        # Use the same module selection as the installed trace checker, including in a copied example.
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(args.checker.resolve().parent))
        from tla_snapshot import copy_modules

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            copy_modules(args.adapter, work)
            (work / "MailboxObservations.tla").write_text(
                observation_module(events), encoding="ascii"
            )
            command = [
                sys.executable,
                args.checker,
                work / args.adapter.name,
                str(len(events)),
                f"Items={args.items}",
            ]
            return subprocess.run(command, check=False).returncode
    except (ImportError, OSError) as error:
        print(f"INCONCLUSIVE {error}")
        return 4


if __name__ == "__main__":
    sys.exit(main())
