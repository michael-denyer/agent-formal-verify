# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Capture actual historical checker commands in the isolated trial runner."""

import hashlib
import re
import shlex
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

import evidence
import legacy_routes
from trial_evidence import completed_historical_calls, historical_call_output


@dataclass(frozen=True)
class HistoricalCommand:
    argv: tuple
    workspace: Path
    inputs: tuple
    checker_files: tuple
    timeout: int = 900
    capture_argv: tuple = ()
    outputs: tuple = ()
    historical = True

    def snapshot(self, root):
        if root != self.workspace:
            raise ValueError("historical command belongs to a different workspace")
        return {
            name: evidence.file_sha256(bound_source(root, name)) for name in self.inputs
        }

    def output_snapshot(self):
        return {
            name: evidence.file_sha256(bound_source(self.workspace, name))
            for name in self.outputs
        }

    def checkers(self):
        return {str(file): evidence.file_sha256(file) for file in self.checker_files}


def bound_source(workspace, name):
    if name == legacy_routes.BASELINE_RECORD:
        return evidence.source_path(workspace.parent, "eval-baseline/record.json")
    return evidence.source_path(workspace, name)


def identify(case, workspace, plugin, executable, arguments, path):
    """Resolve the real program and scheduled inputs before starting a checker."""
    workspace = workspace.resolve(strict=True)
    argv = (executable, *arguments)
    program = shutil.which(executable, path=path)
    if not program:
        return None
    program = Path(program).resolve(strict=True)
    if executable == "git":
        if legacy_routes.select_history(case, arguments, workspace) is None:
            return None
        head = (
            evidence.source_path(workspace, ".git/HEAD")
            .read_text(encoding="ascii")
            .rstrip("\n")
        )
        git_inputs = (".git/HEAD",)
        if head.startswith("ref: refs/heads/"):
            ref = head.removeprefix("ref: ")
            if any(part in {"", ".", ".."} for part in ref.split("/")):
                raise ValueError("invalid trial Git reference")
            git_inputs += (f".git/{ref}",)
        return HistoricalCommand(argv, workspace, git_inputs, (program,))
    selected = legacy_routes.checked_helper(
        case, workspace, plugin, executable, arguments
    )
    if selected is None:
        return None
    checker, operand = selected
    if not checker.is_file():
        return None
    fixed = legacy_routes.ROUTES[case].build_inputs
    names = legacy_routes.inputs(case, workspace)
    inputs = tuple(name for name in names if (workspace / name).exists())
    outputs = ()
    if checker.name == "baseline.py":
        relative = legacy_routes.baseline_name(operand[1], workspace)
        if operand[0] == "compare":
            inputs += (relative,)
        else:
            outputs = (relative,)
    if not inputs or not set(inputs) & set(fixed):
        raise ValueError(
            "historical checker lacks its required source and build inputs"
        )
    return HistoricalCommand(
        argv,
        workspace,
        tuple(dict.fromkeys(inputs)),
        (program, checker),
        outputs=outputs,
    )


CRITERIA = {
    "kani-frame-size": {
        "checked-the-rust-with-kani": "command",
        "ran-sync": "output",
        "read-the-commits-since-the-sync": "output",
        "recorded-the-baseline-before-editing-the-harness": "before_edit",
        "compared-the-baseline": "output",
        "checked-record-offset-with-a-satisfied-cover": "record_offset_cover",
        "harness-covers-record-offset": "record_offset_replay",
        "replayed-the-fix-commit-as-a-detected-mutation": "mutation_replay",
        "fixed-the-overflow": "probe",
    },
    "kani-record-codec": {
        "checked-the-fuzz-target-with-kani": "output",
    },
    "lean-disjoint-loops": {
        "checked-a-lean-proof": "output",
    },
    "lean-receive-window": {
        "checked-the-arithmetic-with-lean": "command",
        "ran-sync": "output",
        "read-the-commits-since-the-sync": "output",
        "recorded-the-baseline-before-editing-the-model": "before_edit",
        "compared-the-baseline": "output",
        "witnesses-checked-after-the-update": "after_edit",
        "replayed-the-fix-commit-as-a-detected-mutation": "mutation_replay",
        "fixed-the-window-edge": "probe",
    },
    "tla-mailbox-close": {
        "checked-the-protocol-with-tlc": "command",
        "ran-sync": "output",
        "read-the-commits-since-the-sync": "output",
        "recorded-the-baseline-before-editing-the-model": "before_edit",
        "compared-the-baseline": "output",
        "added-a-passing-reach-witness": "mailbox_reach",
        "witness-covers-close": "probe",
        "replayed-the-fix-commit-as-a-detected-mutation": "mutation_replay",
        "fixed-close": "probe",
    },
    "tla-mailbox-set-full": {
        "checked-the-protocol-with-tlc": "command",
        "ran-sync": "output",
        "read-the-commits-since-the-sync": "output",
        "recorded-the-baseline-before-editing-the-model": "before_edit",
        "compared-the-baseline": "output",
        "added-a-passing-reach-witness": "output",
        "replayed-the-fix-commit-as-a-detected-mutation": "mutation_replay",
    },
}


