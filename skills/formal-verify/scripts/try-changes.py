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
      every mutation is still detected. The - and + lines show the change as a
      mutations file does. "(may make no difference in any run)" follows a
      change that the engine could not fully compare with the original.
  FAIL <file>:<line> <definition>: <change>: the engine ended without an answer:
      The next lines give the reason, such as too little memory.
  SUMMARY <k> of <n> changes uncaught, <counts of the others>
      A change is caught when a check no longer gives the result that it gives
      on the original, and not judged when the engine ends without an answer or
      reaches its time limit. A change without a difference allows the same
      behaviours as the original in every run, so no check can catch it.

The changes, in the definitions that Spec or a check line uses:
  a condition or an alternative is left out
  the update of a variable is skipped
  the condition of an IF is always true, or always false
  what a => or ~> implies is FALSE
  a bound moves by one, such as < to =<
A condition that only gives a variable's type, or that uses constants alone,
is left alone. So is a checked property when the model has no mutations.

Usage: try-changes.py <Name>.tla [definition ...]
  With definitions, tries only the changes in those.
  The environment settings of tlc-matrix.sh apply. A run on a changed copy also
  stops after ten times what it took on the original, or ten seconds if that is
  longer. TRY_CHANGES_TIMEOUT limits the time for all changes, 5m by default,
  and the SUMMARY line counts those that were not tried. It starts after the
  checks of the original, and the report comes at the end.

Exits 0 when it has tried the changes, whatever it lists, 1 when the original
does not pass its own checks or has no change to try, or when the engine ended
without an answer, 2 for a usage error or a matrix line that tlc-matrix.sh
rejects, and 3 when the engine is unavailable.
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
from tla_source import HEADER
from tlc import Runner
from tlc_engines import engine, reached_modules, run_directory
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


class Verdict(NamedTuple):
    """What the checks say about a change, and the lines of a run that the engine ended without an answer."""

    kind: str
    broken: str = ""


class Trial:
    """One model with its checks, which run on the original first and then on each changed copy.

    A check is a function that takes the engine and returns the lines it fails with, or None. Its name is the same for
    every copy.
    """

    def __init__(self, checker, spec, text, model, mutations, work):
        self.checker, self.spec, self.text = checker, spec, text
        self.model, self.mutations, self.work = model, mutations, work
        self.took, self.caught = {}, Counter()

    def original(self):
        """Return the lines of the first check that the original does not pass, or None."""
        for label, directives in self.mutations:
            make_mutation(label, directives, self.spec, self.text, LANGUAGES[".tla"])
        with self.copied(self.text) as model:
            return self._failure(model)

    def judge(self, change):
        """Return the verdict on a change."""
        name, model = change.definition, self.model
        with self.copied(change.apply(self.text)) as changed:
            if name in model.behaviour:
                failure = self._failure(changed)
            else:
                using = [
                    mutation
                    for mutation in self.mutations
                    if name in model.uses(detectors(mutation))
                ]
                failure = self.first_failure(
                    {**changed.runs(), **changed.detections(using)}
                )
            if failure:
                broken = self.broken_off(failure)
                late = f"{self.checker.name} timed out after " in failure
                return Verdict(UNJUDGED if broken or late else CAUGHT, broken)
            # A change to what a property says is one for the reviewer, whether or not any run differs.
            return Verdict(UNCAUGHT) if name in model.promises else changed.compare()

    def broken_off(self, failure):
        """Return the lines of a failure if the engine ended without an answer before its time limit, or ""."""
        ended = rf"{self.checker.name} exited |Error: .*out of memory"
        return failure if re.search(ended, failure, re.IGNORECASE) else ""

    def _failure(self, model):
        # The check of the actions reads the results of the runs.
        return self.first_failure(model.runs()) or self.first_failure(
            {"actions": model.actions, **model.detections(self.mutations)}
        )

    def first_failure(self, checks):
        """Run the checks until one fails, and return its lines. The quick ones that have caught many go first."""
        for name in sorted(
            checks, key=lambda name: self.took.get(name, 0) / (1 + self.caught[name])
        ):
            start = time.monotonic()
            failure = checks[name](self.within(name))
            self.took.setdefault(name, time.monotonic() - start)
            if failure:
                self.caught[name] += 1
                return failure
        return None

    def within(self, name):
        """Return the engine with a time limit from what the named check took on the original."""
        if name not in self.took:
            return self.checker
        checker = copy.copy(self.checker)
        checker.timeout_seconds = min(
            max(SHORTEST_LIMIT, int(10 * self.took[name]) + 1), checker.timeout_seconds
        )
        checker.limit = f"{checker.timeout_seconds}s"
        return checker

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
            if spec.stem in reached_modules(task.module.parent, task.name)
        }

    def runs(self):
        return {
            name: partial(self._matrix, partial(self.runner.check, task))
            for name, task in self.tasks.items()
        }

    def actions(self, checker):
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
        try:
            found, _ = check_mutation(
                plan,
                checker,
                mutation.detects,
                mutation.only,
                mutation.apply(),
                self.trial.work,
            )
        except ValueError as error:
            return f"mutation '{mutation.label}' did not reach a verdict:\n{error}"
        return None if found else f"MISSED {mutation.label}"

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
                    return Verdict(UNCOMPARED, self.trial.broken_off(failure))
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
