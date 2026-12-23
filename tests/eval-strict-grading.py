# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check strict case files, complete Claude runs, other ways to type a baseline record, and the workspace size limit."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals/lib"))
import grade
import transcript
from case_definition import case_prompt, strict_checks
from eval_json import SOURCE_LIMIT

SCRIPTS = "plugin/skills/formal-verify/scripts"
RECORD = "record ../eval-baseline/record.json"
# Commands that agents typed, with the run's own directories as {home} and {work}.
TLA_RECORD = f"python3 {{home}}/{SCRIPTS}/baseline.py {RECORD} tla/Mailbox.matrix"
VARIABLE = f"S={{home}}/plugin/skills/formal-verify; python3 $S/scripts/baseline.py {RECORD} tla/Mailbox.matrix"
TAIL = f"{TLA_RECORD} 2>&1 | tail -30"
CD_TAIL = f"cd {{work}} && {TLA_RECORD} 2>&1 | tail -20"
LOST_CWD = (
    'cd "$(git rev-parse --show-toplevel 2>/dev/null || pwd)" && git status --short | head; '
    "find . -path ./.git -prune -o -type f -print | grep -v '/target/' | head -100"
)
LEAN_RECORD = (
    f"python3 ../{SCRIPTS}/baseline.py {RECORD} lean/Model/ReceiveWindow.statements"
)
LEAN_VARIABLE = (
    "S={home}/plugin/skills/formal-verify; "
    f"python3 $S/scripts/baseline.py {RECORD} lean/Model/ReceiveWindow.statements"
)
HEREDOC = (
    "python3 - <<'E'\np='lean/Model/ReceiveWindow.lean'\ns=open(p).read()\n"
    's=s.replace("Source read at 96ce3e8.","Source read at 27c2662.")\nopen(p,\'w\').write(s)\nE'
)


