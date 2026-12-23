#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read an agent's event stream into harness-neutral calls, text and token usage.

One reader per harness turns the stream that harness writes (Claude Code stream-json, `opencode run --format json`,
`pi -p --mode json`) into the same Run, so one set of checks grades all three.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

import eval_json
import shell


@dataclass(frozen=True)
class Call:
    """One tool call and its result.

    kind is shell, edit, read, skill or other. name is the harness's own tool name. path is relative to the
    workspace when inside it. ok is False for an error result, a nonzero shell exit or no result. issued and
    answered order calls within one run: event positions for Claude and Pi, the tool's start and end times for
    OpenCode. answered is None for a call with no result. A Claude shell run in the background has its task
    notification as its result, not the note that it started. cwd is the call's starting directory, None after a cd that
    the reader cannot follow. message_id names the Claude Code message that sent the call, and is None for the other
    harnesses.
    """

    kind: str
    name: str
    command: str
    path: str
    skill: str
    output: str
    ok: bool
    issued: int | float | None
    answered: int | float | None
    cwd: str | None = None
    message_id: str | None = None
    tool_id: str | None = None
    exit_code: int | None = None
    result_count: int = 0
    invalid_reply: bool = False
    reported_stdout: str | None = None
    background_read: bool = False
    background_exit: int | None = None
    background_reader: str | None = None
    background_notice: int | None = None


@dataclass(frozen=True)
class Usage:
    """Model requests and tokens. input counts uncached, cache-read and cache-write tokens together."""

    requests: int
    input: int
    output: int


@dataclass(frozen=True)
class Run:
    """text is all assistant text joined by newlines, reply the last assistant text.

    roots are the directories that paths are made relative to: the workspace given, then the stream's own cwd.
    """

    workspace: str | None
    roots: tuple[str, ...]
    calls: tuple[Call, ...]
    text: str
    reply: str
    usage: Usage
    validated_completion: bool = False


NESTED_RECORD = "event stream contains a record that is nested too deeply"


class NestedEvent(ValueError):
    """An event is nested too deeply to decode. The model chooses that depth, so skipping the event could hide an edit."""


def events(lines):
    """Parse JSON lines, skipping blank and malformed ones."""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        except RecursionError as error:
            raise NestedEvent(NESTED_RECORD) from error
        if isinstance(event, dict):
            yield event


