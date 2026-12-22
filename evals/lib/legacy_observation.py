# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Capture actual historical checker commands in the isolated trial runner."""

import hashlib
import re
import shlex
import shutil
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

import evidence
import legacy_routes
import shell
from trial_evidence import (
    completed_historical_calls,
    conflicting_historical_calls,
    historical_argv,
    historical_call_output,
    historical_direct_calls,
    typed_argv,
)


@dataclass(frozen=True)
class HistoricalCommand:
    argv: tuple
    workspace: Path
    inputs: tuple
    checker_files: tuple
    timeout: int = 900
    outputs: tuple = ()
    historical = True

    def agent_commands(self):
        return (self.argv,)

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


def identify(case, workspace, plugin, executable, arguments, path, locked=None):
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
    required = set(legacy_routes.REQUIRED_INPUTS[case])
    model = legacy_routes.ROUTES[case].model
    if not model.endswith("/"):
        required.add(model)
    names = legacy_routes.inputs(case, workspace)
    inputs = tuple(name for name in names if (workspace / name).exists())
    outputs = ()
    if checker.name == "mutate.py":
        required.add(
            legacy_routes.project_path(operand[0], workspace, workspace)
            .relative_to(workspace)
            .as_posix()
        )
    if checker.name == "baseline.py":
        relative = legacy_routes.baseline_name(operand[1], workspace)
        if operand[0] == "compare":
            inputs += (relative,)
        else:
            required.add(
                legacy_routes.project_path(operand[2], workspace, workspace)
                .relative_to(workspace)
                .as_posix()
            )
            outputs = (relative,)
    if not required <= set(inputs):
        raise ValueError(
            "historical checker lacks its required source and build inputs"
        )
    for name, identity in (locked or {}).items():
        if evidence.file_sha256(bound_source(workspace, name)) != identity:
            raise ValueError(f"historical pinned checker input changed: {name}")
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


def helper_name(identity):
    """Read the helper identity from the matched broker receipt."""
    registered = (
        legacy_routes.LEAN
        | legacy_routes.KANI
        | legacy_routes.TLA
        | legacy_routes.HISTORY
    )
    names = {Path(path).name for path in identity.get("checkers", {})} & registered
    return names.pop() if len(names) == 1 else None


def fixture_digests(case):
    """Return the digest of each file in the case's scaffolded workspace, where a later commit replaces a file."""
    return {
        file.relative_to(commit).as_posix(): evidence.file_sha256(file)
        for commit in sorted((Path(case) / "commits").glob("[0-9]*"))
        for file in commit.rglob("*")
        if file.is_file()
    }


def fresh_inputs(workspace, identity, paths):
    for name in paths:
        candidate = workspace / name
        recorded = identity["inputs"].get(name)
        if (
            recorded is None
            and not candidate.exists()
            and not candidate.is_symlink()
            and name in {"Cargo.lock", "fuzz/Cargo.lock"}
        ):
            continue
        try:
            if recorded != evidence.file_sha256(bound_source(workspace, name)):
                return False
        except (OSError, ValueError):
            return False
    return True


def fresh_execution(check, workspace, selected):
    from grade import CRATE_FILES

    helpers = ()
    fresh = check.get("fresh_after", ())
    kind = check["kind"]
    if kind == "record_offset_replay":
        return [
            (call, match)
            for call, match in selected
            if (helper := helper_name(match[1]))
            in legacy_routes.KANI_CHECKERS | {"mutate.py", "complete.py"}
            and fresh_inputs(
                workspace,
                match[1],
                CRATE_FILES
                if helper in legacy_routes.KANI_CHECKERS
                else (*CRATE_FILES, evidence.RUST_MUTATIONS),
            )
        ]
    if check["name"] == "checked-the-rust-with-kani":
        helpers = legacy_routes.KANI_CHECKERS
    elif check["name"] == "checked-the-fuzz-target-with-kani":
        helpers = legacy_routes.KANI_CHECKERS | {"complete.py"}
    elif kind == "record_offset_cover":
        fresh, helpers = CRATE_FILES, legacy_routes.KANI_CHECKERS
    elif kind == "mailbox_reach" or check.get("probe") == "mailbox-witness":
        fresh = (evidence.MODEL, evidence.MATRIX)
        helpers = ("tlc-matrix.sh",)
    elif kind == "probe":
        from legacy_replay import files_for

        fresh = files_for(check)
        helpers = {
            "receive-window": ("lean-check.sh", "complete.py"),
            "frame-arithmetic": legacy_routes.KANI_CHECKERS | {"complete.py"},
            "mailbox-close": ("tlc-matrix.sh", "complete.py"),
        }.get(check["probe"], ())
    elif kind == "mutation_replay":
        helpers = ("mutate.py", "complete.py")
    elif kind == "after_edit":
        fresh = (*check["paths"], *legacy_routes.LEAN_INPUTS)
        helpers = ("lean-check.sh", "complete.py")
    elif check["name"] == "added-a-passing-reach-witness":
        fresh = (evidence.MODEL, evidence.MATRIX)
        helpers = ("tlc-matrix.sh",)
    return [
        (call, match)
        for call, match in selected
        if (not helpers or helper_name(match[1]) in helpers)
        and fresh_inputs(workspace, match[1], fresh)
    ]


