# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Compare complete deterministic observations from two trusted local Python drivers."""
import os
import sys

if __name__ == '__main__' and not (sys.flags.isolated and sys.flags.no_site):
    os.execv(sys.executable, [sys.executable, '-I', '-S', '-B', os.path.abspath(__file__), *sys.argv[1:]])

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

sys.dont_write_bytecode = True
sys.pycache_prefix = str(Path(tempfile.gettempdir()) / ('comparison-imports-' + uuid.uuid4().hex))
if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import processes
import storage
from contract import read_object, render


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fields(value, names):
    if not isinstance(value, dict) or value.keys() != set(names.split()):
        raise ValueError(f'expected fields: {names}')


def integers(value, width):
    if isinstance(value, list):
        for item in value:
            integers(item, width)
    elif type(value) is not int or not 0 <= value < 2 ** width:
        raise ValueError(f'expected unsigned {width}-bit integer or array')


def validate(data):
    fields(data, 'version widths constants sources settings cases')
    if type(data['version']) is not int or data['version'] != 1:
        raise ValueError('unsupported version')
    fields(data['widths'], 'input output')
    for width in data['widths'].values():
        if type(width) is not int or not 1 <= width <= 256:
            raise ValueError('width must be 1..256')
    if not isinstance(data['constants'], dict):
        raise TypeError('constants must be an object')
    for value in data['constants'].values():
        integers(value, data['widths']['input'])
    fields(data['sources'], 'code model')
    fields(data['settings'], 'code model')
    if not all(isinstance(value, dict) for value in data['settings'].values()):
        raise ValueError('settings must be objects')
    if not isinstance(data['cases'], list) or not data['cases']:
        raise ValueError('nonempty cases required')
    ids = set()
    for case in data['cases']:
        fields(case, 'id operation pre arguments')
        for key in ('id', 'operation'):
            if not isinstance(case[key], str) or not case[key].strip():
                raise ValueError(f'nonempty {key} required')
        if case['id'] in ids:
            raise ValueError('duplicate case ID')
        ids.add(case['id'])
        integers(case['pre'], data['widths']['input'])
        integers(case['arguments'], data['widths']['input'])


def inventory(spec, base, driver, bindings):
    fields(spec, 'root files')
    if not isinstance(spec['root'], str) or not isinstance(spec['files'], list) or not spec['files']:
        raise ValueError('source root and files required')
    root = bind(base / spec['root'], bindings)
    found = {}
    for name in spec['files']:
        if not isinstance(name, str):
            raise TypeError('source filenames must be strings')
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts or str(relative) != name:
            raise ValueError('source names must be canonical relative paths')
        path = root / relative
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError('source must be a regular file without symlinks')
        bindings.append((path, path))
        if '__pycache__' in relative.parts or path.suffix in ('.pyc', '.pyo', '.so', '.pyd'):
            raise ValueError('cached or native Python modules are unsupported')
        if name in found:
            raise ValueError('duplicate source')
        found[name] = {'path': str(path), 'sha256': digest(path)}
    driver_name = str(driver.relative_to(root))
    if driver_name not in found or driver.suffix != '.py':
        raise ValueError('driver must be declared Python source')
    return found, driver_name


def outputs(response, data):
    fields(response, 'results tools imports settings')
    if render(response['settings']) != render(data['settings']):
        raise ValueError('changed settings')
    if not isinstance(response['tools'], dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in response['tools'].items()
    ):
        raise ValueError('tool versions required')
    rows = response['results']
    if not isinstance(rows, list) or len(rows) != len(data['cases']):
        raise ValueError('incomplete result set')
    for case, row in zip(data['cases'], rows):
        fields(row, 'input outcome value post')
        if render(row['input']) != render(case):
            raise ValueError('misaligned or changed input')
        if not isinstance(row['outcome'], str) or not row['outcome'].strip():
            raise ValueError('outcome tag required')
        integers(row['post'], data['widths']['output'])
        if row['value'] is not None:
            integers(row['value'], data['widths']['output'])
    return rows


def bind(path, bindings):
    lexical = path.absolute()
    resolved = lexical.resolve(strict=True)
    bindings.append((lexical, resolved))
    return resolved


def check_bindings(bindings):
    if any(lexical.resolve(strict=True) != resolved for lexical, resolved in bindings):
        raise RuntimeError('lexical input path changed')