def claude_terminal_status(events):
    """Require one successful Claude Code result after substantive stream activity."""
    finished = False
    initialized = False
    session = None
    pending, seen = set(), set()
    bash, jobs, completed_jobs = {}, {}, {}
    started_tasks, foreground = set(), {}
    for event in events:
        kind = event.get("type")
        if kind == "error":
            return "failed", "Claude Code reported an error event"
        if finished and (
            kind in ("assistant", "user", "stream_event", "result")
            or kind == "system"
            and event.get("subtype") in ("task_started", "task_notification")
        ):
            return (
                "unscored",
                "Claude Code emitted trial activity after the terminal result",
            )
        if "session_id" in event:
            ident = event["session_id"]
            if (
                not isinstance(ident, str)
                or not ident
                or session is not None
                and ident != session
            ):
                return (
                    "unscored",
                    "Claude Code activity has a missing or conflicting session identity",
                )
            session = ident
        if kind == "system" and event.get("subtype") == "init":
            if initialized:
                return "unscored", "Claude Code reported a repeated session start"
            cwd = event.get("cwd")
            if (
                "session_id" not in event
                or not isinstance(cwd, str)
                or not posixpath.isabs(cwd)
            ):
                return (
                    "unscored",
                    "Claude Code session start lacks its identity or workspace",
                )
            initialized = True
        if not initialized and kind in ("assistant", "user", "stream_event", "result"):
            return (
                "unscored",
                "Claude Code emitted trial activity before its session start",
            )
        if kind == "system" and event.get("subtype") == "task_started":
            owner, task = (
                tool_id(event.get("tool_use_id")),
                tool_id(event.get("task_id")),
            )
            if (
                owner not in bash
                or not task
                or owner in started_tasks
                or owner in completed_jobs
                or owner not in pending
                and jobs.get(owner) != task
                or jobs.get(owner, task) != task
                or any(
                    other != owner and existing == task
                    for other, existing in jobs.items()
                )
            ):
                return (
                    "unscored",
                    "Claude Code background task start is unmatched or repeated",
                )
            jobs[owner] = task
            started_tasks.add(owner)
        if kind == "system" and event.get("subtype") == "task_notification":
            owner, task = (
                tool_id(event.get("tool_use_id")),
                tool_id(event.get("task_id")),
            )
            outcome = event.get("status")
            if (
                not task
                or jobs.get(owner) != task
                or owner in completed_jobs
                or outcome not in ("completed", "failed")
            ):
                return (
                    "unscored",
                    "Claude Code background task notification is unmatched or incomplete",
                )
            completed_jobs[owner] = (task, outcome)
        if kind in ("assistant", "user"):
            content = (event.get("message") or {}).get("content")
            if isinstance(content, list):
                report = event.get("tool_use_result")
                task = (
                    report.get("backgroundTaskId") if isinstance(report, dict) else None
                )
                if (
                    task is not None
                    and sum(block.get("type") == "tool_result" for block in content)
                    != 1
                ):
                    return (
                        "unscored",
                        "Claude Code background task launch lacks a unique tool reply",
                    )
                for block in content:
                    block_kind = block.get("type")
                    if kind == "assistant" and block_kind == "tool_use":
                        ident = tool_id(block.get("id"))
                        if ident is None or ident in seen:
                            return (
                                "unscored",
                                "Claude Code tool request has no unique identity",
                            )
                        pending.add(ident)
                        seen.add(ident)
                        if block.get("name") == "Bash":
                            explicit = (block.get("input") or {}).get(
                                "run_in_background", False
                            )
                            if type(explicit) is not bool:
                                return (
                                    "unscored",
                                    "Claude Code background task request is malformed",
                                )
                            bash[ident] = explicit
                    if kind == "user" and block_kind == "tool_result":
                        ident = tool_id(block.get("tool_use_id"))
                        if ident not in pending:
                            return (
                                "unscored",
                                "Claude Code tool result lacks an unanswered request",
                            )
                        pending.remove(ident)
                        if task is not None or bash.get(ident):
                            failed = block.get("is_error", False)
                            if task is None and failed is True:
                                continue
                            if (
                                ident not in bash
                                or failed is not False
                                or not tool_id(task)
                                or jobs.get(ident, task) != task
                                or any(
                                    other != ident and existing == task
                                    for other, existing in jobs.items()
                                )
                            ):
                                return (
                                    "unscored",
                                    "Claude Code background task launch lacks a unique identity",
                                )
                            jobs[ident] = task
                        elif ident in bash:
                            failed = block.get("is_error", False)
                            if type(failed) is not bool:
                                return (
                                    "unscored",
                                    "Claude Code shell tool reported a malformed exit status",
                                )
                            foreground[ident] = "failed" if failed else "completed"
        if kind != "result":
            continue
        subtype = event.get("subtype")
        if (
            event.get("is_error") is True
            or isinstance(subtype, str)
            and subtype.startswith("error")
        ):
            return "failed", "Claude Code reported a failed terminal result"
        if session is not None and event.get("session_id") != session:
            return (
                "unscored",
                "Claude Code terminal result belongs to a different session",
            )
        if pending:
            return (
                "unscored",
                "Claude Code terminal result left an unanswered tool request",
            )
        if (
            subtype != "success"
            or event.get("is_error") is not False
            or event.get("stop_reason") not in (None, "end_turn")
        ):
            return (
                "unscored",
                "Claude Code did not report a complete successful terminal result",
            )
        finished = True
    if not finished:
        return "unscored", "Claude Code did not emit a terminal result"
    if jobs != {owner: task for owner, (task, _) in completed_jobs.items()}:
        return (
            "unscored",
            "Claude Code did not emit matching completion for every background task",
        )
    if any(
        owner in foreground and foreground[owner] != status
        for owner, (_, status) in completed_jobs.items()
    ):
        return "unscored", "Claude Code foreground and background outcomes disagree"
    return "completed", None


def relative(path, *workspaces):
    """Return path relative to the first workspace that holds it, else path without a leading ./.

    A relative path starts from the first workspace, as the harness's tools take it from their working directory.
    """
    return _relative(path, workspaces, posixpath.normpath)


def relative_keeping_parents(path, *workspaces):
    """Like relative(), but keep .. components so they resolve after following directory links."""
    return _relative(path, workspaces, lambda absolute: str(PurePosixPath(absolute)))


def _relative(path, workspaces, normalize):
    path = path or ""
    first = next((workspace for workspace in workspaces if workspace), None)
    if path and first and not path.startswith("/"):
        path = posixpath.join(os.path.abspath(first), path)
    if path.startswith("/"):
        path = normalize(path)
        for workspace in workspaces:
            if not workspace:
                continue
            for root in _spellings(workspace):
                if path.startswith(root + "/"):
                    return path[len(root) + 1 :]
    while path.startswith("./"):
        path = path[2:]
    return path


def _spellings(directory):
    """Return the directory as given and resolved, each with and without a leading /private, and no trailing /."""
    spellings = {os.path.abspath(directory), os.path.realpath(directory)}
    return {
        root.rstrip("/")
        for root in spellings
        | {re.sub(r"^/private(?=/)", "", root) for root in spellings}
    }


