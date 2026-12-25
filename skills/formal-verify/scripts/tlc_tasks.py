# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run one matrix task on an engine and read its result from the engine's log."""

from __future__ import annotations

import hashlib
import re
import shutil
import time
import uuid
from dataclasses import replace

import tlc_trace
from tlc_engines import (
    completed_search,
    config,
    log_end,
    run_directory,
    run_engine,
    stop_reason,
)
from tlc_results import Outcome, RunResult, violation


def reduced_trace(lines):
    """Return the error trace reduced to what each step changed, or the end of the log when it holds no trace."""
    reduced = tlc_trace.reduce(lines)
    return (
        reduced
        if reduced is not None
        else [line for line in lines if line.strip()][-40:]
    )


def run_task(checker, task, work, source=None, traces=False, *, expected_modules=None):
    """Execute a resolved matrix task, optionally replacing its spec in the private run directory.

    With traces, a FAIL or WITNESS result holds the parsed trace for the HTML report.
    """
    module, run = task.module, task.run
    operator = task.reach.operator if task.reach else ""
    name = task.name
    if not module.is_file():
        return RunResult(task, Outcome.MISSING, detail=task.spec)
    with run_directory(module, work, "run.", source) as directory:
        expected = None if expected_modules is None else dict(expected_modules)
        if expected is not None and source is not None:
            expected[module.name] = hashlib.sha256(source.encode("utf-8")).hexdigest()
        cfg = config(task)
        engine_name = getattr(checker, "name", "TLC")
        if not operator:
            start = time.monotonic()
            # The mutation runner gives source for a mutant, once its original passed this check.
            levels = {
                prop: checker.state_predicate(
                    task, prop, work, expected_modules=expected
                )
                for check in task.checks
                if source is None and check.kind.startswith("PROPERT")
                for prop in check.names
            }
            if initial_only := [prop for prop, (answer, _) in levels.items() if answer]:
                return RunResult(
                    task,
                    Outcome.INCOMPLETE,
                    detail=f"{engine_name} checks a state predicate under PROPERTIES in the initial states only; "
                    f"check {', '.join(initial_only)} under INVARIANTS",
                    duration_s=time.monotonic() - start,
                )
            status, log, timed_out = run_engine(
                checker,
                directory,
                name,
                cfg + "\n".join(check.line for check in task.checks) + "\n",
                expected,
                reach=False,
                progress_label=f"{name} {run.label}",
            )
            elapsed = time.monotonic() - start
            shutil.rmtree(directory / "states", ignore_errors=True)
            result = ordinary(
                task,
                status,
                log,
                checker.limit if timed_out else None,
                traces,
                engine_name=engine_name,
            )
            unclear = [
                (prop, said)
                for prop, (answer, said) in levels.items()
                if answer is None
            ]
            if result.outcome is Outcome.PASS and unclear:
                prop, said = unclear[0]
                result = replace(
                    result,
                    outcome=Outcome.INCOMPLETE,
                    detail=f"{engine_name} did not say whether {prop} is a state predicate, "
                    f"which it checks under PROPERTIES in the initial states only: {said}",
                )
            return replace(
                result,
                duration_s=elapsed,
                exit_code=status,
                trace_finished=bool(
                    re.search(r"^Finished in .+\n?\s*$", log, re.MULTILINE)
                ),
            )
        wrapper = f"Reach{uuid.uuid4().hex}"
        invariant = f"{wrapper}Negated"
        wrapper_source = f"---- MODULE {wrapper} ----\nEXTENDS {name}\n{invariant} == ~{operator}\n====\n"
        (directory / f"{wrapper}.tla").write_text(wrapper_source, encoding="utf-8")
        if expected is not None:
            expected[f"{wrapper}.tla"] = hashlib.sha256(
                wrapper_source.encode("utf-8")
            ).hexdigest()
        # Exhaustive UNREACHED checks in reach: mutations do not depend on shortest-trace determinism.
        reach_workers = checker.workers if source is not None else "1"
        start = time.monotonic()
        status, log, timed_out = run_engine(
            checker,
            directory,
            wrapper,
            cfg + f"INVARIANT {invariant}\n",
            expected,
            reach=True,
            workers=reach_workers,
            progress_label=f"{name} reach {operator} {run.label}",
        )
        elapsed = time.monotonic() - start
        result = witness(
            task,
            invariant,
            status,
            log,
            checker.limit if timed_out else None,
            traces,
            engine_name=engine_name,
        )
        return replace(
            result,
            duration_s=elapsed,
            exit_code=status,
            trace_finished=bool(
                re.search(r"^Finished in .+\n?\s*$", log, re.MULTILINE)
            ),
        )


