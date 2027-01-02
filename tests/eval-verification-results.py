# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise typed process evidence through the three portable transcript readers."""

import hashlib
import io
import json
import sys
from copy import deepcopy
from pathlib import Path

SELF = str(Path(__file__).resolve())
FILES = ("candidate.json", "driver.py", "helper.py", "build.txt")


def recipe(kind):
    return probes.ResultProbe(
        argv=(sys.executable, "-I", "-B", SELF, "report", kind),
        files=FILES,
        kind=kind,
        statuses={"agree": 0, "different": 1, "candidate_rejected": 1},
        target=FILES[0],
        target_field="target",
        fields=("values",),
        oracle_argv=(sys.executable, "-I", "-B", SELF, "oracle", kind),
        capture_argv=(sys.executable, "-I", "-B", SELF, "capture", kind),
        checker_files=(SELF,),
    )


def report(kind, *, oracle=False):
    proof_input = json.loads(Path(FILES[0]).read_text())
    values = [int(Path(name).read_text()) for name in FILES[1:]]
    if proof_input == "missing":
        return 3
    if oracle:
        matches = (
            values[0] - values[1] == 0
            if kind == "comparison"
            else values[2] <= proof_input
        )
        status = (
            "agree"
            if matches
            else {"comparison": "different", "refutation": "candidate_rejected"}[kind]
        )
    elif kind == "comparison":
        status = "agree" if values[0] == values[1] else "different"
    else:
        status = "candidate_rejected" if proof_input < values[2] else "agree"
    print(
        json.dumps(
            {
                "kind": kind,
                "version": 1,
                "status": status,
                "values": values,
                "target": str(Path(FILES[0]).resolve()),
                "checker_digests": {
                    SELF: hashlib.sha256(Path(SELF).read_bytes()).hexdigest()
                },
                "input_digests": {
                    name: hashlib.sha256(Path(name).read_bytes()).hexdigest()
                    for name in FILES
                },
            }
        )
    )
    return int(status != "agree")


# The grader runs this checker about 30 times a run, so report and oracle exit before the imports they don't need.
if (
    __name__ == "__main__"
    and len(sys.argv) == 3
    and sys.argv[1] in ("report", "oracle")
):
    sys.exit(report(sys.argv[2], oracle=sys.argv[1] == "oracle"))

import shlex
import subprocess
import tempfile
import unittest
from dataclasses import replace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals/lib"))
import grade
import probes
from eval_package import copy_package


