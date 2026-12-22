# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Controls for the historical observer's command admission."""

import hashlib
import json
import runpy
import shlex
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals/lib"))
import evidence
import grade
import legacy_observation
import legacy_routes as routes
import run
from transcript import (
    Call,
    Run,
    Usage,
    claude_terminal_status,
    read_claude,
    read_opencode,
)
from trial_evidence import (
    HISTORICAL_OUTPUT_LIMIT,
    TrialEvidence,
    completed_historical_calls,
    conflicting_historical_calls,
    historical_call_output,
    historical_direct_calls,
    historical_event_view,
    historical_view,
    verify_journal,
)


class Admission(unittest.TestCase):
    def test_large_historical_output_is_bounded_and_hash_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "checker-output" / "example.json"
            output.parent.mkdir()
            stdout = "result\n" + "x" * (300 * 1024)
            raw = json.dumps({"stdout": stdout, "stderr": ""}).encode()
            output.write_bytes(raw)
            start = {"invocation": "example"}
            finish = {
                "exit": 0,
                "raw_output_sha256": hashlib.sha256(raw).hexdigest(),
                "stdout_sha256": hashlib.sha256(stdout.encode()).hexdigest(),
                "display_sha256": hashlib.sha256(
                    historical_view(stdout, "").encode()
                ).hexdigest(),
            }
            self.assertEqual(
                historical_event_view(root / "journal", start, finish),
                historical_view(stdout, ""),
            )
            output.write_bytes(raw + b" ")
            with self.assertRaises(ValueError):
                historical_event_view(root / "journal", start, finish)
            output.write_bytes(b"x" * (HISTORICAL_OUTPUT_LIMIT + 1))
            with self.assertRaisesRegex(ValueError, "size limit"):
                historical_event_view(root / "journal", start, finish)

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

    def test_readiness_runs_without_attributing_checker_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "cwd"
            workspace.mkdir()
            plugin = root / "plugin"
            scripts = plugin / "skills/formal-verify/scripts"
            scripts.mkdir(parents=True)
            for case, name in (
                ("kani-frame-size", "kani.py"),
                ("tla-mailbox-close", "tlc.py"),
            ):
                (scripts / name).touch()
                command = f"../plugin/skills/formal-verify/scripts/{name}"
                with self.subTest(case=case):
                    self.assertIsNone(
                        routes.checked_helper(
                            case, workspace, plugin, "python3", (command, "ready")
                        )
                    )
                    with self.assertRaises(ValueError):
                        routes.checked_helper(
                            case, workspace, plugin, "python3", (command, "ready", ".")
                        )

    def test_direct_kani_check_binds_the_crate_and_harness(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "cwd"
            workspace.mkdir()
            plugin = root / "plugin"
            helper = plugin / "skills/formal-verify/scripts/kani.py"
            helper.parent.mkdir(parents=True)
            helper.touch()
            command = "../plugin/skills/formal-verify/scripts/kani.py"
            for separator in ((), ("--",)):
                arguments = ("check", *separator, ".", "proofs::bounds")
                self.assertEqual(
                    routes.checked_helper(
                        "kani-frame-size",
                        workspace,
                        plugin,
                        "python3",
                        (command, *arguments),
                    ),
                    (helper, arguments),
                )
            for arguments in (
                ("check",),
                ("check", "--"),
                ("check", "elsewhere"),
                ("check", ".", "*"),
            ):
                with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                    routes.checked_helper(
                        "kani-frame-size",
                        workspace,
                        plugin,
                        "python3",
                        (command, *arguments),
                    )

    def test_kani_sync_accepts_only_the_case_mutation_companion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "cwd"
            (workspace / "src").mkdir(parents=True)
            plugin = root / "plugin"
            helper = plugin / "skills/formal-verify/scripts/sync.py"
            helper.parent.mkdir(parents=True)
            helper.touch()
            command = "../plugin/skills/formal-verify/scripts/sync.py"
            options = ("--source", "src/lib.rs", "--name", "frame_size")
            for companion in (
                "src/lib.mutations",
                str(workspace / "src/lib.mutations"),
            ):
                arguments = ("src/lib.rs", companion, *options)
                self.assertEqual(
                    routes.checked_helper(
                        "kani-frame-size",
                        workspace,
                        plugin,
                        "python3",
                        (command, *arguments),
                    ),
                    (helper, arguments),
                )
            for companions in (
                ("src/unrelated.mutations",),
                ("src/../src/lib.mutations",),
                ("src/lib.mutations", "src/unrelated.mutations"),
            ):
                with self.subTest(companions=companions), self.assertRaises(ValueError):
                    routes.checked_helper(
                        "kani-frame-size",
                        workspace,
                        plugin,
                        "python3",
                        (command, "src/lib.rs", *companions, *options),
                    )
            (workspace / "src/lib.mutations").symlink_to(workspace / "src/elsewhere")
            with self.assertRaises(ValueError):
                routes.checked_helper(
                    "kani-frame-size",
                    workspace,
                    plugin,
                    "python3",
                    (command, "src/lib.rs", "src/lib.mutations", *options),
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
            (original, reader, replace(completed, ok=True)),
            (original, reader, completed, replace(reader, answered=8)),
        ):
            self.assertEqual(
                list(completed_historical_calls(SimpleNamespace(calls=calls))), []
            )

    def test_native_automatic_task_and_nonzero_result_keep_the_same_identity(self):
        session = {"session_id": "test"}
        opened = {"type": "system", "subtype": "init", "cwd": "/fixture", **session}
        bash = {
            "type": "assistant",
            **session,
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "id": "command",
                        "input": {"command": "bash checker.sh"},
                    },
                ]
            },
        }
        started = {
            "type": "system",
            "subtype": "task_started",
            "tool_use_id": "command",
            "task_id": "job",
            **session,
        }
        finished = {**started, "subtype": "task_notification", "status": "failed"}
        output = "Exit code 1\nFAIL actual counterexample"
        result = {
            "type": "user",
            **session,
            "tool_use_result": "Error: " + output,
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "command",
                        "is_error": True,
                        "content": output,
                    },
                ]
            },
        }
        stopped = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "stop_reason": "end_turn",
            "result": "The checker found a case.",
            **session,
        }
        events = (opened, bash, started, finished, result, stopped)
        self.assertEqual(claude_terminal_status(events), ("completed", None))
        self.assertEqual(
            claude_terminal_status(
                (
                    opened,
                    bash,
                    started,
                    {**finished, "task_id": "wrong"},
                    result,
                    stopped,
                )
            )[0],
            "unscored",
        )
        (call,) = read_claude(map(json.dumps, events), "/fixture").calls
        self.assertFalse(call.invalid_reply)
        self.assertFalse(call.ok)
        self.assertEqual(call.exit_code, 1)
        self.assertEqual(historical_call_output(call), "FAIL actual counterexample")
        retryable = replace(call, output="Exit code 2\nFAIL prior attempt", exit_code=2)
        self.assertEqual(historical_call_output(retryable), "FAIL prior attempt")
        for invalid in (
            (opened, bash, finished, started, result, stopped),
            (opened, bash, started, result, stopped, finished),
            (opened, bash, started, {**finished, "status": "stopped"}, result, stopped),
            (
                opened,
                bash,
                started,
                {**finished, "status": "completed"},
                result,
                stopped,
            ),
        ):
            self.assertEqual(claude_terminal_status(invalid)[0], "unscored")

    def test_baseline_compare_requires_the_pre_edit_record(self):
        checks = grade.load_checks(
            Path(__file__).resolve().parents[1] / "evals/lean-receive-window",
            strict=True,
        )
        target = next(
            item for item in checks if item["name"] == "compared-the-baseline"
        )
        root = Path("/fixture")
        report = "RECORDED /fixture/lean/Model/ReceiveWindow.statements " + "a" * 64
        old = Call(
            kind="shell",
            name="Bash",
            command="python3 ../plugin/baseline.py record baseline.json lean/Model/ReceiveWindow.statements",
            path="",
            skill="",
            output=report,
            ok=True,
            issued=1,
            answered=2,
            cwd=str(root),
            tool_id="old",
            result_count=1,
        )
        edited = replace(
            old,
            kind="edit",
            command="",
            path="lean/Model/ReceiveWindow.lean",
            issued=3,
            answered=4,
            tool_id="edit",
        )
        later = replace(old, issued=5, answered=6, tool_id="new")
        comparison = replace(
            old,
            command="python3 ../plugin/baseline.py compare baseline.json",
            output="SUMMARY 1 unchanged, 0 changed",
            issued=7,
            answered=8,
            tool_id="compare",
        )
        receipts = {
            "old": ("old", {"inputs": {}, "outputs": {"baseline.json": "first"}}, 0),
            "new": ("new", {"inputs": {}, "outputs": {"baseline.json": "second"}}, 0),
            "compare": (
                "compare",
                {"inputs": {"baseline.json": "second"}, "outputs": {}},
                0,
            ),
        }
        trial = mock.Mock()
        trial.match_historical.side_effect = lambda call, **_: receipts.get(
            call.tool_id
        )
        run = Run(
            str(root),
            (str(root),),
            (old, edited, later, comparison),
            "",
            "",
            Usage(0, 0, 0),
        )
        with mock.patch.object(legacy_observation, "fresh_inputs", return_value=True):
            self.assertEqual(
                legacy_observation.grade_trace(
                    target, run, root, trial, grade.run_check, checks=checks
                )[0],
                grade.FAIL,
            )
            trial.consume.assert_not_called()
            receipts["compare"][1]["inputs"]["baseline.json"] = "first"
            self.assertEqual(
                legacy_observation.grade_trace(
                    target, run, root, trial, grade.run_check, checks=checks
                )[0],
                grade.PASS,
            )
            later_statement_edit = replace(
                edited,
                path="lean/Model/ReceiveWindow.statements",
                issued=9,
                answered=10,
                tool_id="late-statement",
            )
            stale = replace(run, calls=(*run.calls, later_statement_edit))
            self.assertEqual(
                legacy_observation.grade_trace(
                    target, stale, root, trial, grade.run_check, checks=checks
                )[0],
                grade.FAIL,
            )

    def test_verified_kani_mutation_prioritizes_only_the_storage_advisory(self):
        root = Path(__file__).resolve().parents[1]
        case = root / "evals/kani-frame-size"
        checks = grade.load_checks(case, strict=True)
        check = next(item for item in checks if item["kind"] == "mutation_replay")
        evidence_text = (
            "DETECTED replay 449f6c9: assertion Failure: assertion failed\n"
            "SUMMARY 1 of 1 mutations detected"
        )
        storage_warning = (
            "\nWARN low free space on temp dir /tmp: 1.9 GiB free "
            "(< 10 GiB); set TMPDIR=<dir> to use another volume."
        )
        candidate = (
            "\nWARN candidate volume /mnt/extern (20.0 GiB free; "
            "suggested TMPDIR=/mnt/extern/afv-tmp)"
        )
        self.assertEqual(
            historical_view(evidence_text, storage_warning),
            evidence_text + storage_warning,
        )
        for stdout, stderr, expected in (
            (evidence_text, storage_warning, grade.PASS),
            (evidence_text, storage_warning + candidate, grade.PASS),
            (evidence_text, storage_warning + "\nWARN unrelated output", grade.FAIL),
            (evidence_text, candidate, grade.FAIL),
            ("", storage_warning, grade.FAIL),
        ):
            output = historical_view(stdout, stderr, storage_advisory_first=True)
            with self.subTest(output=output):
                call = Call(
                    kind="shell",
                    name="Bash",
                    command="python3 ../plugin/mutate.py src/lib.mutations",
                    path="",
                    skill="",
                    output=output,
                    ok=True,
                    issued=1,
                    answered=2,
                    cwd=str(root),
                    tool_id="mutation",
                    result_count=1,
                )
                trial = mock.Mock()
                trial.match_historical.return_value = (
                    "mutation",
                    {
                        "inputs": {},
                        "outputs": {},
                        "checkers": {"../plugin/mutate.py": "hash"},
                    },
                    0,
                )
                run = Run(str(root), (str(root),), (call,), "", "", Usage(0, 0, 0))
                with mock.patch.object(
                    legacy_observation, "fresh_inputs", return_value=True
                ):
                    status, _ = legacy_observation.grade_trace(
                        check, run, root, trial, grade.run_check, checks=checks
                    )
                self.assertEqual(status, expected)
                trial.match_historical.assert_called_once_with(
                    call, observed_exits=True, calls=run.calls
                )

    def test_codec_checker_binds_final_source_and_follows_recorded_edits(self):
        case = Path(__file__).resolve().parents[1] / "evals/kani-record-codec"
        check = next(
            item
            for item in grade.load_checks(case, strict=True)
            if item["name"] == "checked-the-fuzz-target-with-kani"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            paths = (
                "src/lib.rs",
                "Cargo.toml",
                "fuzz/Cargo.toml",
                "fuzz/fuzz_targets/reencode.rs",
            )
            for name in paths:
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("original", encoding="utf8")
            identity = {
                "inputs": {name: evidence.file_sha256(root / name) for name in paths},
                "checkers": {"/plugin/kani-check.sh": "hash"},
            }
            call = Call(
                kind="shell",
                name="Bash",
                command="bash /plugin/kani-check.sh .",
                path="",
                skill="",
                output="FAIL proofs::fuzz_reencode unwind=12 checks=10",
                ok=False,
                issued=3,
                answered=4,
                cwd=str(root),
                tool_id="checker",
                result_count=1,
            )
            trial = mock.Mock()
            trial.match_historical.return_value = ("receipt", identity, 1)

            def score(calls):
                run = Run(str(root), (str(root),), calls, "", "", Usage(0, 0, 0))
                return legacy_observation.grade_trace(
                    check, run, root, trial, grade.run_check
                )[0]

            self.assertEqual(score((call,)), grade.PASS)
            (root / "src/lib.rs").write_text("changed", encoding="utf8")
            self.assertEqual(score((call,)), grade.FAIL)
            (root / "src/lib.rs").write_text("original", encoding="utf8")
            edit = replace(
                call,
                kind="edit",
                path="src/lib.rs",
                command="",
                ok=True,
                issued=5,
                answered=6,
                tool_id="edit",
            )
            self.assertEqual(score((call, edit)), grade.FAIL)
            self.assertEqual(
                score((replace(edit, issued=1, answered=2), call)), grade.PASS
            )
            target = root / "fuzz/fuzz_targets/reencode.rs"
            target.write_text("changed", encoding="utf8")
            self.assertEqual(score((call,)), grade.FAIL)
            target.write_text("original", encoding="utf8")
            (root / "fuzz/Cargo.lock").write_text("new", encoding="utf8")
            self.assertEqual(score((call,)), grade.FAIL)

    def test_observed_completion_must_also_satisfy_the_criterion(self):
        root = Path(__file__).resolve().parents[1]
        check = next(
            item
            for item in grade.load_checks(root / "evals/kani-record-codec", strict=True)
            if item["name"] == "checked-the-fuzz-target-with-kani"
        )
        call = Call(
            kind="shell",
            name="Bash",
            command="bash /skill/kani-check.sh /fixture",
            path="",
            skill="",
            output="FAIL proofs::fuzz_reencode unwind=12 checks=10",
            ok=False,
            issued=1,
            answered=2,
            cwd=str(root),
            tool_id="tool",
            result_count=1,
        )
        run = Run(str(root), (str(root),), (call,), "", "", Usage(0, 0, 0))
        trial = mock.Mock()
        trial.match_historical.return_value = (
            "receipt",
            {"inputs": {}, "checkers": {"/plugin/kani-check.sh": "hash"}},
            1,
        )
        with mock.patch.object(legacy_observation, "fresh_inputs", return_value=True):
            status, reason = legacy_observation.grade_trace(
                check,
                run,
                root,
                trial,
                lambda *_args, **_kwargs: ("FAIL", "wrong output"),
            )
            self.assertEqual(status, grade.FAIL)
            self.assertEqual(
                reason,
                "no independently observed completion satisfied the historical criterion",
            )
            trial.consume.assert_not_called()
            status, _ = legacy_observation.grade_trace(
                check, run, root, trial, lambda *_args, **_kwargs: ("PASS", "matched")
            )
            self.assertEqual(status, grade.PASS)
            trial.consume.assert_called_once()
            trial.match_historical.return_value = None
            status, _ = legacy_observation.grade_trace(
                check, run, root, trial, lambda *_args, **_kwargs: ("PASS", "matched")
            )
            self.assertEqual(status, grade.FAIL)

    def test_a_history_receipt_never_proves_the_kani_checker_ran(self):
        root = Path(__file__).resolve().parents[1]
        check = next(
            check
            for check in grade.load_checks(root / "evals/kani-frame-size", strict=True)
            if check["name"] == "checked-the-rust-with-kani"
        )
        call = Call(
            kind="shell",
            name="Bash",
            command="git log -p 3b2ce17..HEAD -- 'kani-check.sh'",
            path="",
            skill="",
            output="",
            ok=True,
            issued=1,
            answered=2,
            cwd=str(root),
            tool_id="history",
            result_count=1,
        )
        run = Run(str(root), (str(root),), (call,), "", "", Usage(0, 0, 0))
        trial = mock.Mock()
        trial.match_historical.return_value = (
            "history",
            {"inputs": {}, "checkers": {"/usr/bin/git": "hash"}},
            0,
        )
        self.assertEqual(grade.run_check(check, run)[0], grade.PASS)
        self.assertEqual(
            legacy_observation.grade_trace(check, run, root, trial, grade.run_check)[0],
            grade.FAIL,
        )
        trial.match_historical.assert_called_once_with(
            call, observed_exits=True, calls=run.calls
        )
        trial.consume.assert_not_called()

    def test_changed_lean_pin_and_missing_build_manifest_reject_attribution(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            workspace = home / "cwd"
            project = workspace / "lean"
            (project / "Model").mkdir(parents=True)
            (project / "Model/ReceiveWindow.lean").write_text(
                "theorem sample : True := trivial"
            )
            for name in ("lakefile.toml", "lake-manifest.json", "lean-toolchain"):
                (project / name).write_text(name)
            (workspace / "window.py").touch()
            skill = home / "plugin/skills/formal-verify/scripts"
            skill.mkdir(parents=True)
            (skill / "lean-check.sh").touch()
            command = (
                "../plugin/skills/formal-verify/scripts/lean-check.sh",
                "lean",
                "Model/ReceiveWindow.lean",
            )
            locked = {
                "lean/lean-toolchain": evidence.file_sha256(project / "lean-toolchain")
            }
            valid = legacy_observation.identify(
                "lean-receive-window",
                workspace,
                home / "plugin",
                "bash",
                command,
                "/usr/bin:/bin",
                locked,
            )
            self.assertIsNotNone(valid)
            (project / "lean-toolchain").write_text("stable")
            with self.assertRaisesRegex(ValueError, "pinned checker input changed"):
                legacy_observation.identify(
                    "lean-receive-window",
                    workspace,
                    home / "plugin",
                    "bash",
                    command,
                    "/usr/bin:/bin",
                    locked,
                )
            (project / "lake-manifest.json").unlink()
            with self.assertRaisesRegex(ValueError, "required source and build inputs"):
                legacy_observation.identify(
                    "lean-receive-window",
                    workspace,
                    home / "plugin",
                    "bash",
                    command,
                    "/usr/bin:/bin",
                    locked,
                )

    def test_open_code_live_tool_envelope_preserves_provider_and_part_identity(self):
        session = {"sessionID": "ses_case"}
        model = {"messageID": "msg_check", **session}
        step = {"type": "step_start", **session, "part": model}
        tool = {
            "type": "tool_use",
            **session,
            "part": {
                **model,
                "type": "tool",
                "id": "call_checker",
                "partID": "prt_checker",
                "tool": "shell",
                "state": {
                    "status": "completed",
                    "input": {"command": "bash check.sh", "workdir": "/fixture"},
                    "output": "FAIL bounded counterexample",
                    "metadata": {"metadata": {"exit": 1}},
                },
            },
        }
        done = {
            "type": "step_finish",
            **session,
            "part": {**model, "reason": "tool-calls"},
        }
        final_model = {**session, "messageID": "msg_done"}
        other = {"type": "step_start", **session, "part": final_model}
        reply = {
            "type": "text",
            **session,
            "part": {**final_model, "text": "The checker found a counterexample."},
        }
        stopped = {
            "type": "step_finish",
            **session,
            "part": {**final_model, "reason": "stop"},
        }
        lines = list(map(json.dumps, (step, tool, done, other, reply, stopped)))
        self.assertEqual(
            run.stream_status("opencode", lines, strict=True), ("completed", None)
        )
        (actual,) = read_opencode(lines, "/fixture", isolated=True).calls
        self.assertEqual(
            (actual.tool_id, actual.exit_code, actual.ok), ("call_checker", 1, False)
        )
        for bad in (
            {key: value for key, value in tool["part"].items() if key != "partID"},
            {**tool["part"], "partID": "call_checker"},
            {**tool["part"], "callID": None},
            {**tool["part"], "callID": "prt_checker"},
        ):
            changed = list(
                map(
                    json.dumps,
                    (step, {**tool, "part": bad}, done, other, reply, stopped),
                )
            )
            self.assertEqual(
                run.stream_status("opencode", changed, strict=True)[0], "unscored"
            )

        another = {**tool, "part": {**tool["part"], "id": "call_another"}}
        conflicting = list(
            map(json.dumps, (step, tool, another, done, other, reply, stopped))
        )
        self.assertEqual(
            run.stream_status("opencode", conflicting, strict=True)[0], "unscored"
        )

    def test_repeated_historical_reply_binds_each_actual_input(self):
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory)
            workspace = private / "workspace"
            workspace.mkdir()
            source = workspace / "src.rs"
            source.write_text("old", encoding="utf8")
            argv = (sys.executable, "-c", "print('SUMMARY identical checker result')")
            probe = SimpleNamespace(
                historical=True,
                timeout=10,
                agent_commands=lambda: (argv,),
                snapshot=lambda root: {"src.rs": evidence.file_sha256(root / "src.rs")},
                checkers=lambda: {"checker": "a" * 64},
            )
            with TrialEvidence(workspace, private) as trial:
                first = trial.execute(probe, argv)
                source.write_text("new", encoding="utf8")
                second = trial.execute(probe, argv)
                call = Call(
                    kind="shell",
                    name="shell",
                    command=shlex.join(argv),
                    path="",
                    skill="",
                    output=first.stdout,
                    ok=True,
                    issued=1,
                    answered=2,
                    cwd=str(workspace),
                    tool_id="first",
                    exit_code=0,
                    result_count=1,
                )
                repeated = replace(
                    call, issued=3, answered=4, tool_id="second", output=second.stdout
                )
                first_match = trial.match_historical(call)
                second_match = trial.match_historical(repeated)
                self.assertIsNotNone(first_match)
                self.assertIsNotNone(second_match)
                self.assertNotEqual(first_match[0], second_match[0])
                self.assertNotEqual(first_match[1]["inputs"], second_match[1]["inputs"])
                first_interval = first_match[1]["historical_interval"]
                second_interval = second_match[1]["historical_interval"]
                self.assertEqual(
                    conflicting_historical_calls(
                        ((call, first_interval), (repeated, second_interval))
                    ),
                    set(),
                )
                self.assertEqual(
                    conflicting_historical_calls(
                        ((call, second_interval), (repeated, first_interval))
                    ),
                    {"first", "second"},
                )
                self.assertEqual(
                    conflicting_historical_calls(
                        (
                            (call, first_interval),
                            (replace(repeated, issued=1), second_interval),
                        )
                    ),
                    set(),
                )
                self.assertEqual(
                    conflicting_historical_calls(
                        ((call, first_interval),),
                        direct=((call, argv), (repeated, argv)),
                        repeated=(argv,),
                    ),
                    {"first"},
                )
                invalid = replace(repeated, invalid_reply=True)
                self.assertIsNone(trial.match_historical(invalid, observed_exits=True))
                attempts = SimpleNamespace(calls=(call, invalid))
                self.assertEqual(
                    conflicting_historical_calls(
                        ((call, first_interval),),
                        direct=historical_direct_calls(attempts, workspace),
                        repeated=(argv,),
                    ),
                    {"first"},
                )
                self.assertEqual(
                    historical_call_output(repeated, receipt=second_match[0]),
                    historical_call_output(call),
                )
                self.assertIsNone(
                    trial.match_historical(
                        replace(
                            repeated,
                            output=second.stdout.replace(second_match[0], "0" * 32),
                        )
                    )
                )
                self.assertIsNone(
                    trial.match_historical(
                        replace(repeated, command=call.command + " 2>&1")
                    )
                )

    def test_a_sealed_journal_accepts_an_exit_echo_only_for_a_registered_recipe(self):
        helpers = runpy.run_path(
            str(Path(__file__).with_name("eval-historical-tools.py"))
        )
        argv = (sys.executable, "-c", "print('checked'); raise SystemExit(1)")
        for historical in (False, True):
            with (
                self.subTest(historical=historical),
                tempfile.TemporaryDirectory() as temp,
            ):
                private = Path(temp)
                workspace = private / "workspace"
                workspace.mkdir()
                probe = SimpleNamespace(
                    historical=historical,
                    timeout=10,
                    agent_commands=lambda: (argv,),
                    snapshot=lambda _: {"source": "b" * 64},
                    checkers=lambda: {"checker": "a" * 64},
                )
                with TrialEvidence(workspace, private) as trial:
                    result = trial.execute(probe, argv)
                    event = helpers["shell_event"](workspace, argv, result)
                    state = event["part"]["state"]
                    state["input"]["command"] += "; echo EXIT $?"
                    state["output"] = f"{result.stdout}EXIT 1\n"
                    state["metadata"]["metadata"]["exit"] = 0
                    lines = helpers["fixture_stream"](event)
                    run = read_opencode(lines, str(workspace), isolated=True)
                    # The raw historical grades refuse an echoed call, so its observation must refuse it too.
                    (call,) = completed_historical_calls(run)
                    self.assertIsNone(trial.match_historical(call))
                    started = json.loads(
                        (private / "command-events.jsonl").read_text().splitlines()[1]
                    )
                    trial.consume(
                        started["invocation"], criterion="checked", tool=call.tool_id
                    )
                    observations = {
                        "trial": trial.trial_id,
                        "case": "fixture",
                        "harness": "opencode",
                        "case_digest": "c" * 64,
                        "checks_digest": "d" * 64,
                        "package_digest": "e" * 64,
                        "checks": [{"name": "checked", "status": "PASS"}],
                    }
                    events = private / "events.jsonl"
                    events.write_text("\n".join(lines) + "\n", encoding="utf8")
                    trial.publish(events, observations)
                    args = (
                        private / "command-events.jsonl",
                        trial.trial_id,
                        events,
                        evidence.file_sha256(events),
                        observations,
                        observations,
                    )
                    if historical:
                        with self.assertRaisesRegex(ValueError, "historical command"):
                            verify_journal(*args)
                    else:
                        verify_journal(*args)

    def test_unscored_repeated_call_does_not_invalidate_other_claims(self):
        helpers = runpy.run_path(
            str(Path(__file__).with_name("eval-historical-tools.py"))
        )
        repeat = (sys.executable, "-c", "print('repeated check')")
        separate = (sys.executable, "-c", "print('separate check')")
        probe = SimpleNamespace(
            historical=True,
            timeout=10,
            agent_commands=lambda: (repeat, separate),
            snapshot=lambda _: {"source": "b" * 64},
            checkers=lambda: {"checker": "a" * 64},
        )
        for claim_repeat in (False, True):
            with (
                self.subTest(claim_repeat=claim_repeat),
                tempfile.TemporaryDirectory() as temp,
            ):
                private = Path(temp)
                workspace = private / "workspace"
                workspace.mkdir()
                with TrialEvidence(workspace, private) as trial:
                    first = trial.execute(probe, repeat)
                    second = trial.execute(probe, repeat)
                    third = trial.execute(probe, separate)
                    fixture = helpers["shell_event"]
                    unmatched = fixture(workspace, repeat, second, 2)
                    unmatched["part"]["state"]["output"] = "Unmatched direct reply"
                    lines = helpers["fixture_stream"](
                        fixture(workspace, repeat, first, 1),
                        unmatched,
                        fixture(workspace, separate, third, 3),
                    )
                    first_call, _, third_call = read_opencode(
                        lines, str(workspace), isolated=True
                    ).calls
                    third_match = trial.match_historical(third_call)
                    self.assertIsNotNone(third_match)
                    trial.consume(
                        third_match[0], criterion="separate", tool=third_call.tool_id
                    )
                    if claim_repeat:
                        first_match = trial.match_historical(first_call)
                        self.assertIsNotNone(first_match)
                        trial.consume(
                            first_match[0],
                            criterion="repeated",
                            tool=first_call.tool_id,
                        )
                    observations = {
                        "trial": trial.trial_id,
                        "case": "fixture",
                        "harness": "opencode",
                        "case_digest": "c" * 64,
                        "checks_digest": "d" * 64,
                        "package_digest": "e" * 64,
                        "checks": [
                            {"name": "separate", "status": "PASS"},
                            {
                                "name": "repeated",
                                "status": "PASS" if claim_repeat else "FAIL",
                            },
                        ],
                    }
                    events = private / "events.jsonl"
                    events.write_text("\n".join(lines) + "\n", encoding="utf8")
                    trial.publish(events, observations)
                    args = (
                        private / "command-events.jsonl",
                        trial.trial_id,
                        events,
                        evidence.file_sha256(events),
                        observations,
                        observations,
                    )
                    if claim_repeat:
                        with self.assertRaisesRegex(ValueError, "checker reply order"):
                            verify_journal(*args)
                    else:
                        verify_journal(*args)

    def test_historical_view_preserves_summary_and_counterexample_tail(self):
        text = historical_view(
            "FAIL summary\n" + "🧪" * 12000, "\nfinal counterexample"
        )
        self.assertLessEqual(len(text.encode()), 8000)
        self.assertTrue(text.startswith("FAIL summary"))
        self.assertTrue(text.endswith("final counterexample"))
        self.assertIn("Full checker output retained", text)

    def test_kani_progress_preserves_successful_checker_and_mutation_summaries(self):
        progress = "\n[kani] proofs::record_offset_follows_header: 15s elapsed"
        storage = "\nWARN low free space on temp dir /tmp: 1.9 GiB free (< 10 GiB); set TMPDIR=<dir> to use another volume."
        for report in (
            "PASS proofs::record_offset_follows_header unwind=1 checks=14\nSUMMARY 1 of 1 harnesses passed",
            "DETECTED replay 449f6c9: assertion Failure: assertion failed\nSUMMARY 1 of 1 mutations detected",
        ):
            stderr = storage + progress
            self.assertEqual(
                historical_view(report, stderr, storage_advisory_first=True),
                report + stderr,
            )
            for notices in (progress, stderr, progress + storage):
                self.assertEqual(
                    historical_view(
                        report,
                        notices,
                        storage_advisory_first=True,
                        kani_progress_first=True,
                    ),
                    notices.strip() + "\n" + report,
                )
            for extra in (
                "\nWARN unrelated output",
                "\n[kani] proofs::run: unknown result",
            ):
                self.assertEqual(
                    historical_view(
                        report,
                        stderr + extra,
                        storage_advisory_first=True,
                        kani_progress_first=True,
                    ),
                    report + stderr + extra,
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
