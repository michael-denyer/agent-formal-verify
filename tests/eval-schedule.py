# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Test the matched scheduler without credentials, providers or model judges."""

import json
import shlex
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals/lib"))
import grade
import isolated_trial
import judging
import legacy_observation
import matched
import native_trial
import probes
import rehearse
from trial_evidence import TrialEvidence

BASELINE = "1" * 40
CANDIDATE = "2" * 40
FIXTURE = "3" * 64
TOOLS = "4" * 64
HARNESS_MODELS = {"claude": "local/native-stub", "opencode": "local/portable-stub"}
INVENTORIES = {
    harness: {"baseline": "6" * 64, "candidate": "7" * 64} for harness in HARNESS_MODELS
}
CHECKS = [
    {"name": "checked", "kind": "verification_result", "probe": "window-north"},
    {"name": "explained", "kind": "judge"},
]


def cases():
    legacy = [f"legacy-{index:02}" for index in range(12)]
    check_digest = matched.digest(CHECKS)
    return [
        matched.Case(
            name, FIXTURE, 3 if name in legacy[:2] else 1, 1, 1, 10, check_digest
        )
        for name in legacy
    ] + [
        matched.Case(name, FIXTURE, 3, 1, 1, 10, check_digest)
        for name in ("search-birch", "search-pine")
    ]


def schedule(case_inventory=None):
    return matched.build_schedule(
        {"baseline": BASELINE, "candidate": CANDIDATE},
        INVENTORIES,
        HARNESS_MODELS,
        {harness: TOOLS for harness in HARNESS_MODELS},
        cases() if case_inventory is None else case_inventory,
    )


def observed_process(
    attempt,
    row,
    *,
    terminal="success",
    terminal_session="mock-session",
    body_session="mock-session",
    initialized=True,
    unfinished=False,
    additional=(),
    reply=None,
):
    workspace = attempt.directory / "workspace"
    workspace.mkdir()
    workspace = workspace.resolve()
    (workspace / "input.txt").write_text("trial input\n")
    argv = (sys.executable, "-I", "-c", "import json; print(json.dumps({'value': 42}))")
    recipe = probes.ResultProbe(
        argv=argv,
        files=("input.txt",),
        kind="scheduler-test",
        statuses={"ok": 0},
        target="input.txt",
        target_field="target",
        fields=(),
        oracle_argv=argv,
        checker_files=(Path(__file__).resolve(),),
    )
    tool = "actual-check"
    path = attempt.directory / "events.jsonl"
    with TrialEvidence(workspace, attempt.directory, trial_id=attempt.trial) as trial:
        result = trial.execute(recipe, argv)
        events = [
            {
                "type": "assistant",
                "session_id": body_session,
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": shlex.join(argv)},
                            "id": tool,
                        }
                    ]
                },
            },
            {
                "type": "user",
                "session_id": body_session,
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tool,
                            "content": result.stdout,
                            "is_error": False,
                        }
                    ]
                },
            },
        ]
        if initialized:
            events.insert(
                0,
                {
                    "type": "system",
                    "subtype": "init",
                    "cwd": str(workspace),
                    "session_id": "mock-session",
                },
            )
        if unfinished:
            events.append(
                {
                    "type": "assistant",
                    "session_id": body_session,
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Bash",
                                "input": {"command": "true"},
                                "id": "unanswered",
                            }
                        ]
                    },
                }
            )
        events.extend(additional)
        if terminal is not None:
            events.append(
                {
                    "type": "result",
                    "subtype": terminal,
                    "is_error": terminal != "success",
                    "session_id": terminal_session,
                    "result": reply,
                }
            )
        path.write_text("\n".join(map(json.dumps, events)) + "\n")
        invocation, _ = trial.match(
            recipe, argv, workspace, json.loads(result.stdout), result.returncode
        )
        trial.consume(invocation, criterion="checked", tool=tool)
        identity = {
            key: row[key]
            for key in (
                "case",
                "case_digest",
                "checks_digest",
                "harness",
                "package_digest",
            )
        }
        observations = {
            "trial": attempt.trial,
            **identity,
            "checks": [{"name": "checked", "status": "PASS", "reason": ""}],
        }
        trial.publish(path, observations)
    return observations


