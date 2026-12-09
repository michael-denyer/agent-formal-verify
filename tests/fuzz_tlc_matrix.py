# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Fuzz TLC matrix directive parsing and cfg generation for crashes and cfg injection.

Runs under Atheris in CI, or with `--smoke` locally without Atheris.
"""
import random
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts"))

# Tokens that exercise cfg keyword boundaries, comments, strings, escapes and set nesting.
TOKENS = (
    "INVARIANT",
    "INVARIANTS",
    "PROPERTY",
    "PROPERTIES",
    "SYMMETRY",
    "CHECK_DEADLOCK",
    "SPECIFICATION",
    "CONSTANT",
    "CONSTANTS",
    "INIT",
    "NEXT",
    "ALIAS",
    "POSTCONDITION",
    "CONSTRAINT",
    "VIEW",
    "(*",
    "*)",
    "\\*",
    '"',
    "\\",
    "{",
    "}",
    ",",
    "=",
    "|",
    "#",
    " ",
    "\t",
    "A",
    "B",
    "1",
    "x",
    "WF_x",
    "SF_x",
    "MODULE",
    "Spec",
    "TRUE",
)

DIRECTIVES = ("spec", "check", "reach", "symmetry", "unfired", "run")
SAFE_LINE = re.compile(r"^[^\r\n]*$")


def _build_structured_matrix(data):
    """Turn arbitrary bytes into a matrix mixing valid structure with adversarial tokens."""
    lines = ["spec Model.tla"]
    pos = 0
    while pos < len(data):
        kind = DIRECTIVES[data[pos] % len(DIRECTIVES)]
        pos += 1
        count = (data[pos] % 6) if pos < len(data) else 0
        pos += 1
        parts = []
        for _ in range(count):
            if pos >= len(data):
                break
            parts.append(TOKENS[data[pos] % len(TOKENS)])
            pos += 1
        if kind == "run":
            lines.append(f"run case{pos} | " + "".join(parts))
        elif kind == "check":
            lines.append("check INVARIANTS " + " ".join(parts))
        elif kind == "reach":
            lines.append("reach " + "".join(parts) + " | case")
        else:
            lines.append(f"{kind} " + " ".join(parts))
    return lines


def _verify_value_independently(value):
    """Walk value character by character without reusing tlc.value_problem."""
    in_string = False
    for idx, ch in enumerate(value):
        assert ch not in "\r\n", value
        if in_string:
            assert ch != "\\", f"backslash inside string: {value!r}"
            if ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif value[idx:idx + 2] in ("(*", "\\*"):
                raise AssertionError(f"comment opener outside string: {value!r}")
    assert not in_string, f"unclosed string: {value!r}"


def _verify_cfg(tlc, cfg, expected_bindings, symmetry):
    """Independently check that generated cfg text contains no injected statements or comments."""
    for line in cfg.splitlines():
        assert SAFE_LINE.fullmatch(line), line
        assert "(*" not in line and "\\*" not in line, line

    lines = cfg.splitlines()
    assert lines[0] == "CONSTANTS", lines
    idx = 1
    for name, value in expected_bindings:
        assert lines[idx] == f"  {name} = {value}", (lines[idx], name, value)
        assert name not in tlc.CFG_KEYWORDS and name not in tlc.RESERVED_WORDS, name
        assert not any(ch in name for ch in "\r\n \t"), name
        _verify_value_independently(value)
        idx += 1
    assert lines[idx] == "SPECIFICATION Spec", lines
    idx += 1
    if symmetry:
        assert lines[idx] == f"SYMMETRY {symmetry}", lines
        assert symmetry not in tlc.CFG_KEYWORDS and symmetry not in tlc.RESERVED_WORDS, symmetry
        idx += 1
    assert idx == len(lines), lines


def _check_lines(tlc, lines):
    symmetry = None
    for item in tlc._directives(lines):
        if isinstance(item, tlc.Check):
            assert item.kind in tlc.CHECK_KINDS, item
            for name in item.names:
                assert tlc.name_problem(name) is None, name
                assert "(*" not in name and "\\*" not in name, name
        elif isinstance(item, tlc.Reach):
            assert tlc.operator_problem(item.operator) is None, item
        elif isinstance(item, tlc.Symmetry):
            assert tlc.name_problem(item.operator) is None, item
            symmetry = item.operator
        elif isinstance(item, tlc.Run):
            task = tlc.Task(spec="Model.tla", checks=(), run=item, symmetry=symmetry)
            cfg = tlc._config(task)
            _verify_cfg(tlc, cfg, item.bindings, symmetry)


def check_matrix(data, *, tlc=None):
    if tlc is None:
        import tlc

    # Exercise both raw untrusted text and structured adversarial matrix directives.
    raw_lines = data.decode("utf-8", errors="replace").splitlines()
    _check_lines(tlc, raw_lines)
    _check_lines(tlc, _build_structured_matrix(data))


def run_smoke(iterations=500):
    import tlc

    rng = random.Random(2026)
    corpus = [
        b"",
        b"spec Model.tla\nrun ok | N=1 S={INVARIANT,A} Label=\"ok\"\n",
        b"spec Model.tla\nrun bad | N=1\\*comment\n",
        b"spec Model.tla\nrun bad | N=1(*comment*)\n",
        b"spec Model.tla\nrun bad | S=\"unclosed\n",
        b"spec Model.tla\nrun bad | S=\"a\\b\"\n",
        b"spec Model.tla\nrun bad | A=1+INVARIANT\n",
        b"spec Model.tla\ncheck INVARIANTS Safe CHECK_DEADLOCK\n",
        b"spec Model.tla\nsymmetry Perm\nrun ok | N=INVARIANT\n",
    ]
    for sample in corpus:
        check_matrix(sample, tlc=tlc)
    for _ in range(iterations):
        length = rng.randint(0, 64)
        sample = bytes(rng.getrandbits(8) for _ in range(length))
        check_matrix(sample, tlc=tlc)


if __name__ == "__main__":
    if "--smoke" in sys.argv[1:]:
        run_smoke()
    else:
        import atheris

        with atheris.instrument_imports():
            import tlc as _tlc

        def _fuzz(data):
            check_matrix(data, tlc=_tlc)

        atheris.Setup(sys.argv, _fuzz)
        atheris.Fuzz()
