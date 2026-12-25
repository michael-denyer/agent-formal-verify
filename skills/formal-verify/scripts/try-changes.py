#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""List the small changes to a TLA+ model that none of its checks catches.

Takes <Name>.tla, which sits beside <Name>.matrix and, when it has one,
<Name>.mutations. Makes one change at a time in a temporary copy, so the model
in the repository is never changed, and runs the matrix and the mutations on
each copy. The report is for the model's reviewer. It is no verdict on the
model, and a model whose checks catch every change can still miss a bug.

  UNCAUGHT <file>:<line> <definition>: <change>
      every run and reach check still passes, every action still fires and
      every mutation is still detected, but for one whose - text the change
      edits. The - and + lines show the change as a mutations file does. "(may
      make no difference in any run)" follows a change that the engine could
      not fully compare with the original.
  FAIL <file>:<line> <definition>: <change>: the engine ended without an answer:
      The next lines give the reason, such as too little memory.
  NOTE <file>:<line> <definition>: <change>: a run reached its time limit ...
      The change may keep that run from ever ending. No check had failed by
      then, but not every check ran to its end.
  SUMMARY <k> of <n> changes uncaught, <counts of the others>
      A change is caught when a check no longer gives the result that it gives
      on the original. It is not judged when no check caught it and the engine
      ended without an answer or reached its time limit in one. A change without
      a difference allows the same behaviours as the original in every run, so
      no check can catch it.

The changes, in the definitions that Spec or a check line uses:
  a condition or an alternative is left out
  the update of a variable is skipped
  the condition of an IF is always true, or always false
  what a => or ~> implies is FALSE
  a bound moves by one, such as < to =<
A condition that only gives a variable's type or start value, or that uses
constants alone, is left alone. So is a checked property when the model has no
mutations. When a change leaves only a state predicate of a temporal property,
the mutations judge it, although tlc-matrix.sh would refuse to check it.

Usage: try-changes.py <Name>.tla [definition ...]
  With definitions, tries only the changes in those.
  The environment settings of tlc-matrix.sh apply. A run on a changed copy also
  stops after ten times what it took on the original, or ten seconds if that is
  longer. It first has about twice what it took, and can start again if it needs
  longer and no check has caught the change. TRY_CHANGES_TIMEOUT limits the time
  for all changes, 5m by default, and the SUMMARY line counts those that were
  not tried. It starts after the checks of the original, and the report comes at
  the end.

