# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Keep comparison inputs bound until the requested third stage finishes."""

import argparse
import hashlib
import importlib.util
import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts")
)
import comparison_tla

scripts = Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts"
spec = importlib.util.spec_from_file_location(
    "compare_steps", scripts / "compare-steps.py"
)
compare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compare)


class FreshnessTests(unittest.TestCase):
    def test_changes_during_third_stage_invalidate_both_claims(self):
        for change in (
            "source",
            "case",
            "case-delete",
            "source-delete",
            "file-alias",
            "driver-alias",
            "root-alias",
            "case-alias",
        ):
            with self.subTest(change=change):
                self.exercise(change)

    def exercise(self, change=None, missing=False, early=False, differs=False):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for name in ("code", "model"):
                (root / name).mkdir()
                (root / name / "driver.py").write_text("# trusted test driver\n")
                (root / name / "lib.rs").write_text("// original source\n")
                (root / f"{name}-root").symlink_to(
                    root / name, target_is_directory=True
                )
            queue = root / "examples/queue-comparison"
            queue.mkdir(parents=True)
            for name in ("projection.py", "QueueProjection.tla"):
                (queue / name).write_bytes(
                    (scripts.parent / "examples/queue-comparison" / name).read_bytes()
                )
            target = root / "examples/tla-template"
            target.mkdir()
            model = target / "BoundedQueue.tla"
            model.write_text("original" if change != "tla-repair" else "broken")
            cases = root / "cases.json"
            data = {
                "version": 1,
                "widths": {"input": 16, "output": 64},
                "constants": {},
                "settings": {"code": {}, "model": {}},
                "sources": {
                    side: {
                        "root": str(root / f"{side}-root"),
                        "files": ["driver.py", "lib.rs"],
                    }
                    for side in ("code", "model")
                },
                "cases": [
                    {"id": "one", "operation": "claim", "pre": [0, 0], "arguments": [1]}
                ],
            }
            cases.write_text(json.dumps(data))
            args = argparse.Namespace(
                cases=str(cases),
                code=str(root / "code-root/driver.py"),
                model=str(root / "model-root/driver.py"),
                timeout=1,
                tla=str(queue / "QueueProjection.tla"),
            )

            def driver(command, request, work, timeout):
                if early and request["side"] == "code":
                    third(None, None, None, {"status": "inconclusive"})
                return subprocess.CompletedProcess(
                    command,
                    0,
                    json.dumps(
                        {
                            "settings": data["settings"],
                            "tools": {"test": "1"},
                            "imports": [],
                            "results": [
                                {
                                    "input": data["cases"][0],
                                    "outcome": "accepted",
                                    "value": None,
                                    "post": [
                                        int(not differs or request["side"] == "code"),
                                        0,
                                    ],
                                }
                            ],
                        }
                    ).encode(),
                    b"",
                )

            def third(module, inputs, rows, report, *, initial=None):
                self.assertEqual(report["status"], "inconclusive")
                if change in ("tla-break", "tla-repair"):
                    model.write_text("broken" if change == "tla-break" else "original")
                elif change == "tla-extra":
                    (model.parent / "Added.tla").write_text("new module")
                elif change in ("tla-entry-alias", "tla-helper-alias"):
                    path = queue / (
                        "projection.py"
                        if change == "tla-helper-alias"
                        else "QueueProjection.tla"
                    )
                    moved = root / "moved"
                    path.rename(moved)
                    path.symlink_to(moved)
                elif change == "source":
                    (root / "code/lib.rs").write_text("// changed source\n")
                elif change == "case":
                    cases.write_text(json.dumps({**data, "cases": []}))
                elif change == "case-delete":
                    cases.unlink()
                elif change == "source-delete":
                    (root / "code/lib.rs").unlink()
                elif change == "root-alias":
                    (root / "alternate").mkdir()
                    (root / "code-root").unlink()
                    (root / "code-root").symlink_to(
                        root / "alternate", target_is_directory=True
                    )
                elif change in ("file-alias", "driver-alias", "case-alias"):
                    target = {
                        "file-alias": root / "code/lib.rs",
                        "driver-alias": root / "code/driver.py",
                        "case-alias": cases,
                    }[change]
                    moved = root / "retargeted"
                    target.rename(moved)
                    target.symlink_to(moved)
                report.update(status="agree", count=62, runs=["stale evidence"])
                return 0

            report = {"status": "inconclusive"}
            with (
                patch.object(compare, "run_driver", side_effect=driver),
                patch.object(
                    comparison_tla, "__file__", str(root / "scripts/comparison_tla.py")
                ),
            ):
                if missing:
                    with patch.object(
                        comparison_tla,
                        "queue_projection",
                        side_effect=FileNotFoundError("projection.py"),
                    ):
                        self.assertEqual(compare.compare(args, report), 3)
                    self.assertEqual(report["status"], "inconclusive")
                    self.assertEqual(report["tla"]["status"], "inconclusive")
                    self.assertEqual(report["two_way"]["status"], "agree")
                else:
                    with patch.object(
                        comparison_tla, "compare", side_effect=third
                    ) as third_stage:
                        if change and change.startswith("tla-"):
                            self.assertEqual(
                                compare.compare(args, report), 1 if differs else 4
                            )
                            self.assertEqual(
                                report["two_way"]["status"],
                                "different" if differs else "agree",
                            )
                            self.assertEqual(
                                report["tla"]["status"],
                                "not_run" if differs else "inconclusive",
                            )
                            self.assertNotIn("runs", report["tla"])
                            if early:
                                third_stage.assert_not_called()
                        elif change:
                            with self.assertRaises(RuntimeError):
                                compare.compare(args, report)
                            for section in (report, report["two_way"], report["tla"]):
                                self.assertEqual(section["status"], "inconclusive")
                            self.assertNotIn("runs", report["tla"])
                            self.assertNotIn("differences", report)
                        else:
                            self.assertEqual(compare.compare(args, report), 0)
                            self.assertEqual(report["two_way"]["status"], "agree")
                            self.assertEqual(report["tla"]["status"], "agree")

    def test_tla_drift_before_and_during_third_stage(self):
        for early in (True, False):
            for change in (
                "tla-break",
                "tla-repair",
                "tla-extra",
                "tla-entry-alias",
                "tla-helper-alias",
            ):
                with self.subTest(early=early, change=change):
                    self.exercise(change, early=early)

    def test_complete_two_way_disagreement_skips_changed_tla(self):
        self.exercise("tla-break", early=True, differs=True)

    def test_unchanged_inputs_preserve_agreement(self):
        self.exercise()

    def test_missing_mapping_preserves_only_two_way_agreement(self):
        self.exercise(missing=True)

    def test_mapping_ignores_same_size_same_time_bytecode(self):
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary)
            directory = skill / "examples/queue-comparison"
            directory.mkdir(parents=True)
            helper = directory / "projection.py"
            source = (
                scripts.parent / "examples/queue-comparison/projection.py"
            ).read_text()
            original_return = "return rows[len(trace.steps) - 1]['input']['id']"
            self.assertIn(original_return, source)
            helper.write_text(
                source.replace(
                    original_return, "return None".ljust(len(original_return))
                )
            )
            stat = helper.stat()
            cache = Path(py_compile.compile(str(helper), doraise=True))
            helper.write_text(source)
            os.utime(helper, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(helper.stat().st_size, stat.st_size)
            before = cache.read_bytes()
            with patch.object(
                comparison_tla, "__file__", str(skill / "scripts/comparison_tla.py")
            ):
                loaded = comparison_tla.queue_projection()
            trace = SimpleNamespace(
                lasso=False,
                steps=[
                    SimpleNamespace(
                        number=1,
                        values=[("cursor", "1"), ("next", "0"), ("consumed", "0")],
                    )
                ],
            )
            row = {"input": {"id": "first", "pre": [0, 0]}}
            self.assertEqual(loaded.trace_rows(trace, [row], complete=True), "first")
            self.assertEqual(
                loaded.source_sha256, hashlib.sha256(helper.read_bytes()).hexdigest()
            )
            self.assertEqual(cache.read_bytes(), before)

    def test_parent_local_imports_ignore_stale_bytecode(self):
        with tempfile.TemporaryDirectory() as temporary:
            installed = Path(temporary) / "scripts"
            shutil.copytree(
                scripts, installed, ignore=shutil.ignore_patterns("__pycache__")
            )
            helper = installed / "comparison_tla.py"
            current = helper.read_text() + "\nCACHE_MARKER = 0\n"
            helper.write_text(current.replace("CACHE_MARKER = 0", "CACHE_MARKER = 1"))
            stat = helper.stat()
            with patch.object(sys, "pycache_prefix", None):
                py_compile.compile(str(helper), doraise=True)
            helper.write_text(current)
            os.utime(helper, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(helper.stat().st_size, stat.st_size)
            setup = f"import sys; sys.path.insert(0, {str(installed)!r}); "
            inspect = "import comparison_tla; print(comparison_tla.CACHE_MARKER)"
            for boot, expected in [
                ("", "1"),
                (
                    f"import runpy; runpy.run_path({str(installed / 'compare-steps.py')!r}); ",
                    "0",
                ),
            ]:
                result = subprocess.run(
                    [sys.executable, "-B", "-c", setup + boot + inspect],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(result.stdout.strip(), expected)

    def test_installed_adapter_must_match_independent_pin(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            queue = root / "examples/queue-comparison"
            queue.mkdir(parents=True)
            for name in ("projection.py", "QueueProjection.tla"):
                (queue / name).write_bytes(
                    (scripts.parent / "examples/queue-comparison" / name).read_bytes()
                )
            (root / "examples/tla-template").mkdir()
            adapter = queue / "QueueProjection.tla"
            adapter.write_text(
                adapter.read_text().replace("row == Rows[cursor]", "row == Rows[1]")
            )
            with (
                patch.object(
                    comparison_tla, "__file__", str(root / "scripts/comparison_tla.py")
                ),
                self.assertRaisesRegex(ValueError, "trusted adapter"),
            ):
                comparison_tla.snapshot_inputs(str(adapter))

    def test_module_collisions_and_reserved_variants_stop_before_engine(self):
        rows = json.loads(
            (
                scripts.parents[2] / "tests/fixtures/queue-comparison/rows.json"
            ).read_text()
        )
        projection = comparison_tla.queue_projection()
        adapter = (
            Path(projection.__file__).with_name("QueueProjection.tla").read_bytes()
        )
        for name in (
            "boundedqueue.tla",
            "BoundedQueue.TLA",
            "queuevectors.tla",
            "QueueVectors.TLA",
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                first, second = root / "first", root / "second"
                first.mkdir()
                second.mkdir()
                entry = first / "QueueProjection.tla"
                entry.write_bytes(adapter)
                (first / "BoundedQueue.tla").write_text("original")
                (second / name).write_text("colliding or reserved")
                projection.imports = lambda module, directories=(first, second): (
                    directories
                )
                report = {}
                with (
                    patch.object(
                        comparison_tla, "queue_projection", return_value=projection
                    ),
                    patch.object(comparison_tla.tlc, "check_matrix") as run,
                ):
                    status = comparison_tla.compare(
                        str(entry), {"cases": [r["input"] for r in rows]}, rows, report
                    )
                    self.assertEqual(status, 4, report)
                    self.assertEqual(report["status"], "inconclusive")
                    run.assert_not_called()

    def test_explicit_empty_entry_is_invalid_input(self):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(scripts / "compare-steps.py"),
                "absent.json",
                "--code",
                "a.py",
                "--model",
                "b.py",
                "--tla",
                "",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "inconclusive")
        self.assertIn("nonempty entry", report["reason"])

    def test_optional_checker_failures_keep_json_and_the_two_way_verdict(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skill"
            installed = skill / "scripts"
            shutil.copytree(
                scripts, installed, ignore=shutil.ignore_patterns("__pycache__")
            )
            queue = skill / "examples/queue-comparison"
            queue.mkdir(parents=True)
            for name in ("projection.py", "QueueProjection.tla"):
                shutil.copyfile(
                    scripts.parent / "examples/queue-comparison" / name, queue / name
                )
            target = skill / "examples/tla-template"
            target.mkdir()
            shutil.copyfile(
                scripts.parent / "examples/tla-template/BoundedQueue.tla",
                target / "BoundedQueue.tla",
            )
            cases = root / "cases.json"
            driver = """def run(data, side):
    return {'settings': data['settings'], 'tools': {'test': '1'},
            'results': [{'input': case, 'outcome': 'accepted', 'value': None, 'post': [1, 0]} for case in data['cases']]}
"""
            for name in ("code.py", "model.py"):
                (root / name).write_text(driver)
            cases.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "widths": {"input": 16, "output": 64},
                        "constants": {},
                        "settings": {"code": {}, "model": {}},
                        "sources": {
                            side: {"root": str(root), "files": [side + ".py"]}
                            for side in ("code", "model")
                        },
                        "cases": [
                            {
                                "id": "one",
                                "operation": "claim",
                                "pre": [0, 0],
                                "arguments": [1],
                            }
                        ],
                    }
                )
            )
            checker = installed / "comparison_tla.py"
            before_compare = checker.read_text().split("\ndef compare(", 1)[0]
            without_difference = '\ndef compare(module, data, rows, report, **kwargs):\n    report["status"] = "different"\n    return 1\n'
            projection = queue / "projection.py"
            without_trace_return = projection.read_text().split(
                "    return rows[len(trace.steps)", 1
            )[0]
            command = [
                sys.executable,
                "-B",
                installed / "compare-steps.py",
                cases,
                "--code",
                root / "code.py",
                "--model",
                root / "model.py",
                "--tla",
                queue / "QueueProjection.tla",
                "--json",
            ]
            for path, source, reason in (
                (installed / "comparison_tla.py", "def broken(", "comparison_tla.py"),
                (
                    projection,
                    "# truncated",
                    "projection helper differs from the trusted source",
                ),
                (
                    projection,
                    without_trace_return,
                    "projection helper differs from the trusted source",
                ),
                (
                    checker,
                    "# valid but incomplete",
                    "TLA comparison helper is incomplete",
                ),
                (checker, before_compare, "TLA comparison helper is incomplete"),
                (
                    checker,
                    before_compare + "\ndef compare(*args, **kwargs): pass\n",
                    "returned no complete verdict",
                ),
                (
                    checker,
                    before_compare + without_difference,
                    "did not attribute its discrepancy",
                ),
            ):
                with self.subTest(path=path):
                    original = path.read_bytes()
                    try:
                        path.write_text(source)
                        result = subprocess.run(
                            command,
                            capture_output=True,
                            text=True,
                            timeout=30,
                            check=False,
                        )
                        self.assertEqual(
                            result.returncode, 4, result.stderr + result.stdout
                        )
                        report = json.loads(result.stdout)
                        self.assertEqual(report["status"], "inconclusive", report)
                        self.assertEqual(report["two_way"]["status"], "agree", report)
                        self.assertIn(reason, report["tla"]["reason"])
                    finally:
                        path.write_bytes(original)
            backup = root / "second-installation"
            backup.mkdir()
            for missing, reason in (
                (checker, "installed TLA comparison helper is missing"),
                (installed / "tlc_tasks.py", "No module named 'tlc_tasks'"),
            ):
                with self.subTest(missing=missing):
                    replacement = backup / missing.name
                    missing.rename(replacement)
                    try:
                        result = subprocess.run(
                            command,
                            capture_output=True,
                            text=True,
                            timeout=30,
                            check=False,
                            env={**os.environ, "PYTHONPATH": str(backup)},
                        )
                        self.assertEqual(
                            result.returncode, 3, result.stderr + result.stdout
                        )
                        report = json.loads(result.stdout)
                        self.assertEqual(report["status"], "inconclusive", report)
                        self.assertEqual(report["two_way"]["status"], "agree", report)
                        self.assertIn(reason, report["tla"]["reason"])
                    finally:
                        replacement.rename(missing)


if __name__ == "__main__":
    unittest.main()
