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

# Valid values and adversarial mutations used by the skeleton generator so fuzz runs hit both accepted bindings and rejections.
VALUE_TEMPLATES = (
    "1",
    "TRUE",
    "{w1,w2}",
    "{INVARIANT,A}",
    "INVARIANT",
    '"ok"',
    '{"a","b"}',
    "{1,2,3}",
    "A",
    "1+INVARIANT",
    "INVARIANT+1",
    "{1+INVARIANT}",
    '1\\*comment',
    '1(*comment*)',
    '"unclosed',
    '"a\\b"',
    '{A,"x\\y"}',
    "CHECK_DEADLOCK=FALSE",
)

NAMES = ("N", "S", "Workers", "Label", "INVARIANT", "MODULE", "WF_x", "1bad")
CHECK_NAMES = ("Safe", "InWindow", "Liveness", "CHECK_DEADLOCK", "MODULE", "1bad")
DIRECTIVES = ("spec", "check", "reach", "symmetry", "unfired", "run")
SAFE_LINE = re.compile(r"^[^\r\n]*$")
IDENT_RE = re.compile(r"^[A-Za-z0-9_]*[A-Za-z][A-Za-z0-9_]*$")


def _build_skeleton_matrix(data):
    """Build a mostly-valid matrix skeleton with byte-selected bindings, checks and adversarial mutations."""
    lines = ["spec Model.tla"]
    if not data:
        return lines
    pos = 0
    if data[pos] & 1:
        kind = "INVARIANTS" if (data[pos] & 2) else "INVARIANT"
        first = CHECK_NAMES[(data[pos] >> 2) % len(CHECK_NAMES)]
        second = CHECK_NAMES[(data[pos] >> 5) % len(CHECK_NAMES)]
        lines.append(f"check {kind} {first} {second}")
    pos += 1
    if pos < len(data) and (data[pos] & 1):
        lines.append(f"symmetry {NAMES[(data[pos] >> 1) % len(NAMES)]}")
        pos += 1
    run_index = 0
    while pos < len(data):
        binding_count = (data[pos] % 3) + 1
        pos += 1
        bindings = []
        for _ in range(binding_count):
            if pos >= len(data):
                break
            name = NAMES[data[pos] % len(NAMES)]
            pos += 1
            if pos >= len(data):
                val = "1"
            else:
                val = VALUE_TEMPLATES[data[pos] % len(VALUE_TEMPLATES)]
                pos += 1
                if pos < len(data) and (data[pos] & 3) == 0:
                    val += TOKENS[(data[pos] >> 2) % len(TOKENS)]
                    pos += 1
            bindings.append(f"{name}={val}")
        lines.append(f"run case{run_index} | " + " ".join(bindings))
        run_index += 1
    return lines


def _build_arbitrary_matrix(data):
    """Turn arbitrary bytes into directives assembled directly from adversarial tokens."""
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


def _verify_value_independently(value, cfg_keywords):
    """Independently verify string, comment, newline and cfg-keyword-boundary rules without reusing tlc.value_problem."""
    tokens = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        assert ch not in "\r\n", f"line break in constant value: {value!r}"
        if ch == '"':
            start = i
            i += 1
            while i < n and value[i] != '"':
                assert value[i] not in "\r\n", f"line break in string: {value!r}"
                assert value[i] != "\\", f"backslash inside string: {value!r}"
                i += 1
            assert i < n and value[i] == '"', f"unclosed string: {value!r}"
            i += 1
            tokens.append(("str", value[start:i]))
        elif value[i:i + 2] in ("(*", "\\*"):
            raise AssertionError(f"comment opener outside string: {value!r}")
        elif ch.isalnum() or ch == "_":
            start = i
            while i < n and (value[i].isalnum() or value[i] == "_"):
                i += 1
            tokens.append(("word", value[start:i]))
        else:
            tokens.append(("sym", ch))
            i += 1

    depth = 0
    for idx, (kind, tok) in enumerate(tokens):
        if kind == "sym" and tok == "{":
            depth += 1
        elif kind == "sym" and tok == "}":
            depth -= 1
        if kind == "word" and tok in cfg_keywords:
            before = tokens[idx - 1][1] if idx > 0 else ""
            after = tokens[idx + 1][1] if idx + 1 < len(tokens) else ""
            whole = len(tokens) == 1
            element = depth > 0 and before in ("{", ",") and after in (",", "}")
            assert whole or element, f"cfg keyword {tok!r} injected outside whole value or set element: {value!r}"


def _verify_ident(name, cfg_keywords, reserved_words):
    assert SAFE_LINE.fullmatch(name) and not any(ch.isspace() for ch in name), name
    assert IDENT_RE.fullmatch(name) and not name.startswith(("WF_", "SF_")), name
    assert name not in cfg_keywords and name not in reserved_words, name


