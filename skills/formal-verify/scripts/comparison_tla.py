# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Require complete typed matrix evidence for a target-owned finite projection."""

import contextlib
import hashlib
import sys
import tempfile
import types
from dataclasses import replace
from pathlib import Path

import runner
import storage
import tlc
from tlc_engines import engine as selected_engine
from tlc_results import ActionResult, Outcome, RunResult
from tlc_tasks import run_task

ADAPTER_SHA256 = "c039e0f4e843c67a8200bf694bdeb6e45245c812d7a8084ba38d22ace513692b"
PROJECTION_SHA256 = "f98be4d78c1af443aed9ba58360ccf4452b1edf35e7255c2c9ee41f74daafcb4"


def queue_projection():
    path = (
        Path(__file__).absolute().parents[1] / "examples/queue-comparison/projection.py"
    )
    source = path.read_bytes()
    module = types.ModuleType("queue_projection")
    module.__file__ = str(path)
    module.source_sha256 = hashlib.sha256(source).hexdigest()
    code = compile(source, str(path), "exec")
    if module.source_sha256 != PROJECTION_SHA256:
        raise ValueError("installed projection helper differs from the trusted source")
    exec(code, module.__dict__)  # noqa: S102 - execute only the installed helper from its pinned source bytes
    if any(
        not callable(getattr(module, name, None))
        for name in ("imports", "prepare", "vectors", "trace_rows")
    ):
        raise ValueError("installed projection helper is incomplete")
    return module


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def input_state(files, directories):
    """Include directory membership, lexical bindings and bytes, including dangling links."""
    state = {"directories": {}, "files": {}}
    paths = set(files)
    for directory in directories:
        root = Path(directory)
        state["directories"][directory] = str(root.resolve(strict=True))
        paths.update(
            str(path) for path in root.iterdir() if path.suffix.lower() == ".tla"
        )
    for name in sorted(paths):
        path = Path(name)
        state["files"][name] = {
            "resolved": str(path.resolve()),
            "sha256": sha(path) if path.is_file() else None,
        }
    return state


def snapshot_inputs(raw_module):
    """Bind the requested third-stage sources before either observation driver starts."""
    projection = queue_projection()
    module = Path(raw_module).absolute()
    if not module.is_file():
        raise FileNotFoundError(f"TLA entry is missing: {module}")
    helper = Path(projection.__file__)
    files = [str(module), str(helper), str(helper.with_name("QueueProjection.tla"))]
    directories = [str(path.absolute()) for path in projection.imports(module)]
    state = input_state(files, directories)
    if (
        state["files"][str(helper.with_name("QueueProjection.tla"))]["sha256"]
        != ADAPTER_SHA256
    ):
        raise ValueError(
            "installed QueueProjection.tla differs from the trusted adapter"
        )
    if state["files"][str(helper)]["sha256"] != projection.source_sha256:
        raise ValueError("projection source changed while capturing inputs")
    if any(state["files"][name]["sha256"] is None for name in files):
        raise FileNotFoundError("a required projection input is missing")
    return {"files": files, "directories": directories, "state": state}


def check_snapshot(snapshot):
    try:
        if input_state(snapshot["files"], snapshot["directories"]) != snapshot["state"]:
            raise ValueError("requested TLA inputs changed after the initial snapshot")
    except OSError as error:
        raise ValueError(
            f"requested TLA input is no longer available: {error}"
        ) from error