def _within(path, directories):
    """Whether path is one of directories or inside one, however the directory is spelled."""
    return any(
        path == root or path.startswith(root + "/")
        for directory in directories
        if directory
        for root in _spellings(directory)
    )


def skill_of_path(path):
    """Return the skill name when path is a skills/<name>/SKILL.md file, else an empty string."""
    match = re.search(r"(?:^|/)skills/([^/]+)/SKILL\.md$", path or "")
    return match.group(1) if match else ""


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _run(roots, entries, texts, usage, *, replies=None):
    """Freeze the call dicts, relativising paths against each root. The first root is the run's workspace."""
    roots = tuple(root for root in roots if root)
    start_dir = os.path.abspath(roots[-1]) if roots else None
    calls = tuple(
        Call(
            # ty reads the union of every value as each field's type.
            **{  # ty: ignore[invalid-argument-type]
                **entry,
                "path": relative(entry["path"], *roots),
                "result_count": entry.get("result_count", 0)
                if replies is None
                else replies[entry["tool_id"]],
                "cwd": posixpath.join(start_dir or "", entry["cwd"])
                if entry.get("cwd")
                else start_dir,
            }
        )
        for entry in entries
    )
    texts = [text for text in texts if text]
    return Run(
        roots[0] if roots else None,
        roots,
        calls,
        "\n".join(texts),
        texts[-1] if texts else "",
        usage,
    )


def _entry(kind, name, command="", path="", skill="", output="", ok=False):
    return {
        "kind": kind,
        "name": name,
        "command": command,
        "path": path,
        "skill": skill,
        "output": output,
        "ok": ok,
        "issued": None,
        "answered": None,
    }


def tool_id(value):
    return value if isinstance(value, str) and value else None


def _text_arguments(arguments):
    """Return a tool call's text arguments. The model can send any JSON value, so another type counts as absent."""
    if not isinstance(arguments, dict):
        return {}
    return {name: value for name, value in arguments.items() if isinstance(value, str)}


def _reply(pending, replies, value):
    # Count replies even when the request has not appeared. A later well-formed pair with the same ID is ambiguous.
    ident = tool_id(value)
    if ident is None:
        return None
    replies[ident] += 1
    return pending.get(ident)


