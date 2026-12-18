# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Reject incomplete, ambiguous or wrongly attributed projection evidence."""

import copy
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts")
)
import comparison_tla
from tlc_matrix import Check, Reach, Run, Task
from tlc_results import Outcome, RunResult, Violation
from tlc_trace import Step, Trace

root = Path(__file__).resolve().parents[1]


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.projection = comparison_tla.queue_projection()
        self.rows = json.loads(
            (root / "tests/fixtures/queue-comparison/rows.json").read_text()
        )
        self.data = {"cases": [row["input"] for row in self.rows]}
        self.groups = self.projection.prepare(self.data, self.rows)
        self.module = Path("/example/QueueProjection.tla")
        self.results = []
        for window, rows in self.groups.items():
            task = Task(
                self.module.name,
                self.module,
                Run(f"window={window}", (("Window", str(window)),)),
                (Check("INVARIANT ProjectionOK", "INVARIANT", ("ProjectionOK",)),),
            )
            trace = Trace(
                tuple(
                    Step(
                        i,
                        "Advance",
                        tuple(
                            zip(
                                ("cursor", "next", "consumed"),
                                map(str, (i, *row["input"]["pre"])),
                            )
                        ),
                        (),
                    )
                    for i, row in enumerate(rows, 1)
                )
            )
            self.results.extend(
                [
                    RunResult(
                        task, Outcome.PASS, states=len(rows), search_finished=True
                    ),
                    RunResult(
                        replace(
                            task, checks=(), reach=Reach("LastRow", f"window={window}")
                        ),
                        Outcome.WITNESS,
                        transitions=len(rows) - 1,
                        trace=trace,
                        exit_code=12,
                        trace_finished=True,
                    ),
                ]
            )

    def assess(self, results):
        return comparison_tla.assess(results, self.module, self.groups, self.projection)

    def test_bundled_directory_alias_keeps_the_model_import(self):
        bundled = Path(self.projection.__file__).parent
        with tempfile.TemporaryDirectory() as temporary:
            alias = Path(temporary) / "installed skill"
            alias.symlink_to(bundled, target_is_directory=True)
            imports = self.projection.imports(alias / "QueueProjection.tla")
            self.assertEqual(imports, [alias, bundled.parent / "tla-template"])

    def test_complete(self):
        differences, runs = self.assess(self.results)
        self.assertEqual(differences, [])
        self.assertEqual([run["operations"] for run in runs], [26, 36])

    def test_missing_extra_and_duplicate_results(self):
        for results in (
            self.results[:-1],
            [*self.results, self.results[0]],
            [self.results[0], self.results[1], self.results[0], self.results[1]],
        ):
            with self.subTest(results=results), self.assertRaises(ValueError):
                self.assess(results)

    def test_task_identity(self):
        first = self.results[0]
        for task in [
            replace(first.task, module=Path("/other/QueueProjection.tla")),
            replace(first.task, spec="Other.tla"),
            replace(first.task, checks=()),
            replace(first.task, symmetry="Symmetry"),
            replace(first.task, run=Run("window=1", (("Window", "2"),))),
            replace(first.task, run=Run("other", (("Window", "1"),))),
        ]:
            with self.subTest(task=task), self.assertRaises(ValueError):
                self.assess([replace(first, task=task), *self.results[1:]])

    def test_finished_search_and_exact_state_count(self):
        for changes in (
            {"search_finished": False},
            {"states": 25},
            {"states": 27},
            {"states": 0},
            {"outcome": Outcome.INCOMPLETE},
            {"outcome": Outcome.FAIL, "detail": "timeout"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.assess([replace(self.results[0], **changes), *self.results[1:]])

    def test_exact_reach(self):
        reach = self.results[1]
        for changes in (
            {"exit_code": -15},
            {"trace_finished": False},
            {"outcome": Outcome.UNREACHED},
            {"transitions": 24},
            {"trace": None},
            {"trace": replace(reach.trace, steps=reach.trace.steps[1:])},
            {"task": replace(reach.task, reach=Reach("Other", "window=1"))},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.assess(
                    [self.results[0], replace(reach, **changes), *self.results[2:]]
                )

    def test_failure_requires_named_invariant_and_valid_row(self):
        trace = replace(self.results[1].trace, steps=self.results[1].trace.steps[:3])
        failed = replace(
            self.results[0],
            outcome=Outcome.FAIL,
            search_finished=False,
            violation=Violation("Invariant", "ProjectionOK", False),
            trace=trace,
            exit_code=12,
            trace_finished=True,
        )
        differences, _ = self.assess([failed, *self.results[1:]])
        self.assertEqual(differences[0]["id"], "w1-1-0-claim")
        for changes in (
            {"exit_code": -15},
            {"trace_finished": False},
            {"violation": None},
            {"violation": Violation("Invariant", "Other", False)},
            {"violation": Violation("Property", "ProjectionOK", False)},
            {"trace": None},
            {"trace": replace(trace, steps=trace.steps[1:])},
            {
                "trace": replace(
                    trace,
                    steps=(
                        *trace.steps[:2],
                        replace(
                            trace.steps[2],
                            values=(("cursor", "3"), ("next", "0"), ("consumed", "0")),
                        ),
                    ),
                )
            },
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.assess([replace(failed, **changes), *self.results[1:]])

    def test_data_domain_and_numeric_limits(self):
        for rows in (
            self.rows[:-1],
            self.rows + self.rows[:1],
            list(reversed(self.rows)),
        ):
            with self.subTest(length=len(rows)), self.assertRaises(ValueError):
                self.projection.prepare({"cases": [row["input"] for row in rows]}, rows)
        for field, value in [
            ("outcome", "unknown"),
            ("value", 1),
            ("post", [2147483648, 0]),
            ("post", [True, 0]),
            ("post", ["0 /\\ FALSE", 0]),
        ]:
            rows = copy.deepcopy(self.rows)
            rows[0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.projection.prepare(self.data, rows)


if __name__ == "__main__":
    unittest.main()
