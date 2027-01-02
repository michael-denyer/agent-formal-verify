#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run the end-to-end cases on OpenCode or Pi and grade each run with the harness-neutral checks.

    python3 -I evals/lib/run.py --harness opencode|pi (--model <provider/model> | --local-qwen)
        [--case NAME]... [--runs N]
        [--out DIR] [--probe-workspace] [--judge CMD [--judge-protocol evidence-first --judge-retry CMD]]

Each run gets its own home, workspace and copied plugin.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import grade
import judging
import processes
import transcript
from case_definition import case_prompt, case_timeout
from eval_package import copy_package, package_root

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


def kill_group(process):
    """Kill whatever still runs in the group that this process leads."""
    # macOS raises PermissionError when every process left in the group has exited but one is not reaped yet.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


def launch(command, env, workspace, events, stderr, timeout):
    """Run the agent with no stdin and a hard timeout. Return (status, problem)."""

    def finish(process):
        status = process.wait(timeout=timeout)
        # Background jobs the agent left stay in its group and could still write to the workspace while it is graded.
        kill_group(process)
        return status

    with open(events, "wb") as out, open(stderr, "wb") as err:
        try:
            status = processes.guarded(
                command,
                finish,
                own_session=True,
                cwd=workspace,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
            )
        except OSError as error:
            return "failed", f"could not start {command[0]}: {error}"
        except subprocess.TimeoutExpired:
            return "timeout", f"timed out after {timeout} seconds"
    if status != 0:
        return "failed", f"exited with status {status}"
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
    checks=None,
):
    """Run and grade one case, preserving the directory and any partial grades when it fails."""
    case_dir = root / "evals" / name
    run_dir = Path(tempfile.mkdtemp(prefix=f"{name}-{harness}-", dir=out_dir))
    scaffold_log = run_dir / "scaffold.log"
    try:
        prompt, timeout, home, workspace, plugin, env = prepare_case(
            root, case_dir, run_dir
        )
        with open(scaffold_log, "wb") as log:
            scaffold_status = processes.guarded(
                ["bash", str(case_dir / "scaffold.sh")],
                lambda process: process.wait(timeout=SCAFFOLD_TIMEOUT_SECONDS),
                cwd=workspace,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
    except subprocess.TimeoutExpired:
        return CaseResult(
            run_dir, "timeout", f"scaffold.sh timed out; see {scaffold_log}"
        )
    except (grade.UsageError, OSError, ValueError) as error:
        return CaseResult(run_dir, "failed", f"could not prepare case: {error}")
    if scaffold_status != 0:
        return CaseResult(
            run_dir,
            "failed",
            f"scaffold.sh exited with status {scaffold_status}; see {scaffold_log}",
        )
    events = run_dir / "events.jsonl"
    status, problem = None, None
    try:
        if checks is None:
            checks = grade.load_checks(case_dir)
        real = real or real_home()
        if harness == "opencode":
            command = opencode_command(model, prompt)
            opencode_env(env, home, plugin, real, local_qwen=local_qwen)
        else:
            command = pi_command(model, prompt, plugin, real)
        status, problem = launch(
            command, env, workspace, events, run_dir / "stderr.txt", timeout
        )
        with events.open(encoding="utf8", errors="replace") as handle:
            stream = transcript.read_stream(
                harness, handle, str(workspace), strict=False
            )
        if status == "completed":
            status, problem = stream.status, stream.problem
        results, run = grade.grade(
            case_dir,
            harness,
            stream,
            str(workspace),
            judge,
            probe_workspace=probe_workspace,
            checks=checks,
        )
        grades = grade.document(harness, results, run)
        (run_dir / "grades.json").write_text(
            json.dumps(grades, indent=2) + "\n", encoding="utf8"
        )
    except (
        grade.UsageError,
        OSError,
        ValueError,
        TypeError,
        AttributeError,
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
    return CaseResult(run_dir, status, problem, grades)


def case_names(root, wanted):
    available = sorted(p.parent.name for p in (root / "evals").glob("*/case.yaml"))
    unknown = [name for name in wanted if name not in available]
    if unknown:
        raise grade.UsageError(
            f"unknown case {', '.join(unknown)}; available: {', '.join(available)}"
        )
    return wanted or available


def add_arguments(parser, script):
    parser.add_argument("--harness", required=True, choices=HARNESSES)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument(
        "--probe-workspace",
        action="store_true",
        help="run bounded probes on the agent's workspace code",
    )
    judging.add_arguments(parser)
    parser.add_argument(
        "--root",
        default=str(package_root(script)),
        help="repository root holding evals/ and the package files",
    )
    parser.add_argument("--real-home", help="harness home")


def validate_options(args):
    if args.runs < 1:
        raise ValueError("--runs must be a positive integer")
    if args.local_qwen and args.harness != "opencode":
        raise ValueError("--local-qwen requires --harness opencode")
    if args.harness == "pi" and (
        files := pi_prompt_files(args.real_home or real_home())
    ):
        raise ValueError(
            f"Pi would add {' and '.join(files)} to every run's system prompt; move them aside first"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    add_arguments(parser, __file__)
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
    root = Path(args.root).resolve()
    try:
        validate_options(args)
        names = case_names(root, args.case)
        judge = judging.from_args(args)
    except (grade.UsageError, ValueError) as error:
        print(f"run.py: {error}", file=sys.stderr)
        return 2
    out_dir = Path(args.out or tempfile.mkdtemp(prefix="afv-harness-")).resolve()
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
            )
            print(f"RUN {result.directory}")
            if result.problem:
                print(f"PROBLEM {name}: {result.problem}", file=sys.stderr)
                status = 1
    return status


def start(command):
    """Exit with the status of a command's main. A signal stops the scaffold or the agent that it runs first."""
    try:
        with processes.signal_cleanup():
            sys.exit(command())
    except processes.SignalTerminated as error:
        error.exit()


if __name__ == "__main__":
    start(main)