CLAUDE_EDITS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def _claude(records, workspace=None):
    """Read Claude Code stream-json. Assistant events repeat per content block under one message id.

    A shell run sent to the background, or moved there by Claude Code, ends with a task notification, which says
    whether it completed. Until then the run has no result, unless its launch failed, which means it never started.
    Each Read of its output file after that notification adds a copy of the shell call with that Read's text as its
    output.
    """
    pending, entries, texts, message_ids = {}, [], [], []
    replies = Counter()
    results, fallback = [], {}
    finished = {}  # output file of a background run that has ended -> its shell call
    exited = {}  # issue position of a main-session shell call -> whether it ran in the foreground and exited 0
    background = set()  # tool use ids of shell runs in the background
    background_launches = {}
    stream_cwd, working = None, []
    for position, event in enumerate(records):
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            stream_cwd = stream_cwd or event.get("cwd")
            directories = event.get("additional_directories")
            working += (
                [d for d in directories if isinstance(d, str)]
                if isinstance(directories, list)
                else []
            )
        elif (
            kind == "system"
            and event.get("subtype") == "task_notification"
            and event.get("output_file")
        ):
            call = _reply(pending, replies, event.get("tool_use_id"))
            if call is not None and call["kind"] == "shell":
                call.update(ok=event.get("status") == "completed", answered=position)
                finished[event["output_file"]] = (
                    call,
                    event.get("status"),
                    tool_id(event.get("task_id")),
                    position,
                )
        elif kind == "result" and isinstance(event.get("usage"), dict):
            results.append(event["usage"])
        elif kind == "assistant":
            message = event.get("message") or {}
            if message.get("id") and message["id"] not in message_ids:
                message_ids.append(message["id"])
            if isinstance(message.get("usage"), dict) and message.get("id"):
                fallback[message["id"]] = message["usage"]
            for block in message.get("content") or []:
                if block.get("type") == "text":
                    texts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    message_id = (
                        message.get("id")
                        if isinstance(message.get("id"), str)
                        else None
                    )
                    ident = tool_id(block.get("id"))
                    entries.append(
                        {
                            **_claude_call(block),
                            "issued": position,
                            "message_id": message_id or None,
                            "tool_id": ident,
                        }
                    )
                    pending[ident] = entries[-1]
                    if entries[-1]["kind"] == "shell":
                        arguments = block.get("input")
                        if isinstance(arguments, dict) and arguments.get(
                            "run_in_background"
                        ):
                            background.add(ident)
                        elif event.get("parent_tool_use_id") is None:
                            exited[position] = False
        elif kind == "user":
            content = (event.get("message") or {}).get("content")
            report = event.get("tool_use_result", {})
            for block in content if isinstance(content, list) else []:
                ident = tool_id(block.get("tool_use_id"))
                call = (
                    _reply(pending, replies, ident)
                    if block.get("type") == "tool_result"
                    else None
                )
                if call is not None:
                    if (
                        call["kind"] == "shell"
                        and isinstance(report, dict)
                        and report.get("backgroundTaskId")
                    ):
                        background.add(ident)
                        if (
                            tool_id(report["backgroundTaskId"])
                            and report.get("interrupted", False) is False
                            and report.get("returnCodeInterpretation", "") == ""
                            and block.get("is_error", False) is False
                        ):
                            background_launches[ident] = report["backgroundTaskId"]
                    if (
                        "is_error" in block
                        and type(block["is_error"]) is not bool
                        or call["kind"] == "shell"
                        and (ident in background or not _typed_foreground_reply(report))
                    ):
                        call["invalid_reply"] = True
                    if (
                        call["kind"] == "shell"
                        and isinstance(report, dict)
                        and isinstance(report.get("stdout"), str)
                    ):
                        call["reported_stdout"] = report["stdout"]
                    call["output"] = _text_of(block.get("content"))
                    if (
                        call["kind"] == "shell"
                        and ident not in background
                        and block.get("is_error") is True
                        and (status := _claude_error_exit(report, call["output"]))
                        is not None
                    ):
                        call.update(exit_code=status, invalid_reply=False)
                    if ident not in background or block.get("is_error"):
                        call.update(ok=not block.get("is_error"), answered=position)
                    if call["issued"] in exited:
                        exited[call["issued"]] = call["ok"] and _foreground_exit_zero(
                            report
                        )
                    owner = (
                        finished.get(call["path"])
                        if call["kind"] == "read" and call["ok"]
                        else None
                    )
                    if owner is not None:
                        # The Read numbers each line, and Claude Code ends the file with the run's exit line.
                        text = re.sub(r"(?m)^ *\d+\t", "", call["output"])
                        exit_line = re.search(
                            r"\n*\[exited with code (-?\d+)\]\n*\Z", text
                        )
                        if exit_line:
                            text = text[: exit_line.start()] + "\n"
                        original, outcome, task_id, notice = owner
                        entries.append(
                            {
                                **original,
                                "output": text,
                                "answered": position,
                                "background_exit": int(exit_line[1])
                                if exit_line
                                else None,
                                "background_reader": ident,
                                "background_notice": notice,
                                "background_read": task_id is not None
                                and outcome in ("completed", "failed")
                                and task_id
                                == background_launches.get(original["tool_id"]),
                            }
                        )
    usages = results or list(fallback.values())
    tokens_in = sum(
        u.get("input_tokens", 0)
        + u.get("cache_read_input_tokens", 0)
        + u.get("cache_creation_input_tokens", 0)
        for u in usages
    )
    tokens_out = sum(u.get("output_tokens", 0) for u in usages)
    usage = Usage(len(message_ids), tokens_in, tokens_out)
    run = _run((workspace, stream_cwd), entries, texts, usage, replies=replies)
    return replace(run, calls=tuple(_shell_directories(run, exited, working)))


def _foreground_exit_zero(report):
    """Whether a Bash result that is no error also stayed in the foreground and exited 0.

    Claude Code reports a run it sent to the background with its task id, and a nonzero exit it does not call an
    error, such as grep's 1, with its reading of the exit code.
    """
    report = report if isinstance(report, dict) else {}
    return not (
        report.get("backgroundTaskId") or report.get("returnCodeInterpretation")
    )


def _typed_foreground_reply(report):
    """Check supplied Claude Bash status fields before accepting typed checker evidence."""
    return (
        isinstance(report, dict)
        and report.get("interrupted", False) is False
        and report.get("backgroundTaskId", "") == ""
        and report.get("returnCodeInterpretation", "") == ""
        and isinstance(report.get("stdout", ""), str)
    )


def _claude_error_exit(report, output):
    """Read a foreground nonzero exit only when both native result fields agree."""
    if (
        not isinstance(report, str)
        or not report.startswith("Error: ")
        or report[7:] != output
    ):
        return None
    match = re.match(r"Exit code ([1-9][0-9]*)\n", output)
    return int(match[1]) if match else None


