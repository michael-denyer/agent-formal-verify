# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Typed outcomes and console rendering for matrix checks."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path

import tlc_trace
from tlc_matrix import Malformed, Task, Unresolved, module_identity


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
VIOLATION = re.compile(
    r"Error: (?:(Invariant|Property|Action property) (.+) is violated(\.| by the initial state:)"
    r"|(Temporal) propert(?:ies(?: .+)? were|y .+ was) violated\.)"
)


def violation(error):
    """Return the violation that TLC's error line reports, or None for any other error."""
    match = VIOLATION.fullmatch(error)
    if not match:
        return None
    return Violation(
        match[1] or match[4], match[2], match[3] == " by the initial state:"
    )


# Every result answers category, outcome, detail, name, operator and label (the HTML report's label column), and
# renders its console lines and its schema-1 evidence record.


def _record(result, fields):
    """Return a result's schema-1 evidence record: its status, its detail when it has one, then fields."""
    record = {"status": result.outcome.value.replace(" ", "_")}
    if result.detail:
        record["detail"] = result.detail
    record.update(fields)
    return record


@dataclass(frozen=True)
class MalformedResult:
    """A directive the runner cannot read, reported in directive order without executing anything."""

    problem: Malformed
    category = Category.ERROR
    outcome = Outcome.MALFORMED
    name = ""
    operator = ""
    label = "-"

    @property
    def detail(self):
        return self.problem.message

    def render(self, timed=False):
        return [self.problem.diagnostic]

    def record(self):
        return _record(self, {})


@dataclass(frozen=True)
class UnresolvedResult:
    """A reach that no run matches, reported in directive order without executing anything."""

    problem: Unresolved
    category = Category.REACH
    outcome = Outcome.NO_RUN

    @property
    def detail(self):
        return self.problem.reach.match

    @property
    def name(self):
        return self.problem.module.name.removesuffix(".tla")

    @property
    def operator(self):
        return self.problem.reach.operator

    @property
    def label(self):
        return f"reach {self.operator}"

    def render(self, timed=False):
        return [self.problem.diagnostic]

    def record(self):
        return _record(
            self, {**module_identity(self.problem.module), "operator": self.operator}
        )


@dataclass(frozen=True)
class ActionResult:
    module: Path
    outcome: Outcome
    detail: str
    operator: str = ""
    lines: tuple = ()
    category = Category.ACTIONS

    @property
    def name(self):
        return self.module.name.removesuffix(".tla")

    @property
    def kind(self):
        return "action" if self.operator else "actions"

    @property
    def label(self):
        return self.operator or "-"

    def render(self, timed=False):
        subject = f"action {self.operator}" if self.operator else "actions"
        return [
            f"{self.outcome.value.upper()} {self.name} {subject}: {self.detail}",
            *self.lines,
        ]

    def record(self):
        fields = {"kind": self.kind, **module_identity(self.module)}
        if self.operator:
            fields["operator"] = self.operator
        return _record(self, fields)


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
    exit_code: int | None = None
    trace_finished: bool = False

    @property
    def category(self):
        return Category.REACH if self.task.reach else Category.RUN

    @property
    def name(self):
        return self.task.name

    @property
    def operator(self):
        return self.task.reach.operator if self.task.reach else ""

    @property
    def label(self):
        prefix = f"reach {self.operator} " if self.operator else ""
        return f"{prefix}{self.task.run.label}{self.task.under_symmetry}".strip() or "-"

    def render(self, timed=False):
        """Return the lines the matrix runner prints for this result.

        With timed, a run's line (not a reach check's) also gives its wall time. The mutation runner's
        messages quote results untimed, so that two runs of one mutation print the same text.
        """
        task = self.task
        name, label, under, operator = (
            task.name,
            task.run.label,
            task.under_symmetry,
            self.operator,
        )
        took = f" in {self.duration_s:.1f}s" if timed else ""
        subject = (
            f"reach {operator} {label}{under}" if operator else f"{label}{under}{took}"
        )
        head = {
            Outcome.PASS: f"PASS {name} {label} {self.detail}{under}{took}",
            Outcome.FAIL: f"FAIL {name} {label}{under}{took}: {self.detail}",
            Outcome.MISSING: f"FAIL {name} {label}: spec {self.detail} not found",
            Outcome.WITNESS: f"PASS {name} reach {operator} {label}{under}: shortest trace {self.detail}",
            Outcome.UNREACHED: f"FAIL {name} reach {operator} {label}{under}: the model never reaches this state",
            Outcome.INCOMPLETE: f"FAIL {name} {subject}: {self.detail}",
        }[self.outcome]
        return [head, *self.lines]

    def record(self):
        fields = dict(self.task.identity)
        if self.task.reach:
            fields["operator"] = self.operator
        else:
            fields["checks"] = tuple(check.line for check in self.task.checks)
        for field in ("states", "transitions", "search_finished"):
            value = getattr(self, field)
            if value is not None:
                fields[field] = value
        if self.violation is not None:
            fields["violation"] = asdict(self.violation)
        return _record(self, fields)