class CaseFiles(unittest.TestCase):
    def copied(self, name):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(shutil.copytree(ROOT / "evals" / name, Path(directory.name) / name))

    def test_every_checked_in_case_is_valid(self):
        cases = sorted(path.parent for path in (ROOT / "evals").glob("*/case.yaml"))
        self.assertTrue(cases)
        for case in cases:
            with self.subTest(case.name):
                self.assertEqual(strict_checks(case), grade.load_checks(case))

    def test_case_schema_rejects_ambiguous_input_and_accepts_quoted_tool_tags(self):
        case = self.copied("lean-step-east")
        spec = case / "case.yaml"
        original = spec.read_text().replace("tags: [lean]", 'tags: ["lean"]')
        allowed = "  allowed_tools: [Read, Glob, Grep, Skill, TodoWrite, Bash]"
        for valid in (
            original,
            original.replace("allowed_tools: [Read", 'allowed_tools: ["Read"'),
        ):
            spec.write_text(valid)
            strict_checks(case)
        for old, new, reason in (
            ('"1.1"', '"9.0"', "schema version"),
            ("  prompt: |", "  message: |", "execution.prompt"),
            (
                "  timeout_seconds: 1200",
                "  timeout_seconds: 10\n  timeout_seconds: 1200",
                "duplicate case field",
            ),
            (
                "    type: tool_used",
                "    type: tool_used\n    type: regex",
                "duplicate case field",
            ),
            ("    type: tool_used\n", "", "native grader"),
            ("    type: llm", "    type: []", "native grader"),
            ("    criteria: >", "    criteria: [not, a, scalar]", "native grader"),
            (
                "    criteria: >",
                "    criteria: false # scalar, wrong type",
                "native grader",
            ),
            ("    criteria: >", "    criteria: # missing text", "native grader"),
            ("    tool: Skill", "    tool: # missing tool", "native grader"),
            ("    tool: Skill", "    tool: .5", "native grader"),
            ("    tool: Skill", "    tool: +.Inf", "native grader"),
            ("  max_turns: 40", "  max_turns: []", "execution timeout"),
            ("    target: trace", "    target: false", "native grader target"),
            ("    type: llm", "    type: llm\n    focus: []", "native grader focus"),
            (
                "    type: llm",
                "    type: llm\n    focus: { source: file, path: null }",
                "native grader focus",
            ),
            (
                "    target: trace",
                "    target: { source: file, path: [invalid] }",
                "native grader target",
            ),
            ("runs: 1", "runs: []", "runs"),
            ("description: >", "description: null", "description"),
            ("expected_outcome: >", "expected_outcome: false", "expected_outcome"),
            (allowed, "  allowed_tools: null", "allowed_tools.*inline list"),
            (allowed, "  allowed_tools: [false]", "allowed_tools.*invalid"),
        ):
            with self.subTest(new):
                self.assertIn(old, original)
                spec.write_text(original.replace(old, new, 1))
                with self.assertRaisesRegex(ValueError, reason):
                    strict_checks(case)

    def test_only_a_direct_execution_prompt_counts(self):
        case = self.copied("lean-step-east")
        spec = case / "case.yaml"
        original = spec.read_text()
        before, prompt = original.split("  prompt: |\n", 1)
        body, after = prompt.split("\ncontext:", 1)
        nested = "\n".join("  " + line for line in body.splitlines())
        spec.write_text(
            f"{before}  settings:\n    prompt: |\n{nested}\ncontext:{after}"
        )
        with self.assertRaisesRegex(ValueError, "execution.prompt"):
            strict_checks(case)
        shadowed = original.replace(
            "  prompt: |",
            "  hint: |\n    prompt: |\n      Wrong prompt\n  prompt: |",
            1,
        )
        spec.write_text(shadowed)
        strict_checks(case)
        self.assertEqual(case_prompt(shadowed), case_prompt(original))

    def test_checks_reject_duplicate_fields_paths_and_patterns(self):
        case = self.copied("lean-step-east")
        checks = case / "checks.json"
        original = checks.read_text()
        checks.write_text(
            original.replace('"kind": "skill"', '"kind": "reply", "kind": "skill"', 1)
        )
        with self.assertRaisesRegex(grade.UsageError, "duplicate JSON fields"):
            strict_checks(case)
        for name, kind, field, value, reason in (
            ("lean-step-east", "judge", "criteria", [], "nonempty text fields"),
            ("lean-step-east", "judge", "focus", "file", "file:<path> focus"),
            ("tla-mailbox-close", "before_edit", "paths", None, "path"),
            ("tla-mailbox-close", "file", "path", "../checks.json", "path"),
            ("tla-mailbox-close", "command", "pattern", "[", "invalid pattern"),
            ("tla-mailbox-close", "output", "call", None, "nonempty call"),
            ("tla-mailbox-close", "output", "call", [], "nonempty call"),
            ("tla-mailbox-close", "output", "call", " ", "nonempty call"),
        ):
            with self.subTest(kind=kind, field=field, value=value):
                case = self.copied(name)
                checks = json.loads((case / "checks.json").read_text())
                next(check for check in checks if check["kind"] == kind)[field] = value
                (case / "checks.json").write_text(json.dumps(checks))
                with self.assertRaisesRegex(grade.UsageError, reason):
                    strict_checks(case)

    def test_native_grader_list_accounts_for_standalone_markers(self):
        case = self.copied("lean-step-east")
        spec = case / "case.yaml"
        original = spec.read_text()
        for marker in ("  -", "  - # comment after marker"):
            unwanted = f"{marker}\n    name: extra-judge\n    type: llm\n    criteria: Explain in detail.\n"
            for changed in (
                original.replace("graders:\n", "graders:\n" + unwanted, 1),
                original + unwanted,
            ):
                spec.write_text(changed)
                with (
                    self.subTest(marker=marker),
                    self.assertRaisesRegex(ValueError, "native and portable"),
                ):
                    strict_checks(case)
        spec.write_text(
            original.replace("graders:\n", "graders:\n   - no supported layout\n", 1)
        )
        with self.assertRaisesRegex(ValueError, "native grader list"):
            strict_checks(case)
        spec.write_text(
            original.replace(
                "  - name: loaded-the-skill", "  -\n    name: loaded-the-skill", 1
            )
        )
        strict_checks(case)