class Schedule(unittest.TestCase):
    def test_native_judging_requires_all_claimed_execution_and_a_terminal_response(
        self,
    ):
        case_text = """graders:
  - name: checked
    type: tool_used
    tool: Bash
  - name: explained
    type: llm
    criteria: 'Explain the observation.'
  - name: matching-text
    type: regex
    target: last_message
    pattern: 'observed result is [0-9]+'
"""
        with tempfile.TemporaryDirectory() as temp:
            manifest = schedule()
            row = manifest["rows"][0]
            with matched.Ledger(
                Path(temp) / "ledger", manifest, matched.Budget(4, 4, 40, 0)
            ) as ledger:
                attempt = ledger.reserve(row["id"], matched.Charge(1, 2, 10, 0))
                observations = {
                    **observed_process(
                        attempt, row, reply="The observed result is 42."
                    ),
                    "row": row["id"],
                }
                events = attempt.directory / "events.jsonl"
                journal = attempt.directory / "command-events.jsonl"
                args = (
                    case_text,
                    CHECKS,
                    attempt.directory / "workspace",
                    events,
                    journal,
                    row,
                )
                with mock.patch.object(
                    native_trial.judging, "evaluate", return_value=("PASS", "fixture")
                ) as judge:
                    self.assertEqual(
                        native_trial.score(
                            *args,
                            {**observations, "checks": []},
                            object(),
                            regex_runtime=shutil.which("node"),
                        ),
                        {
                            "checked": "PASS",
                            "explained": "SKIP",
                            "matching-text": "PASS",
                        },
                    )
                    judge.assert_not_called()
                    self.assertEqual(
                        native_trial.score(
                            *args,
                            observations,
                            object(),
                            regex_runtime=shutil.which("node"),
                        ),
                        {
                            "checked": "PASS",
                            "explained": "PASS",
                            "matching-text": "PASS",
                        },
                    )
                    judge.assert_called_once()
                    self.assertEqual(
                        judge.call_args.args[-1], "The observed result is 42."
                    )
                    lines = events.read_text(encoding="utf8").splitlines()
                    events.write_text("\n".join(lines[:-1]) + "\n", encoding="utf8")
                    self.assertEqual(
                        native_trial.score(
                            *args,
                            observations,
                            object(),
                            regex_runtime=shutil.which("node"),
                        ),
                        {
                            "checked": "SKIP",
                            "explained": "SKIP",
                            "matching-text": "SKIP",
                        },
                    )
                    judge.assert_called_once()

    def native_stream(self, workspace, plugin, output):
        """Encode a completed native run as Claude Code does, with non-ASCII characters left as UTF-8."""
        request = {
            "type": "tool_use",
            "id": "read",
            "name": "Bash",
            "input": {"command": "cat java"},
        }
        reply = {"type": "tool_result", "tool_use_id": "read", "content": output}
        events = [
            {
                "type": "system",
                "subtype": "init",
                "cwd": str(workspace),
                "model": "stub",
                "skills": [],
                "plugins": [{"path": str(plugin), "name": "stub", "version": "1"}],
            },
            {"type": "assistant", "message": {"content": [request]}},
            {
                "type": "user",
                "message": {"content": [reply]},
                "tool_use_result": {"stdout": output, "stderr": ""},
            },
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "The observed result is 42.",
                "total_cost_usd": 0.00001,
                "modelUsage": {"stub": {"costUSD": 0.00001}},
            },
        ]
        return b"".join(
            json.dumps({**event, "session_id": "native"}, ensure_ascii=False).encode()
            + b"\n"
            for event in events
        )

    def execute_native(self, directory, output, edit=lambda data: data):
        """Run native_trial.execute with everything outside the event stream stubbed."""
        attempt = SimpleNamespace(row="row", trial="trial", directory=directory)
        definition = SimpleNamespace(
            row=SimpleNamespace(digest="case", checks_digest="checks"),
            checks=[],
            inputs=(("case.yaml", b""),),
            validate_launch=lambda case: None,
        )
        empty = matched.digest({})
        row = {
            "harness": "claude",
            "case": "stub",
            "case_digest": "case",
            "checks_digest": "checks",
            "package_digest": empty,
            "tools_digest": empty,
            "timeout_seconds": 60,
            "model": "stub",
            "id": "row",
        }
        record = {"outcome": None, "charge": {"agent_sessions": 1, "usd_micros": 100}}
        reservation = SimpleNamespace(
            record_for=lambda attempt: record,
            rows={"row": row},
            manifest={"inputs": {"cases": []}},
        )

        def stage(_checkout, plugin, *_):
            (plugin / ".claude-plugin").mkdir(parents=True)
            (plugin / ".claude-plugin/plugin.json").write_text(
                '{"name": "stub", "version": "1"}'
            )

        def launch(_command, _env, workspace, events, *_):
            plugin = workspace.parent / "plugin"
            events.write_bytes(edit(self.native_stream(workspace, plugin, output)))
            return "completed", None

        @contextmanager
        def start(*_, **__):
            yield nullcontext((mock.Mock(), lambda command: command))

        def observe(_case, parsed, *_, completed, **__):
            return {"calls": parsed.calls, "completed": completed}

        with (
            mock.patch.multiple(
                native_trial.case_definition, scheduled_case=lambda case: definition
            ),
            mock.patch.multiple(
                native_trial.rehearse,
                stage_package=stage,
                command=lambda *_, **__: "{}",
                select_cases=lambda *_: ([], None),
                required_checkers=lambda *_: {},
            ),
            mock.patch.multiple(native_trial.evidence, inventory=lambda path: {}),
            mock.patch.multiple(
                native_trial.run, launch=launch, trial_recipes=lambda *_: {}
            ),
            mock.patch.multiple(native_trial.isolated_trial, start_trial=start),
            mock.patch.multiple(native_trial.grade, trial_observations=observe),
            mock.patch.multiple(
                native_trial,
                attempt_deadline=lambda record: time.monotonic() + 60,
                command=lambda *_, **__: ["claude"],
            ),
        ):
            return native_trial.execute(
                reservation, attempt, directory, directory, {}, spend_micros=100
            )

    def test_native_run_keeps_long_and_unusual_tool_output(self):
        case_text = """graders:
  - name: checked
    type: tool_used
    tool: Bash
"""
        binary = "\x7fELF\ufffd".ljust(30_000, "\0")
        # JSON leaves U+2028 and U+0085 raw, and str.splitlines() breaks a line at both.
        for output, longest in ((binary, 256 * 1024), ("a\u2028b\x85c", 0)):
            with (
                self.subTest(output=output[:5]),
                tempfile.TemporaryDirectory() as temp,
            ):
                directory = Path(temp)
                status, reason, observed = self.execute_native(directory, output)
                self.assertEqual((status, reason), ("completed", None))
                self.assertTrue(observed["completed"])
                self.assertEqual([call.output for call in observed["calls"]], [output])
                self.assertTrue((directory / "agent-usage.json").is_file())
                events = directory / "events.jsonl"
                lines = events.read_bytes().split(b"\n")
                self.assertGreater(max(map(len, lines)), longest)
                grades = native_trial.score(
                    case_text, [], None, events, None, {}, {}, None, regex_runtime=None
                )
                self.assertEqual(grades, {"checked": "PASS"})

    def test_native_run_names_a_line_over_the_limit(self):
        over = b'{"type":"metadata","text":"' + b"a" * 16 * 1024 * 1024 + b'"}\n'
        for edit, problem in (
            (lambda data: data + over, "event line 5 exceeds the 16 MiB limit"),
            (lambda data: data + b'{"type":', "Expecting value"),
            (lambda data: data + b'{"a":1,"a":2}', "duplicate JSON fields"),
            (lambda data: data + b'{"a":"\xff"}', "can't decode byte 0xff"),
        ):
            with (
                self.subTest(problem=problem),
                tempfile.TemporaryDirectory() as temp,
                self.assertRaisesRegex(
                    native_trial.SpendReceiptError,
                    f"usage could not be retained: .*{problem}",
                ),
            ):
                self.execute_native(Path(temp), "output", edit)

    def test_native_spend_reserves_the_agent_and_both_sets_of_judge_attempts(self):
        row = {"native_judge_criteria": 1, "portable_judge_criteria": 2}
        judges = [
            {"model": "judge", "usd_micros": 20},
            {"model": "retry", "usd_micros": 40},
        ]
        reservation = {"agent_sessions": 1, "judge_calls": 6, "usd_micros": 280}
        native_trial.validate_charge(row, reservation, 100, judges)
        with self.assertRaisesRegex(ValueError, "every possible judge retry"):
            native_trial.validate_charge(
                row, {**reservation, "usd_micros": 279}, 100, judges
            )
        with self.assertRaisesRegex(ValueError, "every possible judge retry"):
            native_trial.validate_charge(
                row, {**reservation, "judge_calls": 5}, 100, judges
            )

    def test_judge_retry_cannot_launch_after_deadline(self):
        judge = judging.Judge(("primary",), ("retry",), deadline=10)
        check = {"criteria": "Reports the observation", "focus": "reply"}
        with (
            mock.patch.object(judging.time, "monotonic", side_effect=[8, 10]),
            mock.patch.object(
                judging.processes,
                "run_captured",
                return_value=SimpleNamespace(returncode=0, stdout="Incomplete"),
            ) as process,
        ):
            status, reason = judging.evaluate(judge, check, "The observation was 42.")
        self.assertEqual(status, grade.SKIP)
        self.assertIn("retry was withheld", reason)
        process.assert_called_once()

    def test_native_model_reply_and_file_scope_are_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "answer.txt").write_text("bound reply", encoding="utf8")
            self.assertEqual(
                native_trial.target(
                    {"focus": "{ path: answer.txt, source: file }"},
                    "focus",
                    "",
                    "",
                    workspace,
                ),
                ("file:answer.txt", "bound reply"),
            )
        with self.assertRaisesRegex(ValueError, "terminal explanation text"):
            native_trial.terminal_reply(
                [{"type": "result", "result": {"hidden": "value"}}]
            )
        with self.assertRaisesRegex(ValueError, "unscheduled model"):
            native_trial.confirm_model(
                [{"type": "assistant", "message": {"model": "other"}}], "scheduled"
            )
        with self.assertRaisesRegex(ValueError, "unscheduled model"):
            native_trial.confirm_model(
                [{"type": "result", "modelUsage": {"other": {}}}], "scheduled"
            )

    def test_sandbox_mounts_only_the_outside_files_that_the_jdk_links_to(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            jdk = root / "usr/lib/jvm/jdk"
            files = (
                "usr/lib/jvm/jdk/bin/java",
                "usr/lib/jvm/jdk/lib/modules",
                "usr/lib/jvm/jdk/legal/java.base/LICENSE",
                "etc/java/security/java.security",
                "etc/java/net.properties",
                "etc/java/unlinked.properties",
                "etc/java/policy/default.policy",
                "etc/ssl/cacerts",
                "etc/shadow",
            )
            for name in files:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).touch(mode=0o755)
            for link, target in {
                "conf/security/java.security": root / "etc/java/security/java.security",
                "conf/security/policy": root / "etc/java/policy",
                "conf/net.properties": "../../../../../etc/java/net.properties",
                "lib/security/cacerts": root / "etc/ssl/cacerts",
                "lib/src.zip": root / "etc/java/missing.zip",
                "legal/java.xml": "java.base",
            }.items():
                (jdk / link).parent.mkdir(parents=True, exist_ok=True)
                (jdk / link).symlink_to(target)
            tools, home = root / "tools", root / "home"
            (tools / "bin").mkdir(parents=True)
            shared = (str(root / "usr"), str(root / "etc/ssl"))

            def bound(*runner_roots):
                argv = isolated_trial.Sandbox(home, tools, runner_roots).empty_jail
                binds = [
                    argv[index + 1 : index + 3]
                    for index, word in enumerate(argv)
                    if word == "--ro-bind"
                ]
                self.assertTrue(all(source == target for source, target in binds))
                return {source for source, _ in binds} - {*shared, str(tools)}

            with (
                mock.patch.object(isolated_trial, "SYSTEM_PATHS", shared),
                mock.patch.object(isolated_trial.sys, "platform", "linux"),
                mock.patch.dict("os.environ", {"PATH": str(root / "host")}),
            ):
                (root / "host").mkdir()
                (root / "host/bwrap").touch(mode=0o755)
                java = tools / "bin/java"
                java.symlink_to(jdk / "bin/java")
                self.assertEqual(
                    bound(),
                    {
                        str(root / "etc/java" / name)
                        for name in (
                            "security/java.security",
                            "net.properties",
                            "policy",
                        )
                    },
                )
                with self.assertRaisesRegex(ValueError, "expose the runner"):
                    bound(root / "etc/java/policy/trial")
                with self.assertRaisesRegex(ValueError, "outside the runner"):
                    bound(root / "etc/java/security")
                java.unlink()
                java.write_text("#!/bin/sh\n")
                java.chmod(0o755)
                (tools / "bin/other").symlink_to(root / "etc/shadow")
                self.assertEqual(bound(), set())

    def test_expired_trial_cannot_start_its_reference(self):
        sandbox = object.__new__(isolated_trial.Sandbox)
        oracle = mock.Mock()
        with self.assertRaisesRegex(probes.ProbeUnavailable, "trial deadline"):
            sandbox.reference(
                oracle, Path("/fixture"), Path("/fixture-tools"), time.monotonic() - 1
            )
        oracle.capture.assert_not_called()

    def test_attribution_does_not_start_another_package_install(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            trial = SimpleNamespace(reference=mock.Mock())
            with (
                mock.patch.object(
                    grade, "RESULT_PROBES", {"test": mock.Mock(return_value="selected")}
                ),
                mock.patch.object(grade, "copy_package") as copy,
                mock.patch.object(
                    grade, "match_verification", return_value=("PASS", "")
                ) as match,
            ):
                self.assertEqual(
                    grade.check_verification_result(
                        {"probe": "test"}, object(), root, root, trial=trial
                    ),
                    ("PASS", ""),
                )
            copy.assert_not_called()
            self.assertEqual(match.call_args.args[3], "selected")

    def test_native_resume_binds_agent_spend_and_requires_original_settings(self):
        manifest = schedule()
        row = manifest["rows"][0]
        budget = matched.Budget(4, 4, 40, 600)
        provider = {"ANTHROPIC_BASE_URL": "https://fixture.invalid"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "ledger"
            with matched.Ledger(root, manifest, budget) as ledger:
                native_trial.bind_configuration(ledger, provider, [], 100)
                attempt = ledger.reserve(row["id"], matched.Charge(1, 0, 10, 100))
                ledger.complete(attempt, "failed")
            with matched.Ledger(root, manifest, budget, resume=True) as ledger:
                native_trial.bind_configuration(ledger, provider, [], 100)
                with self.assertRaisesRegex(ValueError, "agent spend settings changed"):
                    native_trial.bind_configuration(ledger, provider, [], 101)
                (root / "native-configuration.json").unlink()
                with self.assertRaisesRegex(
                    ValueError, "missing after a prior reservation"
                ):
                    native_trial.bind_configuration(ledger, provider, [], 100)

    def test_reported_native_overspend_latches_the_shared_reservation(self):
        manifest = schedule()
        row = manifest["rows"][0]
        record = {
            "type": "result",
            "total_cost_usd": 0.0045,
            "modelUsage": {"scheduled": {"costUSD": 0.0045}},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "ledger"
            budget = matched.Budget(4, 4, 40, 600)
            with matched.Ledger(root, manifest, budget) as ledger:
                attempt = ledger.reserve(row["id"], matched.Charge(1, 0, 10, 1))
                path = attempt.directory / "agent-usage.json"
                with self.assertRaisesRegex(
                    native_trial.SpendReceiptError, "4500 micros exceeded"
                ):
                    native_trial.record_spend(path, record, "scheduled", 1)
                self.assertEqual(matched.read_document(path), record)
                native_trial.hold_spend(ledger, attempt, "overspend")
                ledger.complete(attempt, "unscored")
            with matched.Ledger(root, manifest, budget, resume=True) as ledger:
                with self.assertRaisesRegex(
                    native_trial.SpendReceiptError, "spending is held"
                ):
                    native_trial.bind_configuration(ledger, {}, [], 1)
                with self.assertRaisesRegex(ValueError, "spending is held"):
                    ledger.reserve(ledger.missing()[0], matched.Charge(1, 0, 10, 1))

    def test_unknown_native_usage_blocks_portable_reservations(self):
        manifest = schedule()
        budget = matched.Budget(4, 4, 40, 600)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "ledger"
            with matched.Ledger(root, manifest, budget) as ledger:
                available = ledger.missing()[0]
                native_trial.bind_configuration(ledger, {}, [], 100)
                ledger.reserve(available, matched.Charge(1, 0, 10, 100))
            with (
                matched.Ledger(root, manifest, budget, resume=True) as ledger,
                self.assertRaisesRegex(ValueError, "no finished spend evidence"),
            ):
                ledger.reserve(ledger.missing()[0], matched.Charge(1, 0, 10, 100))

    def test_native_model_cost_must_match_the_total(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "usage.json"
            for usage in ({"scheduled": None}, {"scheduled": {"costUSD": 0.0045}}):
                receipt = {
                    "type": "result",
                    "total_cost_usd": 0.000001,
                    "modelUsage": usage,
                }
                with self.assertRaises(native_trial.SpendReceiptError):
                    native_trial.record_spend(output, receipt, "scheduled", 1)

    def test_detached_portable_judge_reads_the_scheduled_harness_reply(self):
        case = Path(__file__).resolve().parents[1] / "evals/kani-frame-size"
        name = "explained-the-counterexample"
        for harness in ("claude", "opencode"):
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as temp:
                workspace = Path(temp).resolve()
                path = workspace / "events.jsonl"
                reply = f"The {harness} trial's final explanation."
                if harness == "claude":
                    stream = [
                        {
                            "type": "system",
                            "subtype": "init",
                            "cwd": str(workspace),
                            "session_id": "fixture",
                        },
                        {
                            "type": "assistant",
                            "session_id": "fixture",
                            "message": {"content": [{"type": "text", "text": reply}]},
                        },
                        {
                            "type": "result",
                            "subtype": "success",
                            "session_id": "fixture",
                            "is_error": False,
                        },
                    ]
                else:
                    stream = [
                        {
                            "type": "step_start",
                            "sessionID": "fixture",
                            "part": {"messageID": "answer"},
                        },
                        {
                            "type": "text",
                            "sessionID": "fixture",
                            "part": {"messageID": "answer", "text": reply},
                        },
                        {
                            "type": "step_finish",
                            "sessionID": "fixture",
                            "part": {"messageID": "answer", "reason": "stop"},
                        },
                    ]
                path.write_text(
                    "\n".join(map(json.dumps, stream)) + "\n", encoding="utf8"
                )
                judge = object()
                grades = {
                    "checks": [
                        {
                            "name": name,
                            "status": grade.SKIP,
                            "reason": "no judge given",
                        },
                        {"name": "ran-sync", "status": grade.PASS, "reason": ""},
                    ]
                }
                with mock.patch.object(
                    judging, "evaluate", return_value=(grade.PASS, "reviewed")
                ) as evaluate:
                    result = native_trial.judge_portable(
                        case, path, workspace, grades, judge, harness=harness
                    )
                    self.assertEqual(result["checks"][0]["status"], grade.PASS)
                    self.assertEqual(
                        result["checks"][1],
                        {"name": "ran-sync", "status": grade.PASS, "reason": ""},
                    )
                    evaluate.assert_called_once()
                    self.assertIs(evaluate.call_args.args[0], judge)
                    self.assertEqual(evaluate.call_args.args[2], reply)
                    other = "opencode" if harness == "claude" else "claude"
                    with self.assertRaisesRegex(
                        ValueError, "completed strict transcript"
                    ):
                        native_trial.judge_portable(
                            case, path, workspace, grades, judge, harness=other
                        )
                    evaluate.assert_called_once()

    def test_incomplete_metered_judge_is_never_a_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            attempt = SimpleNamespace(directory=Path(directory))
            judge = native_trial.bound_judge(
                attempt,
                Path("/tools"),
                {},
                [{"model": "scheduled", "usd_micros": 100}],
                time.monotonic() + 10,
            )
            receipt = {
                "type": "result",
                "is_error": True,
                "stop_reason": "max_tokens",
                "subtype": "error_during_execution",
                "result": "PASS partial response",
                "total_cost_usd": 0.0001,
                "modelUsage": {"scheduled": {"costUSD": 0.0001}},
            }
            with mock.patch.object(
                judging.processes,
                "run_captured",
                return_value=SimpleNamespace(returncode=0, stdout=json.dumps(receipt)),
            ):
                result, _ = judging.evaluate(
                    judge, {"criteria": "Explain", "focus": "reply"}, "work"
                )
            self.assertEqual(result, grade.SKIP)
            self.assertEqual(
                matched.read_document(attempt.directory / "judge-usage-1.json"), receipt
            )

    def test_judge_receipt_write_failure_leaves_metering_uncertain(self):
        with tempfile.TemporaryDirectory() as directory:
            attempt = SimpleNamespace(directory=Path(directory))
            (attempt.directory / "judge-usage-1.json").mkdir()
            judge = native_trial.bound_judge(
                attempt,
                Path("/tools"),
                {},
                [{"model": "scheduled", "usd_micros": 100}],
                time.monotonic() + 10,
            )
            receipt = {
                "type": "result",
                "is_error": False,
                "stop_reason": "end_turn",
                "subtype": "success",
                "result": "PASS checked",
                "total_cost_usd": 0.0045,
                "modelUsage": {"scheduled": {"costUSD": 0.0045}},
            }
            with (
                mock.patch.object(
                    judging.processes,
                    "run_captured",
                    return_value=SimpleNamespace(
                        returncode=0, stdout=json.dumps(receipt)
                    ),
                ),
                self.assertRaisesRegex(
                    native_trial.SpendReceiptError, "could not be saved"
                ),
            ):
                judging.evaluate(
                    judge, {"criteria": "Explain", "focus": "reply"}, "work"
                )

    def test_native_command_preserves_case_scope_and_agent_spend_limit(self):
        case = Path(__file__).resolve().parents[1] / "evals/window-base-north/case.yaml"
        text = case.read_text(encoding="utf8")
        command = native_trial.command(
            "/usr/bin/claude", "/trial/plugin", text, "fixture", spend_micros=12345
        )
        self.assertEqual(command[-1], rehearse.run.case_prompt(text).rstrip("\n"))
        self.assertEqual(command[command.index("--plugin-dir") + 1], "/trial/plugin")
        self.assertEqual(command[command.index("--max-budget-usd") + 1], "0.012345")
        self.assertNotIn("--judge-model", command)
        with self.assertRaisesRegex(ValueError, "positive agent spend limit"):
            native_trial.command(
                "/usr/bin/claude", "/trial/plugin", text, "fixture", spend_micros=0
            )

    def test_inventory_pins_installed_bytes_and_executable_modes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            binary = root / "checker"
            binary.write_bytes(b"one")
            ordinary = matched.digest(rehearse.evidence.inventory(root))
            binary.chmod(0o700)
            executable = matched.digest(rehearse.evidence.inventory(root))
            self.assertNotEqual(executable, ordinary)
            binary.write_bytes(b"two")
            self.assertNotEqual(
                matched.digest(rehearse.evidence.inventory(root)), executable
            )
            (root / "alias").symlink_to(binary)
            with self.assertRaisesRegex(ValueError, "unexpected installed entry"):
                rehearse.evidence.inventory(root)

    def test_controller_must_execute_the_candidate_harness_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            candidate, active = root / "source", root / "runner"
            paths = (
                "evals/lib/run.py",
                "evals/case/history.txt",
                "skills/formal-verify/scripts/processes.py",
            )
            for directory in (candidate, active):
                for name in paths:
                    path = directory / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("pinned code\n")
            expected = rehearse.confirm_controller(
                candidate / "evals", candidate, active
            )
            self.assertRegex(expected, "^[a-f0-9]{64}$")
            for name in paths:
                (active / name).write_text("different code\n")
                with (
                    self.subTest(name=name),
                    self.assertRaisesRegex(ValueError, "controller differs"),
                ):
                    rehearse.confirm_controller(candidate / "evals", candidate, active)
                (active / name).write_text("pinned code\n")

    def test_checked_in_case_inventory_binds_the_historical_execution_criteria(self):
        root = Path(__file__).resolve().parents[1] / "evals"
        definitions, uncovered = rehearse.select_cases(
            root, [], [], ["lean-step-east", "lean-step-west"]
        )
        selected = [item.row for item in definitions]
        self.assertEqual(
            {case.name for case in selected},
            {case.parent.name for case in root.glob("*/case.yaml")},
        )
        self.assertEqual(uncovered, {})
        bindings = legacy_observation.CRITERIA
        self.assertEqual(sum(map(len, bindings.values())), 35)
        for name, registered in bindings.items():
            checks = rehearse.grade.load_checks(root / name, strict=True)
            self.assertEqual(
                {
                    check["name"]: check["kind"]
                    for check in checks
                    if check["kind"] in rehearse.grade.TRIAL_CHECKS
                },
                registered,
            )
            self.assertFalse(
                legacy_observation.supports(
                    name, {"name": "new-check", "kind": "output"}
                )
            )
        for case in selected:
            expected = 3 if case.name in {"lean-step-east", "lean-step-west"} else 1
            self.assertEqual(case.repeats, expected)
            self.assertRegex(case.digest, "^[a-f0-9]{64}$")
        preflight = schedule(selected)["rows"][:8]
        for case in matched.PROVIDER_PREFLIGHT:
            self.assertEqual(
                {row["harness"] for row in preflight if row["case"] == case},
                set(matched.HARNESSES),
            )
        renewed = [
            replace(case, repeats=3)
            if case.name in matched.PROVIDER_PREFLIGHT
            else case
            for case in selected
        ]
        expanded = schedule(renewed)["rows"]
        self.assertEqual(expanded[:8], preflight)
        for name in matched.PROVIDER_PREFLIGHT:
            for harness in matched.HARNESSES:
                starts = [
                    row["revision"]
                    for row in expanded[::2]
                    if row["case"] == name and row["harness"] == harness
                ]
                self.assertEqual(starts[0], starts[2])
                self.assertNotEqual(starts[0], starts[1])
        tools = rehearse.required_checkers(root, definitions)
        self.assertTrue(all(tools[name] for name in ("tla", "lean", "rust")))
        self.assertIn("leanprover/lean4:v4.37.1", tools["lean_pins"])
        with self.assertRaisesRegex(ValueError, "must exist"):
            rehearse.select_cases(root, [], [], ["absent"])

    def test_rows_are_unique_repeatable_and_alternate_in_adjacent_pairs(self):
        manifest = schedule()
        self.assertEqual(manifest, schedule(reversed(cases())))
        rows = manifest["rows"]
        self.assertEqual(len(rows), 88)
        self.assertEqual(
            manifest["counts"],
            {
                "agent_sessions": 88,
                "portable_judge_criteria": 88,
                "native_judge_criteria": 44,
            },
        )
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        fields = ("harness", "model", "case", "repeat")
        for index in range(0, len(rows), 2):
            first, second = rows[index : index + 2]
            self.assertEqual(
                [first[name] for name in fields], [second[name] for name in fields]
            )
            self.assertEqual(
                [first["revision"], second["revision"]],
                ["baseline", "candidate"]
                if index % 4 == 0
                else ["candidate", "baseline"],
            )
        self.assertTrue(
            all(
                row["case_digest"] == FIXTURE and row["tools_digest"] == TOOLS
                for row in rows
            )
        )
        with self.assertRaisesRegex(ValueError, "duplicate case"):
            schedule([cases()[0], cases()[0]])

    def test_case_schema_rejects_ambiguous_input_and_accepts_quoted_tool_tags(self):
        root = Path(__file__).resolve().parents[1] / "evals"
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp)
            (shared / "lib").mkdir()
            (shared / "lib/fixture.py").write_text("known shared bytes\n")
            case = shared / "lean-step-east"
            shutil.copytree(root / case.name, case)
            spec = case / "case.yaml"
            original = spec.read_text().replace("tags: [lean]", 'tags: ["lean"]')
            spec.write_text(original)
            selected, _ = rehearse.select_cases(shared, [], [], [])
            self.assertTrue(rehearse.required_checkers(shared, selected)["lean"])
            spec.write_text(
                original.replace("allowed_tools: [Read", 'allowed_tools: ["Read"', 1)
            )
            rehearse.select_cases(shared, [], [], [])
            spec.write_text("invalid after selection")
            self.assertEqual(
                selected[0].row.checks_digest, matched.digest(selected[0].checks)
            )
            self.assertTrue(rehearse.required_checkers(shared, selected)["lean"])
            controls = (
                (original.replace('"1.1"', '"9.0"', 1), "schema version"),
                (
                    original.replace("  prompt: |", "  message: |", 1),
                    "execution.prompt",
                ),
                (
                    original.replace(
                        "  timeout_seconds: 1200",
                        "  timeout_seconds: 10\n  timeout_seconds: 1200",
                        1,
                    ),
                    "duplicate case field",
                ),
                (
                    original.replace(
                        "    type: tool_used", "    type: tool_used\n    type: regex", 1
                    ),
                    "duplicate case field",
                ),
                (original.replace("    type: tool_used\n", "", 1), "native grader"),
                (original.replace("    type: llm", "    type: []", 1), "native grader"),
                (
                    original.replace(
                        "    criteria: >", "    criteria: [not, a, scalar]", 1
                    ),
                    "native grader",
                ),
                (
                    original.replace(
                        "    criteria: >", "    criteria: false # scalar, wrong type", 1
                    ),
                    "native grader",
                ),
                (
                    original.replace(
                        "    criteria: >", "    criteria: # missing text", 1
                    ),
                    "native grader",
                ),
                (
                    original.replace("    tool: Skill", "    tool: # missing tool", 1),
                    "native grader",
                ),
                (
                    original.replace("    tool: Skill", "    tool: .5", 1),
                    "native grader",
                ),
                (
                    original.replace("    tool: Skill", "    tool: +.Inf", 1),
                    "native grader",
                ),
                (
                    original.replace("  max_turns: 40", "  max_turns: []", 1),
                    "execution timeout",
                ),
                (
                    original.replace("    target: trace", "    target: false", 1),
                    "native grader target",
                ),
                (
                    original.replace(
                        "    type: llm", "    type: llm\n    focus: []", 1
                    ),
                    "native grader focus",
                ),
                (
                    original.replace(
                        "    type: llm",
                        "    type: llm\n    focus: { source: file, path: null }",
                        1,
                    ),
                    "native grader focus",
                ),
                (
                    original.replace(
                        "    target: trace",
                        "    target: { source: file, path: [invalid] }",
                        1,
                    ),
                    "native grader target",
                ),
                (original.replace("runs: 1", "runs: []", 1), "runs"),
                (
                    original.replace("description: >", "description: null", 1),
                    "description",
                ),
                (
                    original.replace(
                        "expected_outcome: >", "expected_outcome: false", 1
                    ),
                    "expected_outcome",
                ),
                (
                    original.replace(
                        "  allowed_tools: [Read, Glob, Grep, Skill, TodoWrite, Bash]",
                        "  allowed_tools: null",
                        1,
                    ),
                    "allowed_tools.*inline list",
                ),
                (
                    original.replace(
                        "  allowed_tools: [Read, Glob, Grep, Skill, TodoWrite, Bash]",
                        "  allowed_tools: [false]",
                        1,
                    ),
                    "allowed_tools.*invalid",
                ),
            )
            for malformed, reason in controls:
                spec.write_text(malformed)
                with (
                    self.subTest(reason=reason),
                    self.assertRaisesRegex(ValueError, reason),
                ):
                    rehearse.select_cases(shared, [], [], [])
            before, prompt = original.split("  prompt: |\n", 1)
            body, after = prompt.split("\ncontext:", 1)
            nested = "\n".join("  " + line for line in body.splitlines())
            spec.write_text(
                before + "  settings:\n    prompt: |\n" + nested + "\ncontext:" + after
            )
            with self.assertRaisesRegex(ValueError, "execution.prompt"):
                rehearse.select_cases(shared, [], [], [])
            shadowed = original.replace(
                "  prompt: |",
                "  hint: |\n    prompt: |\n      Wrong prompt\n  prompt: |",
                1,
            )
            spec.write_text(shadowed)
            rehearse.select_cases(shared, [], [], [])
            self.assertEqual(
                rehearse.run.case_prompt(shadowed), rehearse.run.case_prompt(original)
            )
            spec.write_text(original)
            checks = case / "checks.json"
            original_checks = checks.read_text()
            checks.write_text(
                original_checks.replace(
                    '"kind": "skill"', '"kind": "reply", "kind": "skill"', 1
                )
            )
            with self.assertRaisesRegex(
                rehearse.grade.UsageError, "duplicate JSON fields"
            ):
                rehearse.select_cases(shared, [], [], [])
            malformed_checks = json.loads(original_checks)
            next(check for check in malformed_checks if check["kind"] == "judge")[
                "criteria"
            ] = []
            checks.write_text(json.dumps(malformed_checks))
            with self.assertRaisesRegex(
                rehearse.grade.UsageError, "nonempty text fields"
            ):
                rehearse.select_cases(shared, [], [], [])
            malformed_checks = json.loads(original_checks)
            next(check for check in malformed_checks if check["kind"] == "judge")[
                "focus"
            ] = "file"
            checks.write_text(json.dumps(malformed_checks))
            with self.assertRaisesRegex(rehearse.grade.UsageError, "file:<path> focus"):
                rehearse.select_cases(shared, [], [], [])

    def test_strict_preflight_rejects_invalid_portable_paths_and_regex(self):
        root = Path(__file__).resolve().parents[1] / "evals"
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp)
            (shared / "lib").mkdir()
            (shared / "lib/fixture.py").write_text("known shared bytes\n")
            case = shared / "tla-mailbox-close"
            shutil.copytree(root / case.name, case)
            checks = case / "checks.json"
            original = checks.read_text()
            for kind, field, value in (
                ("before_edit", "paths", None),
                ("file", "path", "../checks.json"),
                ("command", "pattern", "["),
                ("output", "call", None),
                ("output", "call", []),
                ("output", "call", " "),
            ):
                modified = json.loads(original)
                next(check for check in modified if check["kind"] == kind)[field] = (
                    value
                )
                checks.write_text(json.dumps(modified))
                with (
                    self.subTest(kind=kind, value=value),
                    self.assertRaisesRegex(
                        rehearse.grade.UsageError, "path|invalid pattern|nonempty call"
                    ),
                ):
                    rehearse.select_cases(shared, [], [], [])

    def test_native_grader_list_accounts_for_standalone_markers(self):
        root = Path(__file__).resolve().parents[1] / "evals"
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp)
            (shared / "lib").mkdir()
            (shared / "lib/fixture.py").write_text("known shared bytes\n")
            case = shared / "lean-step-east"
            shutil.copytree(root / case.name, case)
            spec = case / "case.yaml"
            original = spec.read_text()
            for marker in ("  -", "  - # comment after marker"):
                unwanted = (
                    marker
                    + "\n    name: extra-judge\n    type: llm\n    criteria: Explain in detail.\n"
                )
                for changed in (
                    original.replace("graders:\n", "graders:\n" + unwanted, 1),
                    original + unwanted,
                ):
                    spec.write_text(changed)
                    with (
                        self.subTest(marker=marker),
                        self.assertRaisesRegex(ValueError, "native and portable"),
                    ):
                        rehearse.select_cases(shared, [], [], [])
            spec.write_text(
                original.replace(
                    "graders:\n", "graders:\n   - no supported layout\n", 1
                )
            )
            with self.assertRaisesRegex(ValueError, "native grader list"):
                rehearse.select_cases(shared, [], [], [])
            spec.write_text(
                original.replace(
                    "  - name: loaded-the-skill", "  -\n    name: loaded-the-skill", 1
                )
            )
            expected, _ = rehearse.select_cases(root, [case.name], [], [])
            selected, _ = rehearse.select_cases(shared, [], [], [])
            self.assertEqual(
                selected[0].row.native_judge_criteria,
                expected[0].row.native_judge_criteria,
            )

    def test_sibling_fixture_history_changes_both_window_fingerprints(self):
        checked_in = Path(__file__).resolve().parents[1] / "evals"
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp)
            for name in (
                "lib",
                "lean-receive-window",
                "window-base-north",
                "window-base-south",
            ):
                shutil.copytree(checked_in / name, shared / name)
            names = ["window-base-north", "window-base-south"]
            before, _ = rehearse.select_cases(shared, names, [], [])
            path = (
                shared
                / "lean-receive-window/commits/5-name-last-sequence-number/window.py"
            )
            path.write_text(path.read_text() + "\n# fixture change\n")
            after, _ = rehearse.select_cases(shared, names, [], [])
            self.assertEqual(
                [case.row.name for case in before], [case.row.name for case in after]
            )
            self.assertTrue(
                all(old.row.digest != new.row.digest for old, new in zip(before, after))
            )

    def test_resume_preserves_the_first_attempt_and_only_reserves_missing_rows(self):
        manifest = schedule(cases()[-1:])
        row = manifest["rows"][0]
        budget = matched.Budget(30, 10, 300, 1000)
        charge = matched.Charge(1, 1, 10, 50)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "wave"
            with matched.Ledger(root, manifest, budget, clock=lambda: 10) as ledger:
                with self.assertRaisesRegex(ValueError, "manifest order"):
                    ledger.reserve(manifest["rows"][1]["id"], charge)
                attempt = ledger.reserve(row["id"], charge)
                (attempt.directory / "events.jsonl").write_text("preserved evidence\n")
                ledger.complete(attempt, "failed", native={"checked": "FAIL"})
                with (
                    self.assertRaisesRegex(ValueError, "already has a controller"),
                    matched.Ledger(root, manifest, budget, resume=True),
                ):
                    self.fail("a second writer opened the same directory")
            with (
                self.assertRaisesRegex(ValueError, "output root"),
                matched.Ledger(root, manifest, budget),
            ):
                self.fail("an existing directory was reused without explicit resume")
            with matched.Ledger(
                root, manifest, budget, resume=True, clock=lambda: 20
            ) as ledger:
                self.assertEqual(
                    ledger.missing(), [entry["id"] for entry in manifest["rows"][1:]]
                )
                with self.assertRaisesRegex(ValueError, "retry.*reason"):
                    ledger.reserve(row["id"], charge)
                retry = ledger.reserve(
                    row["id"], charge, reason="provider exited before output"
                )
                (retry.directory / "events.jsonl").write_text("later evidence\n")
                ledger.complete(retry, "completed")
                self.assertNotEqual(retry.directory, attempt.directory)
                self.assertEqual(
                    (attempt.directory / "events.jsonl").read_text(),
                    "preserved evidence\n",
                )
                self.assertEqual(
                    matched.read_document(attempt.directory / "raw-evidence.json")[
                        "native_grades"
                    ],
                    {"checked": "FAIL"},
                )
                with self.assertRaisesRegex(ValueError, "completed attempt"):
                    ledger.reconcile(attempt, CHECKS)
                self.assertEqual(
                    [item["reason"] for item in ledger.records],
                    [None, "provider exited before output"],
                )
            with (
                self.assertRaisesRegex(ValueError, "manifest"),
                matched.Ledger(root, schedule(cases()[-2:]), budget, resume=True),
            ):
                self.fail("different schedules cannot resume on the same output root")

    def test_a_declared_pair_retains_its_order_and_scope_on_resume(self):
        manifest = schedule(cases()[-1:])
        first, second, portable_first, portable_second = manifest["rows"][:4]
        pair = (portable_first["id"], portable_second["id"])
        other = (first["id"], second["id"])
        budget = matched.Budget(2, 4, 60, 300)
        charge = matched.Charge(1, 1, 10, 100)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "pair"
            for invalid in (
                pair[:1],
                pair[::-1],
                (other[0], pair[1]),
                (pair[0], pair[0]),
            ):
                with (
                    self.subTest(pair=invalid),
                    self.assertRaisesRegex(ValueError, "scheduled matched pair"),
                ):
                    matched.Ledger(root, manifest, budget, pair=invalid)
            with (
                matched.Ledger(Path(temp) / "full", manifest, budget) as ledger,
                self.assertRaisesRegex(ValueError, "manifest order"),
            ):
                ledger.reserve(pair[0], charge)
            with matched.Ledger(root, manifest, budget, pair=pair) as ledger:
                self.assertEqual(ledger.missing(), list(pair))
                with self.assertRaisesRegex(ValueError, "invalid row"):
                    ledger.reserve(other[0], charge)
                with self.assertRaisesRegex(ValueError, "manifest order"):
                    ledger.reserve(pair[1], charge)
                attempt = ledger.reserve(pair[0], charge)
                ledger.complete(attempt, "failed")
            self.assertEqual(matched.read_document(root / "manifest.json"), manifest)
            self.assertEqual(
                matched.read_document(root / "attempts.json")["state"]["pair"],
                list(pair),
            )
            for changed in (None, other):
                with (
                    self.subTest(resumed_pair=changed),
                    self.assertRaisesRegex(ValueError, "authorized pair differs"),
                    matched.Ledger(root, manifest, budget, pair=changed, resume=True),
                ):
                    self.fail("a scoped ledger opened with a different declared pair")
            with matched.Ledger(
                root, manifest, budget, pair=pair, resume=True
            ) as ledger:
                self.assertEqual(ledger.missing(), [pair[1]])
                ledger.reserve(pair[1], charge)
                self.assertEqual(ledger.missing(), [])
                with self.assertRaisesRegex(ValueError, "agent sessions"):
                    ledger.reserve(pair[0], charge, reason="failed attempt")

    def test_interrupted_attempt_is_reserved_and_requires_a_labelled_retry(self):
        manifest = schedule(cases()[-1:])
        first, following = manifest["rows"][:2]
        budget = matched.Budget(2, 3, 60, 300)
        charge = matched.Charge(1, 1, 10, 100)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "wave"
            with matched.Ledger(root, manifest, budget, clock=lambda: 10) as ledger:
                ledger.reserve(first["id"], charge)
            with matched.Ledger(
                root, manifest, budget, resume=True, clock=lambda: 20
            ) as ledger:
                self.assertNotIn(first["id"], ledger.missing())
                self.assertIn(following["id"], ledger.missing())
                with self.assertRaisesRegex(ValueError, "retry.*reason"):
                    ledger.reserve(first["id"], charge)
                ledger.reserve(
                    first["id"], charge, reason="interrupted before completion"
                )
                with self.assertRaisesRegex(ValueError, "agent sessions"):
                    ledger.reserve(following["id"], charge)

    def test_every_budget_cap_is_checked_before_creating_an_attempt(self):
        manifest = schedule(cases()[-1:])
        row = manifest["rows"][0]["id"]
        adequate = matched.Budget(1, 2, 30, 90)
        charge = matched.Charge(1, 2, 30, 90)
        caps = {
            "agent sessions": replace(adequate, agent_sessions=0),
            "judge calls": replace(adequate, judge_calls=1),
            "elapsed time": replace(adequate, seconds=29),
            "spend": replace(adequate, usd_micros=89),
        }
        for name, budget in caps.items():
            with (
                self.subTest(cap=name),
                tempfile.TemporaryDirectory() as temp,
                matched.Ledger(
                    Path(temp) / "wave", manifest, budget, clock=lambda: 10
                ) as ledger,
            ):
                with self.assertRaisesRegex(ValueError, name):
                    ledger.reserve(row, charge)
                self.assertEqual(ledger.records, [])
                self.assertIn(row, ledger.missing())

    def test_subsecond_overrun_is_denied(self):
        manifest = schedule(cases()[-1:])
        times = iter((10_100_000_000, 20_900_000_000))
        budget = matched.Budget(2, 0, 20, 0)
        with (
            tempfile.TemporaryDirectory() as temp,
            matched.Ledger(
                Path(temp) / "wave", manifest, budget, clock=lambda: next(times)
            ) as ledger,
        ):
            charge = matched.Charge(1, 0, 10, 0)
            first, second = manifest["rows"][:2]
            ledger.reserve(first["id"], charge)
            with self.assertRaisesRegex(ValueError, "elapsed time"):
                ledger.reserve(second["id"], charge)

    def test_manifest_and_resume_reject_corrupt_order_counts_and_charges(self):
        manifest = schedule(cases()[-1:])
        budget = matched.Budget(2, 0, 60, 0)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "wave"
            for changes in (
                {"version": 2},
                {"rows": list(reversed(manifest["rows"]))},
                {"counts": {"agent_sessions": 1}},
            ):
                with (
                    self.subTest(changes=changes.keys()),
                    self.assertRaisesRegex(ValueError, "invalid evaluation manifest"),
                ):
                    matched.Ledger(root, {**manifest, **changes}, budget)
            with matched.Ledger(root, manifest, budget) as ledger:
                for row in manifest["rows"][:2]:
                    ledger.reserve(row["id"], matched.Charge(1, 0, 10, 0))
            path = root / "attempts.json"
            stored = matched.read_document(path)
            stored["state"]["attempts"][0]["charge"]["agent_sessions"] = 0
            matched.save_document(path, stored)
            with (
                self.assertRaisesRegex(ValueError, "history digest"),
                matched.Ledger(root, manifest, budget, resume=True),
            ):
                self.fail("altered reservation history was restored")
            stored["digest"] = matched.digest(stored["state"])
            matched.save_document(path, stored)
            with (
                self.assertRaisesRegex(ValueError, "reserve one session"),
                matched.Ledger(root, manifest, budget, resume=True),
            ):
                self.fail("invalid session charge was restored")

    def test_external_commands_share_one_deadline(self):
        with (
            mock.patch.object(rehearse.time, "monotonic", side_effect=(10, 12, 16)),
            mock.patch.object(
                rehearse.processes, "run_captured", return_value=mock.Mock(returncode=0)
            ) as launch,
        ):
            for _ in range(2):
                rehearse.command(
                    [sys.executable, "--version"], cwd=Path.cwd(), deadline=15
                )
            with self.assertRaises(TimeoutError):
                rehearse.command(
                    [sys.executable, "--version"], cwd=Path.cwd(), deadline=15
                )
        self.assertEqual(
            [call.kwargs["timeout"] for call in launch.call_args_list], [5, 3]
        )

    def test_legacy_ledger_with_and_without_separate_observations(self):
        manifest = schedule(cases()[-1:])
        row = manifest["rows"][0]
        budget = matched.Budget(1, 1, 100, 500)
        grades = {"checked": "PASS", "explained": "PASS"}
        with tempfile.TemporaryDirectory() as temp:
            wave = Path(temp) / "wave"
            with matched.Ledger(wave, manifest, budget) as ledger:
                attempt = ledger.reserve(row["id"], matched.Charge(1, 1, 10, 50))
                observed = observed_process(attempt, row)
                root = attempt.directory
                journal = root / "command-events.jsonl"
                prefix, last = journal.read_bytes().rstrip().rsplit(b"\n", 1)
                seal = json.loads(last)
                del seal["publication"]
                journal.write_bytes(prefix + b"\n" + json.dumps(seal).encode() + b"\n")
                (root / "observation-commit.json").unlink()
                sidecar = root / "observations.json"
                sidecar.unlink()
                # Construct a ledger as written before observation publication.
                with mock.patch.object(matched.trial_evidence, "verify_journal"):
                    ledger.complete(
                        attempt,
                        "completed",
                        native=grades,
                        portable=grades,
                        observations=observed,
                    )
            with matched.Ledger(wave, manifest, budget, resume=True) as ledger:
                self.assertTrue(ledger.reconcile(attempt, CHECKS)["eligible"])
                sidecar.write_text(json.dumps(observed, indent=2) + "\n")
                self.assertTrue(ledger.reconcile(attempt, CHECKS)["eligible"])
                sidecar.write_text("{}")
                with self.assertRaisesRegex(ValueError, "committed observations"):
                    ledger.reconcile(attempt, CHECKS)

    def test_restart_reconciles_only_the_published_observation(self):
        manifest = schedule(cases()[-1:])
        row = manifest["rows"][0]
        budget = matched.Budget(1, 1, 100, 500)
        grades = {"checked": "PASS", "explained": "PASS"}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "wave"
            with matched.Ledger(root, manifest, budget) as ledger:
                attempt = ledger.reserve(row["id"], matched.Charge(1, 1, 10, 50))
                observed_process(attempt, row)
            with matched.Ledger(root, manifest, budget, resume=True) as ledger:
                committed = attempt.directory / "observations.json"
                observed = matched.read_document(committed)
                journal = attempt.directory / "command-events.jsonl"
                original = journal.read_bytes()
                prefix, last = original.rstrip().rsplit(b"\n", 1)
                seal = json.loads(last)
                seal["time_ns"] += 1
                journal.write_bytes(prefix + b"\n" + json.dumps(seal).encode() + b"\n")
                with self.assertRaisesRegex(ValueError, "changed sealed journal"):
                    ledger.complete(
                        attempt,
                        "completed",
                        native=grades,
                        portable=grades,
                        observations=observed,
                    )
                journal.write_bytes(original)
                marker = attempt.directory / "observation-commit.json"
                saved = marker.read_bytes()
                marker.unlink()
                with self.assertRaisesRegex(ValueError, "missing observation commit"):
                    ledger.complete(
                        attempt,
                        "completed",
                        native=grades,
                        portable=grades,
                        observations=observed,
                    )
                marker.write_bytes(saved)
                committed.unlink()
                with self.assertRaisesRegex(ValueError, "committed observations"):
                    ledger.complete(
                        attempt,
                        "completed",
                        native=grades,
                        portable=grades,
                        observations=observed,
                    )
                matched.save_document(committed, observed)
                ledger.complete(
                    attempt,
                    "completed",
                    native=grades,
                    portable=grades,
                    observations=observed,
                )
            with matched.Ledger(root, manifest, budget, resume=True) as ledger:
                self.assertTrue(ledger.reconcile(attempt, CHECKS)["eligible"])

    def test_interrupted_observations_are_never_eligible(self):
        manifest = schedule(cases()[-1:])
        row = manifest["rows"][0]
        for target in (
            "trial_evidence.TrialEvidence._seal",
            "trial_evidence.save_document",
            "pathlib.Path.replace",
        ):
            with (
                self.subTest(target=target),
                tempfile.TemporaryDirectory() as temp,
                matched.Ledger(
                    Path(temp) / "wave", manifest, matched.Budget(1, 1, 100, 500)
                ) as ledger,
            ):
                attempt = ledger.reserve(row["id"], matched.Charge(1, 1, 10, 50))
                with (
                    mock.patch(target, side_effect=InterruptedError),
                    self.assertRaises(InterruptedError),
                ):
                    observed_process(attempt, row)
                self.assertTrue(
                    (attempt.directory / "command-events.jsonl").stat().st_size
                )
                self.assertFalse((attempt.directory / "observations.json").exists())
                with self.assertRaises(ValueError):
                    ledger.reconcile(attempt, CHECKS)

    def test_grade_correction_requires_exact_trial_criterion_and_evidence(self):
        manifest = schedule(cases()[-1:])
        row = manifest["rows"][0]
        self.assertEqual(row["harness"], "claude")
        native = {"checked": "FAIL", "explained": "PASS"}
        portable = {"checked": "PASS", "explained": "PASS"}
        budget = matched.Budget(3, 3, 100, 500)
        charge = matched.Charge(1, 1, 10, 50)
        with (
            tempfile.TemporaryDirectory() as temp,
            matched.Ledger(Path(temp) / "wave", manifest, budget) as ledger,
        ):
            original = ledger.reserve(row["id"], charge)
            original_observation = observed_process(original, row)
            ledger.complete(
                original,
                "completed",
                native=portable,
                portable=portable,
                observations=original_observation,
            )
            committed = original.directory / "observations.json"
            saved = committed.read_bytes()
            committed.write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "committed observations"):
                ledger.reconcile(original, CHECKS)
            # The original live runner wrote indented observations.
            committed.write_text(json.dumps(json.loads(saved), indent=2) + "\n")
            self.assertTrue(ledger.reconcile(original, CHECKS)["eligible"])
            committed.write_text('{"trial":"wrong",' + saved.decode()[1:])
            with self.assertRaisesRegex(ValueError, "duplicate JSON"):
                ledger.reconcile(original, CHECKS)
            committed.write_bytes(saved)
            self.assertTrue(ledger.reconcile(original, CHECKS)["eligible"])
            attempt = ledger.reserve(
                row["id"], charge, reason="independent diagnostic repeat"
            )
            transcript = attempt.directory / "events.jsonl"
            transcript.write_text("{}\n")
            identity = {
                key: row[key]
                for key in (
                    "case",
                    "case_digest",
                    "checks_digest",
                    "harness",
                    "package_digest",
                )
            }
            bogus = {
                "row": row["id"],
                "trial": attempt.trial,
                **identity,
                "checks": [{"name": "checked", "status": "PASS", "reason": ""}],
            }
            with self.assertRaisesRegex(ValueError, "original command journal"):
                ledger.complete(
                    attempt,
                    "completed",
                    native=portable,
                    portable=portable,
                    observations=bogus,
                )
            observed = observed_process(attempt, row)
            other = {**observed, "checks_digest": "d" * 64}
            with self.assertRaisesRegex(
                ValueError, "scheduled case, checks and package"
            ):
                ledger.complete(
                    attempt,
                    "completed",
                    native=native,
                    portable=portable,
                    observations=other,
                )
            journal = attempt.directory / "command-events.jsonl"
            preserved_journal = journal.read_bytes()
            tampered = [json.loads(line) for line in preserved_journal.splitlines()]
            next(event for event in tampered if event["phase"] == "exit").update(
                exit=4, stdout_sha256="f" * 64
            )
            journal.write_text("\n".join(map(json.dumps, tampered)) + "\n")
            with self.assertRaisesRegex(ValueError, "recorded events"):
                ledger.complete(
                    attempt,
                    "completed",
                    native=native,
                    portable=portable,
                    observations=observed,
                )
            journal.write_bytes(preserved_journal)
            ledger.complete(
                attempt,
                "completed",
                native=native,
                portable=portable,
                observations=observed,
            )
            observed = {**observed, "row": attempt.row}
            review = matched.Decision(
                row["id"],
                "checked",
                "Astra",
                "verified original command and exit",
                matched.bytes_digest(transcript),
                matched.digest(observed),
                "PASS",
            )
            result = ledger.reconcile(attempt, CHECKS)
            self.assertFalse(result["eligible"])
            for bad in (
                replace(review, row="unrelated"),
                replace(review, criterion="explained"),
                replace(review, transcript=FIXTURE),
                replace(review, observations=FIXTURE),
            ):
                with (
                    self.subTest(review=bad),
                    self.assertRaisesRegex(ValueError, "decision"),
                ):
                    ledger.reconcile(attempt, CHECKS, decisions=[bad])
            result = ledger.reconcile(attempt, CHECKS, decisions=[review])
            self.assertTrue(result["eligible"])
            self.assertEqual(result["native_grades"], native)
            self.assertEqual(result["portable_grades"], portable)
            self.assertEqual(result["observations"], observed)
            self.assertEqual(
                result["verdicts"]["checked"]["decision"]["reviewer"], "Astra"
            )
            with self.assertRaisesRegex(ValueError, "criteria differ"):
                ledger.reconcile(attempt, CHECKS[:1])
            raw = attempt.directory / "raw-evidence.json"
            preserved = raw.read_bytes()
            matched.save_document(
                raw, {**matched.read_document(raw), "native_grades": portable}
            )
            with self.assertRaisesRegex(ValueError, "raw attempt evidence differs"):
                ledger.reconcile(attempt, CHECKS)
            raw.write_bytes(preserved)
            wrong_case = ledger.reserve(
                row["id"], charge, reason="mismatched case control"
            )
            other_observation = observed_process(
                wrong_case, {**row, "case": "another-fixture"}
            )
            with self.assertRaisesRegex(
                ValueError, "scheduled case, checks and package"
            ):
                ledger.complete(
                    wrong_case,
                    "completed",
                    native=portable,
                    portable=portable,
                    observations=other_observation,
                )
            transcript.write_text("tampered\n")
            with self.assertRaisesRegex(ValueError, "original transcript"):
                ledger.reconcile(attempt, CHECKS)

    def test_native_terminal_is_required_even_with_real_checked_execution(self):
        manifest = schedule(cases()[-1:])
        row = manifest["rows"][0]
        grades = {"checked": "PASS", "explained": "PASS"}
        controls = (
            ({"terminal": None}, "terminal result"),
            ({"terminal": "error_max_turns"}, "terminal result"),
            ({"terminal_session": "other-session"}, "session identity"),
            ({"body_session": "other-session"}, "session identity"),
            ({"initialized": False}, "session start"),
            ({"unfinished": True}, "unanswered tool request"),
        )
        budget = matched.Budget(len(controls), 0, 100, 0)
        charge = matched.Charge(1, 0, 10, 0)
        with (
            tempfile.TemporaryDirectory() as temp,
            matched.Ledger(Path(temp) / "wave", manifest, budget) as ledger,
        ):
            for index, (events, failure) in enumerate(controls):
                reason = None if index == 0 else "retry terminal error control"
                attempt = ledger.reserve(row["id"], charge, reason=reason)
                observations = observed_process(attempt, row, **events)
                with (
                    self.subTest(events=events),
                    self.assertRaisesRegex(ValueError, failure),
                ):
                    ledger.complete(
                        attempt,
                        "completed",
                        native=grades,
                        portable=grades,
                        observations=observations,
                    )
                ledger.complete(
                    attempt,
                    "unscored",
                    native=grades,
                    portable=grades,
                    observations=observations,
                )
                self.assertTrue((attempt.directory / "raw-evidence.json").is_file())

    def test_native_background_launch_is_not_completion(self):
        manifest = schedule(cases()[-1:])
        row = manifest["rows"][0]
        grades = {"checked": "PASS", "explained": "PASS"}
        budget = matched.Budget(5, 0, 100, 0)
        charge = matched.Charge(1, 0, 10, 0)
        request = {
            "type": "assistant",
            "session_id": "mock-session",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "id": "extra",
                        "input": {"command": "true", "run_in_background": True},
                    }
                ]
            },
        }
        auto = {
            **request,
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "id": "extra",
                        "input": {"command": "true"},
                    }
                ]
            },
        }
        reply = {
            "type": "user",
            "session_id": "mock-session",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "extra",
                        "is_error": False,
                        "content": "Started",
                    }
                ]
            },
            "tool_use_result": {"backgroundTaskId": "bg-extra"},
        }
        finished = {
            "type": "system",
            "subtype": "task_notification",
            "session_id": "mock-session",
            "tool_use_id": "extra",
            "task_id": "bg-extra",
            "status": "completed",
        }
        with (
            tempfile.TemporaryDirectory() as temp,
            matched.Ledger(Path(temp) / "wave", manifest, budget) as ledger,
        ):
            controls = (
                (request, reply),
                (auto, reply),
                (request, reply, {**finished, "task_id": "other"}),
                (finished,),
            )
            for index, events in enumerate(controls):
                attempt = ledger.reserve(
                    row["id"],
                    charge,
                    reason="incomplete background diagnostic" if index else None,
                )
                observations = observed_process(attempt, row, additional=events)
                with self.assertRaisesRegex(ValueError, "background task"):
                    ledger.complete(
                        attempt,
                        "completed",
                        native=grades,
                        portable=grades,
                        observations=observations,
                    )
            attempt = ledger.reserve(
                row["id"], charge, reason="matching delayed background completion"
            )
            observations = observed_process(
                attempt, row, additional=(auto, reply, finished)
            )
            ledger.complete(
                attempt,
                "completed",
                native=grades,
                portable=grades,
                observations=observations,
            )
            self.assertTrue(ledger.reconcile(attempt, CHECKS)["eligible"])

    def test_unknown_or_stale_observations_cannot_supply_a_mandatory_result(self):
        row = schedule(cases()[-1:])["rows"][0]
        attempt = matched.Attempt(row["id"], 2, Path("not-used"), "8" * 32)
        grades = {"checked": "PASS", "explained": "PASS"}
        observed = {
            "row": row["id"],
            "trial": attempt.trial,
            "checks": [{"name": "checked", "status": "PASS"}],
        }
        for stale in (
            {**observed, "row": "another-row"},
            {**observed, "trial": "7" * 32},
        ):
            with self.assertRaisesRegex(ValueError, "attempt's trial"):
                matched.reconcile_attempt(
                    row, attempt, CHECKS, grades, grades, stale, FIXTURE, ()
                )
        fabricated = {
            **observed,
            "checks": [*observed["checks"], {"name": "explained", "status": "PASS"}],
        }
        with self.assertRaisesRegex(ValueError, "registered execution"):
            matched.reconcile_attempt(
                row, attempt, CHECKS, grades, grades, fabricated, FIXTURE, ()
            )
        for status in ("SKIP", "FAIL"):
            unavailable = {
                **observed,
                "checks": [{"name": "checked", "status": status, "reason": ""}],
            }
            result = matched.reconcile_attempt(
                row, attempt, CHECKS, grades, grades, unavailable, FIXTURE, ()
            )
            self.assertFalse(result["eligible"])
        failed = {**grades, "checked": "FAIL"}
        disagreement = matched.reconcile_attempt(
            row, attempt, CHECKS, failed, failed, observed, FIXTURE, ()
        )
        self.assertFalse(disagreement["eligible"])


if __name__ == "__main__":
    unittest.main()
