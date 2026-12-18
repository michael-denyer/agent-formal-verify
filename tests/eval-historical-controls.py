# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Controls for the historical observer's command admission."""

import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals/lib"))
import grade
import legacy_observation
import legacy_routes as routes
from transcript import Call
from trial_evidence import completed_historical_calls


class Admission(unittest.TestCase):
    def test_select_installed_helper(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "cwd"
            workspace.mkdir()
            plugin = root / "plugin"
            helper = plugin / "skills/formal-verify/scripts/lean-check.sh"
            helper.parent.mkdir(parents=True)
            helper.write_text("fixture", encoding="utf8")
            args = (
                "../plugin/skills/formal-verify/scripts/lean-check.sh",
                "lean",
                "Model/Example.lean",
            )
            self.assertEqual(
                routes.select_helper(
                    "lean-disjoint-loops", workspace, plugin, "bash", args
                ),
                (helper, ("lean", "Model/Example.lean")),
            )
            (workspace / "lean-check.sh").write_text("forged", encoding="utf8")
            self.assertIsNone(
                routes.select_helper(
                    "lean-disjoint-loops",
                    workspace,
                    plugin,
                    "bash",
                    ("lean-check.sh", *args[1:]),
                )
            )
            self.assertIsNone(
                routes.select_helper(
                    "kani-record-codec", workspace, plugin, "bash", args
                )
            )
            self.assertIsNone(
                routes.select_helper(
                    "lean-disjoint-loops", workspace, plugin, "python3", args
                )
            )

    def test_git_patches_require_the_fixed_history_operation(self):
        scope = "bd70892..HEAD"
        self.assertEqual(
            routes.select_history("tla-mailbox-close", ("log", "--patch", scope)), scope
        )
        self.assertIsNone(
            routes.select_history("lean-disjoint-loops", ("log", "--patch", scope))
        )
        self.assertEqual(
            routes.select_history(
                "tla-mailbox-close", ("log", *routes.HISTORY_FLAGS, "-p", scope)
            ),
            scope,
        )
        for argv in (
            ("show", scope),
            ("log", "-p", scope, "--quiet"),
            ("log", "-p", "HEAD.."),
            ("log", "-p", "bd70892..refs/heads/topic"),
        ):
            self.assertIsNone(routes.select_history("tla-mailbox-close", argv))

    def test_registry_requires_the_exact_case_criterion_and_kind(self):
        allowed = {"name": "checked-a-lean-proof", "kind": "output"}
        self.assertTrue(legacy_observation.supports("lean-disjoint-loops", allowed))
        self.assertFalse(legacy_observation.supports("lean-receive-window", allowed))
        self.assertFalse(
            legacy_observation.supports(
                "lean-disjoint-loops", {**allowed, "kind": "judge"}
            )
        )
        self.assertFalse(
            legacy_observation.supports(
                "lean-disjoint-loops", {**allowed, "name": "fabricated"}
            )
        )

    def test_detached_staging_retains_original_checker_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "input").write_bytes(b"reviewed")
            stage = root / "stage"
            stage.mkdir()
            probe = legacy_observation.HistoricalCommand(
                ("git",), workspace, ("input",), ()
            )
            digests, mounts = legacy_observation.stage_inputs(probe, stage)
            (workspace / "input").write_bytes(b"altered")
            staged, destination = mounts[0]
            self.assertEqual(destination, workspace / "input")
            self.assertEqual(staged.read_bytes(), b"reviewed")
            self.assertNotEqual(probe.snapshot(workspace), digests)

    def test_background_completion_needs_a_unique_read_after_notification(self):
        original = Call(
            kind="shell",
            name="Bash",
            command="bash checker.sh",
            path="",
            skill="",
            output="Started",
            ok=False,
            issued=2,
            answered=None,
            tool_id="run",
            result_count=1,
            invalid_reply=True,
        )
        reader = Call(
            kind="read",
            name="Read",
            command="",
            path="checker.txt",
            skill="",
            output="checker report",
            ok=True,
            issued=5,
            answered=6,
            tool_id="read",
            result_count=1,
        )
        completed = replace(
            original,
            output=reader.output,
            answered=reader.answered,
            background_read=True,
            background_exit=1,
            background_reader=reader.tool_id,
            background_notice=4,
        )
        (result,) = completed_historical_calls(
            SimpleNamespace(calls=(original, reader, completed))
        )
        self.assertFalse(result.invalid_reply)
        self.assertFalse(result.ok)
        self.assertEqual((result.exit_code, result.output), (1, reader.output))
        for calls in (
            (original, replace(reader, issued=3), completed),
            (original, reader, replace(completed, background_read=False)),
            (original, reader, completed, replace(reader, answered=8)),
        ):
            self.assertEqual(
                list(completed_historical_calls(SimpleNamespace(calls=calls))), []
            )

    def test_unobserved_shell_can_establish_edit_but_not_checker_completion(self):
        root = "/fixture"
        edit = Call(
            kind="unobserved_shell",
            name="Bash",
            command="printf value > model.lean",
            path="",
            skill="",
            output="",
            ok=True,
            issued=1,
            answered=2,
            cwd=root,
        )
        run = SimpleNamespace(calls=(edit,), roots=(root,))
        self.assertEqual(grade.recorded_edits(run, ["model.lean"]), [edit])
        self.assertEqual(grade.confirmed_edits(run, ["model.lean"]), [edit])
        self.assertEqual(list(grade.shell_calls(run)), [])

    def test_reject_links_and_parent_segments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "plain").touch()
            (root / "link").symlink_to(root / "plain")
            self.assertEqual(routes.project_path("plain", root, root), root / "plain")
            for path in ("link", "../unrelated", "/tmp/unrelated", "sub/../plain"):
                with self.assertRaises(ValueError):
                    routes.project_path(path, root, root)


if __name__ == "__main__":
    unittest.main()