def _shell_directories(run, exited, working):
    """Yield the calls with each shell call's cwd set to the directory Claude Code's shell is in when it starts.

    The shell starts in the stream's directory and keeps its directory from one call to the next. After a main-session
    call that ran in the foreground and exited 0, it is where the call's literal cds end, or back at the start when that
    is outside the working directories. Claude Code's `Shell cwd was reset to` line is not read, because it arrives in
    the same text as the command's own output. A copy of a background run has its call's issue position and starts
    where that call did.
    """
    start = os.path.abspath(run.roots[-1]) if run.roots else None
    directory, starts = start, {}
    for call in run.calls:
        if call.kind != "shell":
            yield call
            continue
        if call.issued not in starts:
            starts[call.issued] = directory
            if exited.get(call.issued):
                end = shell.effects(call.command, directory).directory
                directory = (
                    end
                    if end is None or _within(end, (*run.roots, *working))
                    else start
                )
        yield replace(call, cwd=starts[call.issued])


def _claude_call(block):
    name, args = block.get("name", ""), _text_arguments(block.get("input"))
    path = args.get("file_path") or args.get("notebook_path") or ""
    if name == "Bash":
        return _entry("shell", name, command=args.get("command", ""))
    if name in CLAUDE_EDITS:
        return _entry("edit", name, path=path)
    if name == "Read":
        return _entry("read", name, path=path)
    if name == "Skill":
        return _entry("skill", name, skill=args.get("skill", "").split(":", 1)[-1])
    return _entry("other", name)


OPENCODE_EDITS = {"edit", "write", "multiedit", "patch", "apply_patch"}


def opencode_tool_identity(part):
    """Read the provider call identity from either recorded OpenCode envelope."""
    if "partID" not in part:
        return tool_id(part.get("callID"))
    ident = tool_id(part.get("id"))
    part_id = tool_id(part.get("partID"))
    if ident is None or part_id is None or ident == part_id:
        return None
    if "callID" in part and tool_id(part["callID"]) != ident:
        return None
    return ident


def _opencode(records, workspace=None, *, strict=False):
    """Read `opencode run --format json`. Events carry no cwd, so the workspace is passed in.

    A tool part arrives when its tool has finished, so its start and end times order the calls. If any part lacks
    them, every call uses the order of the parts instead. In a strict reading, whose progress updates are already
    validated by call ID, the completion is the one call and the first activity gives its issue order.
    """
    entries, texts, positions = [], [], []
    tool_positions, tool_starts = {}, {}
    requests = tokens_in = tokens_out = 0
    for position, event in enumerate(records):
        part = event.get("part") or {}
        if event.get("type") == "text":
            texts.append(part.get("text", ""))
        elif event.get("type") == "step_finish":
            counts = part.get("tokens") or {}
            cache = counts.get("cache") or {}
            requests += 1
            tokens_in += (
                counts.get("input", 0) + cache.get("read", 0) + cache.get("write", 0)
            )
            tokens_out += counts.get("output", 0) + counts.get("reasoning", 0)
        elif event.get("type") == "tool_use":
            issued = position
            if strict:
                state = part.get("state") or {}
                ident = opencode_tool_identity(part)
                issued = tool_positions.setdefault(ident, position)
                start = (state.get("time") or {}).get("start")
                if isinstance(start, (int, float)):
                    tool_starts.setdefault(ident, start)
                if state.get("status") not in ("completed", "error"):
                    continue
            for entry in _opencode_calls(part):
                if strict and ident in tool_starts:
                    entry["issued"] = tool_starts[ident]
                entries.append(entry)
                positions.append((issued, position))
    if not all(
        isinstance(e["issued"], (int, float))
        and isinstance(e["answered"], (int, float))
        for e in entries
    ):
        for index, (entry, (issued, answered)) in enumerate(zip(entries, positions)):
            entry["issued"], entry["answered"] = (
                (issued, answered) if strict else (index, index)
            )
    return _run((workspace,), entries, texts, Usage(requests, tokens_in, tokens_out))


# A patch names each file it changes on a line of its own text, as `*** Update File: src/lib.rs`.
PATCH_FILE = re.compile(
    r"(?m)^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$"
)


def _opencode_calls(part):
    """Return the calls of one tool part: one edit for each file that a patch names, else one call."""
    state = part.get("state") or {}
    args, time = _text_arguments(state.get("input")), state.get("time") or {}
    call = {
        **_opencode_call(part),
        "issued": time.get("start"),
        "answered": time.get("end"),
        "tool_id": tool_id(part.get("callID")) or tool_id(part.get("id")),
        "result_count": int(state.get("status") in ("completed", "error")),
    }
    if call["kind"] != "edit" or call["path"]:
        return [call]
    return [
        {**call, "path": path}
        for path in PATCH_FILE.findall(args.get("patchText") or "")
    ] or [call]