Exits 0 when it has tried the changes, whatever it lists, 1 when the original
does not pass its own checks or has no change to try, or when a FAIL line names
a change, 2 for a usage error or a matrix line that tlc-matrix.sh rejects, and 3
when the engine is unavailable.
"""

from __future__ import annotations

import signal

if __name__ == "__main__":
    # Python's SIGINT handler raises KeyboardInterrupt, which prints a traceback when it arrives during the imports.
    # Until runner.run installs its own handlers, the default action ends the process by the signal instead.
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signal.signal(signal.SIGINT, signal.SIG_DFL)

import copy
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections import Counter
from contextlib import contextmanager, suppress
from dataclasses import replace
from functools import partial
from itertools import zip_longest
from pathlib import Path
from typing import NamedTuple

# Copied skills can be read-only. Keep imported helpers from writing __pycache__ there.
sys.dont_write_bytecode = True

import runner  # isort: skip -- first, since it stops a Python that cannot load the others
import processes
import storage
import tla_changes
from mutate import (
    LANGUAGES,
    check_mutation,
    make_mutation,
    occurrences,
    parse,
    read_utf8,
)
from tla_source import HEADER, reached
from tlc import Runner
from tlc_engines import completed_search, engine, run_directory
from tlc_matrix import Check, MatrixError, MatrixPlan
from tlc_tasks import run_task

DEFAULT_TIMEOUT = "5m"
PROGRESS_INTERVAL = 30.0
SHORTEST_LIMIT = 10

CAUGHT = "caught"
UNJUDGED = "not judged"
UNCAUGHT = "uncaught"
SAME = "without a difference"
# No check catches the change, and whether any could is not known.
UNCOMPARED = "uncaught, and not compared with the original"

# The exit statuses for a model that breaks a check, with 151 for a check that is always FALSE.
BREAKS_CHECK = {*range(10, 15), 151}
# Those for a model that asks for a value it does not have. TLC also ends with them when the machine fails it.
HAS_NO_VALUE = {*range(75, 78), 255}
MACHINE_FAILS = re.compile(
    r"out of memory|heap space|GC overhead limit|java\.(lang\.OutOfMemory|n?io\.[\w.]*)(Error|Exception)",
    re.IGNORECASE,
)
FIRST_ERROR = re.compile(r"^Error:.*?(?=^Error:|\Z)", re.MULTILINE | re.DOTALL)


class Verdict(NamedTuple):
    """What the checks say about a change, and the lines of a run that the engine ended without an answer."""

    kind: str
    broken: str = ""


def answered(status, log):
    """Whether the engine ended by saying what it found in the model."""
    if status == 0:
        search = completed_search(log)
        return search is not None and not search.problem
    if not (error := FIRST_ERROR.search(log)):
        return False
    return status in BREAKS_CHECK or (
        status in HAS_NO_VALUE and not MACHINE_FAILS.search(error[0])
    )


class Trial:
    """One model with its checks, which run on the original first and then on each changed copy.

    A check is a function that takes the engine and returns the lines it fails with, or None. Its name is the same for
    every copy. late and broken say whether a run of the last check reached its time limit or ended without an answer.
    """

    def __init__(self, checker, spec, text, model, mutations, work):
        self.checker, self.spec, self.text = checker, spec, text
        self.model, self.mutations, self.work = model, mutations, work
        self.took, self.caught = {}, Counter()
        self.late = self.broken = False

    def original(self):
        """Return the lines of the first check that the original does not pass, or None."""
        for label, directives in self.mutations:
            make_mutation(label, directives, self.spec, self.text, LANGUAGES[".tla"])
        with self.copied(self.text) as model:
            # The check of the actions reads the results of the runs.
            return self.measure(
                {
                    **model.runs(),
                    "actions": model.actions,
                    **model.detections(self.mutations),
                }
            )

    def judge(self, change):
        """Return the verdict on a change."""
        name, model = change.definition, self.model
        with self.copied(change.apply(self.text)) as changed:
            if name in model.behaviour:
                verdict = self.verdict(changed.runs())
                if verdict != Verdict(CAUGHT):
                    checks = changed.detections(self.mutations)
                    # A run without an answer may be the only one in which an action fires.
                    if not verdict:
                        checks["actions"] = changed.actions
                    verdict = self.verdict(checks, verdict)
            else:
                using = [
                    mutation
                    for mutation in self.mutations
                    if name in model.uses(detectors(mutation))
                ]
                verdict = self.verdict({**changed.runs(), **changed.detections(using)})
            if verdict:
                return verdict
            # A change to what a property says is one for the reviewer, whether or not any run differs.
            return Verdict(UNCAUGHT) if name in model.promises else changed.compare()

    def measure(self, checks):
        """Note what each check takes on the original, until one fails, and return its lines."""
        for name, check in checks.items():
            start = time.monotonic()
            if failure := check(self.checker):
                return failure
            self.took[name] = time.monotonic() - start
        return None

    def verdict(self, checks, unjudged=None):
        """Return the verdict of the checks on a changed copy, or None when it passes them all.

        The quick ones that have caught many go first. A change can keep some runs from ever ending while another
        catches it at once, so each check first has about twice as long as on the original. Then those that need longer
        have their full limit, until one of them still gives no answer. unjudged is the verdict of earlier checks when
        one of those gave no answer, and these then have their first turn only.
        """
        names = sorted(
            checks, key=lambda name: self.took[name] / (1 + self.caught[name])
        )
        broken, stuck = unjudged.broken if unjudged else "", False
        for short in (True, False):
            late = []
            for name in names:
                limit = self.limit(name)
                seconds = min(int(2 * self.took[name]) + 1, limit) if short else limit
                failure = checks[name](self.within(name, seconds))
                if not failure:
                    continue
                if self.broken:
                    broken = broken or failure
                elif self.late and seconds < limit:
                    late.append(name)
                elif self.late:
                    stuck = True
                else:
                    self.caught[name] += 1
                    return Verdict(CAUGHT)
                if not short:
                    return Verdict(UNJUDGED, broken)
            if unjudged:
                return Verdict(UNJUDGED, broken)
            names = late
        return Verdict(UNJUDGED, broken) if stuck or broken else None

    def limit(self, name):
        """Return how many seconds the named check may take on a changed copy, from what it took on the original."""
        return min(
            max(SHORTEST_LIMIT, int(10 * self.took[name]) + 1),
            self.checker.timeout_seconds,
        )

    def within(self, name, seconds=None):
        """Return the engine for the named check on a changed copy, with a time limit."""
        checker = copy.copy(self.checker)
        checker.timeout_seconds = seconds or self.limit(name)
        checker.limit = f"{checker.timeout_seconds}s"
        # The run of the original has asked which properties are state predicates. What a change leaves of a property is
        # for the mutations to judge.
        checker.state_predicate = lambda *_args, **_options: (False, "")
        noted = copy.copy(checker)
        noted.run = partial(self._run, checker.run)
        # The check of the actions copes when the engine cannot say whether a quantifier's set is empty.
        noted.quantifier_empty = checker.quantifier_empty
        self.late = self.broken = False
        return noted

    def _run(self, run, *args, **options):
        """Run the engine, and note when it reaches its time limit or ends without an answer."""
        status, log, timed_out = run(*args, **options)
        self.late |= timed_out
        self.broken |= not timed_out and not answered(status, log)
        return status, log, timed_out

    @contextmanager
    def copied(self, text):
        """Yield the model's files in a folder of their own, with text in place of the spec."""
        with run_directory(self.spec, self.work, "model.", text) as folder:
            matrix = self.spec.with_suffix(".matrix")
            shutil.copyfile(matrix, folder / matrix.name)
            yield Copy(self, folder / self.spec.name, text)


