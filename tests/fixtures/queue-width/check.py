# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check the same harnesses and mutation attributions with two claim guard widths."""

import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(
    0, str(Path(__file__).resolve().parents[3] / "skills/formal-verify/scripts")
)
import mutate
import processes
import runner
from kani_reader import function_sources

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "skills/formal-verify/scripts"
TEMPLATE = ROOT / "skills/formal-verify/examples/kani-template"
CLAIM = "proofs::claim_keeps_invariant"
CONSUME = "proofs::consume_keeps_invariant"
CLAIM_GUARD = "    if state.next < state.consumed + window {"
CONSUME_GUARD = "    if state.consumed < state.next {"
ASSERTIONS = {
    "claim enabledness": "after.is_some() == enabled",
    "consume enabledness": "after.is_some() == enabled",
    "claim counter update": "after.next == state.next + 1 && after.consumed == state.consumed",
    "consume counter update": "after.next == state.next && after.consumed == state.consumed + 1",
}
DETECTORS = {
    "claim past the full window": (
        CLAIM,
        "claim enabledness",
        CLAIM_GUARD,
        "    if state.next <= state.consumed + window {",
    ),
    "consume from the empty queue": (
        CONSUME,
        "consume enabledness",
        CONSUME_GUARD,
        "    if state.consumed <= state.next {",
    ),
    "refuse a claim from the empty queue": (
        CLAIM,
        "claim enabledness",
        CLAIM_GUARD,
        "    if state.consumed < state.next && state.next < state.consumed + window {",
    ),
    "refuse to consume the last pending item": (
        CONSUME,
        "consume enabledness",
        CONSUME_GUARD,
        "    if state.consumed + 1 < state.next {",
    ),
    "claim without advancing the counter": (
        CLAIM,
        "claim counter update",
        "        Some(State { next: state.next + 1, ..state })",
        "        Some(state)",
    ),
    "consume without advancing the counter": (
        CONSUME,
        "consume counter update",
        "        Some(State { consumed: state.consumed + 1, ..state })",
        "        Some(state)",
    ),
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
    if source.count(CLAIM_GUARD) != 1:
        raise ValueError("the shipped claim guard no longer matches the fixture")
    model.write_text(
        f"type Guard = {width};\n\n"
        + source.replace(CLAIM_GUARD, with_width(CLAIM_GUARD)),
        encoding="utf-8",
    )
    if adapt:
        mutations = model.with_suffix(".mutations")
        mutations.write_text(
            with_width(mutations.read_text(encoding="utf-8")), encoding="utf-8"
        )
    return model


def run(argv, cwd):
    result = processes.run_captured(argv, cwd=cwd, encoding="utf-8", timeout=90)
    if result.returncode:
        raise ValueError(
            f"{argv[0]} exited {result.returncode}:\n{result.stdout}{result.stderr}"
        )
    return result.stdout


def check_harnesses(crate):
    output = run(["bash", SCRIPTS / "kani-check.sh", crate], crate)
    passed = [
        line.split()[1]
        for line in output.splitlines()
        if line.startswith("PASS proofs::")
    ]
    if (
        sorted(passed) != [CLAIM, CONSUME]
        or "SUMMARY 2 of 2 harnesses passed" not in output.splitlines()
    ):
        raise ValueError(f"expected the two queue harnesses:\n{output}")
    print(output, end="")


def expected_mutations(path):
    entries = mutate.parse(path)
    if [label for label, _ in entries] != list(DETECTORS):
        raise ValueError("expected the six named queue mutations in order")
    for label, directives in entries:
        harness, _, before, after = DETECTORS[label]
        if (
            dict(directives)
            != {"detects": harness, "-": with_width(before), "+": with_width(after)}
            or len(directives) != 3
        ):
            raise ValueError(f"unexpected edit or detector for {label}")


def assertion_sites(model):
    functions = function_sources(model.read_text(encoding="utf-8"), {CLAIM, CONSUME})
    sites = {}
    for harness, assertion, _, _ in DETECTORS.values():
        proofs = [
            site
            for site in functions
            if site.owner == "::" + harness and site.text.startswith("#[kani::proof]")
        ]
        statement = f'assert!({ASSERTIONS[assertion]}, "{assertion}");'
        lines = [
            site.first + offset
            for site in proofs
            for offset, line in enumerate(site.text.splitlines())
            if line.strip() == statement
        ]
        if len(proofs) != 1 or len(lines) != 1:
            raise ValueError(
                f"missing or ambiguous assertion {assertion!r} inside {harness}"
            )
        sites[harness, assertion] = lines[0]
    return sites


def check_mutations(model):
    expected_mutations(model.with_suffix(".mutations"))
    sites = assertion_sites(model)
    suite = mutate.Suite()
    status = mutate.check(
        model.with_suffix(".mutations"), expected_model=model.resolve(), suite=suite
    )
    if (
        status
        or not suite.finished
        or suite.uncovered
        or [row.label for row in suite.results] != list(DETECTORS)
    ):
        raise ValueError("the six queue mutations did not all reach a detected verdict")
    for row in suite.results:
        harness, assertion, _, _ = DETECTORS[row.label]
        line = sites[harness, assertion]
        if (
            row.verdict is not mutate.Verdict.DETECTED
            or row.detector != harness
            or row.covers != {harness}
            or f'assertion Failure: "{assertion}" at src/lib.rs:{line}:'
            not in row.detail
            or not any(
                cause["kind"] == "assertion_refuted"
                and cause["check"] == harness
                and cause["description"].strip('"') == assertion
                for cause in row.causes
            )
        ):
            raise ValueError(
                f"{row.label} lacks the intended {harness} assertion: {row.report()}"
            )


def check_boundaries(model, wide):
    lines = model.read_text(encoding="utf-8").splitlines()

    def site(line):
        [number] = [index for index, text in enumerate(lines, 1) if text == line]
        return str(number)

    guard = site(with_width(CLAIM_GUARD))
    increment = site(DETECTORS["claim without advancing the counter"][2])
    for overflow in ("yes", "no"):
        profile = model.parents[1] / ("overflow-" + overflow)
        profile.mkdir()
        lib = profile / "libbounded_queue.rlib"
        exe = profile / "boundaries"
        flags = ["--edition=2021", "-C", f"overflow-checks={overflow}"]
        run(
            [
                "rustc",
                *flags,
                "--crate-name",
                "bounded_queue",
                "--crate-type",
                "lib",
                model,
                "-o",
                lib,
            ],
            profile,
        )
        run(
            [
                "rustc",
                *flags,
                "--extern",
                f"bounded_queue={lib}",
                Path(__file__).with_name("boundaries.rs"),
                "-o",
                exe,
            ],
            profile,
        )
        print(
            run(
                [exe, "wide" if wide else "narrow", overflow, model, guard, increment],
                profile,
            ),
            end="",
        )


def reject_unadapted_mutations(crate):
    model = stage(crate, "u32", adapt=False)
    check_harnesses(crate)
    suite = mutate.Suite()
    try:
        mutate.check(
            model.with_suffix(".mutations"), expected_model=model.resolve(), suite=suite
        )
    except mutate.Stopped as error:
        expected = ("claim past the full window", "refuse a claim from the empty queue")
        errors = error.reason.splitlines()
        if (
            error.code == 1
            and len(errors) == 2
            and not suite.results
            and all(
                f"mutation '{label}': its - text occurs 0 times" in line
                for label, line in zip(expected, errors)
            )
        ):
            print(
                "PASS old mutation spelling rejected before detection on the widened fixture"
            )
            return
        raise
    raise ValueError("unadapted edits unexpectedly yielded a mutation verdict")


def reject_changed_mutations(crate):
    path = stage(crate, "u32").with_suffix(".mutations")
    original = path.read_text(encoding="utf-8")
    for label, replacement in (
        (
            "refuse a claim from the empty queue",
            DETECTORS["claim past the full window"][3],
        ),
        (
            "claim without advancing the counter",
            '        { assert!(state.consumed > state.next, "claim counter update"); Some(state) }',
        ),
    ):
        replacement = "+ " + with_width(replacement)
        expected = "+ " + with_width(DETECTORS[label][3])
        start = original.index("mutation " + label + "\n")
        changed = original[:start] + original[start:].replace(expected, replacement, 1)
        if changed == original:
            raise ValueError(f"negative control missed the edit for {label}")
        path.write_text(changed, encoding="utf-8")
        try:
            expected_mutations(path)
        except ValueError as error:
            if str(error) != f"unexpected edit or detector for {label}":
                raise
            print(f"PASS wrong edit rejected for {label}")
        else:
            raise ValueError(f"wrong edit accepted for {label}")


def reject_eager_increment(crate):
    model = stage(crate, "u32")
    original = model.read_text(encoding="utf-8")
    guard = with_width(CLAIM_GUARD)
    model.write_text(
        original.replace(guard, "    std::hint::black_box(state.next + 1);\n" + guard),
        encoding="utf-8",
    )
    try:
        check_boundaries(model, wide=True)
    except ValueError as error:
        if "increment-boundary panic site" not in str(error):
            raise
        print("PASS eager increment rejected at its different panic site")
    else:
        raise ValueError("eager increment passed the boundary attribution control")


def reject_displaced_assertion(crate):
    model = stage(crate, "u32")
    source = model.read_text(encoding="utf-8")
    guard = with_width(CLAIM_GUARD)
    name = "claim counter update"
    proof = f'            assert!({ASSERTIONS[name]}, "{name}");\n'
    displaced = (
        source.replace(proof, "", 1)
        .replace(guard, "    let result =\n" + guard, 1)
        .replace(
            "\n}\n\npub fn consume",
            "\n    ;\n    if let Some(after) = result {\n"
            '        assert!(after.next != state.next, "claim counter update");\n'
            "    }\n    result\n}\n\npub fn consume",
            1,
        )
    )
    if displaced.count(f'"{name}"') != 1 or displaced == source:
        raise ValueError(
            "displaced-assertion control did not change the proof as intended"
        )
    model.write_text(displaced, encoding="utf-8")
    try:
        assertion_sites(model)
    except ValueError as error:
        if str(error) != f"missing or ambiguous assertion {name!r} inside {CLAIM}":
            raise
        print(
            "PASS an identically named production assertion cannot replace the Kani proof assertion"
        )
    else:
        raise ValueError("an assertion outside the named proof earned mutation credit")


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
        reject_changed_mutations(work / "changed")
        reject_eager_increment(work / "eager")
        reject_displaced_assertion(work / "displaced")
    return 0


if __name__ == "__main__":
    runner.run(main)