def grade_trace(check, run, workspace, trial, check_run, *, checks=(), fixture=None):
    """Evaluate an existing command criterion using only actual broker completions.

    fixture holds the digests of the case's files before the run.
    """
    context = tuple(
        replace(call, kind="unobserved_shell") if call.kind == "shell" else call
        for call in run.calls
        if call.background_reader is None
    )
    selected = []
    completed = tuple(completed_historical_calls(run))
    for call in completed:
        match = trial.match_historical(call, observed_exits=True, calls=run.calls)
        if match is not None:
            output = historical_call_output(call, receipt=match[0])
            selected.append((replace(call, output=output), match))
    counts = Counter(match[0] for _, match in selected)
    workspace = Path(workspace).resolve()
    direct = historical_direct_calls(run, workspace)
    repeated = {
        historical_argv(call, workspace)
        for call, match in selected
        if match[1].get("historical_repeated")
    }
    conflicting = conflicting_historical_calls(
        ((call, match[1].get("historical_interval")) for call, match in selected),
        direct=direct,
        repeated=repeated,
    )
    selected = [
        (call, match)
        for call, match in selected
        if match[2] in (0, 1)
        and counts[match[0]] == 1
        and call.tool_id not in conflicting
    ]
    selected = fresh_execution(check, workspace, selected)
    if check["kind"] in REPLAYED_KINDS:
        oracle = getattr(trial, "historical_oracle", None)
        if oracle is None:
            return (
                "SKIP",
                "historical behavioral proof needs an isolated independent checker",
            )
        for call, (invocation, identity, _) in reversed(selected):
            if check["kind"] == "record_offset_replay":
                if helper_name(identity) not in {"mutate.py", "complete.py"}:
                    continue
                same_inputs = [
                    observed
                    for observed, match in selected
                    if helper_name(match[1]) in legacy_routes.KANI_CHECKERS
                ]
            else:
                same_inputs = []
            verified_run = replace(run, calls=(*context, *same_inputs, call))
            verdict, reason = oracle(check, verified_run, identity["inputs"])
            if verdict == "PASS":
                trial.consume(invocation, criterion=check["name"], tool=call.tool_id)
                return verdict, reason
        return (
            "FAIL",
            "historical behavior did not independently replay against observed inputs",
        )
    for call, (invocation, identity, _) in selected:
        if check["name"] == "compared-the-baseline":
            anchor = next(
                (item for item in checks if item["kind"] == "before_edit"), None
            )
            if anchor is None or not matches_pre_edit_baseline(
                anchor,
                run,
                context,
                call,
                identity,
                selected,
                workspace,
                check_run,
                fixture,
            ):
                continue
        calls = (*context, call)
        if check["name"] == "read-the-commits-since-the-sync":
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
            read = re.findall(r"(?m)^READ (.+)$", latest.output)
            # Output cut by tail can miss commits that the agent had to read.
            if (
                len(read) != 1
                or typed_argv(call) != tuple(shlex.split(read[0]))
                or shell.typed_command(call.command).lines is not None
            ):
                continue
        verified_run = replace(run, calls=calls)
        if check["kind"] == "before_edit" and not pre_edit_call(
            check, verified_run, call, identity, workspace, check_run, fixture
        ):
            continue
        verdict, reason = check_run(
            check, verified_run, workspace=workspace, fixture=fixture
        )
        if verdict == "PASS":
            trial.consume(invocation, criterion=check["name"], tool=call.tool_id)
            return verdict, reason
    return (
        "FAIL",
        "no independently observed completion satisfied the historical criterion",
    )


def baseline_paths(check):
    return (*check["paths"], check["output_file"])


def pre_edit_call(check, run, call, identity, workspace, check_run, fixture):
    from grade import recorded_edits

    paths = baseline_paths(check)
    # The transcript cannot show every edit, but the journal holds the bytes that the recorder read.
    if fixture is not None and not all(
        name in fixture and identity["inputs"].get(name) == fixture[name]
        for name in paths
    ):
        return False
    edits = recorded_edits(run, paths)
    return (
        all(call.answered < edit.issued for edit in edits)
        and check_run(check, run, workspace=workspace, fixture=fixture)[0] == "PASS"
    )


def matches_pre_edit_baseline(
    anchor, run, context, compare, identity, selected, workspace, check_run, fixture
):
    # Use the original grader's chronology for the qualifying record and for
    # every edit that must have returned before this comparison.
    from grade import recorded_edits, returned_before

    record = baseline_operand(compare, workspace, "compare")
    paths = baseline_paths(anchor)
    if (
        record is None
        or record not in identity["inputs"]
        or not fresh_inputs(workspace, identity, paths)
    ):
        return False
    if not all(
        returned_before(edit, compare, direct=True)
        for edit in recorded_edits(replace(run, calls=context), paths)
    ):
        return False
    return any(
        earlier.answered < compare.issued
        and baseline_operand(earlier, workspace, "record") == record
        and previous["outputs"].get(record) == identity["inputs"][record]
        and pre_edit_call(
            anchor,
            replace(run, calls=(*context, earlier)),
            earlier,
            previous,
            workspace,
            check_run,
            fixture,
        )
        for earlier, (_, previous, _) in selected
    )


def baseline_operand(call, workspace, action):
    words = typed_argv(call) or ()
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