def _timed_out(engine_name, limit, log):
    """Return the timeout message and the end of the log."""
    return (
        f"{engine_name} timed out after {limit}; set TLC_TIMEOUT to change the limit",
        log_end(log),
    )


def _searched(task, search, unfinished, engine_name, outcome, detail=""):
    """Return the result of a search the engine announced as complete, as outcome when it found states."""
    if search.problem:
        return RunResult(
            task,
            Outcome.INCOMPLETE,
            detail=f"{unfinished}: {search.problem}",
            search_finished=False,
        )
    if search.states == 0:
        return RunResult(
            task,
            Outcome.INCOMPLETE,
            detail=f"{engine_name} found no initial states",
            states=0,
            search_finished=True,
        )
    return RunResult(
        task, outcome, detail=detail, states=search.states, search_finished=True
    )


def ordinary(task, status, log, timeout_limit=None, traces=False, *, engine_name="TLC"):
    if timeout_limit:
        message, tail = _timed_out(engine_name, timeout_limit, log)
        return RunResult(
            task, Outcome.FAIL, search_finished=False, detail=message, lines=tail
        )
    if status == 0 and (search := completed_search(log)) is not None:
        return _searched(
            task,
            search,
            f"{engine_name} did not complete the search",
            engine_name,
            Outcome.PASS,
            f"{search.distinct} distinct states found",
        )
    lines = re.split(r"\r\n|\r|\n", log)
    errors = [line for line in lines if line.startswith("Error:")]
    first = stop_reason(engine_name, status, log)
    return RunResult(
        task,
        Outcome.FAIL,
        detail=first,
        lines=(*errors[1:5], *reduced_trace(lines)),
        search_finished=False,
        violation=violation(first),
        trace=tlc_trace.parse(lines) if traces else None,
    )


def witness(
    task, invariant, status, log, timeout_limit=None, traces=False, *, engine_name="TLC"
):
    incomplete = f"{engine_name} did not complete the reach check"
    if timeout_limit:
        message, tail = _timed_out(engine_name, timeout_limit, log)
        return RunResult(
            task,
            Outcome.INCOMPLETE,
            detail=f"{incomplete}: {message}",
            search_finished=False,
            lines=tail,
        )
    lines = re.split(r"\r\n|\r|\n", log)
    if status == 12:
        transitions, trace = tlc_trace.reach_witness(lines, invariant, keep=traces)
        if transitions is not None:
            return RunResult(
                task,
                Outcome.WITNESS,
                f"{transitions + 1} states ({transitions} transitions)",
                transitions=transitions,
                search_finished=False,
                trace=trace,
            )
    if status == 0 and (search := completed_search(log)) is not None:
        return _searched(task, search, incomplete, engine_name, Outcome.UNREACHED)
    cause = stop_reason(engine_name, status, log)
    found = violation(cause)
    if status != 12 and found and found.name == invariant:
        # The check looks for this violation, so in a run that did not end with it, only the exit status says why.
        cause = f"{engine_name} exited {status}"
    return RunResult(
        task,
        Outcome.INCOMPLETE,
        detail=f"{incomplete}: {cause}",
        search_finished=False,
        lines=tuple(log.removesuffix("\n").split("\n")) if log else (),
    )
