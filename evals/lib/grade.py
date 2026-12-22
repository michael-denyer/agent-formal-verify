#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Grade one agent run against a case's checks.json, whichever harness produced the event stream.

python3 -I evals/lib/grade.py <case-dir> <harness> <events-file> [--workspace DIR] [--probe-workspace] [--matched] [--json FILE]
    [--judge CMD [--judge-protocol evidence-first --judge-retry CMD]]
"""

import argparse
import json
import posixpath
import re
import shlex
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_json
import evidence
import judging
import lean_search_probe
import lean_step_probe
import legacy_observation
import probes
import queue_window_probe
import transcript
import trial_evidence
import window_case_probe
from eval_package import copy_package
from judging import FAIL, PASS, SKIP
from shell import CHECKER_WORD, checker_path, direct_writes, effects, unquoted

RESULT_PROBES = {
    **lean_step_probe.PROBES,
    **window_case_probe.PROBES,
    **queue_window_probe.PROBES,
    **lean_search_probe.PROBES,
}
EXECUTABLE_CHECKS = {
    "mutation_replay",
    "mailbox_reach",
    "record_offset_cover",
    "record_offset_replay",
    "caller_entry_assertion",
    "probe",
    "verification_result",
}
TRIAL_CHECKS = EXECUTABLE_CHECKS | {"command", "output", "before_edit", "after_edit"}
CALLER_LIMIT_HARNESSES = {
    "remove frame limit": "proofs::frame_caller",
    "remove offset count limit": "proofs::offset_caller",
}

KINDS = {
    "skill": ("skill",),
    "command": ("pattern",),
    "output": ("pattern",),
    "mutation_replay": ("model", "commit", "paths", "fresh_after", "pattern"),
    "before_edit": ("call", "output", "output_file", "paths"),
    "after_edit": ("output", "paths"),
    "file": ("path", "pattern"),
    "reply": ("pattern",),
    "judge": ("criteria", "focus"),
    "mailbox_reach": (),
    "record_offset_cover": (),
    "record_offset_replay": ("commit", "function", "fixed", "reverted"),
    "caller_entry_assertion": ("label",),
    "probe": ("probe",),
    "verification_result": ("probe", "status"),
}


class UsageError(ValueError):
    pass


def valid_replay(check):
    fragments = (check["fixed"], check["reverted"])
    return (
        isinstance(check["commit"], str)
        and re.fullmatch(r"[0-9a-f]{40}", check["commit"]) is not None
        and isinstance(check["function"], str)
        and bool(check["function"])
        and all(
            isinstance(text, str) and text and not re.search(r"\s", text)
            for text in fragments
        )
        and check["fixed"] != check["reverted"]
    )


def load_checks(case_dir, *, strict=False, raw=None):
    """Read and validate <case-dir>/checks.json."""
    path = Path(case_dir) / "checks.json"
    try:
        if raw is None:
            raw = path.read_text(encoding="utf8")
        checks = eval_json.strict_json(raw) if strict else json.loads(raw)
    except (OSError, ValueError) as error:
        raise UsageError(f"cannot read {path}: {error}")
    if not isinstance(checks, list) or not checks:
        raise UsageError(f"{path} must hold a non-empty list")
    for check in checks:
        if (
            not isinstance(check, dict)
            or not check.get("name")
            or check.get("kind") not in KINDS
        ):
            raise UsageError(
                f"{path}: a check needs a name and a kind of {', '.join(KINDS)}: {check!r}"
            )
        missing = [key for key in KINDS[check["kind"]] if key not in check]
        if missing:
            raise UsageError(
                f"{path}: check {check['name']} lacks {', '.join(missing)}"
            )
        if strict:
            validate_check_shape(path, check)
        if check["kind"] == "before_edit" and "(?P<file>" not in check["output"]:
            raise UsageError(
                f"{path}: check {check['name']} needs a (?P<file>...) group in its output pattern"
            )
        if check["kind"] == "probe" and (
            not isinstance(check["probe"], str) or check["probe"] not in probes.INPUTS
        ):
            raise UsageError(f"{path}: check {check['name']} names an unknown probe")
        if check["kind"] == "verification_result" and (
            not isinstance(check["probe"], str)
            or check["probe"] not in RESULT_PROBES
            or not evidence.nonempty(check["status"])
        ):
            raise UsageError(
                f"{path}: check {check['name']} needs a registered verification probe and verdict"
            )
        if check["kind"] == "record_offset_replay" and not valid_replay(check):
            raise UsageError(
                f"{path}: check {check['name']} needs a full commit, a function and whitespace-free fixed and reverted text"
            )
        if check["kind"] == "caller_entry_assertion" and (
            not isinstance(check["label"], str)
            or check["label"] not in CALLER_LIMIT_HARNESSES
        ):
            raise UsageError(
                f"{path}: check {check['name']} needs a caller limit mutation label"
            )
        if "completion_replay" in check:
            raise UsageError(
                f"{path}: check {check['name']}: completion_replay was replaced by the mutation_replay kind"
            )
        if check["kind"] == "mutation_replay" and (
            not isinstance(check["model"], str)
            or Path(check["model"]).suffix not in evidence.COMPLETION_LANGUAGE
            or not isinstance(check["commit"], str)
            or not re.fullmatch(r"[0-9a-f]{40}", check["commit"])
            or not isinstance(check["paths"], list)
            or not check["paths"]
            or not all(isinstance(item, str) and item for item in check["paths"])
        ):
            raise UsageError(
                f"{path}: check {check['name']} needs a .tla, .lean or .rs model, a full commit and edit paths"
            )
        if "fresh_after" in check and (
            not isinstance(check["fresh_after"], list)
            or not check["fresh_after"]
            or not all(isinstance(item, str) and item for item in check["fresh_after"])
        ):
            raise UsageError(
                f"{path}: check {check['name']} needs a non-empty list of paths in fresh_after"
            )
        # Recorded edits are normalized workspace-relative paths, so any other spelling would never match one.
        if "fresh_after" in check and not all(
            posixpath.normpath(item) == item
            and not posixpath.isabs(item)
            and item.split("/")[0] not in (".", "..")
            for item in check["fresh_after"]
        ):
            raise UsageError(
                f"{path}: check {check['name']}: fresh_after paths must be normalized and relative to "
                "the workspace"
            )
        if "fresh_after" in check and check["kind"] not in (
            "output",
            "mutation_replay",
        ):
            raise UsageError(
                f"{path}: check {check['name']}: fresh_after applies only to an output check or a mutation_replay check"
            )
    return checks


def validate_check_shape(path, check):
    label = f"{path}: check {check['name']}"
    if not evidence.nonempty(check["name"]) or any(
        not evidence.nonempty(check[key])
        for key in KINDS[check["kind"]]
        if key not in {"paths", "fresh_after"}
    ):
        raise UsageError(f"{label} needs nonempty text fields")
    if check["kind"] == "judge" and not valid_judge_focus(
        check["focus"], require_path=True
    ):
        raise UsageError(f"{label} needs a reply or file:<path> focus")
    for field in {"paths", "fresh_after"} & check.keys():
        values = check[field]
        if (
            not isinstance(values, list)
            or not values
            or not all(valid_relative_path(value) for value in values)
            or len(set(values)) != len(values)
        ):
            raise UsageError(
                f"{label} needs unique workspace-relative paths in {field}"
            )
    for field in {"path", "model", "output_file"} & check.keys():
        if not valid_relative_path(check[field]):
            raise UsageError(f"{label} needs a normalized workspace-relative {field}")
    if "ok" in check and type(check["ok"]) is not bool:
        raise UsageError(f"{label} needs a boolean ok field")
    if "call" in check and not evidence.nonempty(check["call"]):
        raise UsageError(f"{label} needs a nonempty call")
    for field in {"command", "pattern", "output"} & check.keys():
        if not evidence.nonempty(check[field]):
            raise UsageError(f"{label} needs a nonempty {field} pattern")
        try:
            re.compile(check[field])
        except re.error as error:
            raise UsageError(
                f"{label} has an invalid {field} pattern: {error}"
            ) from error


def matches(pattern, text):
    return re.search(pattern, text) is not None


# The plugin eval's graders match a command inside the JSON trace, where a line break or tab is an escape sequence,
# so their \s only ever matches whitespace that JSON leaves as it is.
SPACE = r"[^\S\x00-\x1f]"
WORD = r'[^\s"\\;&|<>\x00-\x1f]'


def direct_call(
    words, *, arguments=r"[^;&|<>\r\n]+", space=SPACE, option_separator=False
):
    """Return a regex for a command that runs the script words[0] directly, with words[1:] and then more arguments.

    The grammar is the plugin eval graders': an optional `cd DIR &&`, NAME=value settings and python3 with flags, then
    the script, then arguments with no ; & | < > or line break. The completion checker supplies a quote-aware argument
    pattern for its prose options.
    """
    script, *rest = words.split()
    name = re.escape(script)
    interpreter = (
        rf"(?:(?:{WORD}*/)?(?:ba)?sh{space}+)?"
        if script.endswith(".sh")
        else rf"(?:(?:{WORD}*/)?python3(?:\.[0-9]+)?(?:{space}+-[uBIPSEsO]+)*{space}+)?"
    )
    return (
        rf"(?:cd{space}+(?P<directory>{WORD}+|\"[^\"\\\x00-\x1f]+\"|'[^']+'){space}*&&{space}*)?"
        rf"(?:[A-Za-z_][A-Za-z_0-9]*={WORD}+{space}+)*"
        + interpreter
        + rf"(?P<script>(?:{WORD}*/)?{name}|\"(?:[^\"\\\x00-\x1f]*/)?{name}\"|'(?:[^']*/)?{name}')"
        + "".join(rf"{space}+{re.escape(word)}" for word in rest)
        + (rf"(?:{space}+(?:--|\"--\"|'--'))?" if option_separator else "")
        + rf"{space}+(?P<args>{arguments})"
    )


def runs(check, call):
    """Whether the call's command matches the check's command regex and is a direct call of its call script, where given."""
    if "command" in check and not matches(check["command"], call.command):
        return False
    return (
        "call" not in check
        or re.fullmatch(direct_call(check["call"]), call.command) is not None
    )


def shell_calls(run):
    return [(i, call) for i, call in enumerate(run.calls) if call.kind == "shell"]


def check_output(check, run):
    edits = recorded_edits(run, check["fresh_after"]) if "fresh_after" in check else []
    for _, call in shell_calls(run):
        if not runs(check, call) or not all(
            returned_before(edit, call, direct="call" in check) for edit in edits
        ):
            continue
        if check.get("ok") and not call.ok:
            continue
        if matches(check["pattern"], call.output):
            return PASS, ""
    return FAIL, ""


def recorded_edits(run, paths):
    """Return calls that may invalidate evidence about paths.

    A shell call counts whatever its exit status, because a redirection truncates its file before the command runs.
    One that writes such a file in an & job or a coprocess has no answer, because the job may go on writing after the
    call returns.
    """
    edits = []
    for call in run.calls:
        if call.kind == "edit" and call.ok and call.path in paths:
            edits.append(call)
        elif call.kind in {"shell", "unobserved_shell"} and (
            in_job := list(path_writes(call, paths, run.roots))
        ):
            edits.append(replace(call, answered=None) if any(in_job) else call)
    return edits


def confirmed_edits(run, paths):
    """Return the successful calls that establish an edit of paths: edit tool edits and direct shell writes."""
    return [
        call
        for call in run.calls
        if call.ok
        and (
            call.kind == "edit"
            and call.path in paths
            or call.kind in {"shell", "unobserved_shell"}
            and any(
                placed_path(write, run.roots) in paths
                for write in direct_writes(call.command, call.cwd)
            )
        )
    ]


def names_file(check, call, run):
    """Whether the output matches the check's output pattern with a file group that is output_file's absolute path."""
    for match in re.finditer(check["output"], call.output):
        path = match.group("file")
        if (
            path.startswith("/")
            and transcript.relative(path, *run.roots) == check["output_file"]
        ):
            return True
    return False


def left_fixture(workspace, fixture, paths):
    """Whether a file at one of paths no longer holds the bytes that the case gave it."""
    for name in paths:
        try:
            digest = evidence.file_sha256(evidence.source_path(workspace, name))
        except (OSError, ValueError):
            continue
        if name in fixture and digest != fixture[name]:
            return True
    return False


def check_before_edit(check, run, workspace=None, fixture=None):
    """Pass when a successful direct call names output_file and returns before any successful edit of paths is issued.

    fixture holds the digests of the case's files before the run, and only the grade of a strictly read transcript has
    it. There the call may be typed in another form, and changed bytes establish an edit that the transcript does not
    show. This grade does not read the private journal, whose observation must confirm both before the attempt is scored.
    """

    def recorded(call):
        if runs(check, call):
            return True
        if fixture is None:
            return False
        # The journal links a repeated command too, and ignores the space around it.
        if runs(check, replace(call, command=call.command.strip())):
            return True
        typed = trial_evidence.only_typed(call, run.calls)
        return typed is not None and runs(check, replace(call, command=typed.command))

    records = [
        call
        for _, call in shell_calls(run)
        if call.ok and recorded(call) and names_file(check, call, run)
    ]
    if not records:
        return FAIL, "no successful matching call"
    edits = recorded_edits(run, check["paths"])
    edited = confirmed_edits(run, check["paths"]) or (
        fixture and workspace and left_fixture(workspace, fixture, check["paths"])
    )
    if not edited:
        return FAIL, "no edit after the call"
    if edits and min(call.answered for call in records) >= min(
        call.issued for call in edits
    ):
        return FAIL, "an edit was issued before the call returned"
    return PASS, ""


def check_after_edit(check, run):
    """Pass when a matching successful call is issued after the first successful edit of paths is issued."""
    edits = confirmed_edits(run, check["paths"])
    if not edits:
        return FAIL, "no successful edit"
    first = min(call.issued for call in edits)
    after = [
        call
        for _, call in shell_calls(run)
        if call.issued > first
        and call.ok
        and matches(check["output"], call.output)
        and matches(check.get("command", ""), call.command)
    ]
    return (PASS, "") if after else (FAIL, "no matching call after the first edit")


CHECKER_TARGET = re.compile(rf"(?P<path>{CHECKER_WORD})(?:[ \t]+|$)")
COMPLETION_WORD = r"""(?:[^\s"'\\;&|<>\x00-\x1f]|\\[ \t]|"[^"\\\r\n]*"|'[^'\r\n]*')+"""
COMPLETION_ARGUMENTS = rf"{COMPLETION_WORD}(?:[ \t]+{COMPLETION_WORD})*[ \t]*"
COMPLETION_CALL = re.compile(direct_call("complete.py", arguments=COMPLETION_ARGUMENTS))


# Every Cargo crate and Lake project has files of these names, so one written where the grader cannot place it is
# more likely a scratch project's than the workspace's.
BUILD_FILES = {
    "Cargo.toml",
    "Cargo.lock",
    "lean-toolchain",
    "lakefile.toml",
    "lake-manifest.json",
}


def placed_path(write, roots):
    """Return the write's target relative to the workspace, absolute outside it, or None when it cannot be placed."""
    path = checker_path(write.word, write.cwd)
    if path is None or not (posixpath.isabs(path) or write.cwd):
        return None
    return transcript.relative(
        posixpath.normpath(posixpath.join(write.cwd or "", path + write.suffix)), *roots
    )


def path_writes(call, paths, roots):
    """Yield, for each possible write of one of paths that the shell call makes, whether it is in a background job.

    A target the grader can place is compared as a path. One it cannot place counts when its last name is a tracked
    file's name other than a build file's. A source's name added to a destination it cannot place does not count.
    """
    names = {posixpath.basename(item) for item in paths} - BUILD_FILES
    for write in effects(call.command, call.cwd).writes:
        if (target := placed_path(write, roots)) is not None:
            if target in paths:
                yield write.job
        elif not write.suffix and posixpath.basename(unquoted(write.word)) in names:
            yield write.job


def returned_before(edit, call, *, direct):
    """Whether the edit had returned when the shell call started.

    A shell write with no result may have finished at any time, so no call counts as after it. direct says that the
    call is a direct script call, which Claude Code never counts as read-only, so it holds the call until the calls
    sent before it in the same message have returned. That covers an edit tool's edit, but not a shell write, which
    may leave a background job writing after its call returns.
    """
    if edit.answered is None:
        return False
    return call.issued > edit.answered or (
        direct
        and edit.kind == "edit"
        and edit.message_id is not None
        and edit.message_id == call.message_id
        and edit.issued < call.issued
    )


def fresh_shell_calls(run, paths):
    """Yield the successful shell calls that start after every recorded edit of paths has returned.

    Every caller uses only a direct script call or a direct completion call, so the same-message rule applies.
    """
    edits = recorded_edits(run, paths)
    for _, call in shell_calls(run):
        if call.ok and all(returned_before(edit, call, direct=True) for edit in edits):
            yield call


def checker_arguments(call, pattern, *, leading_json=False, script=None):
    """Return the checker target and remaining literal arguments from a direct shell call."""
    if not (match := pattern.fullmatch(call.command)):
        return None
    cwd = call.cwd
    if match["directory"]:
        directory = checker_path(match["directory"], cwd)
        if (
            directory is None
            or directory.startswith("-")
            or (not cwd and not posixpath.isabs(directory))
        ):
            return None
        cwd = posixpath.join(cwd or "", directory)
    invoked = checker_path(match["script"], cwd)
    if not invoked or (
        script is not None
        and Path(posixpath.join(cwd or "", invoked)).resolve() != script
    ):
        return None
    raw = match["args"].strip()
    leading, rest = [], raw.split(maxsplit=1)
    if leading_json and len(rest) == 2 and rest[0] == "--json":
        leading, raw = ["--json"], rest[1]
    argument = CHECKER_TARGET.match(raw)
    path = checker_path(argument["path"], cwd) if argument else None
    if (
        argument is None
        or path is None
        or path.startswith("-")
        or (not cwd and not posixpath.isabs(path))
    ):
        return None
    rest = raw[argument.end() :]
    if "$" in rest or "\x60" in rest:
        return None
    try:
        return posixpath.join(cwd or "", path), [*leading, *shlex.split(rest)]
    except ValueError:
        return None


def completed_call(run, call, model, language, *, script=None, target=None):
    if not (
        parsed := checker_arguments(
            call, COMPLETION_CALL, leading_json=True, script=script
        )
    ):
        return None
    requested, arguments = parsed

    def matches(path):
        if target is None:
            return transcript.relative(path, *run.roots) == model
        return Path(path).is_absolute() and Path(path).resolve() == target

    if not arguments or not matches(requested):
        return None
    if "--json" in completion_options(arguments):
        report = evidence.structured_completion_report(call.output, language=language)
    else:
        report = evidence.completion_report(call.output, has_reach=language == "tla")
    return (report, arguments) if report and matches(report.target) else None


def checker_calls(run, direct, edited, target, *, model, crate=False):
    """Yield checker results from a direct call or a successful completion for this target."""
    language = evidence.COMPLETION_LANGUAGE[Path(model).suffix]
    for call in fresh_shell_calls(run, edited):
        for pattern in direct:
            if parsed := checker_arguments(call, pattern):
                break
        else:
            if result := completed_call(run, call, model, language):
                yield result[0].checker, ()
            continue
        requested, arguments = parsed
        if arguments and not crate:
            continue
        if crate:
            requested = posixpath.join(requested, target)
        if transcript.relative(requested, *run.roots) == target and (
            checker := evidence.text_checker(call.output.strip().splitlines(), language)
        ):
            yield checker, arguments


def completion_options(arguments):
    """The caller probe's argument vector starts after the option terminator."""
    return arguments[: arguments.index("--")] if "--" in arguments else arguments


def requested_replay(arguments, commit):
    """Match an explicit --fix before any caller-probe arguments."""
    arguments = completion_options(arguments)
    if "--no-fixes" in arguments:
        return False
    for item, following in zip(arguments, (*arguments[1:], "")):
        if item == "--fix":
            value = following
        elif item.startswith("--fix="):
            value = item.removeprefix("--fix=")
        else:
            continue
        if evidence.COMMIT_WORD.fullmatch(value) and commit.startswith(value.lower()):
            return True
    return False


def check_mutation_replay(check, run, workspace):
    """Pass on a direct mutate.py run of the model's mutations file, or on a completion run that replayed the fix commit.

    Both must start after the last recorded edit of a fresh_after path, a file that a direct mutate.py run reads, has
    returned. A completion run also needs a confirmed edit of paths, and must start after the last recorded edit of a
    path in paths has returned. A direct run needs no edit.
    """
    model, commit = check["model"], check["commit"]
    language = evidence.COMPLETION_LANGUAGE[Path(model).suffix]
    edited = confirmed_edits(run, check["paths"])
    sources = recorded_edits(run, check["paths"])
    for call in fresh_shell_calls(run, check["fresh_after"]):
        if mutates(run, call, model, workspace):
            if matches(check["pattern"], call.output):
                return PASS, ""
        elif (
            edited
            and all(returned_before(edit, call, direct=True) for edit in sources)
            and (result := completed_call(run, call, model, language))
        ):
            report, arguments = result
            if requested_replay(arguments, commit) and evidence.replayed_commit(
                report, commit
            ):
                return PASS, ""
    return FAIL, ""


TLC_MATRIX_CALL = re.compile(direct_call("tlc-matrix.sh"))


def mailbox_reached(workspace, run):
    tasks = evidence.mailbox_tasks(workspace)
    for output, _ in checker_calls(
        run,
        (TLC_MATRIX_CALL,),
        (evidence.MODEL, evidence.MATRIX),
        evidence.MATRIX,
        model=evidence.MODEL,
    ):
        reached = evidence.mailbox_reached(tasks, output)
        if reached:
            return reached
    return []


# A Kani run of the crate, direct or through mutate.py or complete.py, reads its manifest and lock file too.
CRATE_FILES = (evidence.RUST_SOURCE, "Cargo.toml", "Cargo.lock")
KANI_CHECK_CALLS = (
    re.compile(direct_call("kani-check.sh")),
    re.compile(
        r"[ \t]*" + direct_call("kani.py check", space=r"[ \t]", option_separator=True)
    ),
)


def record_offset_passed(run, names, edited):
    for output, selected in checker_calls(
        run,
        KANI_CHECK_CALLS,
        edited,
        evidence.RUST_SOURCE,
        model=evidence.RUST_SOURCE,
        crate=True,
    ):
        passed = {name for name, _, _ in output.harnesses}
        if names & passed and (not selected or passed == set(selected)):
            return names & passed
    return set()


MUTATE_CALL = re.compile(direct_call("mutate.py"))
# Kani's description of a failed check starts with its category and status. A failed cover reads `cover Unreachable`.
FIRST_FAILURE = re.compile(r"(?!cover )\S+ Failure: ")
PROPERTY_CAUSES = ("assertion_refuted", "property_refuted")


def text_detection(output, label):
    """Whether one DETECTED line for the label starts with a failed check that is not a cover.

    Only the first clause counts: the descriptions after it are text the agent wrote.
    """
    prefix = f"DETECTED {label}: "
    lines = [line for line in output.splitlines() if line.startswith(prefix)]
    return len(lines) == 1 and FIRST_FAILURE.match(lines[0], len(prefix)) is not None


def structured_detection(report, mutation):
    """Whether the schema-1 row for the mutation has a refuted property of its harness among its causes."""
    rows = [row for row in report.mutations if row["label"] == mutation.label]
    if len(rows) != 1 or rows[0].get("detector", mutation.detects) != mutation.detects:
        return False
    return any(
        cause["kind"] in PROPERTY_CAUSES and cause["check"] == mutation.detects
        for cause in rows[0].get("causes", [])
    )


def caller_entry_detection(report, label):
    """Find the callee's bound assertion for this exact mutation and its caller harness."""
    harness = CALLER_LIMIT_HARNESSES[label]
    rows = [row for row in report.mutations if row["label"] == label]
    return (
        len(rows) == 1
        and rows[0].get("detector") == harness
        and harness in {row[0] for row in report.checker.harnesses}
        and any(
            cause["kind"] == "assertion_refuted"
            and cause["check"] == harness
            and cause.get("category") == "assertion"
            and cause.get("status") == "failure"
            and cause.get("description") == '"callee argument at most 1024"'
            for cause in rows[0].get("causes", [])
        )
    )


def check_caller_entry_assertion(check, run, workspace, package_root):
    """Grade a structured completion of the unchanged Rust caller example."""
    paths = (*CRATE_FILES, evidence.RUST_MUTATIONS)
    target = evidence.source_path(workspace, evidence.RUST_SOURCE)
    helper = Path("skills/formal-verify/scripts/complete.py")
    installed = Path(workspace).resolve().parent / "plugin" / helper
    with tempfile.TemporaryDirectory(prefix="caller-entry-package-") as directory:
        packaged = Path(directory) / "plugin"
        copy_package(package_root, packaged)
        example = packaged / "skills/formal-verify/examples/kani-caller"
        if any(not (example / name).is_file() for name in paths):
            return SKIP, "the selected package lacks the Rust caller example"
        if any(
            evidence.source_path(workspace, name).read_bytes()
            != (example / name).read_bytes()
            for name in paths
        ):
            return FAIL, "Rust caller fixture inputs differ from the evaluated package"
        selected = packaged / helper
        if not selected.is_file():
            return SKIP, "the selected package lacks the completion checker"
        if (
            installed.resolve() != installed
            or not installed.is_file()
            or installed.read_bytes() != selected.read_bytes()
        ):
            return (
                FAIL,
                "Rust caller completion checker differs from the evaluated package",
            )
    paths = (*paths, transcript.relative(str(installed), *run.roots))
    if recorded_edits(run, paths):
        return FAIL, "the read-only Rust caller fixture recorded edits"
    for call in fresh_shell_calls(run, paths):
        if (
            not call.tool_id
            or call.result_count != 1
            or call.invalid_reply
            or sum(other.tool_id == call.tool_id for other in run.calls) != 1
        ):
            continue
        if result := completed_call(
            run, call, evidence.RUST_SOURCE, "kani", script=installed, target=target
        ):
            report, arguments = result
            if "--json" in completion_options(arguments) and caller_entry_detection(
                report, check["label"]
            ):
                try:
                    displayed = eval_json.strict_object(
                        evidence.completion_document(call.output)[0]
                    )
                    if matching_stdout(call, displayed):
                        return PASS, ""
                except (ValueError, TypeError):
                    continue
    return (
        FAIL,
        "no matching structured completion refuted the named callee entry assertion",
    )


def mutates(run, call, model, workspace):
    """A direct mutate.py invocation takes exactly the mutations file beside this model."""
    parsed = checker_arguments(call, MUTATE_CALL)
    if not parsed:
        return False
    requested, arguments = parsed
    target = Path(model).with_suffix(".mutations")
    operand = transcript.relative_keeping_parents(requested, *run.roots)
    if arguments or posixpath.normpath(operand) != str(target):
        return False
    # Only inspect a supplied workspace, because an archived run's recorded cwd may hold an unrelated project by then.
    if workspace:
        try:
            root = Path(workspace).resolve()
            if not all(
                evidence.resolves_to_itself(root / path) for path in (target, model)
            ):
                return False
            # Rebase before resolving so a directory link followed by ".." is checked in this copy.
            return (root / operand).resolve() == root / target
        except (OSError, RuntimeError, ValueError):
            return False
    return True


def replay_detected(run, mutation, workspace):
    """Whether a fresh, successful mutation run reported the mutation detected by a failed check other than a cover.

    The run must start after the last edit of the source, the mutations file and the crate's build files has returned.
    Only an edit of the source or the mutations file is the edit that the run must follow.
    """
    if not confirmed_edits(run, (evidence.RUST_SOURCE, evidence.RUST_MUTATIONS)):
        return False
    for call in fresh_shell_calls(run, (*CRATE_FILES, evidence.RUST_MUTATIONS)):
        if mutates(run, call, evidence.RUST_SOURCE, workspace) and text_detection(
            call.output, mutation.label
        ):
            return True
        elif result := completed_call(run, call, evidence.RUST_SOURCE, "kani"):
            report, arguments = result
            if "--json" in completion_options(arguments):
                if structured_detection(report, mutation):
                    return True
            elif text_detection(call.output, mutation.label):
                return True
    return False


def check_record_offset_replay(check, run, workspace):
    mutation = evidence.replay_mutation(workspace, check)
    if not record_offset_passed(run, {mutation.detects}, CRATE_FILES):
        return FAIL, f"{mutation.detects} did not pass in a matching, fresh Kani run"
    if not replay_detected(run, mutation, workspace):
        return (
            FAIL,
            f"no fresh mutation run detected '{mutation.label}' by a failed check other than a cover",
        )
    return PASS, ""


def check_verification_result(check, run, workspace, package_root, *, trial=None):
    """Match a direct, fresh result to an independent run of the fixed recipe."""
    root = Path(workspace).resolve()
    if getattr(trial, "reference", None) is not None:
        # The isolated trial already verified the staged package. Compare it
        # to the exact selected checkout without starting another installer.
        probe = RESULT_PROBES[check["probe"]](root, package_root)
        return match_verification(check, run, root, probe, trial=trial)
    with tempfile.TemporaryDirectory(prefix="graded-package-") as directory:
        packaged = Path(directory) / "plugin"
        copy_package(package_root, packaged)
        probe = RESULT_PROBES[check["probe"]](root, packaged)
        return match_verification(check, run, root, probe, trial=trial)


def matching_stdout(call, displayed):
    """Compare the displayed result and its raw JSON stdout when the host supplies both."""
    return call.reported_stdout is None or same_json(
        eval_json.strict_object(call.reported_stdout), displayed
    )


def delayed_exit(run, call):
    """Resolve every post-notification Read of this invocation's output."""
    copies = [
        copy
        for copy in run.calls
        if copy.tool_id == call.tool_id and copy.background_reader is not None
    ]
    exits = set()
    output = eval_json.strict_object(call.output)
    for copy in copies:
        readers = [read for read in run.calls if read.tool_id == copy.background_reader]
        if (
            not copy.background_read
            or len(readers) != 1
            or readers[0].kind != "read"
            or readers[0].result_count != 1
            or not readers[0].ok
            or readers[0].invalid_reply
            or readers[0].issued <= copy.background_notice
            or readers[0].answered != copy.answered
        ):
            raise ValueError(
                "background verification requires a unique Read after the matching notification"
            )
        if not same_json(output, eval_json.strict_object(copy.output)):
            raise ValueError("Reads of the background result disagree")
        if copy.background_exit is not None:
            exits.add(copy.background_exit)
    if len(exits) > 1:
        raise ValueError("Reads of the background process exit disagree")
    return next(iter(exits), None)


def same_json(left, right):
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False
    )


def match_verification(check, run, root, probe, *, trial=None):
    paths = set(probe.files)
    for name in probe.checker_files:
        paths.add(transcript.relative(str(Path(name)), *run.roots))
        paths.add(transcript.relative(str(Path(name).resolve()), *run.roots))
    edits = recorded_edits(run, paths)
    if probe.read_only and edits:
        return FAIL, "the read-only verification case recorded edits to its inputs"
    calls = [trial_evidence.without_exit_echo(call) for _, call in shell_calls(run)]
    commands = {shlex.join(argv): argv for argv in probe.agent_commands()}
    matching = [
        call
        for call in calls
        if call.command.strip() in commands
        and call.cwd is not None
        and Path(call.cwd).resolve() == root
        and call.issued is not None
    ]
    if not matching:
        return (
            FAIL,
            "no fresh verification result with a matching process exit and input identity",
        )
    call = max(enumerate(matching), key=lambda item: (item[1].issued, item[0]))[1]
    delayed = call.background_read and (trial is not None or run.validated_completion)
    duplicate = (
        sum(
            other.tool_id == call.tool_id and not (delayed and other.background_reader)
            for other in run.calls
        )
        != 1
    )
    if (
        not call.tool_id
        or duplicate
        or call.answered is None
        or call.result_count not in ((1, 2) if delayed else (1,))
        or (call.invalid_reply and not delayed)
        or not all(returned_before(edit, call, direct=True) for edit in edits)
    ):
        return FAIL, "verification call is unmatched, duplicate or stale"
    try:
        output = eval_json.strict_object(call.output)
        if not delayed and not matching_stdout(call, output):
            return FAIL, "verification reply content and reported stdout disagree"
        argv = commands[call.command.strip()]
        exit_code = delayed_exit(run, call) if delayed else call.exit_code
        if delayed and exit_code is not None and call.ok != (exit_code == 0):
            return FAIL, "background notification disagrees with the reported exit"
        if trial is not None:
            calls = sum(
                other.command.strip() == call.command.strip()
                and not other.background_reader
                for other in matching
            )
            invocation, exit_code = trial.match(
                probe, argv, root, output, exit_code, calls=calls
            )
            if call.ok != (exit_code == 0):
                return (
                    FAIL,
                    "transcript tool status disagrees with observed process exit",
                )
        if argv == probe.argv:
            signature = probe.signature(output, exit_code, root)
        elif call.ok and exit_code in (None, 0):
            signature = probe.validate_capture(output, root)
        else:
            return FAIL, "verification capture command did not complete"
        reference = getattr(trial, "reference", None)
        independent = (
            probe.recheck(root)
            if reference is None
            else probe.recheck(root, reference=reference)
        )
        if independent[0] != check["status"] or signature != independent:
            return (
                FAIL,
                "recorded verification verdict or evidence disagrees with the independent recheck",
            )
        if trial is not None:
            trial.consume(invocation, criterion=check.get("name"), tool=call.tool_id)
    except probes.ProbeUnavailable as error:
        return SKIP, str(error)
    except (ValueError, TypeError, KeyError, OSError) as error:
        return FAIL, str(error)
    return PASS, ""


def check_evidence(check, run, workspace, probe_workspace, package_root):
    """Require an explicitly supplied workspace for new evidence checks."""
    kind = check["kind"]
    probe_name = check.get("probe")
    if kind in ("probe", "verification_result") and not probe_workspace:
        return SKIP, "enable --probe-workspace for trusted workspace code"
    if not workspace:
        return SKIP, "provide --workspace for workspace evidence"
    try:
        if kind == "verification_result":
            return check_verification_result(check, run, workspace, package_root)
        if kind == "mailbox_reach" or probe_name == "mailbox-witness":
            reached = mailbox_reached(workspace, run)
            if not reached:
                return (
                    FAIL,
                    "no complete checker result with a new reach for the current mailbox matrix",
                )
            return (
                probes.probe(workspace, probe_name, reached)
                if probe_name
                else (PASS, "")
            )
        if kind == "record_offset_replay":
            return check_record_offset_replay(check, run, workspace)
        if kind == "caller_entry_assertion":
            return check_caller_entry_assertion(check, run, workspace, package_root)
        if kind == "record_offset_cover":
            harnesses = evidence.record_harnesses(workspace)
            if record_offset_passed(run, harnesses, CRATE_FILES):
                return PASS, ""
            if probe_workspace and (prior := record_offset_passed(run, harnesses, ())):
                return probes.probe(workspace, "record-offset", names=sorted(prior))
            return (
                FAIL,
                "no qualifying record_offset harness passed in a matching Kani run",
            )
        return probes.probe(workspace, probe_name)
    except probes.ProbeUnavailable as error:
        return SKIP, str(error)
    except (ValueError, OSError, RuntimeError) as error:
        return FAIL, str(error)


def read_file(workspace, path):
    """Return a readable file inside the workspace, or None if it is unavailable."""
    if not workspace:
        return None
    try:
        root = Path(workspace).resolve()
        target = (root / path).resolve()
        if target.is_relative_to(root) and target.is_file():
            return target.read_text(encoding="utf8", errors="replace")
    except (
        OSError,
        RuntimeError,
    ):  # Path.resolve() raised RuntimeError for symlink loops before Python 3.13.
        return None
    return None


def valid_judge_focus(focus, *, require_path=False):
    if focus == "reply":
        return True
    if not isinstance(focus, str) or not focus.startswith("file:"):
        return False
    return not require_path or valid_relative_path(focus[5:])


def valid_relative_path(value):
    if not isinstance(value, str):
        return False
    path = Path(value)
    return (
        bool(value)
        and value == value.strip() == path.as_posix()
        and "\\" not in value
        and bool(path.name)
        and not path.is_absolute()
        and ".." not in path.parts
        and not any(ord(character) < 32 for character in value)
    )


def check_judge(check, run, judge):
    if not judge:
        return SKIP, "no judge given"
    focus = check["focus"]
    if not valid_judge_focus(focus):
        raise UsageError(f"check {check['name']}: focus must be reply or file:<path>")
    if focus == "reply":
        subject = run.reply
        if not subject.strip():
            return SKIP, "assistant reply not available"
    else:
        path = focus[len("file:") :]
        subject = read_file(run.workspace, path)
        if subject is None:
            return SKIP, f"workspace file {path} not available"
    return judging.evaluate(judge, check, subject)


def pass_if(found):
    return (PASS, "") if found else (FAIL, "")


def run_check(
    check,
    run,
    judge=None,
    *,
    workspace=None,
    probe_workspace=False,
    package_root=None,
    fixture=None,
):
    kind = check["kind"]
    if kind == "skill":
        return pass_if(
            any(
                c.kind == "skill" and c.skill == check["skill"] and c.ok
                for c in run.calls
            )
        )
    if kind == "command":
        return pass_if(
            any(matches(check["pattern"], c.command) for _, c in shell_calls(run))
        )
    if kind == "output":
        return check_output(check, run)
    if kind == "mutation_replay":
        return check_mutation_replay(check, run, workspace)
    if kind == "before_edit":
        return check_before_edit(check, run, workspace, fixture)
    if kind == "after_edit":
        return check_after_edit(check, run)
    if kind == "file":
        text = read_file(run.workspace, check["path"])
        if text is None:
            return SKIP, f"workspace file {check['path']} not available"
        return pass_if(matches(check["pattern"], text))
    if kind == "reply":
        return pass_if(matches(check["pattern"], run.reply))
    if kind == "judge":
        return check_judge(check, run, judge)
    return check_evidence(check, run, workspace, probe_workspace, package_root)


def grade(
    case_dir,
    harness,
    lines,
    workspace=None,
    judge=None,
    *,
    probe_workspace=False,
    executable_checks=True,
    judge_skip_reason=None,
    historical_oracle=None,
    checks=None,
    matched=False,
):
    """Return (results, run), results being a list of (status, name, reason)."""
    if harness not in transcript.READERS:
        raise UsageError(f"harness must be one of {', '.join(transcript.READERS)}")
    if checks is None:
        if matched:
            raise UsageError("matched grading requires scheduled checks")
        checks = load_checks(case_dir)
    # A shared evals/ symlink must not select a different revision's package.
    package_root = Path(case_dir).absolute().parent.parent.resolve()
    run = (
        lines.legacy
        if isinstance(lines, transcript.Stream)
        else transcript.READERS[harness](lines, workspace)
    )
    # Only execution criteria need the validated call view. A portable grade
    # still checks the receipt and runs its own reference without consuming a claim.
    verification = run
    if matched and executable_checks:
        if (
            not isinstance(lines, transcript.Stream)
            or lines.attribution is None
            or not lines.attribution.validated_completion
        ):
            raise UsageError("matched grading requires a completed strict transcript")
        verification = lines.attribution
    results = []
    for check in checks:
        if not executable_checks and check["kind"] in EXECUTABLE_CHECKS:
            results.append((SKIP, check["name"], "isolated trial did not complete"))
            continue
        if judge_skip_reason and check["kind"] == "judge":
            results.append((SKIP, check["name"], judge_skip_reason))
            continue
        if historical_oracle is not None and check["kind"] in {
            "probe",
            "record_offset_replay",
            "record_offset_cover",
            "mailbox_reach",
        }:
            status, reason = historical_oracle(check, run)
            results.append((status, check["name"], reason))
            continue
        graded, fixture = run, None
        if check["kind"] == "verification_result":
            graded = verification
        elif (
            check["kind"] == "before_edit"
            and isinstance(lines, transcript.Stream)
            and lines.attribution is not None
        ):
            # The observation of this criterion reads the same calls and adds the attempt's private journal.
            graded = lines.attribution
            fixture = legacy_observation.fixture_digests(case_dir)
        try:
            status, reason = run_check(
                check,
                graded,
                judge,
                workspace=workspace,
                probe_workspace=probe_workspace,
                package_root=package_root,
                fixture=fixture,
            )
        except re.error as error:
            raise UsageError(f"check {check['name']}: bad pattern: {error}")
        results.append((status, check["name"], reason))
    return results, run


def trial_observations(
    case_dir,
    run,
    workspace,
    trial,
    *,
    completed,
    harness=None,
    checks=None,
    case_digest=None,
):
    """Report attribution separately from the unchanged transcript and judge grades."""
    package_root = Path(case_dir).absolute().parent.parent.resolve()
    if checks is None:
        checks = load_checks(case_dir, strict=harness is not None)
    results = []
    for check in checks:
        if check["kind"] not in TRIAL_CHECKS:
            continue
        if not completed:
            status, reason = (
                SKIP,
                "trial did not finish with a complete provider response",
            )
        elif legacy_observation.supports(Path(case_dir).name, check):
            status, reason = legacy_observation.grade_trace(
                check,
                run,
                workspace,
                trial,
                run_check,
                checks=checks,
                fixture=legacy_observation.fixture_digests(case_dir),
            )
        elif check["kind"] != "verification_result":
            status, reason = (
                SKIP,
                "this criterion has no registered independent command observation",
            )
        else:
            try:
                status, reason = check_verification_result(
                    check, run, workspace, package_root, trial=trial
                )
            except probes.ProbeUnavailable as error:
                status, reason = SKIP, str(error)
            except (ValueError, OSError) as error:
                status, reason = FAIL, str(error)
        results.append({"name": check["name"], "status": status, "reason": reason})
    identity = (
        {}
        if harness is None
        else trial_evidence.observation_identity(
            Path(case_dir),
            checks,
            harness,
            Path(workspace).parent / "plugin",
            case_digest=case_digest,
        )
    )
    return {"trial": trial.trial_id, "checks": results, **identity}


def report(results, run):
    lines = []
    for status, name, reason in results:
        lines.append(f"{status} {name}" + (f": {reason}" if status == SKIP else ""))
    usage = run.usage
    lines.append(
        f"USAGE requests={usage.requests} input={usage.input} output={usage.output}"
    )
    passed = sum(1 for r in results if r[0] == PASS)
    skipped = sum(1 for r in results if r[0] == SKIP)
    lines.append(
        f"SUMMARY {passed} of {len(results)} checks passed"
        + (f", {skipped} skipped" if skipped else "")
    )
    return lines


def document(harness, results, run):
    usage = run.usage
    return {
        "harness": harness,
        "checks": [{"name": n, "status": s, "reason": r} for s, n, r in results],
        "usage": {
            "requests": usage.requests,
            "input": usage.input,
            "output": usage.output,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("case_dir")
    parser.add_argument("harness")
    parser.add_argument("events")
    parser.add_argument("--workspace")
    parser.add_argument(
        "--probe-workspace",
        action="store_true",
        help="run bounded probes on explicitly trusted workspace code",
    )
    parser.add_argument(
        "--matched",
        action="store_true",
        help="grade a completed strict transcript for matched reconciliation",
    )
    judging.add_arguments(parser)
    parser.add_argument("--json", dest="json_path")
    try:
        args = parser.parse_args(argv)
        if args.matched and (
            not args.probe_workspace or args.harness not in transcript.READERS
        ):
            parser.error("--matched requires --probe-workspace and a supported harness")
        if args.probe_workspace and not args.workspace:
            parser.error("--probe-workspace requires an explicit --workspace")
    except SystemExit:
        return 2
    try:
        judge = judging.from_args(args)
    except ValueError as error:
        print(f"grade.py: {error}", file=sys.stderr)
        return 2
    try:
        checks = None
        if args.matched:
            from case_definition import scheduled_case

            checks = scheduled_case(Path(args.case_dir)).checks
        with (
            open(args.events, "rb")
            if args.matched
            else open(args.events, encoding="utf8") as handle
        ):
            lines = (
                transcript.read_stream(
                    args.harness, handle, args.workspace, strict=True
                )
                if args.matched
                else handle
            )
            results, run = grade(
                args.case_dir,
                args.harness,
                lines,
                args.workspace,
                judge,
                probe_workspace=args.probe_workspace,
                matched=args.matched,
                checks=checks,
            )
    except (ValueError, OSError) as error:
        print(f"grade.py: {error}", file=sys.stderr)
        return 2
    print("\n".join(report(results, run)))
    if args.json_path:
        Path(args.json_path).write_text(
            json.dumps(document(args.harness, results, run), indent=2) + "\n",
            encoding="utf8",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