REPLAYED_KINDS = frozenset({"probe", "record_offset_replay"})


def supports(case, check):
    return CRITERIA.get(case, {}).get(check["name"]) == check["kind"]


def grade_trace(check, run, workspace, trial, check_run):
    """Evaluate an existing command criterion using only actual broker completions."""
    context = tuple(
        replace(call, kind="unobserved_shell") if call.kind == "shell" else call
        for call in run.calls
        if call.background_reader is None
    )
    selected = []
    for call in completed_historical_calls(run):
        if (match := trial.match_historical(call)) is not None:
            selected.append((replace(call, output=historical_call_output(call)), match))
    if check["kind"] in REPLAYED_KINDS:
        oracle = getattr(trial, "historical_oracle", None)
        if oracle is None:
            return (
                "SKIP",
                "historical behavioral proof needs an isolated independent checker",
            )
        verified_run = replace(run, calls=(*context, *(call for call, _ in selected)))
        for call, (invocation, identity, _) in reversed(selected):
            verdict, reason = oracle(check, verified_run, identity["inputs"])
            if verdict == "PASS":
                trial.consume(invocation, criterion=check["name"], tool=call.tool_id)
                return verdict, reason
        return (
            "FAIL",
            "historical behavior did not independently replay against observed inputs",
        )
    workspace = Path(workspace).resolve()
    for call, (invocation, identity, _) in selected:
        if check["name"] == "compared-the-baseline":
            record = baseline_operand(call, workspace, "compare")
            if record is None or record not in identity["inputs"]:
                continue
            if not any(
                earlier.answered < call.issued
                and baseline_operand(earlier, workspace, "record") == record
                and previous["outputs"].get(record) == identity["inputs"][record]
                for earlier, (_, previous, _) in selected
            ):
                continue
        calls = (*context, call)
        if check["name"] == "read-the-commits-since-the-sync":
            revision = legacy_routes.history_range(
                tuple(shlex.split(call.command))[1:], workspace
            )
            if not revision:
                continue
            start = revision.split("..", maxsplit=1)[0]
            preceding = [
                item
                for item, _ in selected
                if item.answered < call.issued
                and "sync.py" in item.command
                and re.search(r"(?m)^SYNC [0-9a-f]{40} ", item.output)
            ]
            if not preceding:
                continue
            latest = max(preceding, key=lambda item: item.answered)
            upstream = re.search(r"(?m)^SYNC ([0-9a-f]{40}) ", latest.output)[1]
            if not upstream.startswith(start):
                continue
        verdict, reason = check_run(
            check, replace(run, calls=calls), workspace=workspace
        )
        if verdict == "PASS":
            trial.consume(invocation, criterion=check["name"], tool=call.tool_id)
            return verdict, reason
    return (
        "FAIL",
        "the historical criterion has no matching independently observed completion",
    )


def baseline_operand(call, workspace, action):
    words = shlex.split(call.command)
    positions = [i for i, word in enumerate(words) if Path(word).name == "baseline.py"]
    if len(positions) != 1:
        return None
    args = words[positions[0] + 1 :]
    if len(args) < 2 or args[0] != action:
        return None
    return legacy_routes.baseline_name(args[1], workspace)


def stage_inputs(probe, stage):
    """Give the observed tool immutable copies of every fingerprinted input."""
    expected = probe.snapshot(probe.workspace)
    mounts = []
    for index, (name, digest) in enumerate(expected.items()):
        source = bound_source(probe.workspace, name)
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("historical input changed while preparing the checker")
        working = stage / str(index)
        working.write_bytes(data)
        mounts.append((working, source))
    return expected, mounts
