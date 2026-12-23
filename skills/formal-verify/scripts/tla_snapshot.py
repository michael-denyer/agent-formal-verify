# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Copy a spec and its sibling modules for an isolated TLA+ run."""

import shutil


def copy_modules(spec, directory, source=None):
    """Use the entry path's neighbours and names, even when the spec itself is a link."""
    if not spec.is_file():
        raise FileNotFoundError(f"missing TLA+ module {spec}")
    for module in spec.parent.glob("*.tla"):
        # Ignore dangling editor links. A missing import still fails in the engine.
        if not module.is_file():
            continue
        destination = directory / module.name
        if source is not None and module.name == spec.name:
            # mutate.py keeps a byte that is not UTF-8 as a surrogate.
            destination.write_text(source, encoding="utf-8", errors="surrogateescape")
        else:
            shutil.copyfile(module, destination)