def _opencode_call(part):
    name, state = part.get("tool", ""), part.get("state") or {}
    args = _text_arguments(state.get("input"))
    failed = state.get("status") != "completed"
    output = state.get("error") if failed else state.get("output")
    output = output if isinstance(output, str) else ""
    path = args.get("path") or args.get("filePath") or ""
    if name == "shell":
        outer = state.get("metadata", {})
        metadata = outer.get("metadata", {}) if isinstance(outer, dict) else None
        malformed = not isinstance(metadata, dict)
        metadata = {} if malformed else metadata
        exit_code = metadata.get("exit")
        call = _entry(
            "shell",
            name,
            command=args.get("command", ""),
            output=output,
            ok=not failed and exit_code in (None, 0),
        )
        return {
            **call,
            "cwd": args.get("workdir"),
            "exit_code": exit_code if not failed and type(exit_code) is int else None,
            "invalid_reply": failed
            or malformed
            or "exit" in metadata
            and type(exit_code) is not int,
        }
    if name in OPENCODE_EDITS:
        return _entry("edit", name, path=path, output=output, ok=not failed)
    if name == "read":
        return _entry("read", name, path=path, output=output, ok=not failed)
    if name == "skill":
        return _entry(
            "skill", name, skill=args.get("id", ""), output=output, ok=not failed
        )
    return _entry("other", name, output=output, ok=not failed)


PI_EDITS = {"edit", "write"}


def _pi(records, workspace=None):
    """Read `pi -p --mode json`, using only message_end events."""
    pending, entries, texts = {}, [], []
    replies = Counter()
    requests = tokens_in = tokens_out = 0
    stream_cwd = None
    for position, event in enumerate(records):
        if event.get("type") == "session":
            stream_cwd = stream_cwd or event.get("cwd")
        if event.get("type") != "message_end":
            continue
        message = event.get("message") or {}
        if message.get("role") == "assistant":
            usage = message.get("usage") or {}
            requests += 1
            tokens_in += (
                usage.get("input", 0)
                + usage.get("cacheRead", 0)
                + usage.get("cacheWrite", 0)
            )
            tokens_out += usage.get("output", 0)
            for part in message.get("content") or []:
                if part.get("type") == "text":
                    texts.append(part.get("text", ""))
                elif part.get("type") == "toolCall":
                    ident = tool_id(part.get("id"))
                    entries.append(
                        {**_pi_call(part), "issued": position, "tool_id": ident}
                    )
                    pending[ident] = entries[-1]
        elif message.get("role") == "toolResult":
            call = _reply(pending, replies, message.get("toolCallId"))
            if call is None:
                continue
            call.update(
                output=_text_of(message.get("content")),
                ok=not message.get("isError"),
                answered=position,
            )
            if (
                message.get("toolName") != call["name"]
                or "isError" in message
                and type(message["isError"]) is not bool
            ):
                call["invalid_reply"] = True
    return _run(
        (workspace, stream_cwd),
        entries,
        texts,
        Usage(requests, tokens_in, tokens_out),
        replies=replies,
    )


def _pi_call(part):
    name, args = part.get("name", ""), _text_arguments(part.get("arguments"))
    path = (args.get("path") or "").removeprefix(
        "@"
    )  # Pi's file tools drop one leading @
    if name == "bash":
        return _entry("shell", name, command=args.get("command") or "")
    if name in PI_EDITS:
        return _entry("edit", name, path=path)
    if name == "read":
        skill = skill_of_path(path)
        return _entry("skill" if skill else "read", name, path=path, skill=skill)
    return _entry("other", name)


def read_claude(lines, workspace=None):
    return _claude(events(lines), workspace)


def read_opencode(lines, workspace=None):
    return _opencode(events(lines), workspace)


def read_pi(lines, workspace=None):
    return _pi(events(lines), workspace)


READERS = {"claude": read_claude, "opencode": read_opencode, "pi": read_pi}


@dataclass(frozen=True)
class Stream:
    status: str
    problem: str | None
    legacy: Run
    attribution: Run | None


MALFORMED = (
    AttributeError,
    TypeError,
    ValueError,
    RecursionError,
    KeyError,
    IndexError,
)


def diagnostic_prefix(reader, records, workspace):
    """Recover the readable prefix if nested fields break event normalization."""
    good, bad = 0, len(records)
    result = reader([], workspace)
    while bad - good > 1:
        middle = (good + bad) // 2
        try:
            result = reader(records[:middle], workspace)
        except MALFORMED:
            bad = middle
        else:
            good = middle
    return result


MALFORMED_RECORD = "event stream contains an incomplete or malformed record"


def bounded_lines(lines):
    """Yield lines, reading a file no further than one byte or character past the event limit."""
    if not hasattr(lines, "readline"):
        yield from lines
        return
    while line := lines.readline(eval_json.EVENT_LIMIT + 1):
        yield line


