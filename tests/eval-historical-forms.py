# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""A recorded baseline counts however it was typed, when the private command journal shows that it ran."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals/lib"))
import compare
import evidence
import grade
import legacy_observation
import run
import transcript
from trial_evidence import TrialEvidence, verify_journal

SCRIPTS = "plugin/skills/formal-verify/scripts"
RECORD = "record ../eval-baseline/record.json"
# Commands that agents typed in the promotion series, with the run's own directories as {home} and {work}.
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
SED = (
    "sed -i 's/  unfold accepts at ha hb$/  unfold accepts last at ha hb/' lean/Model/ReceiveWindow.lean; "
    f"bash ../{SCRIPTS}/lean-check.sh \"$PWD/lean\" 2>&1 | grep -v '^VECTOR\\|WARN' | tail -8"
)
REPLY = "RECORDED {work}/tla/Mailbox.matrix " + "a" * 64
REPORT = f"print('{REPLY}')"


class Attempt:
    """One attempt at a case, with its workspace, its installed plugin, its private journal and its transcript."""

    def __init__(self, test, case, harness, also=None):
        """Grade the case's before_edit check, and the check named also after it."""
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home, self.work = self.root / "home", self.root / "home/cwd"
        self.harness = harness
        self.case = ROOT / "evals" / case
        checks = grade.load_checks(self.case, strict=True)
        (self.check,) = (check for check in checks if check["kind"] == "before_edit")
        self.checks = [
            self.check,
            *(check for check in checks if check["name"] == also),
        ]
        self.model = self.work / self.check["paths"][0]
        for commit in sorted((self.case / "commits").glob("[0-9]*/")):
            shutil.copytree(commit, self.work, dirs_exist_ok=True)
        shutil.copytree(
            ROOT / "skills/formal-verify/scripts",
            self.home / SCRIPTS,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        (self.home / "eval-baseline").mkdir()
        private = self.root / "private"
        private.mkdir(mode=0o700)
        self.trial = TrialEvidence(self.work, private)
        self.trial.__enter__()
        test.addCleanup(self.trial.__exit__)
        self.events = []

    def text(self, command):
        return command.replace("{home}", str(self.home)).replace(
            "{work}", str(self.work)
        )

    def execute(self, command, *, instead=None):
        """Run a command as the broker does. instead is Python that stands in for the process that the journal sees."""
        argv = tuple(self.text(command).split())
        if instead:
            (self.home / "eval-baseline/record.json").write_text("{}", encoding="utf8")
        probe = legacy_observation.identify(
            self.case.name,
            self.work,
            self.home / "plugin",
            argv[0],
            argv[1:],
            os.environ.get("PATH"),
        )
        return self.trial.execute(
            probe,
            argv,
            wrap=instead and (lambda _: (sys.executable, "-c", self.text(instead))),
        )

    def edit(self):
        self.model.write_text(
            self.model.read_text(encoding="utf8") + "\n", encoding="utf8"
        )

    def edit_tool(self):
        """Change the model with Claude's edit tool, which the transcript shows to both graders."""
        self.edit()
        self.claude("Edit", {"file_path": str(self.model)}, "The file was updated.")

    def shell(self, command, output="", status=0, **options):
        command = self.text(command)
        if self.harness == "claude":
            shown = (f"Exit code {status}\n" if status else "") + output.rstrip("\n")
            self.claude("Bash", {"command": command, **options}, shown, status != 0)
            return
        self.events.append(
            {
                "type": "tool_use",
                "part": {
                    "tool": "shell",
                    "callID": f"call-{len(self.events)}",
                    "messageID": "message",
                    "state": {
                        "status": "completed",
                        "input": {"command": command, "workdir": str(self.work)},
                        "output": output,
                        "metadata": {"metadata": {"exit": status}},
                    },
                },
            }
        )

    def claude(self, name, arguments, output, failed=False):
        ident = f"call-{len(self.events)}"
        for kind, block in (
            (
                "assistant",
                {"type": "tool_use", "name": name, "id": ident, "input": arguments},
            ),
            (
                "user",
                {
                    "type": "tool_result",
                    "tool_use_id": ident,
                    "is_error": failed,
                    "content": output,
                },
            ),
        ):
            self.events.append({"type": kind, "message": {"content": [block]}})

    def lines(self):
        if self.harness == "opencode":
            events = [
                {"type": "step_start", "part": {"messageID": "message"}},
                *self.events,
                {
                    "type": "step_finish",
                    "part": {"messageID": "message", "reason": "stop"},
                },
            ]
            for event in events:
                event["sessionID"] = event["part"]["sessionID"] = "session"
        else:
            events = [
                {"type": "system", "subtype": "init", "cwd": str(self.work)},
                *self.events,
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "stop_reason": "end_turn",
                    "result": "Done.",
                },
            ]
            for event in events:
                event["session_id"] = "session"
        return [json.dumps(event) for event in events]

    def stream(self):
        return transcript.read_stream(
            self.harness, self.lines(), str(self.work), strict=True
        )

    def grades(self):
        """Grade the attempt as the runner does. Return the last check's two verdicts and the comparison row."""
        stream = self.stream()
        assert stream.status == "completed", stream.problem
        self.observations = grade.trial_observations(
            self.case,
            stream.attribution,
            self.work,
            self.trial,
            completed=True,
            harness=self.harness,
            checks=self.checks,
            case_digest="c" * 64,
        )
        results, parsed = grade.grade(
            self.case,
            self.harness,
            stream,
            str(self.work),
            checks=self.checks,
            matched=True,
        )
        row = compare.result_row(
            "model",
            self.case.name,
            1,
            self.checks,
            run.CaseResult(
                self.root,
                "completed",
                grades=grade.document(self.harness, results, parsed),
                observations=self.observations,
            ),
        )
        return results[-1][0], self.observations["checks"][-1]["status"], row

    def verify(self):
        """Seal the attempt and verify it as a later reader does."""
        events = self.root / "private/events.jsonl"
        events.write_text("\n".join(self.lines()) + "\n", encoding="utf8")
        self.trial.publish(events, self.observations)
        verify_journal(
            self.root / "private/command-events.jsonl",
            self.trial.trial_id,
            events,
            evidence.file_sha256(events),
            self.observations,
            self.observations,
        )