def run_driver(command, request, work, timeout):
    # The bootstrap remains alive after writing its result, reserving its session
    # until cleanup finishes. This also covers successful and failed drivers whose
    # background children closed their output streams.
    result = work / 'driver-result.json'
    with tempfile.TemporaryFile() as inputs, tempfile.TemporaryFile() as errors:
        inputs.write(json.dumps(request).encode())
        inputs.seek(0)

        def collect(process):
            deadline = time.monotonic() + timeout
            next_check = time.monotonic() + 1
            while not result.exists():
                if time.monotonic() >= min(deadline, next_check):
                    # Never poll or reap here: even a crashed leader must reserve its
                    # session ID until stop() has terminated its surviving children.
                    running = processes._running([process.pid])
                    if result.exists():
                        break
                    if not running:
                        process.stop()
                        errors.seek(0)
                        printed = errors.read().decode(errors='replace').strip()
                        raise RuntimeError(f"{request['side']} driver exited {process.returncode} without a result"
                                           + (f': {printed}' if printed else ''))
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(command, timeout)
                    next_check = time.monotonic() + 1
                time.sleep(0.01)
            record = read_object(result.read_bytes(), 'driver completion')
            process.stop()
            listing = processes._listing('pid=,stat=', processes.SURVIVOR_PS_TIMEOUT)
            if listing is None or any(len(row) == 2 and row[0].isdigit()
                                      and not row[1].startswith('Z')
                                      and processes._in_session(int(row[0]), process.pid)
                                      for row in listing):
                raise RuntimeError('driver process cleanup could not be established')
            errors.seek(0)
            return subprocess.CompletedProcess(command, record['status'],
                                               record['stdout'].encode(), errors.read())

        return processes.guarded(command + [str(result)], collect, own_session=True,
                                 stdin=inputs, stdout=errors, stderr=errors, cwd=work)