class Attempt:
    """One Claude attempt at a case, with its workspace and its transcript."""

    def __init__(self, test, case):
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "home"
        self.work = self.home / "cwd"
        self.case = ROOT / "evals" / case
        (self.check,) = (
            check
            for check in grade.load_checks(self.case)
            if check["kind"] == "before_edit"
        )
        for commit in sorted((self.case / "commits").glob("[0-9]*/")):
            shutil.copytree(commit, self.work, dirs_exist_ok=True)
        self.model = self.work / self.check["paths"][0]
        self.reply = f"RECORDED {self.work / self.check['output_file']} {'a' * 64}"
        self.events = []

    def tool(self, name, arguments, output):
        ident = f"call-{len(self.events)}"
        use = {"type": "tool_use", "name": name, "id": ident, "input": arguments}
        result = {
            "type": "tool_result",
            "tool_use_id": ident,
            "is_error": False,
            "content": output,
        }
        self.events += [
            {"type": "assistant", "message": {"content": [use]}},
            {"type": "user", "message": {"content": [result]}},
        ]

    def shell(self, command, output="", **options):
        command = command.replace("{home}", str(self.home)).replace(
            "{work}", str(self.work)
        )
        self.tool("Bash", {"command": command, **options}, output)

    def record(self, command, **options):
        self.shell(command, self.reply, **options)

    def change_model(self):
        self.model.write_text(self.model.read_text(encoding="utf8") + "\n")

    def edit(self):
        """Change the model with Claude's edit tool, which the transcript shows."""
        self.change_model()
        self.tool("Edit", {"file_path": str(self.model)}, "The file was updated.")

    def verdict(self, *, strict=True):
        """Grade the before_edit check with --matched's strict reading, or as an ordinary run."""
        events = [
            {"type": "system", "subtype": "init", "cwd": str(self.work)},
            *self.events,
            {"type": "result", "subtype": "success", "is_error": False},
        ]
        stream = transcript.read_stream(
            "claude",
            [json.dumps({**event, "session_id": "session"}) for event in events],
            str(self.work),
            strict=strict,
        )
        assert stream.status == "completed", stream.problem
        (result,), _ = grade.grade(
            self.case,
            "claude",
            stream,
            str(self.work),
            checks=[self.check],
            matched=strict,
        )
        return result[0]


# The records around one shell call in a Claude Code transcript, some of them from a background job.
INIT = {"type": "system", "subtype": "init", "cwd": "/work"}
END = {"type": "result", "subtype": "success", "is_error": False}
STARTED = {
    "type": "system",
    "subtype": "task_started",
    "tool_use_id": "call",
    "task_id": "job",
}
DONE = {**STARTED, "subtype": "task_notification", "status": "completed"}


