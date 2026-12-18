#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run the end-to-end cases on OpenCode or Pi and grade each run with the harness-neutral checks.

    python3 -I evals/lib/run.py --harness opencode|pi (--model <provider/model> | --local-qwen)
        [--case NAME]... [--runs N]
        [--out DIR] [--probe-workspace] [--judge CMD [--judge-protocol evidence-first --judge-retry CMD]]

Each run gets its own home, workspace and copied plugin. Use --isolated-tools for promotion trials with
an isolated agent filesystem and a runner-owned command journal.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import evidence
import grade
import isolated_trial
import judging
import transcript
from eval_package import copy_package
from probes import ProbeUnavailable

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
SCAFFOLD_TIMEOUT_SECONDS = 1800
HARNESSES = ("opencode", "pi")
# OpenCode's permission actions for its subagent and question tools, confirmed with `opencode debug agents`, and for
# execute, whose code can create automations that outlive the run. Denying execute takes it out of the agent's tools.
OPENCODE_DENIED = {"question": "deny", "subagent": "deny", "execute": "deny"}
LOCAL_QWEN_ID = "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"
LOCAL_QWEN_MODEL = f"splash/{LOCAL_QWEN_ID}"
LOCAL_QWEN_URL = "http://127.0.0.1:8000/v1"


@dataclass(frozen=True)
class CaseResult:
    directory: Path
    status: Literal["completed", "failed", "timeout", "unscored"]
    problem: str | None = None
    grades: dict | None = None
    observations: dict | None = None


def execution_block(yaml_text):
    """Return the lines of the case's top-level execution: mapping."""
    lines = yaml_text.splitlines()
    for start, line in enumerate(lines):
        if line.rstrip() == "execution:":
            block = []
            for row in lines[start + 1 :]:
                if row.strip() and not row.startswith(" "):
                    break
                block.append(row)
            return block
    raise ValueError("case.yaml has no execution: block")


def case_prompt(yaml_text):
    """Return execution.prompt, a `|` block scalar, with its common indent removed and one trailing newline."""
    block = execution_block(yaml_text)
    key_indent = min(
        (
            len(row) - len(row.lstrip())
            for row in block
            if row.strip() and not row.lstrip().startswith("#")
        ),
        default=0,
    )
    for i, row in enumerate(block):
        if not re.fullmatch(" " * key_indent + r"prompt: *\| *", row):
            continue
        body = []
        for line in block[i + 1 :]:
            if line.strip() and len(line) - len(line.lstrip()) <= key_indent:
                break
            body.append(line)
        indents = [len(line) - len(line.lstrip()) for line in body if line.strip()]
        if not indents:
            break
        width = indents[0]
        if min(indents) != width:
            raise ValueError("case.yaml has inconsistent execution.prompt indentation")
        return "\n".join(line[width:] for line in body).rstrip("\n") + "\n"
    raise ValueError("case.yaml has no execution.prompt block scalar")


def case_timeout(yaml_text):
    for row in execution_block(yaml_text):
        match = re.match(r"^\s+timeout_seconds:\s*(\d+)\s*$", row)
        if match:
            return int(match.group(1))
    raise ValueError("case.yaml has no execution.timeout_seconds")


def real_home():
    return pwd.getpwuid(os.getuid()).pw_dir


def agent_env(home):
    """Return the scaffold's and the agent's environment: HOME, PATH and a few settings, never the caller's tokens.

    The agent runs with its tools approved and no sandbox. NODE_USE_SYSTEM_CA and the PI_ settings keep the
    caller's certificate trust and opt-outs for the harnesses. The skills' own TLC_, KANI_ and JAVA settings stay
    out, so every run uses their defaults.
    """
    passed = {
        "TMPDIR": os.environ.get("TMPDIR"),
        "USER": os.environ.get("USER"),
        "LOGNAME": os.environ.get("LOGNAME"),
        "SHELL": os.environ.get("SHELL"),
        "LANG": os.environ.get("LANG"),
        "TERM": os.environ.get("TERM"),
        "NODE_USE_SYSTEM_CA": os.environ.get("NODE_USE_SYSTEM_CA"),
        "PI_OFFLINE": os.environ.get("PI_OFFLINE"),
        "PI_SKIP_VERSION_CHECK": os.environ.get("PI_SKIP_VERSION_CHECK"),
        "PI_TELEMETRY": os.environ.get("PI_TELEMETRY"),
    }
    env = {name: value for name, value in passed.items() if value is not None}
    env["HOME"] = str(home)
    env["PATH"] = f"{home / '.local/bin'}{os.pathsep}{os.environ.get('PATH', '')}"
    return env


def opencode_command(model, prompt):
    return [
        "opencode",
        "run",
        "--standalone",
        "--format",
        "json",
        "--auto",
        "--model",
        model,
        prompt,
    ]