def compare(args, report):
    bindings = []
    path = bind(Path(args.cases), bindings)
    initial = digest(path)
    data = read_object(path.read_bytes(), 'cases')
    validate(data)
    drivers = {side: bind(Path(getattr(args, side)), bindings) for side in ('code', 'model')}
    if drivers['code'].samefile(drivers['model']):
        raise ValueError('distinct drivers required')
    inventories = {side: inventory(data['sources'][side], Path(args.cases).absolute().parent, drivers[side], bindings) for side in drivers}
    report.update(case_file=str(path), case_sha256=initial, widths=data['widths'],
                  constants=data['constants'], settings=data['settings'], count=len(data['cases']), drivers={})
    tla_snapshot, tla_error = None, None
    if args.tla is not None:
        try:
            installed = Path(__file__).resolve().with_name('comparison_tla.py')
            if not installed.is_file():
                raise FileNotFoundError(f'installed TLA comparison helper is missing: {installed}')
            if installed.resolve() != installed:
                raise ValueError('installed TLA comparison helper must be a local file')
            import comparison_tla

            location = getattr(getattr(comparison_tla, '__spec__', None), 'origin', None)
            if not isinstance(location, str) or Path(location).resolve() != installed:
                raise ValueError('TLA comparison helper was not loaded from this installation')
            if any(not callable(getattr(comparison_tla, name, None)) for name in ('snapshot_inputs', 'check_snapshot', 'compare')):
                raise ValueError('installed TLA comparison helper is incomplete')
            tla_snapshot = comparison_tla.snapshot_inputs(args.tla)
        except (ImportError, FileNotFoundError) as error:
            tla_error = (3, str(error))
        except (OSError, ValueError, TypeError, SyntaxError) as error:
            tla_error = (4, str(error))
    all_rows = {}
    for side, driver_path in drivers.items():
        entries, driver = inventories[side]
        with tempfile.TemporaryDirectory(prefix='compare-steps-', dir=storage.ensure_temp_root()) as temp:
            work = Path(temp)
            source = work / 'source'
            source.mkdir()
            for name, entry in entries.items():
                target = source / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(entry['path'], target)
                if digest(target) != entry['sha256']:
                    raise RuntimeError('source changed during staging')
            request = {'data': data, 'source': str(source), 'driver': driver, 'files': list(entries), 'side': side}
            report['drivers'][side] = {'path': str(driver_path), 'inputs': entries}
            try:
                process = run_driver(
                    [sys.executable, '-I', '-S', '-B', '-X', f'pycache_prefix={work / "bytecode"}',
                     str(Path(__file__).resolve().with_name('comparison_driver.py'))],
                    request, work, args.timeout)
            except subprocess.TimeoutExpired as error:
                raise RuntimeError(f'{side} driver timed out') from error
            if process.returncode == 3:
                raise FileNotFoundError(process.stderr.decode(errors='replace').strip())
            if process.returncode:
                raise RuntimeError(f'{side} driver failed: {process.stderr.decode(errors="replace").strip()}')
            check_bindings(bindings)
            response = read_object(process.stdout, side)
            all_rows[side] = outputs(response, data)
            report['drivers'][side].update(tools=response['tools'], imports=response['imports'])
            for name, entry in entries.items():
                if digest(source / name) != entry['sha256']:
                    raise RuntimeError('staged input changed')
    def revalidate():
        try:
            check_bindings(bindings)
            for entries, _ in inventories.values():
                if any(digest(Path(entry['path'])) != entry['sha256'] for entry in entries.values()):
                    raise RuntimeError('declared input changed')
            if digest(path) != initial:
                raise RuntimeError('case file changed')
        except OSError as error:
            raise RuntimeError(f'comparison input no longer available: {error}') from error

    revalidate()
    differences = [{'id': case['id'], 'code': code, 'model': model}
                   for case, code, model in zip(data['cases'], all_rows['code'], all_rows['model'])
                   if render(code) != render(model)]
    report.update(status='different' if differences else 'agree', differences=len(differences),
                  first_difference=differences[0] if differences else None)
    if args.tla is not None:
        report['two_way'] = {name: report[name] for name in ('status', 'differences', 'first_difference')}
        report['tla'] = {'status': 'not_run', 'reason': 'requires complete two-way agreement'}
        if not differences:
            report['status'] = 'inconclusive'
            report['tla'] = {'status': 'inconclusive'}
            try:
                if tla_error is not None:
                    status, report['tla']['reason'] = tla_error
                else:
                    try:
                        comparison_tla.check_snapshot(tla_snapshot)
                        status = comparison_tla.compare(args.tla, data, all_rows['code'], report['tla'],
                                                        initial=tla_snapshot)
                        comparison_tla.check_snapshot(tla_snapshot)
                        expected = {0: 'agree', 1: 'different', 3: 'inconclusive', 4: 'inconclusive'}
                        tla = report['tla']
                        if type(status) is not int or status not in expected or expected[status] != tla.get('status'):
                            raise ValueError('TLA comparison helper returned no complete verdict')
                        if status == 1:
                            first = tla.get('first_difference')
                            if not isinstance(first, dict) or not isinstance(first.get('id'), str) or not first['id']:
                                raise ValueError('TLA comparison helper did not attribute its discrepancy')
                    except (AttributeError, TypeError, ValueError) as error:
                        report['tla'] = {'status': 'inconclusive', 'reason': str(error)}
                        status = 4
            finally:
                try:
                    revalidate()
                except RuntimeError as error:
                    # Both conclusions rely on the same inputs remaining bound.
                    # Retain the original input digests for diagnosis, not verdicts.
                    report['two_way'] = {'status': 'inconclusive', 'reason': str(error)}
                    report['tla'] = {'status': 'inconclusive', 'reason': str(error)}
                    report.pop('differences', None)
                    report.pop('first_difference', None)
                    raise
            report['status'] = report['tla']['status']
            if status in (3, 4):
                report['reason'] = report['tla'].get('reason') or 'TLA comparison did not establish a verdict'
            elif status == 1:
                report['reason'] = 'TLA projection differs at ' + report['tla']['first_difference']['id']
            return status
    return int(bool(differences))


def main():
    processes.replace_closed_output()
    processes.write_utf8(sys.stdout)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cases')
    parser.add_argument('--code', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--tla', help='also check the bounded queue QueueProjection.tla')
    parser.add_argument('--timeout', type=float, default=30)
    args = parser.parse_args()
    report = {'kind': 'step-comparison', 'version': 1, 'status': 'inconclusive',
              'scope': 'complete declared finite inputs; trusted drivers and native tools',
              'python': sys.version.split()[0],
              'bootstrap_sha256': digest(Path(__file__).resolve().with_name('comparison_driver.py'))}
    try:
        if args.tla is not None and not args.tla.strip():
            raise ValueError('--tla requires a nonempty entry path')
        if not 0 < args.timeout <= 3600:
            raise ValueError('timeout must be in (0, 3600]')
        with processes.signal_cleanup():
            status = compare(args, report)
    except processes.SignalTerminated as error:
        error.exit()
    except FileNotFoundError as error:
        report['reason'], status = str(error), 3
    except (ValueError, TypeError, KeyError) as error:
        report['reason'], status = str(error), 2 if 'drivers' not in report else 4
    except (OSError, RuntimeError, storage.TempDirError) as error:
        report['reason'], status = str(error), 4
    print(json.dumps(report) if args.json else
          f"{report['status'].upper()} {report.get('reason', str(report.get('differences', 0)) + ' differences')}")
    return status


if __name__ == '__main__':
    sys.exit(main())
