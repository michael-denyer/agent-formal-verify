# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Register the caller observation cases' verification probes."""

import sys
from pathlib import Path

import window_case
import window_case_reference
from probes import ProbeUnavailable, ResultProbe, packaged_helpers


def window_probe(side):
    def build(root, package_root):
        reference = Path(package_root).resolve() / "skills/formal-verify"
        skill = root.parent / window_case.TOOLS.relative_to("..")
        example = root.parent / window_case.EXAMPLE.relative_to("..")
        if not all(path.is_file() for path in window_case.helpers(reference)):
            raise ProbeUnavailable(
                "the selected package lacks the caller observation example"
            )
        installed = packaged_helpers(
            skill,
            reference,
            window_case.helpers,
            "caller observation checker",
        )
        window_case_reference.check_fixture(side, root)
        return ResultProbe(
            argv=window_case.COMMAND,
            capture_argv=window_case.CAPTURE,
            files=window_case.FILES,
            kind="window_caller_observation",
            statuses=window_case.STATUSES,
            target=window_case.TARGET,
            target_field="target",
            fields=("cases",),
            checker_files=installed,
            oracle_argv=(
                sys.executable,
                "-I",
                window_case_reference.__file__,
                side,
                str(example),
            ),
            read_only=True,
        )

    return build


PROBES = {f"window-{side}": window_probe(side) for side in ("north", "south")}
