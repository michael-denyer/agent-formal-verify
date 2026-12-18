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
from tlc_engines import completed_search, config, run_directory
from tlc_results import Outcome, RunResult, violation


def reduced_trace(log):
    """Return the error trace reduced to what each step changed, or the end of the log when it holds no trace."""
    lines = tlc_trace.reduce(re.split(r"\r\n|\r|\n", log))
    return (
        lines
        if lines is not None
        else [line for line in log.split("\n") if line.strip()][-40:]
    )


def require_task_modules(directory, expected):
    modules = [path for path in directory.iterdir() if path.suffix.lower() == ".tla"]
    actual = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in modules
        if not path.is_symlink() and path.is_file()
    }
    if actual != expected or len(actual) != len(modules):
        raise ValueError("TLA modules supplied to the engine changed")


def run_engine(checker, directory, module, cfg, expected, **options):
    if expected is not None:
        require_task_modules(directory, expected)
    result = checker.run(directory, module, cfg, **options)
    if expected is not None:
        require_task_modules(directory, expected)
        config_path = directory / "MC.cfg"
        if (
            config_path.is_symlink()
            or not config_path.is_file()
            or config_path.read_bytes() != cfg.encode("utf-8")
        ):
            raise ValueError("TLA configuration supplied to the engine changed")
    return result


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
    """Return the timeout message and the last ten lines of the log that are not blank."""
    return (
        f"{engine_name} timed out after {limit}; set TLC_TIMEOUT to change the limit",
        tuple(line for line in log.split("\n") if line.strip())[-10:],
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
    errors = [line for line in log.split("\n") if line.startswith("Error:")]
    first = errors[0] if errors else ""
    return RunResult(
        task,
        Outcome.FAIL,
        detail=first,
        lines=(*errors[1:5], *reduced_trace(log)),
        search_finished=False,
        violation=violation(first),
        trace=tlc_trace.parse(re.split(r"\r\n|\r|\n", log)) if traces else None,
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
            detail=incomplete,
            search_finished=False,
            lines=(message, *tail),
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
    return RunResult(
        task,
        Outcome.INCOMPLETE,
        detail=incomplete,
        search_finished=False,
        lines=tuple(log.removesuffix("\n").split("\n")) if log else (),
    )