def assess(results, module, groups, projection):
    tasks = {}
    differences = []
    for result in results:
        if isinstance(result, ActionResult):
            if result.module != module or result.outcome not in (
                Outcome.PASS,
                Outcome.NOTE,
            ):
                raise ValueError("unexpected or incomplete projection action result")
            continue
        if not isinstance(result, RunResult):
            raise TypeError("unexpected projection result")
        task = result.task
        window = next(
            (w for w in groups if task.run.bindings == (("Window", str(w)),)), None
        )
        kind = "reach" if task.reach else "run"
        identity = (window, kind)
        if (
            window is None
            or task.module != module
            or task.spec != module.name
            or task.symmetry
            or not task.check_deadlock
            or task.run.label != f"window={window}"
            or identity in tasks
            or tuple(check.line for check in task.checks)
            != (() if task.reach else ("INVARIANT ProjectionOK",))
            or (
                task.reach
                and (
                    task.reach.operator != "LastRow"
                    or task.reach.match != f"window={window}"
                )
            )
        ):
            raise ValueError("unexpected, duplicate or misidentified projection task")
        tasks[identity] = result
    if tasks.keys() != {(w, kind) for w in groups for kind in ("run", "reach")}:
        raise ValueError("missing projection window or reach result")
    evidence = []
    for window, rows in groups.items():
        reached = tasks[window, "reach"]
        if (
            reached.outcome is not Outcome.WITNESS
            or reached.transitions != len(rows) - 1
            or reached.exit_code != 12
            or not reached.trace_finished
        ):
            raise ValueError(f"window {window} has no exact last-row witness")
        last_id = projection.trace_rows(reached.trace, rows, complete=True)
        if last_id != rows[-1]["input"]["id"]:
            raise ValueError(
                f"window {window} witness did not identify the expected final input"
            )
        result = tasks[window, "run"]
        if result.outcome is Outcome.PASS:
            if result.search_finished is not True or result.states != len(rows):
                raise ValueError(f"window {window} did not finish the entire domain")
        elif (
            result.outcome is Outcome.FAIL
            and result.violation is not None
            and result.violation.kind == "Invariant"
            and result.violation.name == "ProjectionOK"
            and result.exit_code == 12
            and result.trace_finished
        ):
            differing_id = projection.trace_rows(result.trace, rows, complete=False)
            cursor = len(result.trace.steps)
            if (
                not 1 <= cursor <= len(rows)
                or differing_id != rows[cursor - 1]["input"]["id"]
            ):
                raise ValueError(
                    f"window {window} discrepancy did not identify its input"
                )
            differences.append(
                {
                    "window": window,
                    "id": differing_id,
                    "cursor": cursor,
                    "invariant": "ProjectionOK",
                }
            )
        else:
            raise ValueError(
                f"window {window} has no attributed comparison: {result.detail}"
            )
        evidence.append(
            {
                "window": window,
                "operations": len(rows),
                "last_id": last_id,
                "transitions": reached.transitions,
                "run": result.record(),
            }
        )
    return differences, evidence


