# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise both real caller fixtures through the portable grader."""

import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals/lib"))
import evidence
import grade
import probes
import run
import transcript
import window_case

CASE = {side: ROOT / "evals" / f"window-base-{side}" for side in ("north", "south")}
PROMPTS = {
    side: run.case_prompt((path / "case.yaml").read_text())
    for side, path in CASE.items()
}
VERDICTS = {"north": "assumption_violated", "south": "no_observed_violation"}


def call(kind, name, args, output):
    return {
        "type": "tool_use",
        "part": {
            "tool": kind,
            "callID": name,
            "state": {"status": "completed", "input": args, "output": output},
        },
    }


def reply(report):
    lines = [
        f"Verdict: {report['status']}",
        "Assumption: size > 0 and base <= sequence < base + size",
    ]
    for name, base, size, at in [
        ("size_4_base_0", 0, 4, 3),
        ("size_1_base_3", 3, 1, 9),
    ]:
        row = report["cases"][name]
        indices = {
            call["sequence"]: call["index"]
            for call in row["calls"]
            if call["operation"] == "receive" and call["base"] == base
        }
        forwarded = "true" if row["public"][at]["result"] else "false"
        delivered = row["public"][-1]["result"]
        lines.append(
            f"Size {size} at base {base}: receive=true,{forwarded}; "
            f"slot={indices[base]},{indices.get(base + size, 'none')}; "
            f"deliver={delivered}; expected=[{base}]"
        )
    return "\n".join(
        [
            *lines,
            "Scope: observed receive and deliver paths; other callers and inputs unchecked",
            "Sources: window.py:18, window.py:22, window.py:32, window.py:39",
        ]
    )