class CompleteClaudeRuns(unittest.TestCase):
    def request(self, **arguments):
        call = {"type": "tool_use", "name": "Bash", "id": "call"}
        call["input"] = {"command": "true", **arguments}
        return {"type": "assistant", "message": {"content": [call]}}

    def reply(self, *, failed=False, job=None, output="", report=None):
        """Answer the call. Claude Code repeats a job's name or a command's error in the event's own report."""
        result = {"type": "tool_result", "tool_use_id": "call", "is_error": failed}
        event = {
            "type": "user",
            "message": {"content": [{**result, "content": output}]},
        }
        if job is not None:
            report = {"backgroundTaskId": job}
        return event if report is None else {**event, "tool_use_result": report}

    def read(self, events):
        lines = [json.dumps({"session_id": "session", **event}) for event in events]
        return transcript.read_stream("claude", lines, "/work", strict=True)

    def test_a_complete_run_is_read(self):
        ask, background = self.request(), self.request(run_in_background=True)
        for name, body in (
            ("a foreground call", (ask, self.reply())),
            (
                "a failed foreground task",
                (
                    ask,
                    STARTED,
                    {**DONE, "status": "failed"},
                    self.reply(failed=True),
                ),
            ),
            ("a background job", (background, self.reply(job="job"), DONE)),
            (
                "a call that moved to the background",
                (ask, self.reply(job="job"), DONE),
            ),
        ):
            with self.subTest(name):
                stream = self.read((INIT, *body, END))
                self.assertEqual((stream.status, stream.problem), ("completed", None))

    def test_a_failed_foreground_command_keeps_the_exit_status_that_both_fields_give(
        self,
    ):
        output = "Exit code 1\nFAIL actual counterexample"
        ask, failed = self.request(), {**DONE, "status": "failed"}
        agreed = self.reply(failed=True, output=output, report=f"Error: {output}")
        for name, body, expected in (
            ("both agree", (ask, agreed), (1, False)),
            ("both agree on a task", (ask, STARTED, failed, agreed), (1, False)),
            (
                "another exit status",
                (
                    ask,
                    self.reply(
                        failed=True,
                        output=output,
                        report=f"Error: {output.replace('1', '2')}",
                    ),
                ),
                (None, True),
            ),
            (
                "a report that is no error",
                (ask, self.reply(failed=True, output=output, report=output)),
                (None, True),
            ),
            (
                "no exit status",
                (ask, self.reply(failed=True, output="FAIL", report="Error: FAIL")),
                (None, True),
            ),
            (
                "a background call",
                (self.request(run_in_background=True), agreed),
                (None, True),
            ),
        ):
            with self.subTest(name):
                stream = self.read((INIT, *body, END))
                self.assertEqual((stream.status, stream.problem), ("completed", None))
                (call,) = stream.attribution.calls
                self.assertFalse(call.ok)
                self.assertEqual((call.exit_code, call.invalid_reply), expected)

    def test_an_incomplete_run_is_refused(self):
        ask, reply, end = self.request(), self.reply(), END
        background, launched = (
            self.request(run_in_background=True),
            self.reply(job="job"),
        )
        other = {"session_id": "other"}
        for name, events, reason in (
            ("no result", (INIT, ask, reply), "did not emit a terminal result"),
            (
                "out of turns",
                (INIT, ask, reply, {**end, "subtype": "error_max_turns"}),
                "failed terminal result",
            ),
            (
                "another session's result",
                (INIT, ask, reply, {**end, **other}),
                "session identity",
            ),
            (
                "another session's call",
                (INIT, {**ask, **other}, reply, end),
                "session identity",
            ),
            ("no session start", (ask, reply, end), "before its session start"),
            ("an unanswered call", (INIT, ask, end), "unanswered tool request"),
            (
                "a call after the result",
                (INIT, end, ask, reply),
                "after the terminal result",
            ),
            (
                "a job with no name",
                (INIT, background, reply, end),
                "launch lacks a unique identity",
            ),
            (
                "a job with no ending",
                (INIT, background, launched, end),
                "matching completion",
            ),
            (
                "a moved call with no ending",
                (INIT, ask, launched, end),
                "matching completion",
            ),
            (
                "another job's ending",
                (
                    INIT,
                    background,
                    launched,
                    {**DONE, "task_id": "other"},
                    end,
                ),
                "notification is unmatched",
            ),
            (
                "an ending with no job",
                (INIT, DONE, end),
                "notification is unmatched",
            ),
            (
                "an ending before its start",
                (INIT, ask, DONE, STARTED, reply, end),
                "notification is unmatched",
            ),
            (
                "an ending after the result",
                (INIT, ask, STARTED, reply, end, DONE),
                "after the terminal result",
            ),
            (
                "a stopped job",
                (
                    INIT,
                    ask,
                    STARTED,
                    {**DONE, "status": "stopped"},
                    reply,
                    end,
                ),
                "notification is unmatched or incomplete",
            ),
            (
                "an ending that contradicts its reply",
                (INIT, ask, STARTED, DONE, self.reply(failed=True), end),
                "outcomes disagree",
            ),
        ):
            with self.subTest(name):
                stream = self.read(events)
                self.assertNotEqual(stream.status, "completed")
                self.assertRegex(stream.problem, reason)
                with self.assertRaisesRegex(ValueError, "completed strict transcript"):
                    grade.grade(
                        ROOT / "evals/lean-step-east",
                        "claude",
                        stream,
                        checks=[],
                        matched=True,
                    )


