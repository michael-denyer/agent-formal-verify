#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Model-check TLA+ specs with TLC over a matrix of constants read from a matrix file.

Prints one PASS or FAIL line per run with its distinct state count, then a
SUMMARY line with the totals. A failing run prints TLC's error and its error
trace reduced to the variables each step changed (tlc_trace.py). The line of a
run or reach check under a symmetry line says "under symmetry <Operator>": after
the state count when a run passes, and before the colon otherwise. A PASS line
of a run ends with its wall time as " in <seconds>s", and a FAIL line gives it
before the colon, after any symmetry words. Reach lines have none, and nor has
a run whose spec is missing.

A run that names a state predicate under PROPERTY or PROPERTIES fails, because
the engine checks one there in the initial states only.

Matrix file, one directive per line (# starts a comment):
  spec <path.tla>             the spec for the runs below, relative to the file;
                              TLC checks the formula it names Spec
  check <cfg line>            an INVARIANTS or PROPERTIES line, kept until the next spec
  reach <Operator> | <label-substring>   a witness in the first matching run
  symmetry <Operator>         at most one per spec section: adds SYMMETRY <Operator> to the
                              cfg of each run and reach check of the section, wherever the
                              line stands in it; refused, with no symmetry applied, in a
                              section that checks a PROPERTY or PROPERTIES
  run <label> | <Name=Value ...>   one TLC run with those CONSTANTS
  unfired <Action>            exempts an action of the spec above from the check below

After the runs, the runner checks that every action of each spec fired in some
run: it lists the actions of each run, then explores runs again, smallest first
and without their checks, until each action has fired. A FAIL line names one
that none fired, and a NOTE line what the engine cannot tell apart. A spec with
a run that failed or that the label filter left out gets no verdict.

A malformed directive prints a FAIL line and the runner goes on to the next.
A line that could change the cfg beyond itself stops the runner before any run
with a FAIL <matrix>:<line>: line for each and status 2: control or non-ASCII
whitespace anywhere on a directive line (outside `#` comments; trailing `\r` of
CRLF endings is allowed); a check name, reach or symmetry operator or constant
name that is not a TLA+ identifier or is a TLA+ reserved word; a check name,
symmetry operator or constant name that is a cfg keyword; and a constant value
that holds a comment opener, a string that it does not close, a backslash,
backtick or non-ASCII character inside a string (which TLC and everystate read
differently), a cfg keyword outside a string that is not the whole value or a
whole set element, an integer above 2147483647, or anything other than a single
cfg constant value (unsigned 32-bit integer, printable ASCII string, model
value with at most one leading digit, or nested set of them).

Usage: tlc-matrix.sh <matrix-file> [label-substring]
  TLC_ENGINE=<name>  TLA+ engine: tlc (default) or everystate
  TLC_JAR=<path>     use this existing tla2tools.jar (tlc engine)
  TLC_CACHE=<dir>    where the pinned jar lives (default ~/.cache/tla, tlc engine)
  JAVA=<path>        the java binary (default: java on PATH, tlc engine)
  EVERYSTATE=<path>  the everystate binary (default: everystate on PATH, everystate engine)
  TLC_WORKERS=<n>    worker threads (default auto)
  TLC_TIMEOUT=<lim>  per-run time limit, e.g. 90s, 30m, 1h (default 60m)
  TLC_HTML_REPORT=<path>  write a self-contained HTML report to this path

Usage: tlc.py ready
  Checks TLC_ENGINE, TLC_TIMEOUT, TLC_WORKERS, and the selected engine (Java and the pinned or supplied JAR for tlc,
  then a one-state model that TLC can check only where it may listen on a local port; everystate 0.4.6
  or later for everystate), then reports the temporary directory's free space as storage.py report does.
  setup.sh tla runs it.
"""

from __future__ import annotations

import signal

if __name__ == "__main__":
    # Python's SIGINT handler raises KeyboardInterrupt, which prints a traceback when it arrives during the imports.
    # Until runner.run installs its own handlers, the default action ends the process by the signal instead.
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signal.signal(signal.SIGINT, signal.SIG_DFL)

import os
import sys
import tempfile
from pathlib import Path
from typing import cast

sys.dont_write_bytecode = True
import runner
import storage
from tlc_actions import action_verdicts
from tlc_engines import engine
from tlc_matrix import Malformed, MatrixError, MatrixPlan, Unresolved
from tlc_results import MalformedResult, Outcome, UnresolvedResult
from tlc_tasks import run_task


class Runner:
    """Run the selected tasks and report each result to emit."""

    def __init__(
        self, tlc, only, emit, work, keep_results=False, *, expected_modules=None
    ):
        self.tlc, self.only, self.emit, self.work = tlc, only, emit, work
        self.runs_total = self.passed = self.states = self.reach_total = (
            self.reached
        ) = self.never_fired = 0
        self.failed = False
        # HTML reports and opt-in typed observers consume the traces.
        self.results = [] if keep_results else None
        # For check_actions: each spec's passing runs, and what keeps a spec or the whole matrix without a verdict.
        self.passing = {}
        self.unjudged = set()
        self.malformed = False
        self.expected_modules = expected_modules

    def report(self, result):
        if self.results is not None:
            self.results.append(result)
        self.failed |= not result.outcome.passed
        self.emit(result)

    def check(self, task):
        if isinstance(task, Malformed):
            self.malformed = True
            self.report(MalformedResult(task))
            return
        if isinstance(task, Unresolved):
            self.reach_total += 1
            self.report(UnresolvedResult(task))
            return
        module = task.module
        if self.only not in task.run.label:
            if not task.reach:
                self.unjudged.add(module)
            return
        if task.reach:
            self.reach_total += 1
        else:
            self.runs_total += 1
        result = run_task(
            self.tlc,
            task,
            self.work,
            traces=self.results is not None,
            expected_modules=self.expected_modules,
        )
        if result.outcome is Outcome.PASS:
            self.passed += 1
            self.states += result.states
            self.passing.setdefault(module, {})[task.run.bindings, task.symmetry] = (
                task,
                result.states,
            )
        elif result.outcome is Outcome.WITNESS:
            self.reached += 1
        elif not task.reach:
            self.unjudged.add(module)
        self.report(result)

    def check_actions(self, plan):
        """Report whether each action fired in each module context whose runs all ran and passed."""
        if self.malformed:
            return
        exempt = {}
        for spec, action in plan.unfired:
            exempt.setdefault(plan.module_path(spec), set()).add(action)
        for module, runs in self.passing.items():
            if module in self.unjudged:
                continue
            for result in action_verdicts(
                self.tlc,
                list(runs.values()),
                exempt.get(module, set()),
                self.work,
                expected_modules=self.expected_modules,
            ):
                self.never_fired += bool(result.operator)
                self.report(result)


REPORT_REMEDY = "set it to a file in an existing directory that you can write to, or unset it to write no report"


def validate_report_path(raw: str) -> Path | None:
    """Return the TLC_HTML_REPORT path, checked before TLC starts, or None when it is unset.

    Raise runner.Unavailable naming the setting when the report cannot be written there.
    """
    trimmed = raw.strip()
    if not trimmed:
        return None

    def unavailable(problem):
        return runner.Unavailable(
            f"UNAVAILABLE TLC_HTML_REPORT={trimmed!r} {problem}; {REPORT_REMEDY}"
        )

    seps = tuple(dict.fromkeys(s for s in ("/", os.sep, os.altsep) if s))
    dot_suffixes = tuple(f"{sep}." for sep in seps) + tuple(f"{sep}.." for sep in seps)
    if trimmed in (".", "..") or trimmed.endswith(seps + dot_suffixes):
        raise unavailable("is a directory")
    path = Path(trimmed)
    try:
        is_dir = path.is_dir()
        parent_is_dir = path.parent.is_dir()
        exists = path.exists()
        is_file = path.is_file() if exists else False
    except OSError as error:
        raise unavailable(f"is not accessible: {error}") from error
    if is_dir:
        raise unavailable("is a directory")
    if not parent_is_dir:
        raise unavailable("is not in an existing directory")
    if exists and not is_file:
        raise unavailable("is not a regular file")
    try:
        fd, temp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    except OSError as error:
        raise unavailable(f"is not writable: {error}") from error
    try:
        os.close(fd)
    finally:
        Path(temp_path).unlink(missing_ok=True)
    return path


def main():
    if sys.argv[1:] == ["ready"]:
        checker = engine()
        checker.preflight()
        print(checker.ready_line)
        storage.report()
        return 0
    if not 2 <= len(sys.argv) <= 3:
        print("usage: tlc-matrix.sh <matrix-file> [label-substring]")
        return 2
    return check_matrix(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else "")


def check_matrix(
    matrix,
    only="",
    *,
    observed=None,
    planned=None,
    evidence=None,
    traces=False,
    expected_modules=None,
):
    """Run the matrix, optionally sending typed results and requested traces to an observer."""
    evidence = {} if evidence is None else evidence
    if not Path(matrix).is_file():
        message = f"{matrix} does not exist"
        evidence["reason"] = message
        print(f"FAIL {message}")
        return 1
    try:
        plan = MatrixPlan(matrix)
    except MatrixError as error:
        evidence["reason"] = str(error)
        print("\n".join(f"FAIL {problem}" for problem in error.problems))
        return 2
    if planned is not None:
        planned(plan)
    checker = engine(isolated=True) if expected_modules is not None else engine()
    evidence["engine"] = checker.label
    report_path = validate_report_path(os.environ.get("TLC_HTML_REPORT", ""))

    def emit(result):
        if observed is not None:
            observed(result)
        print("\n".join(result.render(timed=True)), flush=True)

    with tempfile.TemporaryDirectory(dir=storage.ensure_temp_root()) as work:
        print(f"ENGINE {checker.label}", flush=True)
        matrix_runner = Runner(
            checker,
            only,
            emit,
            Path(work),
            keep_results=report_path is not None or traces,
            expected_modules=expected_modules,
        )
        for task in plan:
            matrix_runner.check(task)
        matrix_runner.check_actions(plan)
    if matrix_runner.runs_total == 0:
        matching = f"matching '{only}' " if only else ""
        message = f"no run {matching}in {matrix}"
        evidence["reason"] = message
        print(f"FAIL {message}")
        return 1
    summary = (
        f"SUMMARY {matrix_runner.passed} of {matrix_runner.runs_total} runs passed"
    )
    if matrix_runner.reach_total:
        summary += f", {matrix_runner.reached} of {matrix_runner.reach_total} reach checks passed"
    count = matrix_runner.never_fired
    never = f", {count} action{'s' if count > 1 else ''} never fired" if count else ""
    summary_line = f"{summary}, {matrix_runner.states} distinct states in total{never}{checker.summary_suffix}"
    print(summary_line)
    if report_path is not None:
        import tlc_report

        try:
            tlc_report.write_html(
                report_path,
                Path(matrix).name,
                # A report path makes the runner keep its results.
                cast(list, matrix_runner.results),
                summary_line,
                only=only,
                engine=checker.label,
            )
        except OSError as error:
            # A failed run's status wins over a report that could not be written.
            message = f"UNAVAILABLE TLC_HTML_REPORT={str(report_path)!r} could not be written: {error}; {REPORT_REMEDY}"
            evidence["reason"] = message
            print(message)
            return 1 if matrix_runner.failed else 3
    if matrix_runner.failed:
        evidence["reason"] = "one or more matrix checks did not pass"
    return int(matrix_runner.failed)


if __name__ == "__main__":
    runner.run(main)