class OversizedEvent(ValueError):
    """An event line is longer than the limit for one event."""


def strict_events(lines):
    """Yield each event, refusing an over-limit line before decoding it."""
    for number, line in enumerate(bounded_lines(lines), 1):
        if len(line) > eval_json.EVENT_LIMIT:
            limit = eval_json.EVENT_LIMIT // 2**20
            raise OversizedEvent(
                f"event line {number} exceeds the {limit} MiB limit for one event"
            )
        if isinstance(line, bytes):
            line = line.decode("utf8")
        if line.strip():
            yield eval_json.strict_object(line, limit=eval_json.EVENT_LIMIT)


def read_stream(harness, lines, workspace=None, *, strict):
    """Decode once. Keep the valid prefix for diagnostics on malformed or over-limit input."""
    records = []
    refusal = None
    if strict:
        try:
            records.extend(strict_events(lines))
        except OversizedEvent as error:
            refusal = str(error)
        except RecursionError:
            refusal = NESTED_RECORD
        except (TypeError, ValueError):
            refusal = MALFORMED_RECORD
    else:
        try:
            records.extend(events(lines))
        except NestedEvent as error:
            refusal = str(error)
    try:
        if harness == "claude":
            status, problem = claude_terminal_status(records)
        elif strict and harness == "opencode":
            status, problem = strict_opencode_status(records)
        else:
            status, problem = classify_stream(harness, records, strict=strict)
    except MALFORMED:
        status, problem = "unscored", None
        refusal = MALFORMED_RECORD

    reader = {"claude": _claude, "pi": _pi, "opencode": _opencode}[harness]
    try:
        legacy = reader(records, workspace)
    except MALFORMED:
        legacy = diagnostic_prefix(reader, records, workspace)
        refusal = MALFORMED_RECORD
    attribution = legacy if strict else None
    if strict and not refusal and status == "completed" and harness == "opencode":
        try:
            attribution = _opencode(records, workspace, strict=True)
        except MALFORMED:
            refusal = MALFORMED_RECORD
    if refusal and status != "failed":
        status, problem = "unscored", refusal
    if status == "completed" and attribution is not None:
        attribution = replace(attribution, validated_completion=True)
    return Stream(status, problem, legacy, attribution)


def strict_opencode_status(events):
    """Qualify only a terminal event tied to an open, identified model step."""
    message_id = None
    step_open = False
    stopped = False
    session_id = None
    tool_status = {}
    tool_owners = {}
    part_owners = {}
    tool_inputs = {}
    for event in events:
        kind = event.get("type")
        if kind == "error":
            return "failed", "OpenCode reported an error event"
        part = event.get("part") or {}
        for source in (event, part):
            if "sessionID" in source:
                reported = source["sessionID"]
                if (
                    not isinstance(reported, str)
                    or not reported
                    or session_id is not None
                    and reported != session_id
                ):
                    return (
                        "unscored",
                        "OpenCode activity has a missing or conflicting session identity",
                    )
                session_id = reported
        if kind not in ("step_start", "text", "reasoning", "tool_use", "step_finish"):
            continue
        if "sessionID" not in event and "sessionID" not in part:
            return "unscored", "OpenCode activity has no session identity"
        ident = part.get("messageID")
        if not isinstance(ident, str) or not ident:
            return "unscored", "OpenCode activity is missing a message identity"
        if kind == "tool_use":
            tool_id = opencode_tool_identity(part)
            details = part.get("state") or {}
            state = details.get("status")
            if not isinstance(tool_id, str) or not tool_id:
                return (
                    "unscored",
                    "event stream contains tool activity without an identity",
                )
            if tool_id not in tool_owners and (ident != message_id or stopped):
                return "unscored", "OpenCode tool call has no matching model step"
            part_id = part.get("partID")
            if (
                part_id is not None
                and part_owners.setdefault(part_id, tool_id) != tool_id
            ):
                return "unscored", "OpenCode tool part was shared by different calls"
            owner = (ident, part.get("tool"), part_id)
            if tool_owners.setdefault(tool_id, owner) != owner:
                return (
                    "unscored",
                    "OpenCode tool activity changed its message or tool identity",
                )
            if state not in ("pending", "running", "completed", "error"):
                return "unscored", "OpenCode tool activity has an unsupported status"
            previous = tool_status.get(tool_id)
            if previous in ("completed", "error") or (
                previous == "running" and state == "pending"
            ):
                return (
                    "unscored",
                    "OpenCode tool activity repeated a result or returned to an earlier status",
                )
            inputs = details.get("input", {})
            if not isinstance(inputs, dict):
                return "unscored", "OpenCode tool activity has malformed input"
            if (inputs or state != "pending") and tool_inputs.setdefault(
                tool_id, inputs
            ) != inputs:
                return "unscored", "OpenCode tool activity changed its input"
            tool_status[tool_id] = state
            stopped = False
        elif kind == "step_finish":
            if not step_open or ident != message_id:
                return (
                    "unscored",
                    "OpenCode terminal event does not match an open model step",
                )
            reason = part.get("reason")
            if reason not in ("stop", "tool-calls"):
                return terminal_status("OpenCode", reason, strict=True)
            step_open = False
            stopped = reason == "stop"
        else:
            if step_open and (kind == "step_start" or ident != message_id):
                return (
                    "unscored",
                    "OpenCode opened a new request before finishing the prior step",
                )
            if not step_open and ident == message_id and kind != "step_start":
                return (
                    "unscored",
                    "OpenCode emitted response content after the terminal event",
                )
            message_id = ident
            step_open = True
            stopped = False
    if (
        step_open
        or not stopped
        or any(state in ("pending", "running") for state in tool_status.values())
    ):
        return "unscored", "event stream ended without a complete OpenCode response"
    return "completed", None