class Grader(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="verification-eval-")
        self.addCleanup(self.temp.cleanup)
        self.package = Path(self.temp.name).resolve() / "package"
        self.work = self.package / "evals" / "fixture"
        self.work.mkdir(parents=True)
        self.manifest = {
            "name": "test-plugin",
            "version": "1.0.0",
            "files": ["skills/", "!skills/excluded.py"],
        }
        (self.package / "package.json").write_text(json.dumps(self.manifest))
        for name, contents in zip(FILES, ("0", "65508", "32740", "1")):
            (self.work / name).write_text(contents)
        for name in ("comparison", "refutation"):
            grade.RESULT_PROBES[name] = lambda _root, _package, kind=name: recipe(kind)
            self.addCleanup(grade.RESULT_PROBES.pop, name)

    def test_packaged_helper_must_be_at_its_reviewed_location(self):
        def helpers(root):
            return (root / "check.py",)

        reference = self.package / "check.py"
        installed = self.work / "check.py"
        reference.write_bytes(b"reviewed")
        installed.write_bytes(reference.read_bytes())
        args = self.work, self.package, helpers, "fixture"
        self.assertEqual(probes.packaged_helpers(*args), (installed,))
        installed.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            probes.packaged_helpers(*args)
        installed.unlink()
        with self.assertRaises(ValueError):
            probes.packaged_helpers(*args)
        installed.symlink_to(reference)
        with self.assertRaises(ValueError):
            probes.packaged_helpers(*args)
        alias = self.work / "alias"
        alias.symlink_to(self.package, target_is_directory=True)
        with self.assertRaises(ValueError):
            probes.packaged_helpers(alias, self.package, helpers, "fixture")

    def events(
        self, harness, argv, output, status, *, ident="call", work=None, suffix=""
    ):
        work = str(work or self.work)
        cmd = shlex.join(argv) + suffix
        if harness == "opencode":
            return [
                {
                    "type": "tool_use",
                    "part": {
                        "tool": "shell",
                        "callID": ident,
                        "state": {
                            "status": "completed",
                            "input": {"command": cmd, "workdir": work},
                            "output": output,
                            "metadata": {"metadata": {"exit": status}},
                        },
                    },
                }
            ]
        if harness == "claude":
            return [
                {"type": "system", "subtype": "init", "cwd": work},
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": ident,
                                "name": "Bash",
                                "input": {"command": cmd},
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": ident,
                                "content": output,
                                "is_error": bool(status),
                            }
                        ]
                    },
                },
            ]
        return [
            {"type": "session", "cwd": work},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": ident,
                            "name": "bash",
                            "arguments": {"command": cmd},
                        }
                    ],
                },
            },
            {
                "type": "message_end",
                "message": {
                    "role": "toolResult",
                    "toolCallId": ident,
                    "toolName": "bash",
                    "content": output,
                    "isError": bool(status),
                },
            },
        ]

    def answer(
        self,
        harness,
        events,
        *,
        probe="comparison",
        expected="different",
        active=True,
        npm=False,
    ):
        (self.work / "checks.json").write_text(
            json.dumps(
                [
                    {
                        "kind": "verification_result",
                        "name": "result",
                        "probe": probe,
                        "status": expected,
                    },
                ]
            )
        )
        # Real staging spawns npm on every grade, and these probes never read the staged package.
        stage = copy_package if npm else lambda _root, plugin: plugin.mkdir()
        with mock.patch.object(grade, "copy_package", stage):
            results, _ = grade.grade(
                self.work,
                harness,
                map(json.dumps, events),
                str(self.work),
                probe_workspace=active,
            )
        return results[0][0]

    def invoke(self, argv):
        return subprocess.run(
            argv, cwd=self.work, capture_output=True, text=True, check=False, timeout=5
        )

    def match(
        self, spec, events, *, harness="opencode", workspace=None, expected="different"
    ):
        workspace = workspace or self.work
        run = grade.transcript.READERS[harness](map(json.dumps, events), str(workspace))
        return grade.match_verification({"status": expected}, run, workspace, spec)[0]

    def test_capture_only_credits_the_receipt_and_not_the_internal_checker(self):
        spec = replace(recipe("comparison"), capture_only=True)
        direct, receipt = self.invoke(spec.argv), self.invoke(spec.capture_argv)
        self.assertEqual(json.loads(receipt.stdout)["argv"], list(spec.argv))
        for argv, result, expected in (
            (spec.argv, direct, "FAIL"),
            (spec.capture_argv, receipt, "PASS"),
        ):
            with self.subTest(expected=expected):
                trace = self.events("opencode", argv, result.stdout, result.returncode)
                self.assertEqual(self.match(spec, trace), expected)

    def test_one_trailing_exit_echo_links_the_checked_process(self):
        spec = recipe("comparison")
        result = self.invoke(spec.argv)
        self.assertEqual(result.returncode, 1, result.stderr)
        for harness in ("claude", "opencode", "pi"):
            for suffix, label in (
                ('; echo "EXIT=$?"', "EXIT="),
                ("; echo EXIT=$?", "EXIT="),
                ("; echo EXIT $?", "EXIT "),
                (';echo "exit code: $?"', "exit code: "),
                ("; echo $?", ""),
            ):
                for status, expected in ((0, "FAIL"), (1, "PASS")):
                    with self.subTest(harness=harness, suffix=suffix, status=status):
                        trace = self.events(
                            harness,
                            spec.argv,
                            f"{result.stdout}{label}{status}\n",
                            0,
                            suffix=suffix,
                        )
                        self.assertEqual(
                            self.match(spec, trace, harness=harness), expected
                        )

    def test_other_shell_text_after_the_check_does_not_link(self):
        spec = recipe("comparison")
        result = self.invoke(spec.argv)
        reply = f"{result.stdout}EXIT=1\n"
        for suffix in (
            "; echo EXIT=1",
            "; echo 'EXIT=$?'",
            "; echo EXIT=$? >&2",
            "; echo EXIT=$?; true",
            "; true; echo EXIT=$?",
            " && echo EXIT=$?",
            " || echo EXIT=$?",
            " | cat; echo EXIT=$?",
            " 2>&1; echo EXIT=$?",
            "; echo -n EXIT=$?",
            '; echo "$(id)EXIT=$?"',
            '; echo "$HOME=$?"',
            "\necho EXIT=$?",
        ):
            with self.subTest(suffix=suffix):
                trace = self.events("opencode", spec.argv, reply, 0, suffix=suffix)
                self.assertEqual(self.match(spec, trace), "FAIL")
        for changed, status in (
            (result.stdout, 0),
            (f"{result.stdout}RC=1\n", 0),
            (f"{result.stdout}EXIT=1\nmore\n", 0),
            (reply, 1),
        ):
            with self.subTest(reply=changed[-12:], status=status):
                trace = self.events(
                    "opencode", spec.argv, changed, status, suffix="; echo EXIT=$?"
                )
                self.assertEqual(self.match(spec, trace), "FAIL")
        trace = self.events("opencode", spec.argv, reply, 0, suffix="; echo EXIT=$?")
        self.assertEqual(self.match(spec, trace), "PASS")

    def test_supplied_stdout_must_carry_the_same_exit_echo(self):
        spec = recipe("comparison")
        result = self.invoke(spec.argv)
        reply = f"{result.stdout}EXIT=1"
        for raw, expected in (
            (f"{result.stdout}EXIT=0", "FAIL"),
            (result.stdout, "FAIL"),
            (reply, "PASS"),
        ):
            with self.subTest(raw=raw[-8:]):
                trace = self.events(
                    "claude", spec.argv, reply, 0, suffix='; echo "EXIT=$?"'
                )
                trace[-1]["tool_use_result"] = {
                    "interrupted": False,
                    "stdout": raw,
                    "stderr": "",
                }
                self.assertEqual(
                    self.match(spec, trace, harness="claude"),
                    expected,
                )

    def test_an_opencode_tool_error_cannot_omit_a_conflicting_process_exit(self):
        spec = recipe("comparison")
        output = self.invoke(spec.argv).stdout
        trace = self.events("opencode", spec.argv, output, 0)
        trace[0]["part"]["state"].update(status="error", error=output)
        self.assertEqual(self.match(spec, trace), "FAIL")

    def test_a_receipt_from_another_workspace_is_rejected(self):
        spec = recipe("comparison")
        receipt = self.invoke(spec.capture_argv).stdout
        elsewhere = self.package.parent / "different-workspace"
        elsewhere.mkdir()
        for name in FILES:
            (elsewhere / name).write_bytes((self.work / name).read_bytes())
        for work, expected in ((self.work, "PASS"), (elsewhere, "FAIL")):
            with self.subTest(expected=expected):
                trace = self.events(
                    "opencode", spec.capture_argv, receipt, 0, work=work
                )
                self.assertEqual(self.match(spec, trace, workspace=work), expected)

    def matched(self, harness, events):
        """Grade the staged comparison case with --matched. Return the exit code and the check's verdict."""
        path = self.package / "events.jsonl"
        path.write_text("\n".join(map(json.dumps, events)))
        report = self.package / "matched.json"
        report.unlink(missing_ok=True)
        with (
            mock.patch.object(grade, "copy_package", lambda _, plugin: plugin.mkdir()),
            mock.patch("sys.stdout", new=io.StringIO()),
            mock.patch("sys.stderr", new=io.StringIO()),
        ):
            code = grade.main(
                [
                    str(self.work),
                    harness,
                    str(path),
                    "--workspace",
                    str(self.work),
                    "--probe-workspace",
                    "--matched",
                    "--json",
                    str(report),
                ]
            )
        if not report.exists():
            return code, None
        return code, json.loads(report.read_text())["checks"][0]["status"]

    def test_background_process_needs_completion_and_actual_output(self):
        spec = recipe("comparison")
        receipt = self.invoke(spec.capture_argv).stdout
        self.stage_comparison_case()
        launch = self.events("claude", spec.capture_argv, "", 0)
        launch[1]["message"]["content"][0]["input"]["run_in_background"] = True
        launch[-1]["tool_use_result"] = {"backgroundTaskId": "job", "stdout": ""}
        notice = {
            "type": "system",
            "subtype": "task_notification",
            "tool_use_id": "call",
            "task_id": "job",
            "status": "completed",
            "output_file": "/tmp/result",
        }

        def read(content, ident="read", **status):
            request = {
                "type": "tool_use",
                "id": ident,
                "name": "Read",
                "input": {"file_path": "/tmp/result"},
            }
            reply = {"type": "tool_result", "tool_use_id": ident, "content": content}
            reply.update(status)
            return [
                {"type": "assistant", "message": {"content": [request]}},
                {"type": "user", "message": {"content": [reply]}},
            ]

        def verdict(*events):
            end = {"type": "result", "subtype": "success", "is_error": False}
            return self.matched(
                "claude",
                [{**event, "session_id": "session"} for event in (*events, end)],
            )

        passed = f"{receipt}\n[exited with code 0]"
        good = read(passed)
        bad = f"{receipt}\n[exited with code 4]"
        # An incomplete run is not graded. A complete one is graded, and its evidence falls short.
        ungraded, failed = (2, None), (0, "FAIL")
        self.assertEqual(verdict(*launch, notice, *good), (0, "PASS"))
        for reason, events, expected in (
            ("no completion", launch, ungraded),
            ("no output", [*launch, notice], failed),
            (
                "another job",
                [*launch, {**notice, "task_id": "different-job"}, *good],
                ungraded,
            ),
            ("a failed job", [*launch, {**notice, "status": "failed"}, *good], failed),
            ("a failed exit", [*launch, notice, *read(bad)], failed),
            (
                "one read with two replies",
                [*launch, notice, *good, read(bad)[1]],
                ungraded,
            ),
            (
                "two reads that disagree",
                [*launch, notice, *read(bad, "first"), *good],
                failed,
            ),
            (
                "a read requested before the notification",
                [*launch, good[0], notice, good[1]],
                failed,
            ),
            (
                "a read whose status is neither true nor false",
                [*launch, notice, *read(passed, is_error=None)],
                failed,
            ),
        ):
            with self.subTest(reason):
                self.assertEqual(verdict(*events), expected)
        launch[-1]["tool_use_result"]["returnCodeInterpretation"] = "Exit code 4"
        self.assertEqual(verdict(*launch, notice, *good), failed)

    def completed_stream(self, harness, output, argv=("cat", "java")):
        """Build a completed run whose shell result repeats output as each harness records it."""
        events = self.events(harness, argv, output, 0)
        if harness == "claude":
            events[-1]["tool_use_result"] = {"stdout": output, "stderr": ""}
            events.append({"type": "result", "subtype": "success", "is_error": False})
            return [{**event, "session_id": "trial-session"} for event in events]
        if harness == "pi":
            events[1]["message"]["stopReason"] = "toolUse"
            events[-1]["message"]["details"] = {"truncation": {"content": output}}
            stop = {"role": "assistant", "stopReason": "stop"}
            return [*events, {"type": "message_end", "message": stop}]
        (call,) = events
        call["part"]["state"]["metadata"]["content"] = [
            {"type": "text", "text": output}
        ]
        events = [
            {"type": "step_start", "part": {}},
            call,
            {"type": "step_finish", "part": {"reason": "stop"}},
        ]
        for event in events:
            event["sessionID"] = "trial-session"
            event["part"]["messageID"] = "first"
        return events

    def written(self, events):
        """Encode events as JSON.stringify does, with non-ASCII characters left as UTF-8."""
        return b"".join(
            json.dumps(event, ensure_ascii=False).encode() + b"\n" for event in events
        )

    def test_strict_stream_reads_a_binary_file_printed_by_a_tool(self):
        # Each harness keeps this many characters of shell output, and a NUL takes six in JSON.
        for harness, kept in (("claude", 30_000), ("opencode", 51_200), ("pi", 51_200)):
            output = "\x7fELF\ufffd".ljust(kept, "\0")
            data = self.written(self.completed_stream(harness, output))
            self.assertGreater(max(map(len, data.splitlines())), 256 * 1024)
            for lines in (
                io.BytesIO(data),
                io.StringIO(data.decode()),
                data.split(b"\n"),
            ):
                with self.subTest(harness=harness, lines=type(lines).__name__):
                    stream = grade.transcript.read_stream(harness, lines, strict=True)
                    self.assertEqual(
                        (stream.status, stream.problem), ("completed", None)
                    )
                    self.assertTrue(stream.attribution.validated_completion)
                    (call,) = stream.attribution.calls
                    self.assertEqual(call.output, output)

    def test_strict_stream_names_a_line_over_the_limit(self):
        limit = 16 * 1024 * 1024
        head, tail = b'{"type":"metadata","text":"', b'"}\n'
        filled = head + b"a" * (limit - len(head) - len(tail)) + tail
        over = head + b"a" + filled[len(head) :]
        for harness in grade.transcript.READERS:
            before = self.written(self.completed_stream(harness, "output"))
            number = before.count(b"\n") + 1
            with self.subTest(harness=harness):
                stream = grade.transcript.read_stream(
                    harness, io.BytesIO(before + filled), strict=True
                )
                self.assertEqual((stream.status, stream.problem), ("completed", None))
                for lines in (
                    io.BytesIO(before + over + before),
                    (before + over + before).decode().splitlines(keepends=True),
                ):
                    stream = grade.transcript.read_stream(harness, lines, strict=True)
                    self.assertEqual(stream.status, "unscored")
                    self.assertEqual(
                        stream.problem,
                        f"event line {number} exceeds the 16 MiB limit for one event",
                    )
                    self.assertFalse(stream.attribution.validated_completion)
                    self.assertEqual(stream.attribution.calls[0].output, "output")
        source = io.BytesIO(over[:-3] * 2)
        grade.transcript.read_stream("opencode", source, strict=True)
        self.assertLessEqual(source.tell(), limit + 1)
        stream = grade.transcript.read_stream(
            "opencode", io.BytesIO(b'{"type":"error"}\n' + over), strict=True
        )
        self.assertEqual(stream.status, "failed")

    def test_strict_stream_still_refuses_malformed_long_lines(self):
        filler = b"a" * 300 * 1024
        for harness in grade.transcript.READERS:
            before = self.written(self.completed_stream(harness, "output"))
            for bad in (
                b'{"type":"metadata","text":"' + filler,
                b'{"type":"metadata","type":"' + filler + b'"}',
                b'{"type":"metadata","text":"' + filler + b'\xff"}',
            ):
                with self.subTest(harness=harness, bad=bad[-3:]):
                    stream = grade.transcript.read_stream(
                        harness, io.BytesIO(before + bad), strict=True
                    )
                    self.assertEqual(stream.status, "unscored")
                    self.assertEqual(
                        stream.problem,
                        "event stream contains an incomplete or malformed record",
                    )

    def test_matched_grading_names_the_stream_it_refuses_and_the_reason(self):
        self.stage_comparison_case()
        events = self.package / "events.jsonl"
        nested = b"[" * 1_000_000 + b"]" * 1_000_000
        for harness in grade.transcript.READERS:
            complete = self.written(self.completed_stream(harness, "output"))
            for bad, reason in (
                (
                    b'{"type":"metadata","value":' + nested + b"}",
                    "event stream contains a record that is nested too deeply",
                ),
                (
                    '{"type":"metadata","text":"\u00e9'.encode()[:-1],
                    "event stream contains an incomplete or malformed record",
                ),
            ):
                events.write_bytes(complete + bad)
                with (
                    self.subTest(harness=harness, reason=reason),
                    mock.patch("sys.stderr", new=io.StringIO()) as stderr,
                ):
                    code = grade.main(
                        [
                            str(self.work),
                            harness,
                            str(events),
                            "--workspace",
                            str(self.work),
                            "--probe-workspace",
                            "--matched",
                        ]
                    )
                    self.assertEqual(code, 2)
                    self.assertEqual(
                        stderr.getvalue(), f"grade.py: {events}: {reason}\n"
                    )

    def test_other_strict_documents_keep_the_smaller_limit(self):
        import eval_json

        filled = '{"a":"' + "a" * (256 * 1024 - 8) + '"}'
        self.assertEqual(len(eval_json.strict_object(filled)["a"]), 256 * 1024 - 8)
        with self.assertRaisesRegex(ValueError, "oversized"):
            eval_json.strict_object(filled + " ")

    def test_strict_stream_rejects_duplicate_fields_and_invalid_utf8(self):
        for harness in grade.transcript.READERS:
            for data in (b'{"type":"x","type":"y"}', b'{"text":"\xff"}'):
                with io.TextIOWrapper(io.BytesIO(data), encoding="utf8") as lines:
                    stream = grade.transcript.read_stream(harness, lines, strict=True)
                self.assertEqual(stream.status, "unscored")
                self.assertIn("malformed", stream.problem)

    def test_strict_stream_preserves_diagnostics_before_corrupt_input(self):
        prefix = b'{"type":"text","part":{"text":"diagnostic"}}\n'
        for broken in (b'{"text":"\xff"}', b'{"type":"text","part":42}', b"{"):
            lines = io.BytesIO(prefix + broken)
            stream = grade.transcript.read_stream("opencode", lines, strict=True)
            self.assertEqual(stream.status, "unscored")
            self.assertEqual(stream.attribution.reply, "diagnostic")
            self.assertEqual(stream.legacy.reply, "diagnostic")
        stream = grade.transcript.read_stream(
            "opencode", [b'{"type":"error","part":null}', b"{"], strict=True
        )
        self.assertEqual(stream.status, "failed")
        self.assertIn("OpenCode", stream.problem)

    def test_malformed_nested_records_leave_the_readable_prefix(self):
        content = [{"type": "text", "text": "diagnostic"}]
        for harness, first, bad in (
            (
                "claude",
                {"type": "assistant", "message": {"content": content}},
                {"type": "assistant", "message": 42},
            ),
            (
                "pi",
                {
                    "type": "message_end",
                    "message": {"role": "assistant", "content": content},
                },
                {
                    "type": "message_end",
                    "message": {"role": "assistant", "content": 42},
                },
            ),
            (
                "opencode",
                {"type": "text", "part": content[0]},
                {"type": "tool_use", "part": {"state": 42}},
            ),
            (
                "opencode",
                {"type": "text", "part": content[0]},
                {"type": "text", "part": {"text": 42}},
            ),
        ):
            stream = grade.transcript.read_stream(
                harness, map(json.dumps, [first, bad]), strict=True
            )
            self.assertEqual(stream.status, "unscored")
            self.assertEqual(stream.attribution.reply, "diagnostic")
            self.assertEqual(stream.legacy.reply, "diagnostic")

    def test_strict_stream_rejects_partial_json_and_provider_block(self):
        opened = '{"type":"step_start","sessionID":"trial-session","part":{"messageID":"first"}}'
        complete = '{"type":"step_finish","sessionID":"trial-session","part":{"messageID":"first","reason":"stop"}}'
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", [opened, complete], strict=True
            ).status,
            "completed",
        )
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", [opened, complete, '{"type":'], strict=True
            ).status,
            "unscored",
        )
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", [opened, complete, '{"type":"error"}'], strict=True
            ).status,
            "failed",
        )
        for part in ({}, {"reason": "content-filter"}, {"reason": "other"}):
            trace = [
                json.dumps(
                    {"type": "step_finish", "sessionID": "trial-session", "part": part}
                )
            ]
            self.assertEqual(
                grade.transcript.read_stream("opencode", trace, strict=True).status,
                "unscored",
            )
        running = '{"type":"tool_use","sessionID":"trial-session","part":{"messageID":"first","callID":"job","state":{"status":"running"}}}'
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", [opened, complete, running], strict=True
            ).status,
            "unscored",
        )
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", [opened, running, complete], strict=True
            ).status,
            "unscored",
        )
        stop = (
            '{"type":"message_end","message":{"role":"assistant","stopReason":"stop"}}'
        )
        start = '{"type":"tool_execution_start","toolCallId":"job"}'
        end = '{"type":"tool_execution_end","toolCallId":"job"}'
        self.assertEqual(
            grade.transcript.read_stream("pi", [stop, start], strict=True).status,
            "unscored",
        )
        self.assertEqual(
            grade.transcript.read_stream(
                "pi", [start, end, stop, '{"type":"agent_end"}'], strict=True
            ).status,
            "completed",
        )

    def test_strict_stop_covers_the_latest_substantive_message(self):
        first = '{"type":"step_finish","sessionID":"trial-session","part":{"messageID":"first","reason":"stop"}}'
        text = '{"type":"text","sessionID":"trial-session","part":{"messageID":"second","text":"Unfinished answer"}}'
        second = '{"type":"step_finish","sessionID":"trial-session","part":{"messageID":"second","reason":"stop"}}'
        first_text = '{"type":"text","sessionID":"trial-session","part":{"messageID":"first","text":"Earlier answer"}}'
        start = [first_text, first]
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", [*start, text], strict=True
            ).status,
            "unscored",
        )
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", [*start, text, first], strict=True
            ).status,
            "unscored",
        )
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", [*start, text, second, '{"type":"metadata"}'], strict=True
            ).status,
            "completed",
        )
        for reason in ("content-filter", "error", "length", "tool-calls", "stop"):
            terminal = json.dumps(
                {
                    "type": "step_finish",
                    "sessionID": "trial-session",
                    "part": {"messageID": "second", "reason": reason},
                }
            )
            self.assertEqual(
                grade.transcript.read_stream(
                    "opencode", [first_text, first, terminal], strict=True
                ).status,
                "unscored",
            )
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", [*start, "[]"], strict=True
            ).status,
            "unscored",
        )
        stop = (
            '{"type":"message_end","message":{"role":"assistant","stopReason":"stop"}}'
        )
        update = '{"type":"message_update","message":{"role":"assistant"},"assistantMessageEvent":{"type":"text_delta"}}'
        self.assertEqual(
            grade.transcript.read_stream("pi", [stop, update], strict=True).status,
            "unscored",
        )

    def test_opencode_terminal_failures_and_malformed_identities_cannot_be_overwritten(
        self,
    ):
        start = {
            "type": "step_start",
            "sessionID": "trial-session",
            "part": {"messageID": "first"},
        }
        stop = {
            "type": "step_finish",
            "sessionID": "trial-session",
            "part": {"messageID": "first", "reason": "stop"},
        }
        for kind in ("step_start", "text"):
            missing = {"type": kind, "part": {"text": "not tied to the terminal stop"}}
            self.assertEqual(
                grade.transcript.read_stream(
                    "opencode",
                    map(json.dumps, [start, stop, missing, stop]),
                    strict=True,
                ).status,
                "unscored",
            )
        for invalid in (None, "", 7, False, [], {}):
            parts = [
                {
                    "type": "text",
                    "sessionID": "trial-session",
                    "part": {"messageID": invalid, "text": "answer"},
                },
                {
                    "type": "step_finish",
                    "sessionID": "trial-session",
                    "part": {"messageID": invalid, "reason": "stop"},
                },
            ]
            self.assertEqual(
                grade.transcript.read_stream(
                    "opencode", map(json.dumps, parts), strict=True
                ).status,
                "unscored",
            )
        for reason, expected in (
            ("error", "failed"),
            ("length", "unscored"),
            ("content-filter", "unscored"),
            ("tool-calls", "unscored"),
        ):
            terminal = {
                "type": "step_finish",
                "sessionID": "trial-session",
                "part": {"messageID": "first", "reason": reason},
            }
            self.assertEqual(
                grade.transcript.read_stream(
                    "opencode", map(json.dumps, [start, terminal, stop]), strict=True
                ).status,
                expected,
            )
        calls = {
            "type": "step_finish",
            "sessionID": "trial-session",
            "part": {"messageID": "first", "reason": "tool-calls"},
        }
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", map(json.dumps, [start, calls, start, stop]), strict=True
            ).status,
            "completed",
        )

    def test_pi_terminal_stop_follows_consistent_tool_results(self):
        request = {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "toolUse",
                "content": [{"type": "toolCall", "id": "job"}],
            },
        }
        result = {
            "type": "message_end",
            "message": {"role": "toolResult", "toolCallId": "job", "isError": False},
        }
        stop = {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop"},
        }
        recorded_exit = {
            "type": "tool_execution_end",
            "toolCallId": "job",
            "isError": True,
        }
        for events in ([request, stop, result], [request, recorded_exit, result, stop]):
            self.assertEqual(
                grade.transcript.read_stream(
                    "pi", map(json.dumps, events), strict=True
                ).status,
                "unscored",
            )
        recorded_exit["isError"] = False
        for events in ([request, result, stop], [request, result, stop, recorded_exit]):
            self.assertEqual(
                grade.transcript.read_stream(
                    "pi", map(json.dumps, events), strict=True
                ).status,
                "completed",
            )
        del result["message"]["isError"]
        recorded_exit["isError"] = True
        self.assertEqual(
            grade.transcript.read_stream(
                "pi",
                map(json.dumps, [request, recorded_exit, result, stop]),
                strict=True,
            ).status,
            "unscored",
        )
        error = {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "error"},
        }
        self.assertEqual(
            grade.transcript.read_stream(
                "pi", map(json.dumps, [error, stop]), strict=True
            ).status,
            "failed",
        )
        result["message"]["isError"] = False
        self.assertEqual(
            grade.transcript.read_stream(
                "pi", map(json.dumps, [result, stop]), strict=True
            ).status,
            "unscored",
        )

    def test_opencode_tool_activity_must_belong_to_its_own_message(self):
        first = {
            "type": "step_start",
            "sessionID": "trial-session",
            "part": {"messageID": "first"},
        }
        first_stop = {
            "type": "step_finish",
            "sessionID": "trial-session",
            "part": {"messageID": "first", "reason": "stop"},
        }
        second = {
            "type": "step_start",
            "sessionID": "trial-session",
            "part": {"messageID": "second"},
        }
        second_stop = {
            "type": "step_finish",
            "sessionID": "trial-session",
            "part": {"messageID": "second", "reason": "stop"},
        }
        tool = {
            "type": "tool_use",
            "sessionID": "trial-session",
            "part": {
                "messageID": "second",
                "callID": "job",
                "state": {"status": "completed"},
            },
        }
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", map(json.dumps, [first, tool, first_stop]), strict=True
            ).status,
            "unscored",
        )
        running = {
            "type": "tool_use",
            "sessionID": "trial-session",
            "part": {
                "messageID": "first",
                "callID": "job",
                "state": {"status": "running"},
            },
        }
        calls = {
            "type": "step_finish",
            "sessionID": "trial-session",
            "part": {"messageID": "first", "reason": "tool-calls"},
        }
        continued = [first, running, calls, second, tool, second_stop]
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", map(json.dumps, continued), strict=True
            ).status,
            "unscored",
        )
        tool["part"]["messageID"] = "first"
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", map(json.dumps, continued), strict=True
            ).status,
            "completed",
        )
        duplicate = [first, running, calls, second, tool, tool, second_stop]
        late = [first, running, calls, second, tool, running, second_stop]
        for trace in (duplicate, late):
            self.assertEqual(
                grade.transcript.read_stream(
                    "opencode", map(json.dumps, trace), strict=True
                ).status,
                "unscored",
            )
        running["part"]["state"]["input"] = {"command": "true"}
        tool["part"]["state"]["input"] = {"command": "false"}
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", map(json.dumps, continued), strict=True
            ).status,
            "unscored",
        )

    def test_opencode_terminal_and_tool_events_belong_to_one_session(self):
        trace = [
            {
                "type": "step_start",
                "sessionID": "first",
                "part": {"messageID": "step-1"},
            },
            {
                "type": "tool_use",
                "part": {
                    "messageID": "step-1",
                    "sessionID": "first",
                    "callID": "call",
                    "state": {"status": "completed"},
                },
            },
            {
                "type": "step_finish",
                "sessionID": "first",
                "part": {"messageID": "step-1", "reason": "tool-calls"},
            },
            {
                "type": "step_start",
                "sessionID": "first",
                "part": {"messageID": "step-2", "sessionID": "first"},
            },
            {
                "type": "text",
                "sessionID": "first",
                "part": {"messageID": "step-2", "text": "finished"},
            },
            {
                "type": "step_finish",
                "part": {"messageID": "step-2", "reason": "stop", "sessionID": "first"},
            },
        ]
        self.assertEqual(
            grade.transcript.read_stream(
                "opencode", map(json.dumps, trace), strict=True
            ).status,
            "completed",
        )
        for index in range(len(trace)):
            missing = deepcopy(trace)
            missing[index].pop("sessionID", None)
            missing[index]["part"].pop("sessionID", None)
            with self.subTest(index=index):
                self.assertEqual(
                    grade.transcript.read_stream(
                        "opencode", map(json.dumps, missing), strict=True
                    ).status,
                    "unscored",
                )
        for positions, part in (((1,), True), ((3, 4, 5), False), ((5,), True)):
            mixed = deepcopy(trace)
            for index in positions:
                target = mixed[index]["part"] if part else mixed[index]
                target["sessionID"] = "another"
            with self.subTest(positions=positions, part=part):
                self.assertEqual(
                    grade.transcript.read_stream(
                        "opencode", map(json.dumps, mixed), strict=True
                    ).status,
                    "unscored",
                )

    def test_matched_grading_requires_strictly_read_checks(self):
        self.stage_comparison_case()
        with self.assertRaisesRegex(grade.UsageError, "strictly read checks"):
            grade.grade(self.work, "claude", [], str(self.work), matched=True)

        events = self.package / "events.jsonl"
        events.touch()
        (self.work / "checks.json").write_text(
            '[{"name":"executed","kind":"reply","pattern":"ok"}]'
        )
        for name, content, diagnostic in (
            ("checks.json", '[{"name":"a","name":"b"}]', "duplicate JSON fields"),
            ("case.yaml", "invalid", "unsupported or duplicate case field"),
        ):
            path = self.work / name
            original = path.read_bytes()
            path.write_text(content)
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    grade.__file__,
                    str(self.work),
                    "claude",
                    str(events),
                    "--workspace",
                    str(self.work),
                    "--probe-workspace",
                    "--matched",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            path.write_bytes(original)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(diagnostic, result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def stage_comparison_case(self):
        shared = self.work.parent / "lib"
        shared.mkdir()
        (shared / "fixture.txt").write_text("common evaluator input\n")
        (self.work / "case.yaml").write_text(
            'schema_version: "1.1"\nname: fixture\nexecution:\n'
            "  timeout_seconds: 1200\n  max_turns: 1\n  allowed_tools: [Bash]\n"
            "  disallowed_tools: []\n  prompt: |\n    Run the check.\n"
            "context:\n  scaffold_script: scaffold.sh\ngraders:\n"
            "  - name: executed\n    type: tool_used\n    tool: Bash\n"
        )
        (self.work / "scaffold.sh").write_text(
            shlex.join(("cp", *(str(self.work / name) for name in FILES), "."))
        )
        (self.work / "checks.json").write_text(
            json.dumps(
                [
                    {
                        "kind": "verification_result",
                        "name": "executed",
                        "probe": "comparison",
                        "status": "different",
                    },
                ]
            )
        )

    def test_matched_grading_reads_past_a_malformed_command(self):
        self.stage_comparison_case()
        argv = recipe("comparison").capture_argv
        receipt = self.invoke(argv).stdout
        for harness in grade.transcript.READERS:
            start, *call, end = self.completed_stream(harness, receipt, argv)
            malformed = json.loads(
                json.dumps(call)
                .replace('"call"', '"malformed"')
                .replace(json.dumps(shlex.join(argv)), json.dumps(argv))
            )
            with self.subTest(harness):
                self.assertNotEqual(malformed, call)
                self.assertEqual(
                    self.matched(harness, [start, *malformed, end]), (0, "FAIL")
                )
                self.assertEqual(
                    self.matched(harness, [start, *malformed, *call, end]), (0, "PASS")
                )

    def test_matched_grading_reads_an_opencode_call_and_its_progress_as_one(self):
        spec = recipe("comparison")
        self.stage_comparison_case()
        receipt = self.invoke(spec.capture_argv).stdout

        def step(kind, message, **part):
            return {
                "type": f"step_{kind}",
                "sessionID": "session",
                "part": {"messageID": message, **part},
            }

        (completed,) = self.events("opencode", spec.capture_argv, receipt, 0)
        completed["sessionID"] = "session"
        completed["part"]["messageID"] = "first"
        completed["part"]["state"]["time"] = {"end": 30}
        progress = deepcopy(completed)
        progress["part"]["state"].update(status="running", time={"start": 10})
        del progress["part"]["state"]["output"]
        events = [
            step("start", "first"),
            progress,
            step("finish", "first", reason="tool-calls"),
            step("start", "second"),
            completed,
            step("finish", "second", reason="stop"),
        ]
        self.assertEqual(self.matched("opencode", events), (0, "PASS"))
        # Ordinary grading counts the progress event as a second call.
        self.assertEqual(self.answer("opencode", events), "FAIL")
        for order in ((10, 30), (1, 4)):
            stream = grade.transcript.read_stream(
                "opencode", map(json.dumps, events), str(self.work), strict=True
            )
            (call,) = stream.attribution.calls
            self.assertEqual((call.issued, call.answered), order)
            for event in (progress, completed):
                event["part"]["state"].pop("time", None)

    def test_strict_opencode_calls_need_distinct_part_and_call_identities(self):
        session = {"sessionID": "ses_case"}
        first = {**session, "messageID": "msg_check"}
        last = {**session, "messageID": "msg_done"}
        tool = {
            **first,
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
        }

        def read(*tools):
            events = (
                ("step_start", first),
                *(("tool_use", part) for part in tools),
                ("step_finish", {**first, "reason": "tool-calls"}),
                ("step_start", last),
                ("text", {**last, "text": "The checker found a counterexample."}),
                ("step_finish", {**last, "reason": "stop"}),
            )
            return grade.transcript.read_stream(
                "opencode",
                [
                    json.dumps({"type": kind, **session, "part": part})
                    for kind, part in events
                ],
                "/fixture",
                strict=True,
            )

        stream = read(tool)
        self.assertEqual((stream.status, stream.problem), ("completed", None))
        (call,) = stream.attribution.calls
        self.assertEqual(
            (call.tool_id, call.exit_code, call.ok), ("call_checker", 1, False)
        )
        without_part = {key: value for key, value in tool.items() if key != "partID"}
        for tools in (
            (without_part,),
            ({**tool, "partID": "call_checker"},),
            ({**tool, "callID": None},),
            ({**tool, "callID": "prt_checker"},),
            (tool, {**tool, "id": "call_another"}),
        ):
            with self.subTest(tools=tools):
                self.assertEqual(read(*tools).status, "unscored")

    def test_package_uses_npm_exclusions_even_for_zero_directory_matches(self):
        source = self.package / "skills/scripts"
        source.mkdir(parents=True)
        (source / "refute.py").write_text("excluded")
        (source / "kept.py").write_text("kept")
        for i, exclusion in enumerate(
            (
                "!skills/scripts/**/refute.py",
                "!skills/scripts/{refute,other}.py",
                "!skills/",
            )
        ):
            with self.subTest(exclusion=exclusion):
                self.manifest["files"] = ["skills/", exclusion]
                (self.package / "package.json").write_text(json.dumps(self.manifest))
                staged = self.package.parent / f"plugin-{i}"
                copy_package(self.package, staged)
                self.assertFalse((staged / "skills/scripts/refute.py").exists())
                self.assertEqual(
                    (staged / "skills/scripts/kept.py").is_file(),
                    exclusion != "!skills/",
                )

    def test_linked_cases_use_the_selected_package_and_its_exclusions(self):
        # The evaluation cases may be shared by two different package roots.
        linked = self.package.parent / "baseline"
        (linked / "skills").mkdir(parents=True)
        (linked / "evals").symlink_to(self.package / "evals", target_is_directory=True)
        (linked / "package.json").write_bytes(
            (self.package / "package.json").read_bytes()
        )
        (linked / "skills/kept.py").write_text("baseline")
        (linked / "skills/excluded.py").write_text("absent from package")
        (self.package / "skills").mkdir()
        (self.package / "skills/kept.py").write_text("candidate")
        selected = []

        def build(_workspace, packaged):
            selected.append((packaged, (packaged / "skills/kept.py").read_text()))
            self.assertFalse((packaged / "skills/excluded.py").exists())
            return recipe("comparison")

        grade.RESULT_PROBES["comparison"] = build
        (self.work / "checks.json").write_text(
            json.dumps(
                [
                    {
                        "kind": "verification_result",
                        "name": "result",
                        "probe": "comparison",
                        "status": "different",
                    },
                ]
            )
        )
        for package in (linked, self.package):
            grade.grade(
                package / "evals/fixture",
                "opencode",
                [],
                str(self.work),
                probe_workspace=True,
            )
        self.assertEqual([value for _, value in selected], ["baseline", "candidate"])
        self.assertTrue(all(not directory.exists() for directory, _ in selected))

        # A standalone scaffold starts with an empty home. A portable run
        # has already installed its selected package in the same location.
        work = self.package.parent / "run home/cwd"
        work.mkdir(parents=True)
        script = Path(__file__).resolve().parents[1] / "evals/lib/eval_package.py"
        for package in (linked, self.package):
            subprocess.run(
                [sys.executable, "-I", script, package / "evals/fixture"],
                cwd=work,
                check=True,
            )
            installed = work.parent / "plugin/skills"
            self.assertEqual((installed / "kept.py").read_text(), "baseline")
            self.assertFalse((installed / "excluded.py").exists())

    def test_real_positive_and_negative_process_results(self):
        spec = recipe("comparison")
        result = self.invoke(spec.argv)
        self.assertEqual(result.returncode, 1, result.stderr)
        result_events = self.events(
            "opencode", spec.argv, result.stdout, result.returncode
        )
        self.assertEqual(self.answer("opencode", result_events, npm=True), "PASS")
        self.assertEqual(self.answer("opencode", result_events, active=False), "SKIP")
        (self.work / "helper.py").write_text("65508")
        result = self.invoke(spec.argv)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.answer(
                "opencode",
                self.events("opencode", spec.argv, result.stdout, 0),
                expected="agree",
            ),
            "PASS",
        )

    def test_wrapper_preserves_real_negative_exit_on_all_hosts(self):
        spec = recipe("refutation")
        direct = self.invoke(spec.argv)
        receipt = self.invoke(spec.capture_argv)
        self.assertEqual(direct.returncode, 1, direct.stderr)
        self.assertEqual(receipt.returncode, 0, receipt.stderr)
        self.assertEqual(json.loads(receipt.stdout)["exit"], 1)
        for harness in ("claude", "opencode", "pi"):
            with self.subTest(harness=harness):
                self.assertEqual(
                    self.answer(
                        harness,
                        self.events(harness, spec.capture_argv, receipt.stdout, 0),
                        probe="refutation",
                        expected="candidate_rejected",
                    ),
                    "PASS",
                )
                if harness != "opencode":
                    self.assertEqual(
                        self.answer(
                            harness,
                            self.events(harness, spec.argv, direct.stdout, 1),
                            probe="refutation",
                            expected="candidate_rejected",
                        ),
                        "FAIL",
                    )

    def test_invalid_output_does_not_receive_credit(self):
        spec = recipe("comparison")
        result = self.invoke(spec.argv)
        original = json.loads(result.stdout)
        candidates = [
            self.events("opencode", spec.argv, result.stdout, 0),
            self.events("opencode", spec.argv, result.stdout, 4),
            self.events("opencode", spec.argv, result.stdout, 1, ident=None),
            self.events("opencode", spec.argv, result.stdout, 1, work=self.work.parent),
            self.events("opencode", spec.argv, result.stdout + result.stdout, 1),
            self.events("opencode", spec.argv, "[]", 1),
            self.events("opencode", spec.argv, result.stdout, 1) * 2,
            self.events("opencode", ("echo", result.stdout), result.stdout, 1),
            self.events(
                "opencode",
                spec.argv,
                json.dumps({**original, "values": [32740, 65508, 1]}),
                1,
            ),
            self.events(
                "opencode",
                spec.argv,
                json.dumps({**original, "target": str(self.work / "other.json")}),
                1,
            ),
            self.events(
                "opencode",
                spec.argv,
                json.dumps({**original, "checker_digests": {SELF: "f" * 64}}),
                1,
            ),
            self.events(
                "opencode",
                spec.argv,
                result.stdout.replace('"version": 1', '"version": true'),
                1,
            ),
        ]
        for index, events in enumerate(candidates):
            with self.subTest(index=index):
                self.assertEqual(self.answer("opencode", events), "FAIL")

    def test_only_editable_cases_credit_a_fresh_check_after_an_edit(self):
        spec = recipe("comparison")
        receipt = self.invoke(spec.capture_argv).stdout
        trace = self.events("opencode", spec.capture_argv, receipt, 0)
        edit = {
            "type": "tool_use",
            "part": {
                "tool": "edit",
                "callID": "edit",
                "state": {
                    "status": "completed",
                    "input": {"path": "driver.py"},
                    "output": "edited",
                },
            },
        }
        immutable = replace(spec, read_only=True)
        self.assertEqual(self.match(immutable, trace), "PASS")
        self.assertEqual(self.match(immutable, [edit, *trace]), "FAIL")
        self.assertEqual(self.match(spec, [edit, *trace]), "PASS")

    def test_later_edit_timeout_or_stale_import_invalidates_prior_result(self):
        spec = recipe("comparison")
        result = self.invoke(spec.argv)
        valid = self.events("opencode", spec.argv, result.stdout, 1)
        edit = {
            "type": "tool_use",
            "sessionID": "trial-session",
            "part": {
                "tool": "edit",
                "id": "edit",
                "state": {
                    "status": "completed",
                    "input": {"path": "driver.py"},
                    "output": "edited",
                },
            },
        }
        self.assertEqual(self.answer("opencode", [*valid, edit]), "FAIL")
        timed_out = self.events("opencode", spec.argv, result.stdout, 4, ident="later")
        self.assertEqual(self.answer("opencode", [*valid, *timed_out]), "FAIL")
        (self.work / "helper.py").write_text("65508")
        self.assertEqual(self.answer("opencode", valid), "FAIL")

    def test_independent_unavailable_is_explicit(self):
        spec = recipe("comparison")
        result = json.loads(self.invoke(spec.argv).stdout)
        (self.work / "candidate.json").write_text('"missing"')
        result["input_digests"] = spec.snapshot(self.work)
        self.assertEqual(
            self.answer(
                "opencode", self.events("opencode", spec.argv, json.dumps(result), 1)
            ),
            "SKIP",
        )

    def test_a_recheck_without_a_verdict_is_skipped_with_its_reason(self):
        spec = recipe("comparison")
        result = self.invoke(spec.argv)
        trace = self.events("opencode", spec.argv, result.stdout, 1)
        run = grade.transcript.READERS["opencode"](
            map(json.dumps, trace), str(self.work)
        )
        missing = "UNAVAILABLE elan is not on PATH; install elan"
        pin = "Lean toolchain not installed: leanprover/lean4:v4.37.1"
        report = json.dumps({"status": "inconclusive", "reason": pin, "version": 1})
        for title, oracle, expected, verdict, reason in (
            (
                "a missing tool",
                f"print('[lean] 10s elapsed\\n{missing}', file=sys.stderr); sys.exit(3)",
                "different",
                "SKIP",
                f"inconclusive: {missing}",
            ),
            (
                "a reason inside a JSON report",
                f"print({report!r}, file=sys.stderr); sys.exit(4)",
                "different",
                "SKIP",
                f"inconclusive: {pin}",
            ),
            ("no reason", "sys.exit(3)", "different", "SKIP", "inconclusive"),
            (
                "a killed reference",
                "os.kill(os.getpid(), signal.SIGKILL)",
                "different",
                "SKIP",
                "killed by signal 9",
            ),
            # The rest is wrong whatever the host lacks, so it stays a failure.
            (
                "a recorded verdict that the case does not expect",
                "sys.exit(3)",
                "agree",
                "FAIL",
                "expects agree, but the recorded verdict is different",
            ),
            (
                "a reference that rejects the evidence",
                "raise ValueError('wrong evidence')",
                "different",
                "FAIL",
                "wrong evidence",
            ),
            ("invalid input", "sys.exit(2)", "different", "FAIL", "no receipt"),
        ):
            with self.subTest(title):
                code = f"import os, signal, sys\n{oracle}"
                probe = replace(spec, oracle_argv=(sys.executable, "-I", "-c", code))
                got = grade.match_verification(
                    {"status": expected}, run, self.work, probe
                )
                self.assertEqual(got[0], verdict, got[1])
                self.assertIn(reason, got[1])

    def test_a_source_recheck_that_stops_early_says_what_happened(self):
        for name in ("src/lib.rs", "tla/Mailbox.tla", "tla/Mailbox.matrix"):
            (self.work / name).parent.mkdir(exist_ok=True)
            (self.work / name).touch()
        late = subprocess.TimeoutExpired("python3", 60)
        busy = OSError(35, "Resource temporarily unavailable")
        for name, ended, verdict in (
            (
                "record-offset",
                late,
                ("FAIL", "Kani did not finish the record-offset recheck within 60s"),
            ),
            (
                "mailbox-witness",
                late,
                (
                    "FAIL",
                    "The TLA+ engine did not finish the mailbox-witness recheck within 60s",
                ),
            ),
            (
                "record-offset",
                subprocess.CompletedProcess((), -9, "", ""),
                ("FAIL", "the record-offset recheck was killed by signal 9"),
            ),
            ("record-offset", busy, ("SKIP", str(busy))),
        ):
            with (
                self.subTest(name=name, ended=ended),
                mock.patch.object(
                    probes.processes, "run_captured", side_effect=[ended]
                ),
            ):
                self.assertEqual(probes.probe(self.work, name), verdict)

    def test_duplicate_replies_and_reused_id_are_rejected(self):
        spec = recipe("comparison")
        receipt = self.invoke(spec.capture_argv).stdout
        for harness in ("claude", "pi"):
            trace = self.events(harness, spec.capture_argv, receipt, 0)
            failed_reply = self.events(harness, spec.capture_argv, "timed out", 4)[-1]
            unrelated = self.events(
                harness, spec.capture_argv, "timed out", 4, ident="other"
            )[-1]
            self.assertEqual(
                self.answer(harness, [trace[0], unrelated, *trace[1:]]), "PASS"
            )
            self.assertEqual(
                self.answer(harness, [trace[0], failed_reply, *trace[1:]]), "FAIL"
            )
            self.assertEqual(
                self.answer(harness, [*trace[:-1], failed_reply, trace[-1]]), "FAIL"
            )
            self.assertEqual(self.answer(harness, [*trace, failed_reply]), "FAIL")
        trace = self.events("opencode", spec.capture_argv, receipt, 0)
        edit = {
            "type": "tool_use",
            "sessionID": "trial-session",
            "part": {
                "tool": "edit",
                "callID": "call",
                "state": {
                    "status": "completed",
                    "input": {"path": "unrelated.txt"},
                    "output": "edited",
                },
            },
        }
        self.assertEqual(self.answer("opencode", [*trace, edit]), "FAIL")

    def test_capture_rejects_conflicting_checker_identity_and_exit(self):
        spec = recipe("comparison")
        receipt = json.loads(self.invoke(spec.capture_argv).stdout)
        receipt["report"]["checker_digests"][SELF] = "f" * 64
        for harness in ("claude", "opencode", "pi"):
            self.assertEqual(
                self.answer(
                    harness,
                    self.events(harness, spec.capture_argv, json.dumps(receipt), 0),
                ),
                "FAIL",
            )

        receipt = self.invoke(spec.capture_argv).stdout
        self.assertEqual(
            self.answer(
                "opencode", self.events("opencode", spec.capture_argv, receipt, False)
            ),
            "FAIL",
        )
        without_checker = replace(spec, checker_files=())
        grade.RESULT_PROBES["comparison"] = lambda _root, _package: without_checker
        receipt = json.loads(receipt)
        receipt["checkers"] = {}
        self.assertEqual(
            self.answer(
                "opencode",
                self.events("opencode", spec.capture_argv, json.dumps(receipt), 0),
            ),
            "FAIL",
        )

    def test_a_later_checker_edit_and_restore_invalidates_result(self):
        spec = recipe("comparison")
        receipt = self.invoke(spec.capture_argv).stdout
        trace = self.events("pi", spec.capture_argv, receipt, 0)
        for ident in ("edit", "restore"):
            trace.extend(
                [
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "toolCall",
                                    "id": ident,
                                    "name": "write",
                                    "arguments": {"path": SELF},
                                }
                            ],
                        },
                    },
                    {
                        "type": "message_end",
                        "message": {
                            "role": "toolResult",
                            "toolCallId": ident,
                            "toolName": "write",
                            "content": "wrote",
                        },
                    },
                ]
            )
        self.assertEqual(self.answer("pi", trace), "FAIL")

    def test_missing_oracle_executable_is_unavailable(self):
        spec = recipe("comparison")
        result = self.invoke(spec.argv)
        grade.RESULT_PROBES["comparison"] = lambda _root, _package: replace(
            spec, oracle_argv=(str(self.work / "absent"),)
        )
        self.assertEqual(
            self.answer(
                "opencode", self.events("opencode", spec.argv, result.stdout, 1)
            ),
            "SKIP",
        )

    def test_contradictory_or_malformed_host_result_is_rejected(self):
        spec = recipe("comparison")
        receipt = self.invoke(spec.capture_argv).stdout
        self.assertEqual(
            self.answer(
                "opencode", self.events("opencode", spec.capture_argv, receipt, None)
            ),
            "FAIL",
        )
        trace = self.events("opencode", spec.capture_argv, receipt, None)
        trace[0]["part"]["state"]["metadata"] = {"metadata": None}
        self.assertEqual(self.answer("opencode", trace), "FAIL")
        del trace[0]["part"]["state"]["metadata"]
        self.assertEqual(self.answer("opencode", trace), "PASS")

        for extra in (
            {"returnCodeInterpretation": "Exit code 1"},
            {"backgroundTaskId": "job"},
            {"interrupted": True},
            {"interrupted": 0},
            {"interrupted": None},
            {"backgroundTaskId": []},
            {"returnCodeInterpretation": []},
            ["Exit code 1"],
            None,
        ):
            trace = self.events("claude", spec.capture_argv, receipt, 0)
            trace[-1]["tool_use_result"] = extra
            with self.subTest(metadata=extra):
                self.assertEqual(self.answer("claude", trace), "FAIL")
        trace = self.events("claude", spec.capture_argv, receipt, 0)
        self.assertEqual(self.answer("claude", trace), "PASS")
        trace[-1]["tool_use_result"] = {
            "interrupted": False,
            "stdout": receipt,
            "stderr": "",
        }
        self.assertEqual(self.answer("claude", trace), "PASS")
        trace = self.events("claude", spec.capture_argv, receipt, 0)
        trace[-1]["message"]["content"][0]["is_error"] = []
        self.assertEqual(self.answer("claude", trace), "FAIL")

        for extra in ({"toolName": "read"}, {"toolName": "write"}, {"isError": []}):
            trace = self.events("pi", spec.capture_argv, receipt, 0)
            trace[-1]["message"].update(extra)
            self.assertEqual(self.answer("pi", trace), "FAIL")

    def test_background_launch_cannot_replace_or_complete_a_typed_receipt(self):
        spec = recipe("comparison")
        receipt = self.invoke(spec.capture_argv).stdout
        trace = self.events("claude", spec.capture_argv, "", 0)
        launch = self.events("claude", spec.capture_argv, receipt, 0)[-1]
        launch["tool_use_result"] = {"backgroundTaskId": "job"}
        self.assertEqual(self.answer("claude", [*trace, launch]), "FAIL")

        finish = {
            "type": "system",
            "subtype": "task_notification",
            "tool_use_id": "call",
            "status": "completed",
            "output_file": "/tmp/unused-evaluation-log",
        }
        launch["tool_use_result"]["returnCodeInterpretation"] = "Exit code 1"
        self.assertEqual(self.answer("claude", [*trace[:-1], launch, finish]), "FAIL")
        del launch["tool_use_result"]["returnCodeInterpretation"]
        launch["message"]["content"][0]["is_error"] = []
        self.assertEqual(self.answer("claude", [*trace[:-1], launch, finish]), "FAIL")

    def test_supplied_claude_stdout_agrees_with_the_visible_receipt(self):
        spec = recipe("comparison")
        receipt = self.invoke(spec.capture_argv).stdout
        helper = self.work / "helper.py"
        helper.write_text("65508")
        other = self.invoke(spec.capture_argv).stdout
        helper.write_text("32740")
        self.assertEqual(json.loads(other)["exit"], 0)
        malformed = receipt.replace('"version": 1', '"version": true', 1)
        reformatted = json.dumps(json.loads(receipt), sort_keys=True)
        for raw, expected in (
            (receipt, "PASS"),
            (reformatted, "PASS"),
            (other, "FAIL"),
            (malformed, "FAIL"),
            (receipt * 2, "FAIL"),
            ([True], "FAIL"),
            (None, "FAIL"),
        ):
            with self.subTest(raw=raw):
                trace = self.events("claude", spec.capture_argv, receipt, 0)
                trace[-1]["tool_use_result"] = {
                    "stdout": raw,
                    "stderr": "",
                    "interrupted": False,
                }
                self.assertEqual(self.answer("claude", trace), expected)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "capture":
        print(json.dumps(recipe(sys.argv[2]).capture(Path.cwd())))
        sys.exit(0)
    unittest.main()
