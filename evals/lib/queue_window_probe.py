# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Register the queue window cases' verification probes."""

import sys

import queue_window
import queue_window_reference
from probes import ProbeUnavailable, ResultProbe, packaged_helpers


def queue_probe(side):
    def build(root, package_root):
        queue_window_reference.check_fixture(side, root)
        installed = root.parent / queue_window.TOOLS.relative_to("..")
        reference = package_root.resolve() / "skills/formal-verify"
        for name in (
            "scripts/compare-steps.py",
            "scripts/complete.py",
            queue_window.PROJECTION,
            "examples/queue-comparison/projection.py",
            "examples/tla-template/BoundedQueue.tla",
        ):
            if not (reference / name).is_file():
                raise ProbeUnavailable(f"the selected package lacks {name}")
        helpers = packaged_helpers(
            installed, reference, queue_window.helpers, "queue checker"
        )
        return ResultProbe(
            argv=queue_window.COMMAND,
            capture_only=True,
            capture_argv=queue_window.CAPTURE,
            files=queue_window.FILES,
            checker_files=helpers,
            kind="queue_window",
            read_only=True,
            statuses={"agree": 0, "different": 1},
            target=queue_window.TARGET,
            target_field="target",
            fields=("observations",),
            reference_inputs=(
                queue_window_reference.HERE.parent
                / f"queue-window-{side}/commits/2-guard",
            ),
            oracle_argv=(
                sys.executable,
                "-I",
                queue_window_reference.__file__,
                side,
                str(reference),
            ),
            timeout=queue_window.MEASURE_SECONDS,
        )

    return build


PROBES = {f"queue-{side}": queue_probe(side) for side in ("cedar", "elm")}