def pi_tool_activity(event):
    kind = event.get("type")
    if kind in ("tool_execution_start", "tool_execution_update", "tool_execution_end"):
        complete = kind == "tool_execution_end"
        return (
            (
                event.get("toolCallId"),
                "end" if complete else "start",
                event.get("isError"),
            ),
        )
    if kind == "message_end":
        message = event.get("message") or {}
        if message.get("role") == "toolResult":
            return ((message.get("toolCallId"), "result", message.get("isError")),)
        if message.get("role") == "assistant":
            return tuple(
                (part.get("id"), "request", None)
                for part in message.get("content") or ()
                if isinstance(part, dict) and part.get("type") == "toolCall"
            )
    return ()


def classify_stream(harness, events, *, strict=False):
    """Recognize harness errors and missing or truncated final model requests."""
    finished = False
    pending = False
    finish_reason = None
    open_tools = set()
    unreported_tools = set()
    reported_tools = set()
    tool_status = {}
    for event in events:
        for ident, phase, failed in pi_tool_activity(event) if strict else ():
            if not isinstance(ident, str) or not ident:
                return (
                    "unscored",
                    "event stream contains tool activity without an identity",
                )
            if phase == "result" and ident not in unreported_tools:
                return "unscored", "Pi tool result has no matching unanswered request"
            if phase == "result" and type(failed) is not bool:
                return "unscored", "Pi tool result is missing a boolean error status"
            if failed is not None and (
                type(failed) is not bool
                or tool_status.setdefault(ident, failed) != failed
            ):
                return (
                    "unscored",
                    "event stream contains conflicting tool result statuses",
                )
            if phase == "request":
                unreported_tools.add(ident)
            elif phase == "start":
                open_tools.add(ident)
            else:
                open_tools.discard(ident)
                if phase == "result":
                    unreported_tools.discard(ident)
                    reported_tools.add(ident)
                elif ident in reported_tools:
                    # Pi may publish a matching execution-end notice after the tool result.
                    continue
            pending = True
        kind = event.get("type")
        if harness == "opencode":
            if kind == "error":
                return "failed", "OpenCode reported an error event"
            if kind == "step_start":
                pending = True
            elif kind == "step_finish":
                part = event.get("part")
                finish_reason = part.get("reason") if isinstance(part, dict) else None
                finished = True
                pending = False
        elif strict and kind == "error":
            return "failed", "Pi reported an error event"
        elif (
            kind in ("message_start", "message_end")
            or strict
            and kind == "message_update"
        ):
            message = event.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                pending = kind != "message_end"
                if not pending:
                    finish_reason = message.get("stopReason")
                    if strict and finish_reason not in ("stop", "toolUse"):
                        return terminal_status("Pi", finish_reason, strict=True)
                    finished = True
    if pending or open_tools or unreported_tools:
        return "unscored", "event stream ended with an unfinished model request"
    if not finished:
        return "unscored", "event stream contains no finished model request"
    return terminal_status(
        "OpenCode" if harness == "opencode" else "Pi", finish_reason, strict=strict
    )


def terminal_status(display_name, finish_reason, *, strict):
    if finish_reason in ("error", "aborted"):
        return (
            "failed",
            f"{display_name} reported a final stop reason of {finish_reason}",
        )
    if finish_reason == "length":
        return (
            "unscored",
            f"{display_name} truncated the final model response at its output limit",
        )
    if finish_reason in ("tool-calls", "toolUse"):
        return (
            "unscored",
            f"{display_name} did not finish the model response after a tool call",
        )
    if strict and finish_reason != "stop":
        return "unscored", f"{display_name} did not report a successful terminal stop"
    return "completed", None
