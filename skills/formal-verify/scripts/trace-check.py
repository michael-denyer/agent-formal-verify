#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check whether an adapter admits a complete, validated history.

The target owns capture validation, observation data and the adapter. Place its
TLA+ modules beside the adapter. The adapter exports Spec and TraceConsumed,
binds TraceLength, and consumes at most TraceLength events from the same history.
The cutoff must leave initial states and earlier transitions intact. At
TraceLength = 0, TraceConsumed must hold in an initial state. Pass the length
of the full history after validation.

Exits 0 on MATCH, 1 on MISMATCH, 2 on a usage error, 3 when the engine is
unavailable and 4 on any other INCONCLUSIVE result.
"""

import argparse
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
import runner
import storage
import tlc_matrix
from tla_snapshot import copy_modules
from tlc_engines import engine
from tlc_results import Outcome
from tlc_tasks import run_task

PREFIX_CHECK_LIMIT = 8
INCONCLUSIVE = 4


class InvalidWitness(ValueError):
    """The adapter's reported witness violates the history transition contract."""


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "adapter", type=Path, help="TLA+ adapter for the validated history"
    )
    parser.add_argument(
        "count", type=int, help="number of operations in the validated history"
    )
    parser.add_argument(
        "constants",
        nargs="*",
        metavar="Name=Value",
        help="the capture's model bindings",
    )
    args = parser.parse_args()
    if args.adapter.suffix != ".tla" or tlc_matrix.operator_problem(args.adapter.stem):
        parser.error("adapter must be a .tla file with a TLA+ module name")
    if not 1 <= args.count <= tlc_matrix.CFG_INT_MAX:
        parser.error(f"count must be between 1 and {tlc_matrix.CFG_INT_MAX}")
    bindings = {}
    for raw in args.constants:
        if not raw.isprintable():
            parser.error(
                f"constant {raw!r} contains a control character or non-printable whitespace"
            )
        name, _, value = raw.partition("=")
        if problem := tlc_matrix.name_problem(name) or tlc_matrix.value_problem(value):
            parser.error(f"constant {raw!r} {problem}")
        if name == "TraceLength" or name in bindings:
            parser.error(f"constant {name} is reserved or repeated")
        bindings[name] = value
    return args.adapter, args.count, tuple(bindings.items())


def diagnostic(result):
    print(result.detail, *result.lines, sep="\n")


def report_rejection(check, count, label):
    # An exhaustive rejection of the full history is already known. A witness
    # for an earlier prefix makes every shorter prefix reachable too.
    possible, rejected = 0, count
    for _ in range(PREFIX_CHECK_LIMIT):
        if rejected - possible <= 1:
            break
        prefix = (possible + rejected) // 2
        try:
            result = check(prefix)
        except (OSError, runner.Unavailable) as error:
            print(f"Prefix {prefix} could not be checked. {error}")
            break
        if result.outcome is Outcome.WITNESS:
            possible = prefix
        elif result.outcome is Outcome.UNREACHED:
            rejected = prefix
        else:
            print(f"Prefix {prefix} could not be checked.")
            diagnostic(result)
            break
    if possible == 0:
        # No successful nonempty prefix has established that the model can start.
        empty = check(0)
        if empty.outcome is not Outcome.WITNESS:
            print(f"INCONCLUSIVE {label}")
            if empty.outcome is Outcome.UNREACHED or empty.states == 0:
                print("The adapter has no model witness for the empty prefix.")
            else:
                print("Could not check the empty prefix.")
                diagnostic(empty)
            return INCONCLUSIVE
    print(f"MISMATCH {label}")
    if rejected - possible == 1:
        print(f"First incompatible operation: {rejected}")
    else:
        print(
            f"First incompatible operation is between {possible + 1} and {rejected}; diagnostic search incomplete"
        )
    return 1


def main():
    # An engine log stdout cannot encode would otherwise raise, and a traceback exits 1, the MISMATCH status.
    sys.stdout.reconfigure(errors="backslashreplace")  # ty: ignore[missing-union-attribute]  # a script's stdout is a TextIOWrapper
    adapter, count, bindings = arguments()
    label = f"{adapter.stem} operations={count}"
    try:
        if not adapter.is_file():
            print(f"INCONCLUSIVE {label}\nAdapter does not exist: {adapter}")
            return INCONCLUSIVE
        checker = engine()
        print(f"ENGINE {checker.label}", flush=True)
        with tempfile.TemporaryDirectory(dir=storage.ensure_temp_root()) as scratch:
            work = Path(scratch)
            snapshot = work / "snapshot"
            snapshot.mkdir()
            # Freeze the adapter, model and observations across the full and prefix runs.
            copy_modules(adapter, snapshot)

            def check(length):
                run = tlc_matrix.Run(
                    f"operations={length}", (*bindings, ("TraceLength", str(length)))
                )
                task = tlc_matrix.Task(
                    adapter.name,
                    snapshot / adapter.name,
                    run,
                    reach=tlc_matrix.Reach("TraceConsumed", ""),
                )
                result = run_task(checker, task, work)
                if result.outcome is Outcome.WITNESS:
                    transitions = result.transitions
                    if transitions is None:
                        raise InvalidWitness(
                            f"Missing transition count for a witness of prefix length {length}."
                        )
                    steps = f"{transitions} transition{'s' if transitions != 1 else ''}"
                    if length == 0 and transitions:
                        raise InvalidWitness(
                            f"The empty prefix needs an initial-state witness. It was reached after {steps}."
                        )
                    if transitions < length:
                        operations = f"{length} operation{'s' if length != 1 else ''}"
                        raise InvalidWitness(
                            f"Witness for {operations} has only {steps}."
                        )
                return result

            result = check(count)
            if result.outcome is Outcome.WITNESS:
                print(f"MATCH {label} ({result.detail})")
                return 0
            if result.outcome is Outcome.UNREACHED:
                return report_rejection(check, count, label)
            print(f"INCONCLUSIVE {label}")
            diagnostic(result)
    except runner.Unavailable as error:
        print(f"INCONCLUSIVE {label}\n{error}")
        return 3
    except (InvalidWitness, OSError, storage.TempDirError) as error:
        print(f"INCONCLUSIVE {label}\n{error}")
    return INCONCLUSIVE


if __name__ == "__main__":
    runner.run(main)
