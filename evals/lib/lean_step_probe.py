# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Register the Lean step cases' verification probes."""

import sys

import lean_step
import lean_step_reference
from probes import ProbeUnavailable, ResultProbe, packaged_helpers


def step_probe(side, action):
    def build(root, package_root):
        lean_step_reference.check_fixture(side, root)
        skill = root.parent / lean_step.TOOLS.relative_to("..")
        # compare.py may stage two different packages under the same runner.
        reference = package_root.resolve() / "skills/formal-verify"
        installed = packaged_helpers(
            skill, reference, lean_step.helpers, "step checker"
        )
        if not (reference / "scripts" / (action + ".py")).is_file():
            raise ProbeUnavailable(f"the selected package lacks {action}.py")
        statuses = (
            {"complete": 0, "incomplete": 1}
            if action == "complete"
            else {"counterexample_checked": 0, "candidate_rejected": 1}
        )
        return ResultProbe(
            argv=lean_step.command(action, lean_step.TOOLS),
            capture_only=True,
            capture_argv=("python3", "-I", "check-step.py", action),
            files=lean_step.FILES,
            checker_files=installed,
            kind="lean_step",
            read_only=True,
            statuses=statuses,
            target=lean_step.MODEL,
            target_field="target",
            fields=("result",),
            reference_inputs=(
                lean_step_reference.HERE.parent / f"lean-step-{side}/commits",
            ),
            oracle_argv=(
                sys.executable,
                "-I",
                lean_step_reference.__file__,
                side,
                action,
                str(reference),
            ),
            timeout=420,
        )

    return build


PROBES = {
    f"step-{side}-{action}": step_probe(side, action)
    for side in ("east", "west")
    for action in ("complete", "refute")
}
