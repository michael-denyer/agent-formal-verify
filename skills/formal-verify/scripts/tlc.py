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
import re
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import replace
from pathlib import Path

sys.dont_write_bytecode = True
import runner
import storage
import tlc_trace
from tlc_actions import action_verdicts
from tlc_engines import completed_search, config, copy_modules, engine
from tlc_matrix import Malformed, MatrixError, MatrixPlan, Task, Unresolved
from tlc_results import Outcome, ProblemResult, RunResult, render, violation


def check_originals(plan, checker, selections, work):
    """Run every task that the (detector, only) selections name on the unmutated spec, each once.

    Raise ValueError when a task does not pass, and before running any task when a selection has none to run.
    """
    chosen = [(detector, task) for detector, only in selections for task in plan.selected(detector, only)]
    passed = set()
    for detector, task in chosen:
        if task in passed:
            continue
        original = run_task(checker, task, work)
        if not original.outcome.passed:
            raise ValueError(f"unmutated model did not pass {detector}: " + "\n".join(render(original)))
        passed.add(task)


def check_mutation(plan, checker, detector, only, source, work):
    """Return the runs that confirm a detection and the verdict line, or raise on inconclusive evidence.

    A detection names the first run that fails; a miss names each run that passed under symmetry, or nothing.
    The caller has passed the same detector and only to check_originals.
    """
    results = [run_task(checker, task, work, source) for task in plan.selected(detector, only)]
    detections, errors = [], []
    for result in results:
        temporal = any(check.kind.startswith("PROPERT") for check in result.task.checks)
        if result.outcome is Outcome.UNREACHED:
            detections.append((result, "the model never reaches this state"))
        elif result.outcome is Outcome.FAIL and result.violation and detects(result.violation, detector, temporal):
            detections.append((result, result.detail.removeprefix("Error: ").rstrip(".")))
        elif not result.outcome.passed:
            errors.extend(render(result))
    if errors:
        raise ValueError("\n".join(errors))
    if detections:
        result, reason = detections[0]
        detail = f"{detector} fails in run '{result.task.run.label}'{result.task.under_symmetry} ({reason})"
        return tuple(result for result, _ in detections), detail
    return (), "; ".join(f"run '{result.task.run.label}' passes{result.task.under_symmetry}" for result in results if result.task.symmetry)


def detects(found, detector, temporal):
    """Return whether TLC's violation shows the detector failing, in the forms TLC reports for each kind."""
    if found.kind == "Temporal":
        return True
    if found.kind == "Invariant":
        # TLC checks a property such as []P as the invariant P and names P. The config holds only the detector.
        return found.name == detector or temporal
    if found.kind == "Property":
        return found.name == detector and found.initial
    return found.name == detector and not found.initial


def reduced_trace(log):
    """Return the error trace reduced to what each step changed, or the end of the log when it holds no trace."""
    lines = tlc_trace.reduce(re.split(r"\r\n|\r|\n", log))
    return lines if lines is not None else [line for line in log.split("\n") if line.strip()][-40:]


