# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Fixed isolated bootstrap: source-only staging and transitive import provenance."""
import contextlib
import importlib.machinery
import io
import json
import pathlib
import runpy
import shutil
import sys
import sysconfig
import time


def main(request):
    root = pathlib.Path(request['source']).resolve()
    allowed = {root / name for name in request['files']}
    stdlib = pathlib.Path(sysconfig.get_path('stdlib')).resolve()
    for name in request['files']:
        relative = pathlib.Path(name)
        module_name = relative.parts[0].removesuffix('.py') if len(relative.parts) == 1 else relative.parts[0]
        if relative.suffix == '.py' and module_name in sys.modules:
            raise ImportError(f'ambiguous source shadows bootstrap module: {module_name}')
    sys.path[:] = [str(root), *sys.path]
    seen = set()

    class Sources(importlib.machinery.PathFinder):
        @classmethod
        def find_spec(cls, fullname, path=None, target=None):
            spec = super().find_spec(fullname, path, target)
            if spec is None:
                return None
            if spec.origin is None:
                raise ImportError(f'unresolved module origin: {fullname}')
            origin = pathlib.Path(spec.origin).resolve()
            if origin in allowed:
                if origin.suffix != '.py':
                    raise ImportError('only declared Python source may be imported')
                seen.add(str(origin.relative_to(root)))
            elif stdlib not in origin.parents or 'site-packages' in origin.parts:
                raise ImportError(f'undeclared import: {fullname}')
            return spec

    sys.meta_path[:] = [finder if finder is not importlib.machinery.PathFinder else Sources
                        for finder in sys.meta_path]

    def audit(event, args):
        if event == 'subprocess.Popen':
            if args[2] is not None or args[3] is not None:
                raise RuntimeError('custom subprocess cwd or environment is unsupported')
            executable_path = pathlib.Path(shutil.which(args[0]) or args[0]).resolve(strict=True)
            launched, program = pathlib.Path(args[0]).name.lower(), executable_path.name.lower()
            # sh can be a link to a program with another name. Under BusyBox cat is one as well, and both lead to busybox.
            names = (launched,) if program == 'busybox' else (launched, program)
            with executable_path.open('rb') as stream:
                scripted = stream.read(2) == b'#!'
            if scripted or any('python' in name or 'pypy' in name or name in (
                    'sh', 'ash', 'bash', 'busybox', 'csh', 'dash', 'env', 'fish', 'ksh', 'tcsh', 'zsh') for name in names):
                raise RuntimeError('Python children and shell wrappers have no established provenance')
            # Otherwise subprocess may start the checked program with os.posix_spawn, which is refused below.
            sys.modules['subprocess']._USE_POSIX_SPAWN = False
        if event == 'exec':
            filename = pathlib.Path(args[0].co_filename)
            if not (str(filename).startswith('<') and str(filename).endswith('>')):
                origin = filename.resolve()
                if origin in allowed:
                    if str(origin.relative_to(root)) != request['driver']:
                        seen.add(str(origin.relative_to(root)))
                elif stdlib not in origin.parents or 'site-packages' in origin.parts:
                    raise ImportError('executed Python source outside declared staging')
        if event in ('os.system', 'os.exec', 'os.posix_spawn'):
            raise RuntimeError('untracked process launch')

    sys.addaudithook(audit)
    with contextlib.redirect_stdout(io.StringIO()):
        namespace = runpy.run_path(str(root / request['driver']))
        if 'run' not in namespace:
            raise ValueError('driver must define run(data, side)')
        response = namespace['run'](request['data'], request['side'])
    if not isinstance(response, dict) or response.keys() != {'results', 'tools', 'settings'}:
        raise ValueError('driver must return results, tools and settings')
    response['imports'] = sorted(seen)
    return json.dumps(response)


def describe(error, source):
    """Name the exception and the last line of the staged source that led to it."""
    # This does not import traceback, which loads token on most versions: main would refuse a source named token.py, or
    # an import here would run it.
    where, tb = '', error.__traceback__
    while tb:
        path = pathlib.Path(tb.tb_frame.f_code.co_filename)
        if path.is_relative_to(source):
            where = f' ({path.relative_to(source)}, line {tb.tb_lineno})'
        tb = tb.tb_next
    message = f': {error}' if str(error) else ''
    return type(error).__name__ + message + where


if __name__ == '__main__':
    destination = pathlib.Path(sys.argv[1])
    request = json.load(sys.stdin)
    try:
        completed = {'status': 0, 'stdout': main(request)}
    except FileNotFoundError as error:
        print(str(error), file=sys.stderr, flush=True)
        completed = {'status': 3, 'stdout': ''}
    except BaseException as error:  # noqa: BLE001 - reserve the session even after a driver failure
        print(describe(error, request['source']), file=sys.stderr, flush=True)
        completed = {'status': 4, 'stdout': ''}
    temporary = destination.with_suffix('.pending')
    temporary.write_text(json.dumps(completed), encoding='utf-8')
    temporary.replace(destination)
    while True:
        time.sleep(60)
