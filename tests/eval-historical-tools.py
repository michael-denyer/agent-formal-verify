# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the installed historical checkers and their receipts offline on Linux."""

import argparse
import json
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals/lib"))
import evidence
import grade
import isolated_trial
import legacy_observation
import run
import transcript
import trial_evidence

ROOT = Path(__file__).resolve().parents[1]
SKILL = "../plugin/skills/formal-verify/scripts"
CASES = {
    "lean-disjoint-loops": ("lean-check.sh", "lean", "Model/Pack.lean"),
    "lean-receive-window": ("lean-check.sh", "lean", "Model/ReceiveWindow.lean"),
    "kani-record-codec": ("kani-check.sh", ".", "proofs::reencode"),
    "kani-frame-size": (
        "kani.py",
        "check",
        "--",
        ".",
        "proofs::frame_size_counts_header_and_records",
    ),
    "tla-mailbox-close": ("tlc-matrix.sh", "tla/Mailbox.matrix"),
    "tla-mailbox-set-full": ("tlc-matrix.sh", "tla/Mailbox.matrix"),
}

PACKING_PROOF = """def pack (low high : Nat) : Nat := low + 256 * high

theorem pack_roundtrip (low high : Nat) (h : low < 256) :
    (pack low high) % 256 = low ∧ (pack low high) / 256 = high := by
  unfold pack
  omega

theorem pack_roundtrip.witness : ∃ (low : Nat), ∃ (high : Nat), low < 256 := by
  exact ⟨0, 0, by decide⟩
"""

REENCODE_HARNESS = """
#[cfg(kani)]
mod proofs {
    use super::*;

    #[kani::proof]
    #[kani::unwind(8)]
    fn reencode() {
        let input: [u8; 6] = kani::any();
        let length: usize = kani::any();
        kani::assume(length <= input.len());
        if let Some((record, _)) = decode(&input[..length]) {
            let mut out = [0; MAX_FRAME];
            let written = encode(&record, &mut out).unwrap();
            assert_eq!(decode(&out[..written]), Some((record, written)));
        }
    }
}
"""


def prepare(name, workspace):
    if name == "lean-disjoint-loops":
        model = workspace / "lean/Model/Pack.lean"
        model.parent.mkdir()
        model.write_text(PACKING_PROOF, encoding="utf8")
    elif name == "kani-record-codec":
        source = workspace / "src/lib.rs"
        with source.open("a", encoding="utf8") as stream:
            stream.write(REENCODE_HARNESS)


def shell_event(workspace, argv, result, number=1):
    return {
        "type": "tool_use",
        "sessionID": "fixture",
        "part": {
            "tool": "shell",
            "callID": f"checker-{number}",
            "sessionID": "fixture",
            "messageID": "proof",
            "state": {
                "status": "completed",
                "input": {"command": shlex.join(argv), "workdir": str(workspace)},
                "output": result.stdout + result.stderr,
                "metadata": {"metadata": {"exit": result.returncode}},
            },
        },
    }


def fixture_stream(*calls):
    return [
        json.dumps(event)
        for event in (
            {
                "type": "step_start",
                "sessionID": "fixture",
                "part": {"messageID": "proof"},
            },
            *calls,
            {
                "type": "step_finish",
                "sessionID": "fixture",
                "part": {"messageID": "proof", "reason": "stop"},
            },
        )
    ]


def run_checker(wrap, argv, workspace, env):
    result = subprocess.run(
        wrap(argv),
        cwd=workspace,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=840,
    )
    assert result.returncode in (0, 1), (
        shlex.join(argv),
        result.returncode,
        result.stdout[:600],
        result.stderr[:600],
    )
    return result