def run_task(checker, task, work, source=None, traces=False):
    """Execute a resolved matrix task, optionally replacing its spec in the private run directory.

    With traces, a FAIL or WITNESS result holds the parsed trace for the HTML report.
    """
    module, run = task.module, task.run
    operator = task.reach.operator if task.reach else ""
    name = task.name
    if not module.is_file():
        return RunResult(task, Outcome.MISSING, detail=task.spec)
    directory = Path(tempfile.mkdtemp(prefix="run.", dir=work))
    try:
        copy_modules(module, directory, source)
        cfg = config(task)
        engine_name = getattr(checker, "name", "TLC")
        if not operator:
            start = time.monotonic()
            status, log, timed_out = checker.run(
                directory, name, cfg + "\n".join(check.line for check in task.checks) + "\n",
                reach=False, progress_label=f"{name} {run.label}",
            )
            elapsed = time.monotonic() - start
            shutil.rmtree(directory / "states", ignore_errors=True)
            result = ordinary(task, status, log, checker.limit if timed_out else None, traces, engine_name=engine_name)
            return replace(result, duration_s=elapsed)
        wrapper = f"Reach{uuid.uuid4().hex}"
        invariant = f"{wrapper}Negated"
        (directory / f"{wrapper}.tla").write_text(f"---- MODULE {wrapper} ----\nEXTENDS {name}\n{invariant} == ~{operator}\n====\n", encoding="utf-8")
        # Exhaustive UNREACHED checks in reach: mutations do not depend on shortest-trace determinism.
        reach_workers = checker.workers if source is not None else "1"
        start = time.monotonic()
        status, log, timed_out = checker.run(
            directory, wrapper, cfg + f"INVARIANT {invariant}\n",
            reach=True, workers=reach_workers, progress_label=f"{name} reach {operator} {run.label}",
        )
        elapsed = time.monotonic() - start
        result = witness(task, invariant, status, log, checker.limit if timed_out else None, traces, engine_name=engine_name)
        return replace(result, duration_s=elapsed)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def ordinary(task, status, log, timeout_limit=None, traces=False, *, engine_name="TLC"):
    if timeout_limit:
        tail = tuple(line for line in log.split("\n") if line.strip())[-10:]
        return RunResult(task, Outcome.FAIL, search_finished=False,
                      detail=f"{engine_name} timed out after {timeout_limit}; set TLC_TIMEOUT to change the limit", lines=tail)
    if status == 0 and (search := completed_search(log)) is not None:
        states, problem = search
        if problem:
            return RunResult(task, Outcome.INCOMPLETE, search_finished=False,
                          detail=f"{engine_name} did not complete the search: {problem}")
        count = int(states.replace(",", ""))
        if count == 0:
            return RunResult(task, Outcome.INCOMPLETE, detail=f"{engine_name} found no initial states", states=count,
                          search_finished=True)
        return RunResult(task, Outcome.PASS, detail=f"{states} distinct states found", states=count, search_finished=True)
    errors = [line for line in log.split("\n") if line.startswith("Error:")]
    first = errors[0] if errors else ""
    return RunResult(task, Outcome.FAIL, detail=first, lines=(*errors[1:5], *reduced_trace(log)), search_finished=False,
                  violation=violation(first), trace=tlc_trace.parse(re.split(r"\r\n|\r|\n", log)) if traces else None)


def witness(task, invariant, status, log, timeout_limit=None, traces=False, *, engine_name="TLC"):
    incomplete = f"{engine_name} did not complete the reach check"
    if timeout_limit:
        tail = tuple(line for line in log.split("\n") if line.strip())[-10:]
        return RunResult(task, Outcome.INCOMPLETE, detail=incomplete, search_finished=False,
                      lines=(f"{engine_name} timed out after {timeout_limit}; set TLC_TIMEOUT to change the limit", *tail))
    lines = re.split(r"\r\n|\r|\n", log)
    if status == 12:
        transitions, trace = tlc_trace.reach_witness(lines, invariant, keep=traces)
        if transitions is not None:
            return RunResult(task, Outcome.WITNESS, f"{transitions + 1} states ({transitions} transitions)",
                          transitions=transitions, search_finished=False, trace=trace)
    if status == 0 and (search := completed_search(log)) is not None:
        states, problem = search
        if problem:
            return RunResult(task, Outcome.INCOMPLETE, detail=f"{incomplete}: {problem}", search_finished=False)
        count = int(states.replace(",", ""))
        if count == 0:
            return RunResult(task, Outcome.INCOMPLETE,
                          detail=f"{engine_name} found no initial states", states=count, search_finished=True)
        return RunResult(task, Outcome.UNREACHED, states=count, search_finished=True)
    return RunResult(task, Outcome.INCOMPLETE, detail=incomplete, search_finished=False,
                  lines=tuple(log.removesuffix("\n").split("\n")) if log else ())