def compare(raw_module, data, rows, report, *, initial=None):
    report.clear()
    report.update(
        status="inconclusive",
        scope="62 isolated queue operations; one worker, seven items, "
        "open and unparked, all pending slots ready; counters and operation phase only",
    )
    try:
        initial = snapshot_inputs(raw_module) if initial is None else initial
        check_snapshot(initial)
        report["initial_inputs"] = initial["state"]
        projection = queue_projection()
        groups = projection.prepare(data, rows)
        canonical = Path(projection.__file__).with_name("QueueProjection.tla")
        adapter = canonical.read_bytes()
        report["projection"] = {
            "path": projection.__file__,
            "sha256": projection.source_sha256,
        }
        report["adapter_sha256"] = hashlib.sha256(adapter).hexdigest()
        module = Path(raw_module).absolute()
        if module.name != "QueueProjection.tla" or not module.is_file():
            raise ValueError("expected an existing QueueProjection.tla entry module")
        if module.read_bytes() != adapter:
            raise ValueError(
                "QueueProjection.tla must match the installed adapter; edit the sibling queue model"
            )
        snapshot = {}
        modules = {}
        names = set()
        for directory in projection.imports(module):
            for path in directory.iterdir():
                if path.suffix.lower() != ".tla":
                    continue
                if not path.is_file():
                    continue  # An unrelated dangling editor link is not an imported module.
                folded = path.name.casefold()
                if folded == "queuevectors.tla":
                    raise ValueError(
                        "QueueVectors.tla is reserved for validated observations"
                    )
                if folded in names:
                    raise ValueError(f"ambiguous module: {path.name}")
                if path.suffix != ".tla" or not path.stem.isascii():
                    raise ValueError(
                        "module names require ASCII and a lowercase .tla suffix"
                    )
                names.add(folded)
                modules[path.name] = path
                snapshot[str(path)] = {
                    "resolved": str(path.resolve()),
                    "sha256": sha(path),
                }
        report.update(module=str(module), inputs=snapshot)
        with tempfile.TemporaryDirectory(
            prefix="comparison-tla-", dir=storage.ensure_temp_root()
        ) as temp:
            work = Path(temp)
            for name, path in modules.items():
                with (work / name).open("xb") as destination:
                    destination.write(path.read_bytes())
                if sha(work / name) != snapshot[str(path)]["sha256"]:
                    raise ValueError("TLA input changed while staging")
            vectors = work / "QueueVectors.tla"
            vector_text = projection.vectors(groups)
            vectors.write_text(vector_text, encoding="utf-8")
            report["vectors_sha256"] = hashlib.sha256(vector_text.encode()).hexdigest()
            matrix = work / "QueueProjection.matrix"
            matrix_text = (
                "spec QueueProjection.tla\ncheck INVARIANT ProjectionOK\n"
                + "".join(f"reach LastRow | window={w}\n" for w in groups)
                + "".join(f"run window={w} | Window={w}\n" for w in groups)
            )
            matrix.write_text(matrix_text, encoding="utf-8")
            staged = {
                "directories": {str(work): str(work.resolve())},
                "files": {
                    str(work / name): {
                        "resolved": str((work / name).resolve()),
                        "sha256": snapshot[str(path)]["sha256"],
                    }
                    for name, path in modules.items()
                },
            }
            staged["files"][str(vectors)] = {
                "resolved": str(vectors.resolve()),
                "sha256": report["vectors_sha256"],
            }
            staged["files"][str(matrix)] = {
                "resolved": str(matrix.resolve()),
                "sha256": hashlib.sha256(matrix_text.encode()).hexdigest(),
            }
            expected_modules = {
                Path(path).name: entry["sha256"]
                for path, entry in staged["files"].items()
                if Path(path).suffix == ".tla"
            }
            results, engine = [], {}
            with contextlib.redirect_stdout(sys.stderr):
                status = tlc.check_matrix(
                    matrix,
                    observed=results.append,
                    evidence=engine,
                    traces=True,
                    expected_modules=expected_modules,
                )
            if input_state([str(matrix)], [str(work)]) != staged:
                raise ValueError("staged TLA inputs changed during comparison")
            report["engine"] = engine.get("engine")
            differences, runs = assess(results, work / module.name, groups, projection)
            # A prefix of a failed trace is not proof that its last printed row
            # failed. Isolate that row in a fresh one-state check of the same action.
            for difference in differences:
                window, cursor = difference["window"], difference["cursor"]
                result = next(
                    r
                    for r in results
                    if isinstance(r, RunResult)
                    and not r.task.reach
                    and r.task.run.bindings == (("Window", str(window)),)
                )
                task = replace(
                    result.task, run=replace(result.task.run, label=f"isolate={cursor}")
                )
                isolated = adapter.decode("utf-8").replace(
                    "Rows == Vectors(Window)", f"Rows == <<Vectors(Window)[{cursor}]>>"
                )
                checked = run_task(
                    selected_engine(isolated=True),
                    task,
                    work,
                    source=isolated,
                    traces=True,
                    expected_modules=expected_modules,
                )
                if (
                    checked.outcome is not Outcome.FAIL
                    or checked.exit_code != 12
                    or not checked.trace_finished
                    or checked.violation is None
                    or checked.violation.kind != "Invariant"
                    or checked.violation.name != "ProjectionOK"
                    or not checked.violation.initial
                ):
                    raise ValueError(
                        "the attributed row did not independently violate ProjectionOK"
                    )
                if (
                    projection.trace_rows(
                        checked.trace, [groups[window][cursor - 1]], complete=True
                    )
                    != difference["id"]
                ):
                    raise ValueError(
                        "isolated row replay did not identify the attributed input"
                    )
            if status != int(bool(differences)):
                raise ValueError("matrix exit and typed projection evidence disagree")
            if (
                sha(Path(projection.__file__)) != projection.source_sha256
                or canonical.read_bytes() != adapter
            ):
                raise ValueError(
                    "installed projection source changed during comparison"
                )
            for path, entry in snapshot.items():
                if (
                    str(Path(path).resolve()) != entry["resolved"]
                    or sha(Path(path)) != entry["sha256"]
                ):
                    raise ValueError("TLA input changed during comparison")
            check_snapshot(initial)
            if input_state([str(matrix)], [str(work)]) != staged:
                raise ValueError("staged TLA inputs changed during comparison")
            for run in runs:
                run["run"]["spec"] = str(module.resolve())
                run["run"]["module_path"] = str(module)
            report.update(
                status="different" if differences else "agree",
                count=sum(map(len, groups.values())),
                runs=runs,
                first_difference=differences[0] if differences else None,
            )
            return int(bool(differences))
    except (FileNotFoundError, ImportError, runner.Unavailable) as error:
        report["reason"] = str(error)
        return 3
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        SyntaxError,
        storage.TempDirError,
    ) as error:
        report["reason"] = str(error)
        return 4
