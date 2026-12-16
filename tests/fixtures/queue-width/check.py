# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check the same harnesses and mutation attributions with two claim guard widths."""

import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "skills/formal-verify/scripts"))
import mutate
import processes
import runner

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "skills/formal-verify/scripts"
TEMPLATE = ROOT / "skills/formal-verify/examples/kani-template"
CLAIM = "proofs::claim_keeps_invariant"
CONSUME = "proofs::consume_keeps_invariant"
DETECTORS = {
    "claim past the full window": (CLAIM, "claim enabledness"),
    "consume from the empty queue": (CONSUME, "consume enabledness"),
    "refuse a claim from the empty queue": (CLAIM, "claim enabledness"),
    "refuse to consume the last pending item": (CONSUME, "consume enabledness"),
    "claim without advancing the counter": (CLAIM, "claim counter update"),
    "consume without advancing the counter": (CONSUME, "consume counter update"),
}


def with_width(source):
    for op in ("<", "<="):
        guard = f"state.next {op} state.consumed + window"
        converted = f"Guard::from(state.next) {op} Guard::from(state.consumed) + Guard::from(window)"
        source = source.replace(guard, converted)
    return source


def stage(crate, width, *, adapt=True):
    """Copy the shipped queue and change only the arithmetic type of the claim guard."""
    (crate / "src").mkdir(parents=True)
    for name in ("Cargo.toml", "Cargo.lock", "src/lib.mutations"):
        shutil.copyfile(TEMPLATE / name, crate / name)
    model = crate / "src/lib.rs"
    source = (TEMPLATE / "src/lib.rs").read_text(encoding="utf-8")
    if source.count("state.next < state.consumed + window") != 1:
        raise ValueError("the shipped claim guard no longer matches the fixture")
    model.write_text(f"type Guard = {width};\n\n" + with_width(source), encoding="utf-8")
    if adapt:
        mutations = model.with_suffix(".mutations")
        mutations.write_text(with_width(mutations.read_text(encoding="utf-8")), encoding="utf-8")
    return model


def run(argv, cwd):
    result = processes.run_captured(argv, cwd=cwd, encoding="utf-8", timeout=90)
    if result.returncode:
        raise ValueError(f"{argv[0]} exited {result.returncode}:\n{result.stdout}{result.stderr}")
    return result.stdout


def check_harnesses(crate):
    output = run(["bash", SCRIPTS / "kani-check.sh", crate], crate)
    passed = [line.split()[1] for line in output.splitlines() if line.startswith("PASS proofs::")]
    if sorted(passed) != [CLAIM, CONSUME] or "SUMMARY 2 of 2 harnesses passed" not in output.splitlines():
        raise ValueError(f"expected the two queue harnesses:\n{output}")
    print(output, end="")


def check_mutations(model):
    suite = mutate.Suite()
    status = mutate.check(model.with_suffix(".mutations"), expected_model=model.resolve(), suite=suite)
    if status or not suite.finished or suite.uncovered or [row.label for row in suite.results] != list(DETECTORS):
        raise ValueError("the six queue mutations did not all reach a detected verdict")
    for row in suite.results:
        harness, assertion = DETECTORS[row.label]
        if (row.verdict is not mutate.Verdict.DETECTED or row.detector != harness or row.covers != {harness}
                or not any(cause["kind"] == "assertion_refuted" and cause["check"] == harness
                           and cause["description"].strip('"') == assertion for cause in row.causes)):
            raise ValueError(f"{row.label} lacks the intended {harness} assertion: {row.report()}")


def check_boundaries(model, wide):
    for overflow in ("yes", "no"):
        profile = model.parents[1] / ("overflow-" + overflow)
        profile.mkdir()
        lib = profile / "libbounded_queue.rlib"
        exe = profile / "boundaries"
        flags = ["--edition=2021", "-C", f"overflow-checks={overflow}"]
        run(["rustc", *flags, "--crate-name", "bounded_queue", "--crate-type", "lib", model, "-o", lib], profile)
        run(["rustc", *flags, "--extern", f"bounded_queue={lib}", Path(__file__).with_name("boundaries.rs"),
             "-o", exe], profile)
        print(run([exe, "wide" if wide else "narrow", overflow], profile), end="")


def reject_unadapted_mutations(crate):
    model = stage(crate, "u32", adapt=False)
    check_harnesses(crate)
    suite = mutate.Suite()
    try:
        mutate.check(model.with_suffix(".mutations"), expected_model=model.resolve(), suite=suite)
    except mutate.Stopped as error:
        expected = ("claim past the full window", "refuse a claim from the empty queue")
        errors = error.reason.splitlines()
        if (error.code == 1 and len(errors) == 2 and not suite.results
                and all(f"mutation '{label}': its - text occurs 0 times" in line
                        for label, line in zip(expected, errors))):
            print("PASS old mutation spelling rejected before detection on the widened fixture")
            return
        raise
    raise ValueError("unadapted edits unexpectedly yielded a mutation verdict")


def main():
    with TemporaryDirectory(prefix="queue-width-") as temporary:
        work = Path(temporary)
        for width in ("u16", "u32"):
            print(f"Checking {width} claim guard", flush=True)
            model = stage(work / width, width)
            check_harnesses(model.parents[1])
            check_mutations(model)
            check_boundaries(model, width == "u32")
        reject_unadapted_mutations(work / "unadapted")
    return 0


if __name__ == "__main__":
    runner.run(main)