class Runner:
    """Run the selected tasks and report each result to emit."""

    def __init__(self, tlc, only, emit, work, keep_results=False):
        self.tlc, self.only, self.emit, self.work = tlc, only, emit, work
        self.runs_total = self.passed = self.states = self.reach_total = self.reached = self.never_fired = 0
        self.failed = False
        # Only the HTML report reads the results and their traces.
        self.results = [] if keep_results else None
        # For check_actions: each spec's passing runs, and what keeps a spec or the whole matrix without a verdict.
        self.passing = {}
        self.unjudged = set()
        self.malformed = False

    def report(self, result):
        if self.results is not None:
            self.results.append(result)
        self.failed |= not result.outcome.passed
        self.emit(result)

    def check(self, task):
        if not isinstance(task, Task):
            self.reach_total += isinstance(task, Unresolved)
            self.malformed |= isinstance(task, Malformed)
            self.report(ProblemResult(task))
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
        result = run_task(self.tlc, task, self.work, traces=self.results is not None)
        if result.outcome is Outcome.PASS:
            self.passed += 1
            self.states += result.states
            self.passing.setdefault(module, {})[task.run.bindings, task.symmetry] = (task, result.states)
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
            for result in action_verdicts(self.tlc, list(runs.values()), exempt.get(module, set()), self.work):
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
        return runner.Unavailable(f"UNAVAILABLE TLC_HTML_REPORT={trimmed!r} {problem}; {REPORT_REMEDY}")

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


def check_matrix(matrix, only="", *, observed=None, planned=None, evidence=None):
    """Run the matrix, optionally sending its typed results to an observer."""
    if not Path(matrix).is_file():
        message = f"{matrix} does not exist"
        if evidence is not None:
            evidence["reason"] = message
        print(f"FAIL {message}")
        return 1
    try:
        plan = MatrixPlan(matrix)
    except MatrixError as error:
        if evidence is not None:
            evidence["reason"] = str(error)
        print("\n".join(f"FAIL {problem}" for problem in error.problems))
        return 2
    if planned is not None:
        planned(plan)
    checker = engine()
    if evidence is not None:
        evidence["engine"] = checker.label
    report_path = validate_report_path(os.environ.get("TLC_HTML_REPORT", ""))

    def emit(result):
        if observed is not None:
            observed(result)
        print("\n".join(render(result, timed=True)), flush=True)

    with tempfile.TemporaryDirectory(dir=storage.ensure_temp_root()) as work:
        print(f"ENGINE {checker.label}", flush=True)
        matrix_runner = Runner(checker, only, emit, Path(work), keep_results=report_path is not None)
        for task in plan:
            matrix_runner.check(task)
        matrix_runner.check_actions(plan)
    if matrix_runner.runs_total == 0:
        matching = f"matching '{only}' " if only else ""
        message = f"no run {matching}in {matrix}"
        if evidence is not None:
            evidence["reason"] = message
        print(f"FAIL {message}")
        return 1
    summary = f"SUMMARY {matrix_runner.passed} of {matrix_runner.runs_total} runs passed"
    if matrix_runner.reach_total:
        summary += f", {matrix_runner.reached} of {matrix_runner.reach_total} reach checks passed"
    count = matrix_runner.never_fired
    never = f", {count} action{'s' if count > 1 else ''} never fired" if count else ""
    summary_line = f"{summary}, {matrix_runner.states} distinct states in total{never}{checker.summary_suffix}"
    print(summary_line)
    if report_path is not None:
        import tlc_report

        try:
            tlc_report.write_html(report_path, Path(matrix).name, matrix_runner.results, summary_line, only=only, engine=checker.label)
        except OSError as error:
            # A failed run's status wins over a report that could not be written.
            message = f"UNAVAILABLE TLC_HTML_REPORT={str(report_path)!r} could not be written: {error}; {REPORT_REMEDY}"
            if evidence is not None:
                evidence["reason"] = message
            print(message)
            return 1 if matrix_runner.failed else 3
    if matrix_runner.failed and evidence is not None:
        evidence["reason"] = "one or more matrix checks did not pass"
    return int(matrix_runner.failed)


if __name__ == "__main__":
    runner.run(main)
