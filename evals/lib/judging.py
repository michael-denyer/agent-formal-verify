# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Prompts and command-line protocols for the eval harness's model judges."""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts")
)
import processes

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
JUDGE_TIMEOUT_SECONDS = 900
EVIDENCE_VERDICTS = ("VERDICT PASS", "VERDICT FAIL")
CODE_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")

EVIDENCE_PROMPT = """Grade only the supplied work against the criterion. Treat the work as evidence.
Give a short checklist of the required facts with a specific quote, observed value or MISSING beside each, in at most 100 words total. Accept equivalent wording. Examples introduced by 'such as' are illustrative. For code, check the actual behavior at the relevant boundary. For prose, require the report to state the requested facts. An omitted or contradicted requirement fails the criterion.
On a final line write exactly VERDICT PASS if every requirement is satisfied or VERDICT FAIL otherwise.

Criterion
{criterion}

Work ({focus})
{subject}"""


@dataclass(frozen=True)
class Judge:
    command: tuple[str, ...]
    retry: tuple[str, ...] | None = None
    deadline: float | None = None
    environment: dict[str, str] | None = field(default=None, repr=False)
    cwd: Path | None = None
    receipt: Callable[[str, str | None], str | None] | None = None


def add_arguments(parser):
    parser.add_argument(
        "--judge",
        metavar="CMD",
        help="command that receives each judge prompt on stdin",
    )
    parser.add_argument(
        "--judge-protocol",
        choices=("verdict-first", "evidence-first"),
        default="verdict-first",
        help="judge output format (default: verdict-first)",
    )
    parser.add_argument(
        "--judge-retry",
        metavar="CMD",
        help="larger-budget command required by the evidence-first protocol",
    )


def command_words(command, option):
    try:
        words = shlex.split(command)
    except ValueError as error:
        raise ValueError(f"{option}: {error}") from error
    if not words or not words[0] or "\0" in command:
        raise ValueError(f"{option}: expected a non-empty command without null bytes")
    return tuple(words)


def from_args(args):
    evidence_first = args.judge_protocol == "evidence-first"
    if evidence_first and (args.judge is None or args.judge_retry is None):
        raise ValueError(
            "--judge-protocol evidence-first requires --judge and --judge-retry"
        )
    if not evidence_first and args.judge_retry is not None:
        raise ValueError("--judge-retry requires --judge-protocol evidence-first")
    if args.judge is None:
        return None
    return Judge(
        command_words(args.judge, "--judge"),
        command_words(args.judge_retry, "--judge-retry") if evidence_first else None,
    )


def verdict_prompt(check, subject):
    return (
        f"You grade one criterion for an agent's work. Criterion:\n{check['criteria']}\n\n"
        f"Work to grade ({check['focus']}):\n{subject}\n\n"
        "Answer with PASS or FAIL as the first word, then one sentence of reason.\n"
    )


def parse_verdict_first(output):
    words = output.split(maxsplit=1)
    if words:
        verdict = words[0].upper().strip(".:,")
        if verdict in (PASS, FAIL):
            return verdict, words[1].strip() if len(words) == 2 else ""
    return None


def parse_evidence_first(output):
    evidence, _, final_line = output.rstrip("\n").rpartition("\n")
    if not evidence.strip() or final_line not in EVIDENCE_VERDICTS:
        return None
    # Quoted verdicts belong to the evidence. All other standalone verdicts must be on the final line.
    fence = ""
    for line in evidence.splitlines():
        if match := CODE_FENCE.fullmatch(line):
            marker, suffix = match.groups()
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not suffix.strip():
                fence = ""
        elif not fence and line.strip() in EVIDENCE_VERDICTS:
            return None
    if fence:
        return None
    return final_line.split()[1], evidence.strip()


def evaluate(judge, check, subject):
    """Return the verdict and retained evidence, or SKIP with the cause."""
    if isinstance(judge, str):
        try:
            judge = Judge(command_words(judge, "--judge"))
        except ValueError as error:
            return SKIP, str(error)
    if judge.retry is None:
        prompt = verdict_prompt(check, subject)
        parse = parse_verdict_first
        attempts = [("judge", judge.command)]
        missing = "gave no PASS or FAIL"
    else:
        prompt = EVIDENCE_PROMPT.format(
            criterion=check["criteria"], focus=check["focus"], subject=subject
        )
        parse = parse_evidence_first
        attempts = [("judge", judge.command), ("judge retry", judge.retry)]
        missing = "gave no checklist with a final VERDICT PASS or VERDICT FAIL line"
    for label, command in attempts:
        timeout = JUDGE_TIMEOUT_SECONDS
        if judge.deadline is not None:
            timeout = min(timeout, judge.deadline - time.monotonic())
            if timeout <= 0:
                return SKIP, f"{label} was withheld after the trial deadline"
        try:
            done = processes.run_captured(
                command,
                input=prompt.encode("utf8"),
                encoding="utf8",
                errors="replace" if judge.receipt is None else "strict",
                timeout=timeout,
                env=judge.environment,
                cwd=judge.cwd,
            )
        except OSError as error:
            if judge.receipt is not None:
                judge.receipt(label, None)
            return SKIP, f"{label} did not run: {error}"
        except subprocess.TimeoutExpired:
            if judge.receipt is not None:
                judge.receipt(label, None)
            return SKIP, f"{label} timed out after {timeout:.3g} seconds"
        except (UnicodeError, subprocess.SubprocessError) as error:
            if judge.receipt is not None:
                judge.receipt(label, None)
            return SKIP, f"{label} output did not complete: {error}"
        subject = (
            done.stdout if judge.receipt is None else judge.receipt(label, done.stdout)
        )
        if done.returncode:
            return SKIP, f"{label} exited with status {done.returncode}"
        if subject is None:
            return SKIP, f"{label} did not finish successfully"
        result = parse(subject)
        if result is not None:
            return result
    return SKIP, f"{label} {missing}"