class Copy:
    """A copy of the model with the changed text, and its checks."""

    def __init__(self, trial, spec, text):
        self.trial, self.spec, self.text = trial, spec, text
        self.plan = MatrixPlan(spec.with_suffix(".matrix"))
        self.results = []
        self.runner = Runner(trial.checker, "", self.results.append, trial.work)
        # A change also reaches the runs of another spec that extends or instances this one.
        self.tasks = {
            ("run", index): task
            for index, task in enumerate(self.plan)
            if spec.stem in reached(task.module.parent, task.name)
        }

    def runs(self):
        return {
            name: partial(self._matrix, partial(self.runner.check, task))
            for name, task in self.tasks.items()
        }

    def actions(self, checker):
        # Every run has passed by now. One that was late on its first turn is still noted as failed.
        self.runner.unjudged.clear()
        return self._matrix(partial(self.runner.check_actions, self.plan), checker)

    def _matrix(self, step, checker):
        self.results.clear()
        self.runner.tlc = checker
        step()
        failure = next(
            (result for result in self.results if not result.outcome.passed), None
        )
        return "\n".join(failure.render()) if failure else None

    def detections(self, mutations):
        """Return the checks of the mutations, without those whose text the change has edited."""
        checks = {}
        for label, directives in mutations:
            with suppress(ValueError):
                mutation = make_mutation(
                    label, directives, self.spec, self.text, LANGUAGES[".tla"]
                )
                checks["mutation", label] = partial(self._detected, mutation)
        return checks

    def _detected(self, mutation, checker):
        plan = self.plan.mutations_for(self.spec)
        stopping = copy.copy(checker)
        stopping.run = partial(self._unless_late, checker.run)
        try:
            found, _ = check_mutation(
                plan,
                stopping,
                mutation.detects,
                mutation.only,
                mutation.apply(),
                self.trial.work,
            )
        except ValueError as error:
            return f"mutation '{mutation.label}' did not reach a verdict:\n{error}"
        return None if found else f"MISSED {mutation.label}"

    def _unless_late(self, run, *args, **options):
        """Start a run of a mutation, unless one before it was late, since the mutation then has no verdict anyway."""
        if self.trial.late:
            raise ValueError("a run reached its time limit")
        return run(*args, **options)

    def compare(self):
        """Return the verdict SAME, UNCAUGHT when some run differs, or UNCOMPARED when the engine stops too early to tell.

        The engine checks in each run, both ways, that every behaviour of one model is one of the other.
        """
        name, token = self.spec.stem, uuid.uuid4().hex
        original, allowed = f"Original{token}", f"Allowed{token}"
        renamed = re.sub(
            rf"({HEADER.pattern}\s*){name}\b",
            rf"\g<1>{original}",
            self.trial.text,
            count=1,
        )
        self._write(original, renamed)
        modules = [
            self._write(
                title + token,
                f"---- MODULE {title}{token} ----\nEXTENDS {one}\nOther{token} == INSTANCE {other}\n"
                f"{allowed} == Other{token}!Spec\n====\n",
            )
            for title, one, other in (
                ("Added", name, original),
                ("Lost", original, name),
            )
        ]
        check = Check(f"PROPERTIES {allowed}", "PROPERTIES", (allowed,))
        own = {
            task.run.bindings: run
            for run, task in self.tasks.items()
            if not task.reach and task.name == name
        }
        for run in sorted(own.values(), key=self.trial.took.get):
            for module in modules:
                task = replace(
                    self.tasks[run],
                    module=module,
                    checks=(check,),
                    symmetry="",
                )
                result = run_task(self.trial.within(run), task, self.trial.work)
                if result.violation:
                    return Verdict(UNCAUGHT)
                if not result.outcome.passed:
                    failure = "\n".join((result.detail, *result.lines))
                    return Verdict(UNCOMPARED, failure if self.trial.broken else "")
        # What the runs of another spec allow is not compared.
        others = {task.name for task in self.tasks.values()} - {name}
        return Verdict(UNCOMPARED if others else SAME)

    def _write(self, name, text):
        """Write a module beside the changed one, and return its path."""
        module = self.spec.with_name(f"{name}.tla")
        module.write_text(text, encoding="utf-8", errors="surrogateescape")
        return module


