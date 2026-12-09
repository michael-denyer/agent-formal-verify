# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check that reducing a generated TLC trace reports exactly the state changes, and that parse() reads the same trace.

Runs under Atheris in CI, or with `--smoke` locally without Atheris.
"""
import random
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _format_value(code, multiline):
    if multiline:
        return f"[a |-> {code},\n  b |-> {code ^ 1}]"
    return str(code)


def check_trace(data, *, tlc_trace=None, tlc_trace_agreement=None):
    if tlc_trace is None:
        import tlc_trace
    if tlc_trace_agreement is None:
        import tlc_trace_agreement

    lines = ["Error: The behavior up to this point is:"]
    expected = []
    expected_named = set()
    previous = {}

    if not data:
        assert tlc_trace.reduce(lines) is None
        assert tlc_trace_agreement.differences(lines) == ([], [])
        return

    # Byte 0 selects one-variable (no "/\\ ") vs two-variable traces and optional lasso form.
    header = data[0]
    single_var = bool(header & 1)
    lasso_mode = (header >> 1) & 3
    steps = data[1:]
    if not steps:
        assert tlc_trace.reduce(lines) is None
        assert tlc_trace_agreement.differences(lines) == ([], [])
        return

    for step, byte in enumerate(steps, start=1):
        stuttering = step > 1 and (byte & 0x30) == 0x30
        if stuttering:
            lines.append(f"State {step}: Stuttering")
            lines.append("")
            expected.append(f"--- state {step}: Stuttering")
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
        lines.append(f"State {step}: <{action}>")
        expected.append(f"--- state {step}: {action}")
        prefix = "" if single_var else "/\\ "
        for name, value in values.items():
            lines.extend(f"{prefix}{name} = {value}".split("\n"))
            if previous.get(name) != value:
                expected.extend(f"    {name} = {value}".split("\n"))
        lines.append("")
        previous = values

    if lasso_mode in (1, 2):
        target = (header >> 3) % len(steps) + 1
        if lasso_mode == 1:
            lasso = f"Back to state {target}: <Step>"
            expected_named.add("lasso location")
        else:
            lasso = f"Back to state {target}: <Step line 10, col 1 to line 10, col 9 of module Spec>"
            expected_named.add("lasso location")
        lines.append(lasso)
        expected.append(f"--- {lasso}")

    assert tlc_trace.reduce(lines) == expected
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
        b"\x00\x00\x30\x01",
        b"\x01\x40\x30\x41",
        b"\x02\x00\x05\x42",
        b"\x05\x41\x30\x02",
        b"\x04\xc0\x30\x85",
    ]
    for sample in corpus:
        check_trace(sample, tlc_trace=tlc_trace, tlc_trace_agreement=tlc_trace_agreement)
    for _ in range(iterations):
        length = rng.randint(0, 24)
        sample = bytes(rng.getrandbits(8) for _ in range(length))
        check_trace(sample, tlc_trace=tlc_trace, tlc_trace_agreement=tlc_trace_agreement)


if __name__ == "__main__":
    if "--smoke" in sys.argv[1:]:
        run_smoke()
    else:
        import atheris

        with atheris.instrument_imports():
            import tlc_trace as _tlc_trace
        import tlc_trace_agreement as _tlc_trace_agreement

        def _fuzz(data):
            check_trace(data, tlc_trace=_tlc_trace, tlc_trace_agreement=_tlc_trace_agreement)

        atheris.Setup(sys.argv, _fuzz)
        atheris.Fuzz()
