# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Fixed isolated bootstrap: source-only staging and transitive import provenance."""
import contextlib
import importlib.machinery
import io
import json
import pathlib
import runpy
import sys
import sysconfig


def main():
    request = json.load(sys.stdin)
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
            executable = pathlib.Path(args[0]).name.lower()
            if 'python' in executable or executable in ('sh', 'bash', 'zsh', 'env'):
                raise RuntimeError('Python children and shell wrappers have no established provenance')
        if event in ('os.system', 'os.exec', 'os.posix_spawn'):
            raise RuntimeError('untracked process launch')

    sys.addaudithook(audit)
    with contextlib.redirect_stdout(io.StringIO()):
        namespace = runpy.run_path(str(root / request['driver']))
        response = namespace['run'](request['data'], request['side'])
    if not isinstance(response, dict) or response.keys() != {'results', 'tools', 'settings'}:
        raise ValueError('driver must return results, tools and settings')
    response['imports'] = sorted(seen)
    print(json.dumps(response))


if __name__ == '__main__':
    try:
        main()
    except FileNotFoundError as error:
        print(str(error), file=sys.stderr)
        sys.exit(3)
    except Exception as error:  # noqa: BLE001 - any driver failure leaves evidence unfinished
        print(str(error), file=sys.stderr)
        sys.exit(4)
