#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check caller guarantees recorded before an implementation or model change."""

import hashlib
import json
import math
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

sys.dont_write_bytecode = True
import processes
import runner

PROBE_TIMEOUT = 30
USAGE = "contract.py record <cases.json> | contract.py check <cases.json> <digest> -- <probe> [args...]"


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def finite_number(text):
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"non-finite number {text!r}")
    return number


def read_object(raw, label):
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_float=finite_number,
            parse_constant=finite_number,
        )
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{label}: {error}") from error
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be a JSON object")
    return value


def render(value):
    # Ignore JSON object key order and distinguish JSON booleans from numbers.
    return json.dumps(value, sort_keys=True)


def load_cases(path):
    raw = path.read_bytes()
    cases = read_object(raw, "contract cases")
    if not cases:
        raise ValueError("contract cases must name at least one case")
    for name, case in cases.items():
        if (
            not name.strip()
            or not isinstance(case, dict)
            or case.keys() != {"input", "expected"}
        ):
            raise ValueError(
                f"case {name!r} needs a nonempty name and exactly 'input' and 'expected' fields"
            )
    return cases, hashlib.sha256(raw).hexdigest()


@contextmanager
def shown_errors():
    """Yield a file for the probe's stderr and then print it: a probe that writes where nobody reads would fail."""
    with tempfile.TemporaryFile() as stream:
        try:
            yield stream
        finally:
            stream.seek(0)
            if text := stream.read().decode("utf-8", errors="replace"):
                processes.report_progress(text.removesuffix("\n"))


def check(cases, command, *, evidence=None):
    evidence = {} if evidence is None else evidence
    inputs = render({name: case["input"] for name, case in cases.items()}).encode(
        "utf-8"
    )

    def inconclusive(message):
        evidence.update(outcome="inconclusive", reason=message)
        print(f"INCONCLUSIVE {message}")
        return 3

    try:
        with shown_errors() as errors:
            probe = processes.run_captured(
                command,
                input=inputs,
                text=False,
                timeout=PROBE_TIMEOUT,
                stderr=errors,
            )
        status, stdout = probe.returncode, probe.stdout
    except subprocess.TimeoutExpired:
        return inconclusive(f"probe timed out after {PROBE_TIMEOUT}s")
    except OSError as error:
        evidence["status"] = "unavailable"
        return inconclusive(f"could not run probe: {error}")
    if status != 0:
        return inconclusive(f"probe exited {status}")

    observed = read_object(stdout, "probe output") if stdout.strip() else {}
    extra = observed.keys() - cases.keys()
    if extra:
        raise ValueError(
            f"probe returned unknown cases: {', '.join(map(repr, sorted(extra)))}"
        )

    missing = [name for name in cases if name not in observed]
    disagreements = [
        name
        for name, case in cases.items()
        if name in observed and render(observed[name]) != render(case["expected"])
    ]
    evidence.update(
        total=len(cases),
        matched=len(cases) - len(missing) - len(disagreements),
        missing=missing,
        contradictions=disagreements,
        outcome="contradiction"
        if disagreements
        else "missing"
        if missing
        else "matched",
    )
    if disagreements or missing:
        evidence["reason"] = "recorded cases disagreed with the probe or were missing"
    if disagreements:
        print(f"CONTRADICTION {len(disagreements)}/{len(cases)} cases differed")
        for name in disagreements:
            print(
                f"  {name!r}: expected {render(cases[name]['expected'])}, observed {render(observed[name])}"
            )
        if missing:
            print(f"  missing observations: {', '.join(map(repr, missing))}")
        return 1
    if missing:
        print(f"MISSING observations for {', '.join(map(repr, missing))}")
        return 4
    print(f"PASS {len(cases)}/{len(cases)} recorded cases matched")
    return 0


def main():
    args = sys.argv[1:]
    if args == ["--help"]:
        print(f"Usage: {USAGE}")
        return 0
    record = len(args) == 2 and args[0] == "record"
    compare = len(args) >= 5 and args[0] == "check" and args[3] == "--"
    if not (record or compare):
        print(f"INVALID usage: {USAGE}")
        return 2
    return check_record(args[1], args[2] if compare else None, args[4:])


def check_record(path, expected, probe, *, evidence=None):
    """Load the recorded case file, validate its digest and run the reviewed probe."""
    evidence = {} if evidence is None else evidence
    try:
        cases, digest = load_cases(Path(path))
        if expected is None:
            print(f"RECORDED {digest}")
            return 0
        if not re.fullmatch("[0-9a-f]{64}", expected):
            raise ValueError("check needs the 64-digit digest printed by record")
        if digest != expected:
            raise ValueError(
                f"contract file changed since record: expected digest {expected}, got {digest}"
            )
        return check(cases, probe, evidence=evidence)
    except FileNotFoundError:
        message = f"contract file {path!r}"
        evidence.update(outcome="missing", reason=f"missing {message}")
        print(f"MISSING {message}")
        return 4
    except (OSError, TypeError, ValueError, RecursionError) as error:
        evidence.update(outcome="invalid", reason=str(error))
        print(f"INVALID {error}")
        return 2


if __name__ == "__main__":
    runner.run(main, inconclusive=3)
