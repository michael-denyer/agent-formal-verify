# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Typed outcomes and console rendering for matrix checks."""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import tlc_trace
from tlc_matrix import Malformed, Task, Unresolved


class Category(Enum):
    """The CLI, schema-1 report and HTML share one classification."""

    RUN = ("run", "runs")
    REACH = ("reach", "reaches")
    ACTIONS = ("actions", "actions")
    ERROR = ("error", "matrix_errors")

    def __init__(self, title, section):
        self.title = title
        self.section = section


class Outcome(Enum):
    PASS = "pass"
    FAIL = "fail"
    MISSING = "missing"
    WITNESS = "witness"
    UNREACHED = "unreached"
    INCOMPLETE = "incomplete"
    NO_RUN = "no run"
    MALFORMED = "malformed"
    NOTE = "note"

    @property
    def passed(self):
        return self in (Outcome.PASS, Outcome.WITNESS, Outcome.NOTE)


@dataclass(frozen=True)
class Violation:
    """A property violation as TLC's first error line names it."""
    kind: str
    name: str | None
    initial: bool


# TLC 2.19 prints "Temporal properties were violated."; newer TLC names the violated property or properties.
VIOLATION = re.compile(r"Error: (?:(Invariant|Property|Action property) (.+) is violated(\.| by the initial state:)"
                       r"|(Temporal) propert(?:ies(?: .+)? were|y .+ was) violated\.)")


def violation(error):
    """Return the violation that TLC's error line reports, or None for any other error."""
    match = VIOLATION.fullmatch(error)
    if not match:
        return None
    return Violation(match[1] or match[4], match[2], match[3] == " by the initial state:")


@dataclass(frozen=True)
class ProblemResult:
    """A planning diagnostic, emitted in directive order without executing anything."""

    problem: Malformed | Unresolved

    @property
    def category(self):
        return Category.ERROR if isinstance(self.problem, Malformed) else Category.REACH

    @property
    def outcome(self):
        return Outcome.MALFORMED if isinstance(self.problem, Malformed) else Outcome.NO_RUN

    @property
    def detail(self):
        return self.problem.message if isinstance(self.problem, Malformed) else self.problem.reach.match

    @property
    def name(self):
        return "" if isinstance(self.problem, Malformed) else self.problem.module.name.removesuffix(".tla")


@dataclass(frozen=True)
class ActionResult:
    module: Path
    outcome: Outcome
    detail: str
    operator: str = ""
    category = Category.ACTIONS

    @property
    def name(self):
        return self.module.name.removesuffix(".tla")

    @property
    def kind(self):
        return "action" if self.operator else "actions"


@dataclass(frozen=True)
class RunResult:
    """Attach measurements to the exact planned task, retaining the entry module for symlinked specs."""

    task: Task
    outcome: Outcome
    detail: str = ""
    lines: tuple = ()
    states: int | None = None
    violation: Violation | None = None
    duration_s: float = 0.0
    trace: tlc_trace.Trace | None = None
    transitions: int | None = None
    search_finished: bool | None = None

    @property
    def category(self):
        return Category.REACH if self.task.reach else Category.RUN

    @property
    def name(self):
        return self.task.name


def render(result: ProblemResult | ActionResult | RunResult, timed=False):
    """Return the lines the matrix runner prints for one result.

    With timed, a run's line (not a reach check's) also gives its wall time. The mutation runner's
    messages quote results untimed, so that two runs of one mutation print the same text.
    """
    if isinstance(result, ProblemResult):
        return [result.problem.diagnostic]
    if isinstance(result, ActionResult):
        subject = f"action {result.operator}" if result.operator else "actions"
        return [f"{result.outcome.value.upper()} {result.name} {subject}: {result.detail}"]
    task = result.task
    name, label, under = task.name, task.run.label, task.under_symmetry
    operator = task.reach.operator if task.reach else ""
    took = f" in {result.duration_s:.1f}s" if timed else ""
    subject = f"reach {operator} {label}{under}" if operator else f"{label}{under}{took}"
    head = {
        Outcome.PASS: f"PASS {name} {label} {result.detail}{under}{took}",
        Outcome.FAIL: f"FAIL {name} {label}{under}{took}: {result.detail}",
        Outcome.MISSING: f"FAIL {name} {label}: spec {result.detail} not found",
        Outcome.WITNESS: f"PASS {name} reach {operator} {label}{under}: shortest trace {result.detail}",
        Outcome.UNREACHED: f"FAIL {name} reach {operator} {label}{under}: the model never reaches this state",
        Outcome.INCOMPLETE: f"FAIL {name} {subject}: {result.detail}",
    }[result.outcome]
    return [head, *result.lines]