def _verify_cfg(tlc, cfg, expected_bindings, symmetry, checks):
    """Independently check that the full generated cfg (including check lines) has no injected statements or comments."""
    lines = cfg.split("\n")
    assert lines[-1] == "", lines
    lines = lines[:-1]
    for line in lines:
        assert SAFE_LINE.fullmatch(line), line
        assert "(*" not in line and "\\*" not in line, line

    assert lines[0] == "CONSTANTS", lines
    idx = 1
    for name, value in expected_bindings:
        assert lines[idx] == f"  {name} = {value}", (lines[idx], name, value)
        _verify_ident(name, tlc.CFG_KEYWORDS, tlc.RESERVED_WORDS)
        _verify_value_independently(value, tlc.CFG_KEYWORDS)
        idx += 1
    assert lines[idx] == "SPECIFICATION Spec", lines
    idx += 1
    if symmetry:
        assert lines[idx] == f"SYMMETRY {symmetry}", lines
        _verify_ident(symmetry, tlc.CFG_KEYWORDS, tlc.RESERVED_WORDS)
        idx += 1
    for check in checks:
        assert lines[idx] == check.line, (lines[idx], check.line)
        parts = lines[idx].split()
        assert len(parts) >= 2 and parts[0] in tlc.CHECK_KINDS, lines[idx]
        for op in parts[1:]:
            _verify_ident(op, tlc.CFG_KEYWORDS, tlc.RESERVED_WORDS)
        idx += 1
    assert idx == len(lines), lines


def _check_lines(tlc, lines):
    checks = []
    symmetry = None
    stats = {"nonempty_runs": 0, "rejected": 0, "checks": 0}
    for item in tlc._directives(lines):
        if isinstance(item, tlc.Spec):
            checks = []
            symmetry = None
        elif isinstance(item, tlc.Rejected):
            stats["rejected"] += 1
        elif isinstance(item, tlc.Check):
            assert item.kind in tlc.CHECK_KINDS, item
            for name in item.names:
                _verify_ident(name, tlc.CFG_KEYWORDS, tlc.RESERVED_WORDS)
            checks.append(item)
            stats["checks"] += 1
        elif isinstance(item, tlc.Reach):
            assert tlc.operator_problem(item.operator) is None, item
        elif isinstance(item, tlc.Symmetry):
            _verify_ident(item.operator, tlc.CFG_KEYWORDS, tlc.RESERVED_WORDS)
            symmetry = item.operator
        elif isinstance(item, tlc.Run):
            task = tlc.Task(spec="Model.tla", checks=tuple(checks), run=item, symmetry=symmetry)
            cfg = tlc._config(task) + ("".join(f"{c.line}\n" for c in checks))
            _verify_cfg(tlc, cfg, item.bindings, symmetry, checks)
            if item.bindings:
                stats["nonempty_runs"] += 1
    return stats


def check_matrix(data, *, tlc=None):
    if tlc is None:
        import tlc

    # Match production line splitting in tlc.py (split("\n"), not splitlines()).
    raw_lines = data.decode("utf-8", errors="replace").split("\n")
    s1 = _check_lines(tlc, raw_lines)
    s2 = _check_lines(tlc, _build_skeleton_matrix(data))
    s3 = _check_lines(tlc, _build_arbitrary_matrix(data))
    return {
        "nonempty_runs": s1["nonempty_runs"] + s2["nonempty_runs"] + s3["nonempty_runs"],
        "rejected": s1["rejected"] + s2["rejected"] + s3["rejected"],
        "checks": s1["checks"] + s2["checks"] + s3["checks"],
    }


def _check_expected_seeds(tlc):
    positive = [
        ("spec Model.tla\ncheck INVARIANTS Safe InWindow\nsymmetry Perm\nrun ok | N=1 S={INVARIANT,A} Label=\"ok\"\n", 1, 1),
        ("spec Model.tla\nrun kw | N=INVARIANT\n", 1, 0),
    ]
    for text, want_runs, want_checks in positive:
        stats = _check_lines(tlc, text.split("\n"))
        assert stats["nonempty_runs"] == want_runs, (text, stats)
        assert stats["checks"] == want_checks, (text, stats)
        assert stats["rejected"] == 0, (text, stats)

    negative = [
        "spec Model.tla\nrun bad | N=1\\*comment\n",
        "spec Model.tla\nrun bad | N=1(*comment*)\n",
        'spec Model.tla\nrun bad | S="unclosed\n',
        'spec Model.tla\nrun bad | S="a\\b"\n',
        "spec Model.tla\nrun bad | A=1+INVARIANT\n",
        "spec Model.tla\nrun bad | A=INVARIANT+1\n",
        "spec Model.tla\nrun bad | S={1+INVARIANT}\n",
        "spec Model.tla\ncheck INVARIANTS Safe CHECK_DEADLOCK\n",
        "spec Model.tla\nsymmetry INVARIANT\n",
    ]
    for text in negative:
        stats = _check_lines(tlc, text.split("\n"))
        assert stats["rejected"] >= 1, (text, stats)
        assert stats["nonempty_runs"] == 0 and stats["checks"] == 0, (text, stats)


def run_smoke(iterations=500):
    import tlc

    _check_expected_seeds(tlc)
    rng = random.Random(2026)
    totals = {"nonempty_runs": 0, "rejected": 0, "checks": 0}
    for _ in range(iterations):
        length = rng.randint(1, 64)
        sample = bytes(rng.getrandbits(8) for _ in range(length))
        stats = check_matrix(sample, tlc=tlc)
        for name in totals:
            totals[name] += stats[name]
    assert totals["nonempty_runs"] >= 100, f"too few nonempty accepted bindings fuzzed: {totals}"
    assert totals["rejected"] >= 50, f"too few rejected directives fuzzed: {totals}"
    assert totals["checks"] >= 50, f"too few accepted check directives fuzzed: {totals}"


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