class Forms(unittest.TestCase):
    def tla(self, also=None):
        return Attempt(self, "tla-mailbox-close", "claude", also)

    def lean(self):
        return Attempt(self, "lean-receive-window", "opencode")

    def assert_credited(self, attempt):
        raw, observed, row = attempt.grades()
        self.assertEqual((raw, observed), ("PASS", "PASS"))
        self.assertEqual(row["status"], "completed")
        self.assertEqual(
            row["score"], {"passed": len(attempt.checks), "failed": 0, "skipped": 0}
        )
        attempt.verify()

    def assert_refused(self, attempt):
        """A refusal leaves the row unscored, because only an observed pass may give a scored failure."""
        _, observed, row = attempt.grades()
        self.assertEqual(observed, "FAIL")
        self.assertEqual(row["status"], "unscored")
        self.assertIsNone(row["score"])

    def assert_calls_refused(self, attempt, *calls):
        """Refuse calls made before an edit. One attempt can serve many transcripts, because none claims its journal."""
        attempt.events = []
        for command, output, status in calls:
            attempt.shell(command, attempt.text(output), status)
        attempt.edit_tool()
        self.assert_refused(attempt)

    def test_each_typed_form_is_credited_from_the_journal(self):
        for name, before, command in (
            ("the plain command", (), TLA_RECORD),
            ("a variable", (), VARIABLE),
            ("a lost directory", (LOST_CWD,), TLA_RECORD),
            ("tail", (), TAIL),
            ("cd and tail", (), CD_TAIL),
            ("cd and tail in a lost directory", (LOST_CWD,), CD_TAIL),
        ):
            with self.subTest(name):
                attempt = self.tla()
                for earlier in before:
                    attempt.shell(earlier)
                attempt.shell(command, attempt.execute(TLA_RECORD).stdout)
                attempt.edit_tool()
                self.assert_credited(attempt)

    def test_an_edit_made_only_in_the_shell_is_credited_from_the_journal(self):
        for record, registered, edits in (
            (LEAN_RECORD, LEAN_RECORD, (HEREDOC, SED)),
            (LEAN_RECORD, LEAN_RECORD, (HEREDOC,)),
            (LEAN_VARIABLE, LEAN_RECORD.replace("..", "{home}", 1), (SED,)),
        ):
            with self.subTest(record=record, edits=edits):
                attempt = self.lean()
                attempt.shell(record, attempt.execute(registered).stdout)
                for edit in edits:
                    attempt.edit()
                    attempt.shell(edit)
                self.assert_credited(attempt)

    def test_space_around_a_repeated_command_does_not_split_the_grades(self):
        for command in (TLA_RECORD + "\n", "\n" + TLA_RECORD):
            with self.subTest(command):
                attempt = self.tla()
                attempt.shell(command, attempt.execute(TLA_RECORD).stdout)
                attempt.edit_tool()
                attempt.shell(TLA_RECORD, attempt.execute(TLA_RECORD).stdout)
                self.assert_credited(attempt)

    def test_the_comparison_is_credited_in_the_same_forms(self):
        relative = f"python3 {{home}}/{SCRIPTS}/baseline.py compare ../eval-baseline/record.json"
        absolute = relative.replace("..", "{home}")
        script = (
            f"B={{home}}/{SCRIPTS}/baseline.py; python3 $B {RECORD} tla/Mailbox.matrix"
        )
        for record, command, registered in (
            (TLA_RECORD, relative, relative),
            (script, relative, relative),
            (TLA_RECORD, f"cd {{work}} && {relative} 2>&1 | tail -20", relative),
            (TLA_RECORD, "W={home}; " + absolute.replace("{home}", "$W"), absolute),
        ):
            with self.subTest(record=record, command=command):
                attempt = self.tla("compared-the-baseline")
                attempt.shell(record, attempt.execute(TLA_RECORD).stdout)
                attempt.edit_tool()
                attempt.shell(command, attempt.execute(registered).stdout)
                self.assert_credited(attempt)

    def test_reading_the_commits_needs_their_whole_output(self):
        sync = f"python3 {{home}}/{SCRIPTS}/sync.py tla/Mailbox.tla"
        read = "git log -p aaaaaaa..bbbbbbb"
        other = "git log -p ccccccc..bbbbbbb"
        synced = f"SYNC {'a' * 40} tla/Mailbox.tla\nREAD {read}"
        oldest = (
            "diff --git a/src/mailbox.c b/src/mailbox.c\nindex 1111111..2222222 100644"
        )
        shown = oldest.replace("mailbox.c", "mailbox.h") + "\n" + oldest
        for command, registered, reply, verdict in (
            (read, read, shown, "PASS"),
            (f"cd {{work}} && {read}", read, shown, "PASS"),
            (f"cd {{work}} && {other}", other, shown, "FAIL"),
            (f"{read} | tail -2", read, oldest, "FAIL"),
            (f"{read} | tail -50", read, shown, "FAIL"),
        ):
            with self.subTest(command):
                attempt = self.tla("read-the-commits-since-the-sync")
                head = attempt.work / ".git/HEAD"
                head.parent.mkdir()
                head.write_text("b" * 40 + "\n", encoding="utf8")
                for typed, argv, output, answer in (
                    (sync, sync, synced, synced),
                    (command, registered, shown, reply),
                ):
                    attempt.execute(argv, instead=f"print({output!r})")
                    attempt.shell(typed, answer)
                self.assertEqual(attempt.grades()[:2], ("PASS", verdict))

    def test_the_same_transcript_earns_nothing_without_a_journal(self):
        attempt = self.tla()
        for command in (VARIABLE, TAIL, CD_TAIL):
            with self.subTest(command):
                self.assert_calls_refused(attempt, (command, REPLY, 0))
                # A run without the isolated tools has no journal, and the runner reads its transcript this way.
                stream = transcript.read_stream(
                    "claude", attempt.lines(), str(attempt.work), strict=False
                )
                for lines in (attempt.lines(), stream):
                    (result,), _ = grade.grade(
                        attempt.case,
                        "claude",
                        lines,
                        str(attempt.work),
                        checks=[attempt.check],
                    )
                    self.assertEqual(result[0], "FAIL")

    def test_a_run_that_does_not_support_the_reply_is_refused(self):
        for name, process, output, status in (
            ("a hidden failure", f"{REPORT}; raise SystemExit(1)", REPLY, 0),
            ("a wrong exit", REPORT, REPLY, 1),
            ("a forged reply", REPORT, REPLY.replace("a" * 64, "b" * 64), 0),
            ("an added line", REPORT, REPLY + "\nRECORDED more", 0),
        ):
            attempt = self.tla()
            attempt.execute(TLA_RECORD, instead=process)
            for command in (TLA_RECORD, VARIABLE, TAIL, CD_TAIL):
                with self.subTest(name, command=command):
                    self.assert_calls_refused(attempt, (command, output, status))

    def test_a_run_whose_inputs_changed_is_refused(self):
        attempt = self.tla()
        change = "open('tla/Mailbox.tla', 'a').write(' ')"
        with self.assertRaisesRegex(ValueError, "changed during"):
            attempt.execute(TLA_RECORD, instead=f"{REPORT}; {change}")
        for command in (TLA_RECORD, VARIABLE, TAIL, CD_TAIL):
            with self.subTest(command):
                self.assert_calls_refused(attempt, (command, REPLY, 0))

    def test_tail_must_show_the_end_of_the_observed_output(self):
        short = TAIL.replace("-30", "-n 1")
        attempt = self.tla()
        attempt.execute(TLA_RECORD, instead=f"print('first'); {REPORT}")
        self.assert_calls_refused(attempt, (short, "first\n" + REPLY, 0))
        self.assert_calls_refused(attempt, (TAIL, REPLY, 0))
        attempt.events = []
        attempt.shell(short, attempt.text(REPLY))
        attempt.edit_tool()
        self.assert_credited(attempt)

    def test_a_repeated_or_background_command_is_refused(self):
        once, twice = self.tla(), self.tla()
        for attempt in (once, twice, twice):
            attempt.execute(TLA_RECORD, instead=REPORT)
        for command in (VARIABLE, TAIL, CD_TAIL):
            call = (command, REPLY, 0)
            with self.subTest("two runs", command=command):
                self.assert_calls_refused(twice, call)
                self.assert_calls_refused(twice, call, call)
            with self.subTest("one run and two calls", command=command):
                self.assert_calls_refused(once, call, call)
                self.assert_calls_refused(once, call, (TLA_RECORD, "", 1))
            with self.subTest("a background job", command=command):
                self.assert_calls_refused(once, (f"{command} &", REPLY, 0))
            with self.subTest("a background task", command=command):
                once.events = []
                once.shell(command, once.text(REPLY), run_in_background=True)
                calls = once.stream().attribution.calls
                self.assertEqual(len(calls), 1)
                self.assertIsNone(once.trial.match_historical(calls[0], calls=calls))

    def test_other_shell_forms_are_refused(self):
        attempt = self.tla()
        attempt.execute(TLA_RECORD, instead=REPORT)
        for command in (
            f"cd {{home}} && {TLA_RECORD}",
            f"cd /tmp && {TLA_RECORD} 2>&1 | tail -20",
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
                self.assert_calls_refused(attempt, (command, REPLY, 0))

    def test_a_model_edited_before_the_record_is_refused(self):
        attempt = self.lean()
        attempt.edit()
        attempt.shell(HEREDOC)
        attempt.shell(LEAN_RECORD, attempt.execute(LEAN_RECORD).stdout)
        attempt.edit()
        attempt.shell(SED)
        self.assert_refused(attempt)

    def test_a_model_never_edited_is_refused(self):
        attempt = self.lean()
        attempt.shell(LEAN_RECORD, attempt.execute(LEAN_RECORD).stdout)
        attempt.shell(HEREDOC)
        self.assert_refused(attempt)

    def test_a_sealed_claim_for_a_repeated_command_does_not_verify(self):
        attempt = self.tla()
        for _ in range(2):
            attempt.execute(TLA_RECORD, instead=REPORT)
        self.assert_calls_refused(attempt, (VARIABLE, REPLY, 0))
        journal = attempt.root / "private/command-events.jsonl"
        started = json.loads(journal.read_text(encoding="utf8").splitlines()[1])
        attempt.trial.consume(
            started["invocation"], criterion=attempt.check["name"], tool="call-0"
        )
        attempt.observations["checks"][0].update(status="PASS", reason="")
        with self.assertRaisesRegex(ValueError, "historical command"):
            attempt.verify()


if __name__ == "__main__":
    unittest.main()
