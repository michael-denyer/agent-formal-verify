#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the restricted Lean refutation method on prepared repository fixtures."""

import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "skills/formal-verify/scripts"))
import lean
import lean_mutations
import mutate
import processes
import runner
from lean_records import read_record


class Rejected(ValueError):
    """An expected restriction prevented a verdict."""


HERE = Path(__file__).resolve().parent
PROJECT_FILES = ("lean-toolchain", "lakefile.toml", "lake-manifest.json")
QUEUE = "BoundedQueue.claim_keeps_invariant"
QUEUE_MUTATION = "claim one item past the window"
TUPLE = [[1], [1, 0], [2, 0]]


def fixture_tool(pin, *args, library=None):
    env = os.environ.copy()
    env.pop("LEAN_PATH", None)
    env.pop("LEAN_SRC_PATH", None)
    if library is not None:
        env["LEAN_PATH"] = str(library)
    argv = ["elan", "run", pin, "lean", "--run", str(HERE / "Refutation.lean"), *map(str, args)]
    result = processes.run_captured(argv, env=env, timeout=90, encoding="utf-8")
    if result.returncode:
        raise Rejected(result.stdout + result.stderr)
    return result.stdout.strip()


def copy_project(template, project, file, source):
    # mkdir without exist_ok rejects reuse of any old compiled project.
    project.mkdir()
    for name in PROJECT_FILES:
        shutil.copyfile(template / name, project / name)
    model = project / "Model" / file
    model.parent.mkdir()
    model.write_bytes(source)
    return model


def checked(project, model):
    output = []
    status = lean.check(str(project), [str(model)], False, output.append, require_replay=True)
    if status:
        raise Rejected("\n".join(output))
    replay = [line for line in output if line == "REPLAYED 1 modules through the Lean kernel"]
    if len(replay) != 1:
        raise Rejected("the exact module was not replayed")


def select_edit(model, path, label):
    [(name, directives)] = [(name, directives) for name, directives in mutate.parse(path) if name == label]
    return mutate.make_mutation(name, directives, model, model.read_text(encoding="utf-8"), mutate.LANGUAGES[".lean"])


def analyze(model, project, pin):
    return lean_mutations._analyze(model, project, pin, "feasibility", "90s", 90)


def require_attribution(original, mutant, edit, theorem, project, pin):
    before = analyze(original, project, pin)
    frozen = read_record(original.with_suffix(".statements"))
    names = {entry["name"] for entry in frozen["declarations"] if entry["kind"] == "theorem"}
    checks = lean_mutations.OriginalChecks(original, names, before, require_frozen_properties=True)
    label = "theorem " + theorem
    if label not in checks.targets:
        raise Rejected("target is not a frozen public theorem")
    after = analyze(mutant, project, pin)
    original_keys = [entry["type"] for entry in before["declarations"] if entry["name"] == theorem]
    mutant_keys = [entry["type"] for entry in after["declarations"] if entry["name"] == theorem]
    if len(original_keys) != 1 or mutant_keys != original_keys:
        raise Rejected("the mutation changes the theorem statement")
    result = mutate.check_lean(lambda mutation, _work: checks.broken_checks(
        mutation, mutant.read_text(encoding="utf-8"), mutant, after), edit, mutant.parent)
    if {"kind": "proof_sensitivity", "check": label} not in result.causes:
        raise Rejected("target has no proof sensitivity: " + result.detail)


def projection(pin, model):
    source = model.read_bytes()
    spans = json.loads(fixture_tool(pin, "retain", model))
    return [source[span["start"]:span["stop"]] for span in spans], spans


def check_projection(pin, original, mutant, edit):
    before, spans = projection(pin, original)
    after, _ = projection(pin, mutant)
    start = len(edit.original[:edit.start].encode("utf-8"))
    old, new = edit.old.encode("utf-8"), edit.new.encode("utf-8")
    affected = [i for i, span in enumerate(spans)
                if span["definition"] and span["start"] <= start and start + len(old) <= span["stop"]]
    if len(affected) != 1:
        raise Rejected("the edit is not inside a single retained command")
    [i] = affected
    offset = start - spans[i]["start"]
    if before[i][offset:offset + len(old)] != old:
        raise Rejected("retained edit bytes do not match the real mutation")
    expected = before.copy()
    expected[i] = before[i][:offset] + new + before[i][offset + len(old):]
    if after != expected:
        raise Rejected("additional retained commands changed")
    return b"\n\n".join(before), b"\n\n".join(after)


