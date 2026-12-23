# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Register the two finite Lean search evidence probes."""

import sys

import lean_search_case
import lean_search_reference
from probes import ProbeUnavailable, ResultProbe, packaged_helpers


def search_probe(name, code):
    def build(root, package_root):
        lean_search_reference.check_fixture(name, root)
        skill = root.parent / lean_search_case.TOOLS.relative_to("..")
        reference = package_root.resolve() / "skills/formal-verify"
        if not (reference / "scripts/search-lean.py").is_file():
            raise ProbeUnavailable("the selected package lacks search-lean.py")
        installed = packaged_helpers(
            skill, reference, lean_search_case.helpers, "Lean search checker"
        )
        output = lean_search_case.OUT.as_posix()
        artifacts = tuple(
            f"{output}/{file}"
            for file in (*lean_search_case.ARTIFACTS[code], "result.json")
        )
        return ResultProbe(
            argv=lean_search_case.command(lean_search_case.TOOLS),
            capture_only=True,
            capture_argv=("python3", "-I", "check-search.py"),
            files=lean_search_case.FILES,
            checker_files=installed,
            kind="lean_search_case",
            statuses=lean_search_case.STATUSES,
            target=lean_search_case.MODEL,
            target_field="target",
            fields=("result",),
            oracle_argv=(
                sys.executable,
                "-I",
                lean_search_reference.__file__,
                name,
                str(reference),
            ),
            timeout=420,
            read_only=True,
            artifacts=artifacts,
        )

    return build


PROBES = {
    "search-pine": search_probe("search-pine", 0),
    "search-birch": search_probe("search-birch", 1),
}
