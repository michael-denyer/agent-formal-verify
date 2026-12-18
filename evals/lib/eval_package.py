# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Stage the same package for the agent and the independent evaluator."""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def copy_package(root, plugin):
    """Let npm apply its own file selection rules without running package scripts."""
    try:
        with tempfile.TemporaryDirectory(prefix="eval-pack-") as cache:
            result = subprocess.run(
                [
                    "npm",
                    "pack",
                    "--dry-run",
                    "--ignore-scripts",
                    "--offline",
                    "--json",
                    "--cache",
                    cache,
                ],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"npm pack timed out for {root}") from error
    if result.returncode:
        raise ValueError(f"npm pack failed for {root}: {result.stderr.strip()}")
    # npm 12 keys its results by package name. Previous versions emit an array.
    listing = json.loads(result.stdout)
    (package,) = listing.values() if isinstance(listing, dict) else listing
    plugin.mkdir(parents=True)
    for entry in package["files"]:
        name = Path(entry["path"])
        if name.is_absolute() or ".." in name.parts:
            raise ValueError(f"invalid package path: {name}")
        target = plugin / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / name, target)


if __name__ == "__main__":
    # Standalone scaffolds get a case directory and an empty workspace.
    # Take the lexical parent before following a shared evaluation tree.
    # The portable runner has already staged its own selected package.
    plugin = Path("../plugin")
    if not plugin.is_dir():
        copy_package(Path(sys.argv[1]).absolute().parents[1], plugin)
