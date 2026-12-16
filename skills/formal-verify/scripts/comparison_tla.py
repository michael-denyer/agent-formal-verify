# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Require complete typed matrix evidence for a target-owned finite projection."""
import contextlib
import hashlib
import importlib.util
import sys
import tempfile
from pathlib import Path

import runner
import storage
import tlc
from tlc_results import ActionResult, Outcome, RunResult


def queue_projection():
    path = Path(__file__).resolve().parents[1] / 'examples/queue-comparison/projection.py'
    spec = importlib.util.spec_from_file_location('queue_projection', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def assess(results, module, groups, projection):
    tasks = {}
    differences = []
    for result in results:
        if isinstance(result, ActionResult):
            if result.module != module or result.outcome not in (Outcome.PASS, Outcome.NOTE):
                raise ValueError('unexpected or incomplete projection action result')
            continue
        if not isinstance(result, RunResult):
            raise TypeError('unexpected projection result')
        task = result.task
        window = next((w for w in groups if task.run.bindings == (('Window', str(w)),)), None)
        kind = 'reach' if task.reach else 'run'
        identity = (window, kind)
        if (window is None or task.module != module or task.spec != module.name or task.symmetry or not task.check_deadlock
                or task.run.label != f'window={window}' or identity in tasks
                or tuple(check.line for check in task.checks) != (() if task.reach else ('INVARIANT ProjectionOK',))
                or (task.reach and (task.reach.operator != 'LastRow' or task.reach.match != f'window={window}'))):
            raise ValueError('unexpected, duplicate or misidentified projection task')
        tasks[identity] = result
    if tasks.keys() != {(w, kind) for w in groups for kind in ('run', 'reach')}:
        raise ValueError('missing projection window or reach result')
    evidence = []
    for window, rows in groups.items():
        reached = tasks[window, 'reach']
        if reached.outcome is not Outcome.WITNESS or reached.transitions != len(rows) - 1:
            raise ValueError(f'window {window} has no exact last-row witness')
        last_id = projection.trace_rows(reached.trace, rows, complete=True)
        result = tasks[window, 'run']
        if result.outcome is Outcome.PASS:
            if result.search_finished is not True or result.states != len(rows):
                raise ValueError(f'window {window} did not finish the entire domain')
        elif (result.outcome is Outcome.FAIL and result.violation is not None
              and result.violation.kind == 'Invariant' and result.violation.name == 'ProjectionOK'):
            differing_id = projection.trace_rows(result.trace, rows, complete=False)
            differences.append({'window': window, 'id': differing_id,
                                'cursor': len(result.trace.steps), 'invariant': 'ProjectionOK'})
        else:
            raise ValueError(f'window {window} has no attributed comparison: {result.detail}')
        evidence.append({'window': window, 'operations': len(rows), 'last_id': last_id,
                         'transitions': reached.transitions, 'run': result.record()})
    return differences, evidence


def compare(raw_module, data, rows, report):
    report.clear()
    report.update(status='inconclusive', scope='62 isolated queue operations; one worker, seven items, '
                  'open and unparked, all pending slots ready; counters and operation phase only')
    projection = queue_projection()
    try:
        groups = projection.prepare(data, rows)
        module = Path(raw_module).absolute()
        if module.name != 'QueueProjection.tla' or not module.is_file():
            raise ValueError('expected an existing QueueProjection.tla entry module')
        snapshot = {}
        modules = {}
        for directory in projection.imports(module):
            for path in directory.glob('*.tla'):
                if not path.is_file():
                    continue  # An unrelated dangling editor link is not an imported module.
                if path.name == 'QueueVectors.tla':
                    raise ValueError('QueueVectors.tla is reserved for validated observations')
                if path.name in modules:
                    raise ValueError(f'ambiguous module: {path.name}')
                modules[path.name] = path
                snapshot[str(path)] = {'resolved': str(path.resolve()), 'sha256': sha(path)}
        report.update(module=str(module), inputs=snapshot)
        with tempfile.TemporaryDirectory(prefix='comparison-tla-', dir=storage.ensure_temp_root()) as temp:
            work = Path(temp)
            for name, path in modules.items():
                (work / name).write_bytes(path.read_bytes())
                if sha(work / name) != snapshot[str(path)]['sha256']:
                    raise ValueError('TLA input changed while staging')
            vectors = work / 'QueueVectors.tla'
            vectors.write_text(projection.vectors(groups), encoding='utf-8')
            report['vectors_sha256'] = sha(vectors)
            matrix = work / 'QueueProjection.matrix'
            matrix.write_text('spec QueueProjection.tla\ncheck INVARIANT ProjectionOK\n'
                              + ''.join(f'reach LastRow | window={w}\n' for w in groups)
                              + ''.join(f'run window={w} | Window={w}\n' for w in groups), encoding='utf-8')
            results, engine = [], {}
            with contextlib.redirect_stdout(sys.stderr):
                status = tlc.check_matrix(matrix, observed=results.append, evidence=engine, traces=True)
            report['engine'] = engine.get('engine')
            differences, runs = assess(results, work / module.name, groups, projection)
            if status != int(bool(differences)):
                raise ValueError('matrix exit and typed projection evidence disagree')
            for path, entry in snapshot.items():
                if str(Path(path).resolve()) != entry['resolved'] or sha(Path(path)) != entry['sha256']:
                    raise ValueError('TLA input changed during comparison')
            for run in runs:
                run['run']['spec'] = str(module.resolve())
                run['run']['module_path'] = str(module)
            report.update(status='different' if differences else 'agree', count=sum(map(len, groups.values())),
                          runs=runs, first_difference=differences[0] if differences else None)
            return int(bool(differences))
    except (FileNotFoundError, runner.Unavailable) as error:
        report['reason'] = str(error)
        return 3
    except (ValueError, TypeError, KeyError, OSError, storage.TempDirError) as error:
        report['reason'] = str(error)
        return 4