def certificate(template, project, file, source, proposition, *, tactic="decide"):
    theorem = f"\n\ntheorem feasibility_certificate : {proposition} := by {tactic}\n"
    model = copy_project(template, project, file, source + theorem.encode("utf-8"))
    checked(project, model)
    observed = fixture_tool(lean.pin(project), "type", "Model." + model.stem, "feasibility_certificate",
                            library=project / ".lake/build/lib/lean")
    if observed != proposition:
        raise Rejected("the replayed certificate has a different proposition")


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
    shutil.copyfile(source.with_suffix(".statements"), original.with_suffix(".statements"))
    snapshot = lean.Original.capture(baseline, original)
    checked(baseline, original)
    edit = select_edit(original, source.with_suffix(".mutations"), QUEUE_MUTATION)
    mutant = work / "BoundedQueue.lean"
    mutant.write_text(edit.apply(), encoding="utf-8")
    require_attribution(original, mutant, edit, QUEUE, baseline, pin)

    retained_original, retained_mutant = check_projection(pin, original, mutant, edit)
    opposite, proposed = json.loads(fixture_tool(pin, "derive", "Model.BoundedQueue", QUEUE, json.dumps(TUPLE),
                                                 library=baseline / ".lake/build/lib/lean"))
    if lean.Original.capture(baseline, original) != snapshot:
        raise Rejected("original model inputs changed")

    control = work / "fresh control"
    certificate(template, control, source.name, retained_original, opposite)
    certificate(template, work / "fresh mutant", source.name, retained_mutant, proposed)
    print(f"PASS replayed control and counterexample for {QUEUE}: {proposed}")

    must_reject("unrelated theorem", "target has no proof sensitivity", lambda: require_attribution(
        original, mutant, edit, "BoundedQueue.consume_keeps_invariant", baseline, pin))
    edited_header = work / "wrong header" / source.name
    edited_header.parent.mkdir()
    edited_header.write_text(edit.apply().replace("(hs : Invariant w s)", "(hs : True)"), encoding="utf-8")
    must_reject("changed hypothesis", "changes the theorem statement", lambda: require_attribution(
        original, edited_header, edit, QUEUE, baseline, pin))
    missing = b"\n".join(line for line in retained_mutant.splitlines()
                         if not line.startswith((b"def Invariant", b"instance (w : Nat)")))
    must_reject("missing declaration", "Unknown identifier `Invariant`", lambda: certificate(
        template, work / "missing definition", source.name, missing, proposed))
    if not (control / ".lake/build/lib/lean/Model/BoundedQueue.olean").is_file():
        raise Rejected("stale-module test has no compiled control")
    must_reject("stale compiled module", "File exists", lambda: certificate(
        template, control, source.name, retained_mutant, proposed))
    must_reject("unfinished proof", "declaration uses", lambda: certificate(
        template, work / "unfinished proof", source.name, retained_mutant, proposed, tactic="sorry"))
    imported = work / "Imported.lean"
    imported.write_bytes(b"import Lean\n" + source.read_bytes())
    must_reject("explicit import", "explicit imports are outside", lambda: projection(pin, imported))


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
    opposite, proposed = json.loads(fixture_tool(pin, "derive", "Model.Step", "Step.vacuous", "[[0]]",
                                                 library=baseline / ".lake/build/lib/lean"))
    must_reject("vacuous premise", "proposition", lambda: certificate(
        template, work / "vacuous mutant", "Step.lean", retained, proposed))
    certificate(template, work / "vacuous opposite", "Step.lean", retained, opposite)


def main():
    template, work = map(Path, sys.argv[1:])
    pin = lean.ready_pin(template)
    status, prefix, errors = lean.toolchain_prefix(pin)
    if status:
        raise Rejected(errors)
    if not (Path(prefix.strip()) / "bin/leanchecker").is_file():
        raise runner.Unavailable(f"UNAVAILABLE kernel replay: {pin} ships no leanchecker")
    queue_controls(template, work, pin)
    vacuous_control(template, work, pin)
    return 0


if __name__ == "__main__":
    try:
        runner.run(main)
    except (Rejected, lean_mutations.AnalysisError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        sys.exit(1)
