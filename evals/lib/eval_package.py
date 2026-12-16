# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Stage the same package for the agent and the independent evaluator."""
import json
import shutil
from fnmatch import fnmatch
from pathlib import Path


def copy_package(root, plugin):
    """Copy what the npm package ships: the entries of package.json files, less its exclusions."""
    package = json.loads((root / "package.json").read_text(encoding="utf8"))
    files = package.get("files", [])
    entries = [name for name in files if not name.startswith("!")]
    excluded = [name[1:].rstrip("/") for name in files if name.startswith("!")]

    def ignore(directory, names):
        base = Path(directory).relative_to(root)
        return [n for n in names if any(fnmatch((base / n).as_posix(), pattern) for pattern in excluded)]

    plugin.mkdir(parents=True)
    shutil.copy2(root / "package.json", plugin / "package.json")
    for name in entries:
        source = root / name.rstrip("/")
        if source.is_dir():
            shutil.copytree(source, plugin / source.name, ignore=ignore)
        elif source.is_file():
            shutil.copy2(source, plugin / source.name)