def opencode_env(env, home, plugin, real, *, local_qwen=False):
    config = {"plugin": [f"file://{plugin}"], "permission": OPENCODE_DENIED}
    data_home = home if local_qwen else Path(real)
    if local_qwen:
        config["provider"] = {
            "splash": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Local Qwen 4",
                "options": {"baseURL": LOCAL_QWEN_URL},
                "models": {
                    LOCAL_QWEN_ID: {
                        "name": "Qwen 4",
                        "limit": {"context": 131072, "output": 8192},
                        "tool_call": True,
                    },
                },
            },
        }
    env.update(
        {
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(data_home / ".local/share"),
            "XDG_CACHE_HOME": str(Path(real) / ".cache"),
            "XDG_STATE_HOME": str(data_home / ".local/state"),
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_CONFIG_CONTENT": json.dumps(config),
        }
    )
    return env


def pi_prompt_files(real):
    """Return the files in Pi's agent dir that Pi adds to the system prompt whatever flags it is given."""
    agent = Path(real) / ".pi/agent"
    return [
        str(agent / name)
        for name in ("SYSTEM.md", "APPEND_SYSTEM.md")
        if (agent / name).exists()
    ]


def pi_command(model, prompt, plugin, real):
    skills = [
        arg
        for name in ("formal-verify", "setup")
        for arg in ("--skill", str(plugin / "skills" / name))
    ]
    return [
        "pi",
        "-p",
        "--mode",
        "json",
        "--model",
        model,
        "--agent-dir",
        str(Path(real) / ".pi/agent"),
        "--no-session",
        "--no-context-files",
        "--no-skills",
        "--no-extensions",
        "--no-prompt-templates",
        "--no-themes",
        "--no-mcp",
        *skills,
        prompt,
    ]