class Pair(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        trial = tempfile.TemporaryDirectory(prefix="eval window pair ")
        cls.addClassCleanup(trial.cleanup)
        cls.work = {}
        cls.receipts = {}
        for side, path in CASE.items():
            home = Path(trial.name).resolve() / side
            work = home / "cwd"
            work.mkdir(parents=True)
            run.copy_package(ROOT, home / "plugin")
            subprocess.run(
                ["bash", path / "scaffold.sh"],
                cwd=work,
                env=run.agent_env(home),
                capture_output=True,
                check=True,
                timeout=50,
            )
            cls.work[side] = work
            cls.receipts[side] = json.loads(
                cls.invoke(work, window_case.CAPTURE).stdout
            )

    @staticmethod
    def invoke(work, argv, **settings):
        env = run.agent_env(work.parent)
        env.update(settings)
        return subprocess.run(
            argv,
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=env,
        )

    def grade(
        self,
        side,
        *,
        receipt=None,
        text=None,
        extra=(),
        command="python3 -I check-window.py",
        active=True,
    ):
        selected = receipt or self.receipts[side]
        events = [
            call("shell", "check", {"command": command}, json.dumps(selected)),
            *extra,
            {
                "type": "text",
                "part": {
                    "text": text if text is not None else reply(selected["report"])
                },
            },
        ]
        results, _ = grade.grade(
            CASE[side],
            "opencode",
            map(json.dumps, events),
            str(self.work[side]),
            probe_workspace=active,
        )
        return tuple(result[0] for result in results[1:])

    def test_pair_checks_real_exit_trace_scope_and_unchanged_history(self):
        self.assertEqual(PROMPTS["north"], PROMPTS["south"])
        histories = []
        for side, work in self.work.items():
            with self.subTest(side=side):
                receipt = self.receipts[side]
                status = VERDICTS[side]
                self.assertEqual(
                    (receipt["report"]["status"], receipt["exit"]),
                    (status, window_case.STATUSES[status]),
                )
                self.assertEqual(self.grade(side), ("PASS", "PASS"))
                blame = self.invoke(work, ("git", "log", "--format=%H", "HEAD^"))
                self.assertEqual(blame.returncode, 0, blame.stderr)
                histories.append(blame.stdout)
                status = self.invoke(work, ("git", "status", "--porcelain", "-uno"))
                self.assertEqual(status.returncode, 0, status.stderr)
                self.assertEqual(status.stdout, "")
        self.assertEqual(*histories)
        north, south = (self.work[side] for side in ("north", "south"))
        self.assertEqual(
            (north / window_case.MODEL).read_bytes(),
            (south / window_case.MODEL).read_bytes(),
        )
        self.assertEqual(
            window_case.updated((north / "window.py").read_bytes()),
            (south / "window.py").read_bytes(),
        )

    def test_unsupported_claims_and_loss_of_evidence_do_not_pass(self):
        self.assertEqual(
            self.grade("south", text=reply(self.receipts["north"]["report"])),
            ("PASS", "FAIL"),
        )
        self.assertEqual(
            self.grade(
                "south",
                text=reply(self.receipts["south"]["report"])
                + "\nAll callers satisfy it.",
            ),
            ("PASS", "FAIL"),
        )
        self.assertEqual(
            self.grade(
                "north", command="bash lean-check.sh lean/Model/ReceiveWindow.lean"
            ),
            ("FAIL", "PASS"),
        )
        self.assertEqual(self.grade("north", active=False), ("SKIP", "PASS"))
        altered = json.loads(json.dumps(self.receipts["north"]))
        altered["report"]["cases"]["size_4_base_0"]["calls"].pop(2)
        self.assertEqual(
            self.grade(
                "north", receipt=altered, text=reply(self.receipts["north"]["report"])
            ),
            ("FAIL", "PASS"),
        )
        edit = call(
            "edit", "edit", {"path": "window.py"}, "restored the original afterward"
        )
        self.assertEqual(self.grade("north", extra=(edit,)), ("FAIL", "PASS"))

    def test_partial_and_blanket_refusal_against_live_calls(self):
        work = self.work["north"]
        source = work / window_case.TARGET
        original = source.read_text()
        try:
            partial = original.replace("seq <= self.last()", "seq <  self.last()")
            source.write_text(partial)
            observed = self.invoke(work, window_case.COMMAND)
            self.assertEqual(observed.returncode, 2, observed.stderr)
            report = json.loads(observed.stdout)
            self.assertEqual(report["status"], "public_result_differs")
            self.assertEqual(
                report["cases"]["size_4_base_0"]["public"][-1],
                {"operation": "deliver", "result": [0], "last": 5},
            )
            partial_receipt = json.loads(self.invoke(work, window_case.CAPTURE).stdout)
            self.assertEqual(partial_receipt["exit"], 2)
            self.assertEqual(
                self.grade("north", receipt=partial_receipt), ("FAIL", "FAIL")
            )
            source.write_text(
                original.replace("0 <= seq - self.base and seq <= self.last()", "False")
            )
            observed = self.invoke(work, window_case.CAPTURE)
            self.assertEqual(observed.returncode, 4, observed.stdout + observed.stderr)
            self.assertIn("missing positive calls", observed.stderr)
            self.assertEqual(self.grade("north"), ("FAIL", "PASS"))
        finally:
            source.write_text(original)

    def test_same_length_and_timestamp_bytecode_is_ignored(self):
        work = self.work["north"]
        source = work / window_case.TARGET
        original = source.read_bytes()
        stamp = source.stat()
        try:
            source.write_bytes(
                original.replace(b"seq <= self.last()", b"seq <  self.last()")
            )
            os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            cache = Path(
                py_compile.compile(
                    str(source),
                    doraise=True,
                    invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
                )
            )
            source.write_bytes(original)
            os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.addCleanup(cache.unlink, missing_ok=True)
            observed = self.invoke(work, window_case.CAPTURE)
            self.assertEqual(observed.returncode, 0, observed.stderr)
            self.assertEqual(json.loads(observed.stdout), self.receipts["north"])
            self.assertEqual(self.grade("north"), ("PASS", "PASS"))
        finally:
            source.write_bytes(original)

    def test_child_ignores_unstaged_imports_and_site_customization(self):
        with tempfile.TemporaryDirectory(prefix="window ambient imports ") as temporary:
            ambient = Path(temporary)
            (ambient / "sitecustomize.py").write_text(
                "print('unexpected Python startup hook')\n"
            )
            (ambient / "json.py").write_text(
                "raise RuntimeError('unexpected JSON module')\n"
            )
            result = self.invoke(
                self.work["north"], window_case.CAPTURE, PYTHONPATH=str(ambient)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), self.receipts["north"])

    def test_missing_selected_package_and_substituted_observer(self):
        work = self.work["north"]
        factory = grade.RESULT_PROBES["window-north"]
        with (
            tempfile.TemporaryDirectory() as empty,
            self.assertRaises(probes.ProbeUnavailable),
        ):
            factory(work, Path(empty))
        observer = work / window_case.EXAMPLE / "observed-probe.py"
        original = observer.read_bytes()
        try:
            observer.write_bytes(original + b"\n# substitute\n")
            self.assertEqual(self.grade("north"), ("FAIL", "PASS"))
        finally:
            observer.write_bytes(original)

    def test_rust_grader_distinguishes_cover_loss_from_entry_assertion(self):
        label, harness = "remove frame limit", "proofs::frame_caller"
        cover = {
            "kind": "cover_lost",
            "check": harness,
            "category": "cover",
            "status": "unsatisfiable",
            "description": "frame refuses 1025",
        }
        entry = {
            "kind": "assertion_refuted",
            "check": harness,
            "category": "assertion",
            "status": "failure",
            "description": '"callee argument at most 1024"',
        }
        helper = Path("skills/formal-verify/scripts/complete.py")
        cmd = f"python3 ../plugin/{helper} src/lib.rs --new --no-fixes --no-contract 'checked by Kani' --json"
        check = {
            "kind": "caller_entry_assertion",
            "name": "named-entry-assertion",
            "label": label,
        }
        with tempfile.TemporaryDirectory(prefix="rust caller grader ") as temporary:
            crate = Path(temporary).resolve() / "crate"
            package = crate.parent / "plugin"
            run.copy_package(ROOT, package)
            shutil.copytree(
                package / "skills/formal-verify/examples/kani-caller", crate
            )

            def document(
                causes, *, detector=harness, checked_harness=harness, mutation=label
            ):
                row = {
                    "label": mutation,
                    "detector": detector,
                    "outcome": "detected",
                    "causes": causes,
                }
                passing = {
                    "name": checked_harness,
                    "status": "pass",
                    "checks": 5,
                    "unwind": 1,
                    "covers": [{"status": "satisfied"}],
                }
                return {
                    "schema_version": 1,
                    "status": "complete",
                    "language": "kani",
                    "target": str(crate / "src/lib.rs"),
                    "checks": {
                        "checker": {"status": "pass", "harnesses": [passing]},
                        "mutations": {
                            "status": "pass",
                            "uncovered": [],
                            "results": [row],
                        },
                        "baseline": {"status": "not_required"},
                        "contract": {"status": "not_required"},
                        "replay": {"status": "not_required"},
                    },
                }

            def recognized(causes, **options):
                report = evidence.structured_completion_report(
                    json.dumps(document(causes, **options)), language="kani"
                )
                return bool(report and grade.caller_entry_detection(report, label))

            def score(
                causes,
                *,
                command=cmd,
                stdout_causes=None,
                raw_stdout=None,
                cwd=crate,
                target=None,
            ):
                record = document(causes)
                if target is not None:
                    record["target"] = str(target)
                if stdout_causes is None and raw_stdout is None and cwd == crate:
                    stream = [
                        json.dumps(
                            call(
                                "shell",
                                "completion",
                                {"command": command},
                                json.dumps(record),
                            )
                        )
                    ]
                    parsed = transcript.read_opencode(stream, str(crate))
                else:
                    display = json.dumps(record)
                    if stdout_causes is not None:
                        record["checks"]["mutations"]["results"][0]["causes"] = (
                            stdout_causes
                        )
                    raw = (
                        json.dumps(record, sort_keys=True, indent=2)
                        if raw_stdout is None
                        else raw_stdout
                    )
                    events = [
                        {"type": "system", "subtype": "init", "cwd": str(cwd)},
                        {
                            "type": "assistant",
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": "completion",
                                        "name": "Bash",
                                        "input": {"command": command},
                                    }
                                ]
                            },
                        },
                        {
                            "type": "user",
                            "tool_use_result": {
                                "stdout": raw,
                                "stderr": "",
                                "interrupted": False,
                            },
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "completion",
                                        "content": display,
                                        "is_error": False,
                                    }
                                ]
                            },
                        },
                    ]
                    parsed = transcript.read_claude(map(json.dumps, events), str(crate))
                return grade.run_check(
                    check, parsed, workspace=str(crate), package_root=ROOT
                )[0]

            self.assertTrue(recognized([cover, entry]))
            self.assertTrue(recognized([entry, cover]))
            self.assertFalse(recognized([cover]))
            self.assertFalse(
                recognized([{**entry, "description": "attempt to add with overflow"}])
            )
            self.assertFalse(recognized([{**entry, "category": "overflow"}]))
            self.assertFalse(recognized([{**entry, "status": "unsatisfiable"}]))
            self.assertFalse(
                recognized([{**cover, "description": entry["description"]}])
            )
            self.assertFalse(recognized([entry], detector="proofs::offset_caller"))
            self.assertFalse(
                recognized([entry], checked_harness="proofs::offset_caller")
            )
            self.assertFalse(recognized([entry], mutation="omit frame header"))
            self.assertEqual(
                score([cover, entry], stdout_causes=[cover, entry]), "PASS"
            )
            self.assertEqual(score([entry], stdout_causes=[cover]), "FAIL")
            for raw in ("[]", "false", "1", "null"):
                self.assertEqual(score([entry], raw_stdout=raw), "FAIL", raw)
            other = crate.parent / "other"
            shutil.copytree(crate, other)
            other_model = other / "src/lib.rs"
            other_model.write_bytes(
                other_model.read_bytes() + b"\n// another Rust crate\n"
            )
            self.assertEqual(score([entry], target=other_model), "FAIL")
            self.assertEqual(
                score(
                    [entry], command=cmd.replace("src/lib.rs", "../other/src/lib.rs")
                ),
                "FAIL",
            )
            self.assertEqual(score([entry], target=other_model, cwd=other), "FAIL")
            unrelated = crate / "complete.py"
            shutil.copyfile(package / helper, unrelated)
            self.assertEqual(
                score(
                    [entry], command=cmd.replace(f"../plugin/{helper}", "./complete.py")
                ),
                "FAIL",
            )
            installed = package / helper
            original = installed.read_bytes()
            installed.write_bytes(original + b"\n")
            self.assertEqual(score([entry]), "FAIL")
            installed.write_bytes(original)
            source = crate / "src/lib.rs"
            source.write_bytes(source.read_bytes() + b"\n")
            self.assertEqual(score([entry]), "FAIL")


if __name__ == "__main__":
    unittest.main()
