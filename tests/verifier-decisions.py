# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Compare the proved Lean decisions with the Python completion and history helpers."""

import io
import itertools
import json
import re
import runpy
import subprocess
import sys
from collections import Counter
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts")
)
import complete
from tlc_matrix import Reach, Run, Task
from tlc_results import Outcome, RunResult

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/formal-verify/scripts"
PIN = ROOT / "skills/formal-verify/examples/lean-template/lean-toolchain"


def lean_decisions():
    result = subprocess.run(
        [
            "elan",
            "run",
            PIN.read_text().strip(),
            "lean",
            "-DwarningAsError=true",
            "--run",
            str(ROOT / "tests/VerifierDecisions.lean"),
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode:
        raise SystemExit(result.stdout or f"Lean exited {result.returncode}")
    completions, splits = {}, {}
    for line in result.stdout.splitlines():
        rule, *fields = line.split()
        if rule == "completion":
            decision, *stages = fields
            key = tuple(stages)
            assert key not in completions, line
            completions[key] = decision
        else:
            assert rule == "prefix", line
            lo, hi, probe, found_lo, found_hi, miss_lo, miss_hi = map(int, fields)
            decision = (probe, (found_lo, found_hi), (miss_lo, miss_hi))
            assert splits.setdefault((lo, hi), decision) == decision, line
    return completions, splits


def check_completion_decisions(completions):
    count = len(completions)
    for size in range(7):
        for stages in itertools.product(complete.StageStatus, repeat=size):
            expected = completions.pop(tuple(stage.value for stage in stages))
            assert complete.decide_completion(iter(stages)).value == expected, stages
    assert not completions and count == 19531
    print(f"AGREE {count} completion decisions across Lean and Python")


def completion_output(argv):
    with io.TextIOWrapper(io.BytesIO(), encoding="utf-8") as output:
        diagnostics = io.StringIO()
        with (
            patch.object(sys, "argv", argv),
            redirect_stdout(output),
            redirect_stderr(diagnostics),
        ):
            code = complete.main()
        output.seek(0)
        return code, output.read(), diagnostics.getvalue()


def check_stage_combinations():
    stages = (
        ("checker", complete, "check_target"),
        ("reach", complete, "check_reach"),
        ("mutations", complete.mutate, "check"),
        ("replay", complete, "check_replay"),
        ("baseline", complete, "check_baseline"),
        ("contract", complete.contract, "check_record"),
    )
    with TemporaryDirectory() as work, ExitStack() as mocks:
        model = Path(work).resolve() / "Example.tla"
        model.touch()
        arguments = [
            str(model),
            "--reach",
            "Full",
            "--fix",
            "0123456",
            "--baseline",
            "baseline.json",
            "a" * 64,
            "--contract",
            "cases.json",
            "b" * 64,
            "--",
            "probe",
        ]
        stubs = [
            mocks.enter_context(patch.object(owner, method))
            for _, owner, method in stages
        ]
        distribution = Counter()
        status = {0: "pass", 1: "fail", 3: "unavailable"}
        completion = {0: "complete", 1: "incomplete", 3: "unavailable"}
        for values in itertools.product(*([(0, 1, 3)] * 5), (0, 1, 2, 3, 4)):
            *other, caller = values
            expected = 1 if 1 in other or caller else 3 if 3 in other else 0
            expected_stages = dict(
                zip(
                    (name for name, _, _ in stages),
                    (status[value] for value in [*other, int(caller != 0)]),
                )
            )
            for stub, value in zip(stubs, values):
                stub.return_value = value
                stub.reset_mock()

            summary = f"{'COMPLETE' if expected == 0 else 'INCOMPLETE'} {model}"
            code, stdout, stderr = completion_output(["complete.py", *arguments])
            assert code == expected and stdout.splitlines()[-1] == summary, values
            assert not stderr, values

            code, stdout, stderr = completion_output(
                ["complete.py", "--json", *arguments]
            )
            assert code == expected and stderr.splitlines()[-1] == summary, values
            report = json.loads(stdout)
            assert report["status"] == completion[expected], values
            assert {
                key: stage["status"] for key, stage in report["checks"].items()
            } == expected_stages, values
            assert all(stub.call_count == 2 for stub in stubs), values
            distribution[expected] += 1
    assert distribution == {0: 1, 1: 1183, 3: 31}
    print(
        f"PASS {sum(distribution.values())} legacy stage combinations in text and JSON"
    )


def check_prefix_searches(splits):
    report_rejection = runpy.run_path(str(SCRIPTS / "trace-check.py"))[
        "report_rejection"
    ]
    seen_splits = set()

    def trial(length, first_bad, interrupted):
        bounds = 0, length
        probes = []

        def check(prefix):
            nonlocal bounds
            probes.append(prefix)
            task = Task(
                "Trace.tla",
                Path("Trace.tla"),
                Run(str(prefix), ()),
                reach=Reach("TraceConsumed", ""),
            )
            if prefix == 0:
                return RunResult(task, Outcome.WITNESS, transitions=prefix)
            probe, found, missed = splits[bounds]
            seen_splits.add(bounds)
            assert prefix == probe, (
                length,
                first_bad,
                interrupted,
                bounds,
                prefix,
                probe,
            )
            if len(probes) == interrupted:
                return RunResult(
                    task, Outcome.INCOMPLETE, detail="simulated interruption"
                )
            if prefix < first_bad:
                bounds = found
                return RunResult(task, Outcome.WITNESS, transitions=prefix)
            bounds = missed
            return RunResult(task, Outcome.UNREACHED, states=1, search_finished=True)

        with redirect_stdout(io.StringIO()) as out:
            status = report_rejection(check, length, "simulated monotone history")
        lo, hi = bounds
        assert status == 1 and len(probes) <= 8 + (lo == 0), (
            length,
            first_bad,
            interrupted,
            probes,
        )
        assert probes.count(0) == (lo == 0), (length, first_bad, interrupted, probes)
        line = out.getvalue().splitlines()[-1]
        reported = list(map(int, re.findall(r"[0-9]+", line)))
        assert reported == ([hi] if hi == lo + 1 else [lo + 1, hi]), (bounds, line)
        assert 1 <= reported[0] <= first_bad <= reported[-1] <= length, (
            length,
            first_bad,
            interrupted,
            line,
        )
        if length <= 256 and interrupted is None:
            assert reported == [first_bad], (length, first_bad, line)

    count = 0
    for length in [*range(1, 65), 255, 256, 257, 1000]:
        for first_bad in range(1, length + 1):
            for interruption in (None, *range(1, 9)):
                trial(length, first_bad, interruption)
                count += 1
    assert count == 34632 and seen_splits == splits.keys()
    print(f"AGREE {count} history prefix searches with Lean split decisions")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled.")
    completion_table, prefix_splits = lean_decisions()
    check_completion_decisions(completion_table)
    check_stage_combinations()
    check_prefix_searches(prefix_splits)