def launch(command, env, workspace, events, stderr, timeout):
    """Run the agent with no stdin and a hard timeout. Return (status, problem)."""
    with open(events, "wb") as out, open(stderr, "wb") as err:
        try:
            process = subprocess.Popen(
                command,
                cwd=workspace,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        except OSError as error:
            return "failed", f"could not start {command[0]}: {error}"
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            return "timeout", f"timed out after {timeout} seconds"
        # Background jobs the agent left stay in its group and could still write to the workspace while it is graded.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.returncode != 0:
        return "failed", f"exited with status {process.returncode}"
    return "completed", None


def stream_status(harness, lines, *, strict=False):
    try:
        events = (
            (evidence.strict_object(line) for line in lines if line.strip())
            if strict
            else transcript.events(lines)
        )
        if harness == "claude":
            return transcript.claude_terminal_status(events)
        if strict and harness == "opencode":
            return strict_opencode_status(events)
        return classify_stream(harness, events, strict=strict)
    except (AttributeError, TypeError, ValueError, RecursionError):
        return "unscored", "event stream contains an incomplete or malformed record"


def strict_opencode_status(events):
    """Qualify only a terminal event tied to an open, identified model step."""
    message_id = None
    step_open = False
    stopped = False
    session_id = None
    tool_status = {}
    tool_owners = {}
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
            tool_id = part.get("callID")
            details = part.get("state") or {}
            state = details.get("status")
            if not isinstance(tool_id, str) or not tool_id:
                return (
                    "unscored",
                    "event stream contains tool activity without an identity",
                )
            if tool_id not in tool_owners and (ident != message_id or stopped):
                return "unscored", "OpenCode tool call has no matching model step"
            owner = (ident, part.get("tool"))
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


def prepare_case(root, case_dir, run_dir):
    yaml_text = (case_dir / "case.yaml").read_text(encoding="utf8")
    prompt, timeout = case_prompt(yaml_text).rstrip("\n"), case_timeout(yaml_text)
    home, workspace, plugin = (
        run_dir / "home",
        run_dir / "home/cwd",
        run_dir / "home/plugin",
    )
    workspace.mkdir(parents=True)
    (home / ".local/bin").mkdir(parents=True)
    copy_package(root, plugin)
    return prompt, timeout, home, workspace, plugin, agent_env(home)


def trial_recipes(checks, workspace, plugin):
    names = dict.fromkeys(
        check["probe"] for check in checks if check["kind"] == "verification_result"
    )
    recipes = []
    for name in names:
        try:
            recipes.append(grade.RESULT_PROBES[name](workspace, plugin))
        except ProbeUnavailable:
            # A baseline package may genuinely lack the candidate helper.
            continue
    return recipes


def provider_files(harness):
    if harness == "opencode":
        return (".local/share/opencode/opencode.db", ".local/share/opencode/auth.json")
    return (".pi/agent/auth.json",)


def stage_provider_auth(harness, source, home):
    """Use an explicitly selected, dedicated credential profile in an isolated trial."""
    if source is None:
        return
    profile = Path(source).resolve(strict=True)
    home = Path(home).resolve(strict=True)
    for relative in provider_files(harness):
        auth = profile / relative
        if not auth.is_file():
            continue
        auth = auth.resolve(strict=True)
        if not auth.is_relative_to(profile):
            raise ValueError(
                "provider credentials must reside in the dedicated profile"
            )
        target = home / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.parent.resolve() != target.parent:
            raise ValueError("provider credentials need a regular trial directory")
        target.touch(mode=0o600, exist_ok=False)
        if target.suffix == ".db":
            # Take a consistent snapshot, including committed changes in a SQLite WAL.
            with (
                closing(sqlite3.connect(auth.as_uri() + "?mode=ro", uri=True)) as saved,
                closing(sqlite3.connect(target)) as local,
            ):
                saved.backup(local)
        else:
            shutil.copyfile(auth, target)
        return
    raise ValueError("the dedicated profile has no supported provider credential file")


def remove_provider_auth(harness, home):
    home = Path(home).resolve(strict=True)
    for relative in provider_files(harness):
        target = home / relative
        # The agent could have replaced a parent directory with a symlink.
        if target.parent.resolve() != target.parent:
            continue
        suffixes = (
            ("", "-wal", "-shm", "-journal") if target.suffix == ".db" else ("", ".bak")
        )
        for suffix in suffixes:
            target.with_name(target.name + suffix).unlink(missing_ok=True)


def run_case(
    root,
    name,
    harness,
    model,
    out_dir,
    judge,
    real,
    *,
    probe_workspace=False,
    local_qwen=False,
    isolated_tools=None,
    trial_id=None,
    checks=None,
):
    """Run and grade one case, preserving the directory and any partial grades when it fails."""
    if isolated_tools is not None and not probe_workspace:
        raise ValueError("--isolated-tools requires --probe-workspace")
    if trial_id is not None and isolated_tools is None:
        raise ValueError("a reserved trial identity requires isolated tools")
    case_dir = root / "evals" / name
    run_dir = Path(tempfile.mkdtemp(prefix=f"{name}-{harness}-", dir=out_dir))
    scaffold_log = run_dir / "scaffold.log"
    try:
        prompt, timeout, home, workspace, plugin, env = prepare_case(
            root, case_dir, run_dir
        )
        with open(scaffold_log, "wb") as log:
            scaffold = subprocess.run(
                ["bash", str(case_dir / "scaffold.sh")],
                check=False,
                cwd=workspace,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=SCAFFOLD_TIMEOUT_SECONDS,
            )
    except subprocess.TimeoutExpired:
        return CaseResult(
            run_dir, "timeout", f"scaffold.sh timed out; see {scaffold_log}"
        )
    except (OSError, ValueError) as error:
        return CaseResult(run_dir, "failed", f"could not prepare case: {error}")
    if scaffold.returncode != 0:
        return CaseResult(
            run_dir,
            "failed",
            f"scaffold.sh exited with status {scaffold.returncode}; see {scaffold_log}",
        )
    events = run_dir / "events.jsonl"
    observations = None
    status, problem = None, None
    try:
        if checks is None or trial_id is not None:
            checks = grade.load_checks(case_dir, strict=trial_id is not None)
        case_digest = (
            evidence.case_sha256(case_dir, history=evidence.fixture_history(case_dir))
            if trial_id is not None
            else None
        )
        with ExitStack() as stack:
            trial = None
            source = real
            real = home if isolated_tools is not None else real or real_home()
            if harness == "opencode":
                command = opencode_command(model, prompt)
                opencode_env(env, home, plugin, real, local_qwen=local_qwen)
            else:
                command = pi_command(model, prompt, plugin, real)
            if isolated_tools is not None:
                deadline = time.monotonic() + timeout
                recipes = trial_recipes(checks, workspace.resolve(), plugin)
                trial, wrap, finish = stack.enter_context(
                    isolated_trial.start_trial(
                        home,
                        isolated_tools,
                        recipes,
                        env,
                        deadline,
                        (
                            root,
                            case_dir,
                            case_dir / "case.yaml",
                            case_dir / "checks.json",
                        ),
                        trial_id=trial_id,
                    )
                )
                stack.callback(remove_provider_auth, harness, home)
                if not local_qwen:
                    stage_provider_auth(harness, source, home)
                command = wrap(command)
                timeout = max(0, deadline - time.monotonic())
            status, problem = launch(
                command, env, workspace, events, run_dir / "stderr.txt", timeout
            )
            if trial is not None:
                finish()
            with events.open(encoding="utf8", errors="replace") as handle:
                if status == "completed":
                    status, problem = stream_status(
                        harness, handle, strict=trial is not None
                    )
                    handle.seek(0)
                live_judge = judge
                judge_skip_reason = None
                if trial is not None:
                    if harness == "opencode" and status == "completed":
                        parsed = transcript.read_opencode(
                            handle, str(workspace), isolated=True
                        )
                    else:
                        parsed = transcript.READERS[harness](handle, str(workspace))
                    observations = grade.trial_observations(
                        case_dir,
                        parsed,
                        workspace,
                        trial,
                        checks=checks,
                        case_digest=case_digest,
                        completed=status == "completed",
                        harness=harness if trial_id is not None else None,
                    )
                    trial.seal(events, observations)
                    observed = observations["checks"]
                    if not observed or any(
                        check["status"] != grade.PASS for check in observed
                    ):
                        live_judge = None
                        if judge is not None:
                            judge_skip_reason = "judging requires passing independent execution observations"
                    handle.seek(0)
                results, run = grade.grade(
                    case_dir,
                    harness,
                    handle,
                    str(workspace),
                    live_judge,
                    probe_workspace=probe_workspace,
                    executable_checks=trial is None or status == "completed",
                    judge_skip_reason=judge_skip_reason,
                    checks=checks,
                )
            grades = grade.document(harness, results, run)
            (run_dir / "grades.json").write_text(
                json.dumps(grades, indent=2) + "\n", encoding="utf8"
            )
            if observations is not None:
                (run_dir / "observations.json").write_text(
                    json.dumps(observations, indent=2) + "\n", encoding="utf8"
                )
    except (
        grade.UsageError,
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        sqlite3.Error,
    ) as error:
        if status is None:
            return CaseResult(
                run_dir, "failed", f"could not prepare or capture agent output: {error}"
            )
        detail = f"could not grade run: {error}"
        if problem:
            return CaseResult(run_dir, status, f"{problem}; {detail}")
        return CaseResult(run_dir, "unscored", detail)
    print(f"== {name} ({harness}, {model})")
    print("\n".join(grade.report(results, run)))
    return CaseResult(run_dir, status, problem, grades, observations)


def case_names(root, wanted):
    available = sorted(p.parent.name for p in (root / "evals").glob("*/case.yaml"))
    unknown = [name for name in wanted if name not in available]
    if unknown:
        raise grade.UsageError(
            f"unknown case {', '.join(unknown)}; available: {', '.join(available)}"
        )
    return wanted or available


def add_arguments(parser):
    parser.add_argument("--harness", required=True, choices=HARNESSES)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument(
        "--probe-workspace",
        action="store_true",
        help="run bounded probes on the agent's workspace code",
    )
    parser.add_argument(
        "--isolated-tools",
        type=Path,
        help="tool-only directory for Linux isolated promotion trials",
    )
    judging.add_arguments(parser)
    parser.add_argument(
        "--root",
        default=str(DEFAULT_ROOT),
        help="repository root holding evals/ and the package files",
    )
    parser.add_argument(
        "--real-home",
        help="harness home, or the dedicated credential profile for isolated trials",
    )


def validate_options(args):
    if args.runs < 1:
        raise ValueError("--runs must be a positive integer")
    if args.local_qwen and args.harness != "opencode":
        raise ValueError("--local-qwen requires --harness opencode")
    if args.isolated_tools is not None and not args.probe_workspace:
        raise ValueError("--isolated-tools requires --probe-workspace")
    if (
        args.harness == "pi"
        and args.isolated_tools is None
        and (files := pi_prompt_files(args.real_home or real_home()))
    ):
        raise ValueError(
            f"Pi would add {' and '.join(files)} to every run's system prompt; move them aside first"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    add_arguments(parser)
    model = parser.add_mutually_exclusive_group(required=True)
    model.add_argument("--model")
    model.add_argument(
        "--local-qwen",
        action="store_true",
        help="use the local Qwen 4 provider on port 8000",
    )
    parser.add_argument("--out")
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return error.code
    root = Path(args.root)
    try:
        validate_options(args)
        names = case_names(root, args.case)
        judge = judging.from_args(args)
    except (grade.UsageError, ValueError) as error:
        print(f"run.py: {error}", file=sys.stderr)
        return 2
    out_dir = (
        Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="afv-harness-"))
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    selected_model = LOCAL_QWEN_MODEL if args.local_qwen else args.model
    status = 0
    for name in names:
        for _ in range(args.runs):
            result = run_case(
                root,
                name,
                args.harness,
                selected_model,
                out_dir,
                judge,
                args.real_home,
                probe_workspace=args.probe_workspace,
                local_qwen=args.local_qwen,
                isolated_tools=args.isolated_tools,
            )
            print(f"RUN {result.directory}")
            if result.problem:
                print(f"PROBLEM {name}: {result.problem}", file=sys.stderr)
                status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
