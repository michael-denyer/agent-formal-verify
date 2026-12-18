#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the restricted Lean refutation method on prepared repository fixtures."""

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[3] / "skills/formal-verify/scripts")
)
import lean
import lean_mutations
import runner
from refute import (
    Rejected,
    certificate,
    check_projection,
    checked,
    copy_project,
    projection,
    require_attribution,
    select_edit,
    source_environment,
)
from refute import analysis_tool as fixture_tool

QUEUE = "BoundedQueue.claim_keeps_invariant"
QUEUE_MUTATION = "claim one item past the window"
TUPLE = [1, [1, 0], [2, 0]]


def must_reject(label, message, callback):
    try:
        callback()
    except (Rejected, FileExistsError) as error:
        if message in str(error):
            print(f"PASS {label}: {message}")
            return
        raise
    raise Rejected(f"{label} unexpectedly accepted")


def queue_controls(template, work, pin):
    source = template / "Model/BoundedQueue.lean"
    baseline = work / "checked original"
    original = copy_project(template, baseline, source.name, source.read_bytes())
    shutil.copyfile(
        source.with_suffix(".statements"), original.with_suffix(".statements")
    )
    snapshot = lean.Original.capture(baseline, original)
    checked(baseline, original)
    edit = select_edit(original, source.with_suffix(".mutations"), QUEUE_MUTATION)
    mutant = work / "BoundedQueue.lean"
    mutant.write_text(edit.apply(), encoding="utf-8")
    require_attribution(original, mutant, edit, QUEUE, baseline, pin)

    retained_original, retained_mutant = check_projection(pin, original, mutant, edit)
    inputs = ("Model.BoundedQueue", QUEUE, json.dumps(TUPLE))
    library = baseline / ".lake/build/lib/lean"
    opposite, proposed = json.loads(
        fixture_tool(pin, "derive", *inputs, library=library)
    )
    keys = json.loads(fixture_tool(pin, "keys", *inputs, library=library))
    original_env = source_environment(
        pin, original, work / "queue-original.json", original=True
    )
    mutant_env = source_environment(
        pin, mutant, work / "queue-mutant.json", original=False
    )
    if lean.Original.capture(baseline, original) != snapshot:
        raise Rejected("original model inputs changed")

    control = work / "fresh control"
    certificate(
        template,
        control,
        source.name,
        retained_original,
        opposite,
        environment=original_env,
        expected_key=keys[0],
    )
    certificate(
        template,
        work / "fresh mutant",
        source.name,
        retained_mutant,
        proposed,
        environment=mutant_env,
        expected_key=keys[1],
    )
    print(f"PASS replayed control and counterexample for {QUEUE}: {proposed}")

    must_reject(
        "unrelated theorem",
        "target has no proof sensitivity",
        lambda: require_attribution(
            original,
            mutant,
            edit,
            "BoundedQueue.consume_keeps_invariant",
            baseline,
            pin,
        ),
    )
    edited_header = work / "wrong header" / source.name
    edited_header.parent.mkdir()
    edited_header.write_text(
        edit.apply().replace("(hs : Invariant w s)", "(hs : True)"), encoding="utf-8"
    )
    must_reject(
        "changed hypothesis",
        "changes the theorem statement",
        lambda: require_attribution(
            original, edited_header, edit, QUEUE, baseline, pin
        ),
    )
    missing = b"\n".join(
        line
        for line in retained_mutant.splitlines()
        if not line.startswith((b"def Invariant", b"instance (w : Nat)"))
    )
    must_reject(
        "missing declaration",
        "Unknown identifier `Invariant`",
        lambda: certificate(
            template,
            work / "missing definition",
            source.name,
            missing,
            proposed,
            environment=mutant_env,
            expected_key=keys[1],
        ),
    )
    if not (control / ".lake/build/lib/lean/Model/BoundedQueue.olean").is_file():
        raise Rejected("stale-module test has no compiled control")
    must_reject(
        "stale compiled module",
        "File exists",
        lambda: certificate(
            template,
            control,
            source.name,
            retained_mutant,
            proposed,
            environment=mutant_env,
            expected_key=keys[1],
        ),
    )
    must_reject(
        "unfinished proof",
        "declaration uses",
        lambda: certificate(
            template,
            work / "unfinished proof",
            source.name,
            retained_mutant,
            proposed,
            environment=mutant_env,
            expected_key=keys[1],
            tactic="sorry",
        ),
    )
    imported = work / "Imported.lean"
    imported.write_bytes(b"import Lean\n" + source.read_bytes())
    must_reject(
        "explicit import",
        "explicit imports are outside",
        lambda: projection(pin, imported),
    )


def vacuous_control(template, work, pin):
    source = b"""namespace Step
def step (n : Nat) : Nat := n + 1
theorem vacuous (n : Nat) (_h : n < 0) : n < step n := by simp [step]
end Step
"""
    baseline = work / "vacuous original"
    original = copy_project(template, baseline, "Step.lean", source)
    if lean.check(str(baseline), [str(original)], True, print):
        raise Rejected("could not freeze the vacuous control")
    checked(baseline, original)
    path = original.with_suffix(".mutations")
    path.write_text("mutation no increment\n- n + 1\n+ n\n", encoding="utf-8")
    edit = select_edit(original, path, "no increment")
    mutant = work / "Step.lean"
    mutant.write_text(edit.apply(), encoding="utf-8")
    require_attribution(original, mutant, edit, "Step.vacuous", baseline, pin)
    _, retained = check_projection(pin, original, mutant, edit)
    inputs = ("Model.Step", "Step.vacuous", "[0]")
    library = baseline / ".lake/build/lib/lean"
    opposite, proposed = json.loads(
        fixture_tool(pin, "derive", *inputs, library=library)
    )
    keys = json.loads(fixture_tool(pin, "keys", *inputs, library=library))
    mutant_env = source_environment(
        pin, mutant, work / "vacuous-mutant.json", original=False
    )
    must_reject(
        "vacuous premise",
        "proposition",
        lambda: certificate(
            template,
            work / "vacuous mutant",
            "Step.lean",
            retained,
            proposed,
            environment=mutant_env,
            expected_key=keys[1],
        ),
    )
    certificate(
        template,
        work / "vacuous opposite",
        "Step.lean",
        retained,
        opposite,
        environment=mutant_env,
        expected_key=keys[0],
    )


def main():
    template, work = map(Path, sys.argv[1:])
    pin = lean.ready_pin(template)
    status, prefix, errors = lean.toolchain_prefix(pin)
    if status:
        raise Rejected(errors)
    if not (Path(prefix.strip()) / "bin/leanchecker").is_file():
        raise runner.Unavailable(
            f"UNAVAILABLE kernel replay: {pin} ships no leanchecker"
        )
    queue_controls(template, work, pin)
    vacuous_control(template, work, pin)
    return 0


if __name__ == "__main__":
    try:
        runner.run(main)
    except (Rejected, lean_mutations.AnalysisError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        sys.exit(1)