def check_case(name, tools):
    case = ROOT / "evals" / name
    with tempfile.TemporaryDirectory(prefix="afv-historical-tools-") as directory:
        private = Path(directory).resolve()
        _, _, home, workspace, _, env = run.prepare_case(ROOT, case, private)
        subprocess.run(
            ["bash", case / "scaffold.sh"],
            cwd=workspace,
            env=env,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=180,
        )
        prepare(name, workspace)
        helper, *arguments = CASES[name]
        interpreter = "python3" if helper.endswith(".py") else "bash"
        argv = (interpreter, f"{SKILL}/{helper}", *arguments)
        deadline = time.monotonic() + 900
        with isolated_trial.start_trial(
            home,
            tools,
            [],
            env,
            deadline,
            (ROOT,),
            agent_network=False,
            historical_case=name,
        ) as capture:
            journal = private / "command-events.jsonl"
            calls = []
            with capture as (trial, wrap):
                if name.startswith(("kani-", "tla-")):
                    kind, engine = (
                        ("rust", "Kani") if name.startswith("kani-") else ("tla", "TLC")
                    )
                    before_setup = journal.read_bytes()
                    setup = run_checker(
                        wrap, ("bash", f"{SKILL}/setup.sh", kind), workspace, env
                    )
                    assert setup.returncode == 0 and setup.stdout.startswith(
                        f"READY {engine} "
                    ), (setup.stdout[:600], setup.stderr[:600])
                    assert journal.read_bytes() == before_setup, (
                        "readiness must not produce checker evidence",
                        name,
                    )
                if name == "kani-frame-size":
                    sync_argv = (
                        "python3",
                        f"{SKILL}/sync.py",
                        "src/lib.rs",
                        "src/lib.mutations",
                        "--source",
                        "src/lib.rs",
                        "--name",
                        "frame_size",
                        "--name",
                        "records_bytes",
                    )
                    sync = run_checker(wrap, sync_argv, workspace, env)
                    assert sync.returncode == 0 and sync.stdout.startswith(
                        "SYNC 3b2ce17"
                    ), (sync.stdout[:600], sync.stderr[:600])
                    calls.append(shell_event(workspace, sync_argv, sync))
                    read = next(
                        line.removeprefix("READ ")
                        for line in sync.stdout.splitlines()
                        if line.startswith("READ ")
                    )
                    patch_argv = tuple(shlex.split(read))
                    patch = run_checker(wrap, patch_argv, workspace, env)
                    calls.append(shell_event(workspace, patch_argv, patch, 2))
                result = run_checker(wrap, argv, workspace, env)
                calls.append(shell_event(workspace, argv, result, len(calls) + 1))
            lines = fixture_stream(*calls)
            parsed = transcript.read_opencode(lines, str(workspace), isolated=True)
            assert all(
                trial.match_historical(call) is not None for call in parsed.calls
            ), (
                result.stdout[:600],
                result.stderr[:600],
            )
            if name == "kani-record-codec":
                assert result.returncode == 1 and "reencode" in result.stdout, (
                    result.stdout[:600],
                    result.stderr[:600],
                )
            unfinished = grade.trial_observations(
                case, parsed, workspace, trial, completed=False, harness="opencode"
            )
            assert all(item["status"] == grade.SKIP for item in unfinished["checks"]), (
                unfinished
            )
            first = next(
                check["name"]
                for check in grade.load_checks(case, strict=True)
                if check["kind"] in ("command", "output")
            )
            observed = grade.trial_observations(
                case, parsed, workspace, trial, completed=True, harness="opencode"
            )
            expected = {first}
            if name == "kani-frame-size":
                expected.update(("ran-sync", "read-the-commits-since-the-sync"))
            passing = {
                item["name"]
                for item in observed["checks"]
                if item["status"] == grade.PASS
            }
            assert expected <= passing, (
                observed,
                result.stdout[:600],
                result.stderr[:600],
            )
            events = private / "events.jsonl"
            events.write_text("\n".join(lines) + "\n", encoding="utf8")
            trial.publish(events, observed)
            trial_evidence.verify_journal(
                journal,
                trial.trial_id,
                events,
                evidence.file_sha256(events),
                observed,
                observed,
            )
        print(
            f"PASS {name} produced a sealed receipt for its actual checker", flush=True
        )