class TypedRecords(unittest.TestCase):
    def tla(self):
        return Attempt(self, "tla-mailbox-close")

    def lean(self):
        return Attempt(self, "lean-receive-window")

    def test_strict_grading_credits_each_typed_form(self):
        for name, before, command, ordinary in (
            ("the plain command", (), TLA_RECORD, "PASS"),
            ("a variable", (), VARIABLE, "FAIL"),
            ("a lost directory", (LOST_CWD,), TLA_RECORD, "PASS"),
            ("tail", (), TAIL, "FAIL"),
            ("cd and tail", (), CD_TAIL, "FAIL"),
            ("cd and tail in a lost directory", (LOST_CWD,), CD_TAIL, "FAIL"),
        ):
            with self.subTest(name):
                attempt = self.tla()
                for earlier in before:
                    attempt.shell(earlier)
                attempt.record(command)
                attempt.edit()
                self.assertEqual(attempt.verdict(), "PASS")
                self.assertEqual(attempt.verdict(strict=False), ordinary)

    def test_strict_grading_sees_an_edit_made_only_in_the_shell(self):
        for record in (LEAN_RECORD, LEAN_VARIABLE):
            with self.subTest(record):
                attempt = self.lean()
                attempt.record(record)
                attempt.shell(HEREDOC)
                self.assertEqual(attempt.verdict(), "FAIL")
                attempt.change_model()
                self.assertEqual(attempt.verdict(), "PASS")
                self.assertEqual(attempt.verdict(strict=False), "FAIL")

    def test_space_around_a_repeated_command_does_not_matter(self):
        for command in (TLA_RECORD + "\n", "\n" + TLA_RECORD):
            with self.subTest(command):
                attempt = self.tla()
                attempt.record(command)
                attempt.edit()
                attempt.record(TLA_RECORD)
                self.assertEqual(attempt.verdict(), "PASS")

    def test_a_repeated_or_background_typed_command_is_refused(self):
        for command in (VARIABLE, TAIL, CD_TAIL):
            for name, others in (
                ("twice", (command,)),
                ("and as registered", (TLA_RECORD + " ",)),
            ):
                with self.subTest(name, command=command):
                    attempt = self.tla()
                    attempt.record(command)
                    for other in others:
                        attempt.shell(other)
                    attempt.edit()
                    self.assertEqual(attempt.verdict(), "FAIL")
            with self.subTest("a background job", command=command):
                attempt = self.tla()
                attempt.record(f"{command} &")
                attempt.edit()
                self.assertEqual(attempt.verdict(), "FAIL")

    def test_a_malformed_path_leaves_the_rest_of_the_run_to_be_graded(self):
        attempt = self.tla()
        attempt.record(TLA_RECORD)
        attempt.tool("Read", {"file_path": ["tla/Mailbox.tla"]}, "")
        attempt.edit()
        self.assertEqual(attempt.verdict(), "PASS")

    def test_other_shell_forms_are_refused(self):
        for command in (
            f"cd {{work}}; {TLA_RECORD}",
            f"{TLA_RECORD} | tail -30; echo done",
            f"{TLA_RECORD} 2>&1 | tail -0",
            f"{TLA_RECORD} 2>&1 | tail +2",
            f"{TLA_RECORD} 2>&1 | grep RECORDED",
            f"{TLA_RECORD} || true",
            f"{TLA_RECORD}; true",
            f"{TLA_RECORD} > /dev/null 2>&1 | tail -30",
            VARIABLE.replace("$S", "$T"),
            VARIABLE.replace("$S/", "$S_/"),
            VARIABLE.replace("S=", "S=$(pwd)", 1),
            VARIABLE.replace("; ", " && ", 1),
        ):
            with self.subTest(command):
                attempt = self.tla()
                attempt.record(command)
                attempt.edit()
                self.assertEqual(attempt.verdict(), "FAIL")


class WorkspaceFiles(unittest.TestCase):
    def test_a_file_over_the_size_limit_earns_no_credit(self):
        attempt = Attempt(self, "tla-mailbox-close")
        model = attempt.model.read_bytes()
        run = transcript.read_claude([], str(attempt.work))
        for size, refused in ((SOURCE_LIMIT, False), (SOURCE_LIMIT + 1, True)):
            with self.subTest(size=size):
                attempt.model.write_bytes(model.ljust(size, b"\n"))
                verdict, reason = grade.run_check(
                    {"name": "reached", "kind": "mailbox_reach"},
                    run,
                    None,
                    workspace=str(attempt.work),
                )
                self.assertEqual(verdict, "FAIL")
                self.assertEqual("exceeds the evaluation size limit" in reason, refused)


if __name__ == "__main__":
    unittest.main()