def detectors(mutation):
    _, directives = mutation
    return [
        rest.strip().removeprefix("reach:")
        for word, rest in directives
        if word == "detects"
    ]


def as_mutation(text, change):
    """Return the change as the - and + lines of a mutation, with enough lines above it to occur once in the model."""
    first, last = (
        text.rfind("\n", 0, change.start) + 1,
        (text + "\n").index("\n", change.end),
    )
    new = text[first : change.start] + change.new + text[change.end : last]
    while first and len(occurrences(text, text[first:last])) > 1:
        above = text.rfind("\n", 0, first - 1) + 1
        new = text[above:first] + new
        first = above
    return [f"- {line}" for line in text[first:last].split("\n")] + [
        f"+ {line.rstrip()}" for line in new.split("\n") if line.strip()
    ]


def in_turn(changes):
    """Order the changes so that a search that ends early has tried some in each definition."""
    definitions = {}
    for change in changes:
        definitions.setdefault(change.definition, []).append(change)
    return [
        change
        for turn in zip_longest(*definitions.values())
        for change in turn
        if change
    ]


def refuse(message, status=1):
    print(f"FAIL {message}")
    return status


def main():
    if len(sys.argv) < 2 or Path(sys.argv[1]).suffix != ".tla":
        print("usage: try-changes.py <Name>.tla [definition ...]")
        return 2
    spec, wanted = Path(sys.argv[1]), sys.argv[2:]
    matrix, listed = spec.with_suffix(".matrix"), spec.with_suffix(".mutations")
    for path in (spec, matrix):
        if not path.is_file():
            return refuse(f"{path} does not exist")
    text = read_utf8(spec, "surrogateescape")
    try:
        plan = MatrixPlan(matrix)
        beside = {
            task.spec: task.module.name
            for task in plan.checked_tasks()
            if task.module.parent == spec.parent.resolve()
        }
        if spec.name not in beside.values():
            return refuse(f"no run of {spec} in {matrix}")
        # The copied matrix has to lead to the copied modules.
        if apart := [name for path, name in beside.items() if Path(path) != Path(name)]:
            return refuse(f"{matrix} has to name {apart[0]} without a folder")
        model = tla_changes.Model(text, plan.mutations_for(spec).properties)
    except MatrixError as error:
        print("\n".join(f"FAIL {problem}" for problem in error.problems))
        return 2
    except ValueError as error:
        return refuse(error)
    if not model.behaviour:
        return refuse(f"{spec} does not define Spec")
    if unused := [
        name for name in wanted if name not in model.behaviour | model.promises
    ]:
        return refuse(
            f"neither Spec nor a check of {matrix} uses {', '.join(unused)}", 2
        )
    mutations = parse(listed) if listed.is_file() else []
    if not mutations:
        print(f"NOTE {listed} does not exist, so the checked properties are left alone")
    changes = [
        change
        for change in model.changes()
        if (not wanted or change.definition in wanted)
        and (mutations or change.definition in model.behaviour)
    ]
    if not changes:
        return refuse(f"no change to try in {', '.join(wanted) or spec}")
    limit, seconds = runner.parse_limit(
        "TRY_CHANGES_TIMEOUT",
        os.environ.get("TRY_CHANGES_TIMEOUT", "").strip() or DEFAULT_TIMEOUT,
        "time limit",
        "five minutes",
    )
    checker = engine()
    with tempfile.TemporaryDirectory(
        prefix="formal-changes-", dir=storage.ensure_temp_root()
    ) as work:
        print(f"ENGINE {checker.label}", flush=True)
        trial = Trial(checker, spec, text, model, mutations, Path(work))
        try:
            failure = trial.original()
        except ValueError as error:
            return refuse(error)
        if failure:
            return refuse(f"the original does not pass its own checks:\n{failure}")
        found = try_changes(trial, changes, time.monotonic() + seconds)
    for change in filter(found.get, changes):
        kind, broken = found[change]
        shown = f"{spec}:{change.line} {change.definition}: {change.what}"
        if kind in (UNCAUGHT, UNCOMPARED):
            note = " (may make no difference in any run)" * (kind == UNCOMPARED)
            print(f"UNCAUGHT {shown}{note}")
            print("\n".join(as_mutation(text, change)))
        if broken:
            print(f"FAIL {shown}: the engine ended without an answer:\n{broken}")
        elif kind == UNJUDGED:
            print(f"NOTE {shown}: a run reached its time limit before any check failed")
    counts = Counter(verdict.kind for verdict in found.values())
    uncaught = counts[UNCAUGHT] + counts[UNCOMPARED]
    summary = f"SUMMARY {uncaught} of {len(found)} changes uncaught"
    summary += "".join(
        f", {counts[kind]} {kind}" for kind in (SAME, CAUGHT, UNJUDGED) if counts[kind]
    )
    if len(found) < len(changes):
        summary += f"; {len(changes) - len(found)} more not tried within {limit}"
    print(summary + checker.summary_suffix)
    return 1 if any(verdict.broken for verdict in found.values()) else 0


def try_changes(trial, changes, deadline):
    """Return the verdict on each change that is tried before the deadline, and say from time to time how far it is."""
    # A change in what the model does says more about its checks than one in what they promise.
    ordered = sorted(
        in_turn(changes),
        key=lambda change: change.definition not in trial.model.behaviour,
    )
    found, reported = {}, time.monotonic()
    for change in ordered:
        now = time.monotonic()
        if now >= deadline:
            break
        if now - reported >= PROGRESS_INTERVAL:
            reported = now
            processes.report_progress(
                f"[changes] {len(found)} of {len(ordered)} changes tried"
            )
        found[change] = trial.judge(change)
    return found


if __name__ == "__main__":
    runner.run(main)