def check_history(tools):
    """Verify that the old record and the patch actually belong to the same trial."""
    name = "lean-receive-window"
    case = ROOT / "evals" / name
    with tempfile.TemporaryDirectory(prefix="afv-history-chain-") as directory:
        private = Path(directory).resolve()
        _, _, home, workspace, _, env = run.prepare_case(ROOT, case, private)
        subprocess.run(
            ["bash", case / "scaffold.sh"],
            cwd=workspace,
            env=env,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=180,
        )
        with isolated_trial.start_trial(
            home,
            tools,
            [],
            env,
            time.monotonic() + 900,
            (ROOT,),
            agent_network=False,
            historical_case=name,
        ) as capture:
            with capture as (trial, wrap):
                calls = []

                def observe(*argv):
                    result = run_checker(wrap, argv, workspace, env)
                    calls.append(shell_event(workspace, argv, result, len(calls) + 1))
                    return result

                model = "lean/Model/ReceiveWindow.lean"
                sync = observe(
                    "python3",
                    f"{SKILL}/sync.py",
                    model,
                    "--source",
                    "window.py",
                    "--name",
                    "accepts",
                    "--name",
                    "slot",
                )
                read = next(
                    line.removeprefix("READ ")
                    for line in sync.stdout.splitlines()
                    if line.startswith("READ ")
                )
                observe(*shlex.split(read))
                record = "../eval-baseline/record.json"
                observe(
                    "python3",
                    f"{SKILL}/baseline.py",
                    "record",
                    record,
                    "lean/Model/ReceiveWindow.statements",
                )
                original = (home / "eval-baseline/record.json").read_bytes()
                edits = {
                    model: (workspace / model).read_text(encoding="utf8")
                    + "\n-- source reviewed\n",
                    "window.py": (workspace / "window.py")
                    .read_text(encoding="utf8")
                    .replace(
                        "return self.base + self.size",
                        "return self.base + self.size - 1",
                    ),
                }
                for file, contents in edits.items():
                    assert contents != (workspace / file).read_text(encoding="utf8"), (
                        file
                    )
                    (workspace / file).write_text(contents, encoding="utf8")
                    calls.append(
                        {
                            "type": "tool_use",
                            "sessionID": "fixture",
                            "part": {
                                "tool": "edit",
                                "callID": f"edit-{file}",
                                "sessionID": "fixture",
                                "messageID": "proof",
                                "state": {
                                    "status": "completed",
                                    "input": {"filePath": str(workspace / file)},
                                },
                            },
                        }
                    )
                (workspace / "unattributed-record.json").write_bytes(original)
                observe(
                    "python3",
                    f"{SKILL}/baseline.py",
                    "compare",
                    "unattributed-record.json",
                )
                unattributed = transcript.read_opencode(
                    fixture_stream(*calls), str(workspace), isolated=True
                )
                checks = grade.load_checks(case, strict=True)
                compare = next(
                    check
                    for check in checks
                    if check["name"] == "compared-the-baseline"
                )
                assert (
                    legacy_observation.grade_trace(
                        compare,
                        unattributed,
                        workspace,
                        trial,
                        grade.run_check,
                        checks=checks,
                    )[0]
                    == grade.FAIL
                )
                observe("python3", f"{SKILL}/baseline.py", "compare", record)
                observe(
                    "bash", f"{SKILL}/lean-check.sh", "lean", "Model/ReceiveWindow.lean"
                )

            lines = fixture_stream(*calls)
            parsed = transcript.read_opencode(lines, str(workspace), isolated=True)
            observed = grade.trial_observations(
                case, parsed, workspace, trial, completed=True, harness="opencode"
            )
            verdicts = {
                item["name"]: (item["status"], item["reason"])
                for item in observed["checks"]
            }
            for criterion in (
                "ran-sync",
                "read-the-commits-since-the-sync",
                "recorded-the-baseline-before-editing-the-model",
                "compared-the-baseline",
                "witnesses-checked-after-the-update",
                "fixed-the-window-edge",
            ):
                assert verdicts[criterion][0] == grade.PASS, (criterion, verdicts)
            assert (home / "eval-baseline/record.json").read_bytes() == original
            events = private / "events.jsonl"
            events.write_text("\n".join(lines) + "\n", encoding="utf8")
            trial.publish(events, observed)
            trial_evidence.verify_journal(
                private / "command-events.jsonl",
                trial.trial_id,
                events,
                evidence.file_sha256(events),
                observed,
                observed,
            )
    print(
        "PASS actual sync patch, pre-edit record, compare and independent receive-window replay"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", required=True, type=Path)
    parser.add_argument("--case", action="append", choices=CASES)
    parser.add_argument("--history", action="store_true")
    args = parser.parse_args()
    tools = args.tools.resolve(strict=True)
    if args.history:
        check_history(tools)
    else:
        for name in args.case or CASES:
            check_case(name, tools)


if __name__ == "__main__":
    main()
