# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check that reducing a generated TLC trace reports exactly the state changes, and that parse() reads the same trace.

Covers ordinary invariant/deadlock behavior traces, temporal counterexample traces (with optional located headers,
stuttering, actionless/bare/located lassos, and preamble/footer log lines), initial-state violations, and arbitrary
malformed log text. Runs under Atheris in CI, or with `--smoke` locally without Atheris.
"""

import random
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts")
)
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _format_value(code, multiline):
    if multiline:
        return f"[a |-> {code},\n  b |-> {code ^ 1}]"
    return str(code)


def _check_raw_invariants(data, tlc_trace):
    """Ensure arbitrary/malformed logs never crash parse()/reduce() and preserve Step.changed consistency."""
    raw_lines = data.decode("utf-8", errors="replace").splitlines(keepends=True)
    tlc_trace.reduce(raw_lines)
    parsed = tlc_trace.parse(raw_lines)
    if parsed is None:
        return
    prev = None
    for step in parsed.steps:
        val_map = dict(step.values)
        if prev is None:
            want = [(k, None, v) for k, v in step.values]
        else:
            want = [(k, prev.get(k), v) for k, v in step.values if prev.get(k) != v]
        got = [(d.name, d.old, d.new) for d in step.changed]
        assert got == want, (step.number, got, want)
        prev = val_map


def check_trace(data, *, tlc_trace=None, tlc_trace_agreement=None):
    if tlc_trace is None:
        import tlc_trace
    if tlc_trace_agreement is None:
        import tlc_trace_agreement

    _check_raw_invariants(data, tlc_trace)

    if not data:
        lines = ["Error: The behavior up to this point is:"]
        assert tlc_trace.reduce(lines) is None
        assert tlc_trace.parse(lines) is None
        assert tlc_trace_agreement.differences(lines) == ([], [])
        return

    # Byte 0 selects 1-var vs 2-var, entry marker format, lasso form (0 none, 1 bare <Step>, 2 located, 3 actionless),
    # located state headers, and optional preamble/footer log noise.
    header = data[0]
    single_var = bool(header & 1)
    entry_mode = (header >> 1) & 3
    lasso_mode = (header >> 3) & 3
    located_states = bool(header & 0x20)
    with_noise = bool(header & 0x40)
    steps = data[1:]

    preamble = (
        [
            "TLC2 Version 2.19 of 08 August 2024",
            "Running breadth-first search Model-Checking.",
        ]
        if with_noise
        else []
    )
    footer = (
        [
            "12 states generated, 6 distinct states found, 0 states left on queue.",
            "Finished in 00s",
        ]
        if with_noise
        else []
    )

    if entry_mode == 3:
        # Initial-state violation: no "State 1:" header, only the initial state's variable assignments.
        lines = [*preamble, "Error: Invariant Safe is violated by the initial state:"]
        if not steps:
            lines.extend(footer)
            assert tlc_trace.reduce(lines) is None
            assert tlc_trace.parse(lines) is None
            assert tlc_trace_agreement.differences(lines) == ([], [])
            return
        byte = steps[0]
        multiline = bool(byte & 0x40)
        if single_var:
            values = {"x": _format_value(byte & 3, multiline)}
        else:
            values = {
                "x": _format_value(byte & 3, multiline),
                "y": _format_value((byte >> 2) & 3, bool(byte & 0x80)),
            }
        prefix = "" if single_var else "/\\ "
        for name, value in values.items():
            lines.extend(f"{prefix}{name} = {value}".split("\n"))
        lines.append("")
        lines.extend(footer)
        assert tlc_trace.reduce(lines) is None
        parsed = tlc_trace.parse(lines)
        assert parsed is not None and parsed.lasso is None and len(parsed.steps) == 1
        only = parsed.steps[0]
        assert only.number == 1 and only.action == "Initial predicate"
        assert only.values == tuple(values.items())
        assert [(d.name, d.old, d.new) for d in only.changed] == [
            (k, None, v) for k, v in values.items()
        ]
        assert tlc_trace_agreement.differences(lines) == (["initial state"], [])
        return

    marker = (
        "Error: The following behavior constitutes a counter-example:"
        if entry_mode == 2
        else "Error: The behavior up to this point is:"
    )
    lines = [*preamble, marker]
    expected = []
    expected_changes = []
    expected_named = set()
    previous = {}

    if not steps:
        lines.extend(footer)
        assert tlc_trace.reduce(lines) is None
        assert tlc_trace.parse(lines) is None
        assert tlc_trace_agreement.differences(lines) == ([], [])
        return

    for step, byte in enumerate(steps, start=1):
        stuttering = step > 1 and (byte & 0x30) == 0x30
        if stuttering:
            stutter_header = (
                f"State {step}: <Stuttering>"
                if (byte & 0x01)
                else f"State {step}: Stuttering"
            )
            lines.append(stutter_header)
            if byte & 2:
                lines.append("")
            expected.append(f"--- state {step}: Stuttering")
            expected_changes.append([])
            expected_named.add("stuttering values")
            continue

        multiline = bool(byte & 0x40)
        if single_var:
            values = {"x": _format_value(byte & 3, multiline)}
        else:
            values = {
                "x": _format_value(byte & 3, multiline),
                "y": _format_value((byte >> 2) & 3, bool(byte & 0x80)),
            }
        action = "Initial predicate" if step == 1 else "Step"
        if step > 1 and located_states:
            lines.append(
                f"State {step}: <{action} line 10, col 1 to line 10, col 9 of module Spec>"
            )
        else:
            lines.append(f"State {step}: <{action}>")
        expected.append(f"--- state {step}: {action}")
        prefix = "" if single_var else "/\\ "
        step_changes = []
        for name, value in values.items():
            lines.extend(f"{prefix}{name} = {value}".split("\n"))
            if step == 1:
                expected.extend(f"    {name} = {value}".split("\n"))
                step_changes.append((name, None, value))
            elif previous.get(name) != value:
                expected.extend(f"    {name} = {value}".split("\n"))
                step_changes.append((name, previous.get(name), value))
        if byte & 2:
            lines.append("")
        expected_changes.append(step_changes)
        previous = values

    want_lasso = None
    if lasso_mode in (1, 2, 3):
        target = (header >> 5) % len(steps) + 1
        if lasso_mode == 1:
            lasso = f"Back to state {target}: <Step>"
            want_lasso = tlc_trace.Lasso(target, "Step")
            expected_named.add("lasso location")
        elif lasso_mode == 2:
            lasso = f"Back to state {target}: <Step line 10, col 1 to line 10, col 9 of module Spec>"
            want_lasso = tlc_trace.Lasso(target, "Step")
            expected_named.add("lasso location")
        else:
            lasso = f"Back to state {target}"
            want_lasso = tlc_trace.Lasso(target, "")
        lines.append(lasso)
        expected.append(f"--- {lasso}")

    lines.extend(footer)

    assert tlc_trace.reduce(lines) == expected
    parsed = tlc_trace.parse(lines)
    assert parsed is not None
    assert parsed.lasso == want_lasso, (parsed.lasso, want_lasso)
    assert len(parsed.steps) == len(expected_changes)
    for parsed_step, want_changes in zip(parsed.steps, expected_changes):
        got_changes = [(diff.name, diff.old, diff.new) for diff in parsed_step.changed]
        assert got_changes == want_changes, (
            parsed_step.number,
            got_changes,
            want_changes,
        )
    named, other = tlc_trace_agreement.differences(lines)
    assert other == [], other
    assert set(named) == expected_named, (named, expected_named)


def run_smoke(iterations=500):
    import tlc_trace
    import tlc_trace_agreement

    rng = random.Random(2026)
    corpus = [
        b"",
        b"\x00",
        b"\x00\x00\x30\x01",  # ordinary 2-var with stuttering
        b"\x21\x40\x31\x41",  # 1-var multiline with located headers + <Stuttering>
        b"\x44\x00\x05\x42",  # temporal counter-example marker with preamble/footer
        b"\x0c\x00\x30\x02",  # temporal counter-example + angle-bracket lasso
        b"\x54\x41\x30\x02",  # temporal counter-example + located lasso + noise
        b"\x5c\x00\x05\x02",  # actionless Back to state N lasso (lasso_mode=3)
        b"\x46\x05",  # initial-state violation, 2-var with noise
        b"\x07\x42",  # initial-state violation, 1-var multiline
        b"\x06",  # empty initial-state violation
    ]
    for sample in corpus:
        check_trace(
            sample, tlc_trace=tlc_trace, tlc_trace_agreement=tlc_trace_agreement
        )
    for _ in range(iterations):
        length = rng.randint(0, 24)
        sample = bytes(rng.getrandbits(8) for _ in range(length))
        check_trace(
            sample, tlc_trace=tlc_trace, tlc_trace_agreement=tlc_trace_agreement
        )


if __name__ == "__main__":
    if "--smoke" in sys.argv[1:]:
        run_smoke()
    else:
        import atheris

        with atheris.instrument_imports():
            import tlc_trace as _tlc_trace
        import tlc_trace_agreement as _tlc_trace_agreement

        def _fuzz(data):
            check_trace(
                data, tlc_trace=_tlc_trace, tlc_trace_agreement=_tlc_trace_agreement
            )

        atheris.Setup(sys.argv, _fuzz)
        atheris.Fuzz()
