# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Fuzz TLC matrix planning (MatrixPlan) and cfg generation (run_task) for crashes and cfg injection.

Runs under Atheris in CI, or with `--smoke` locally without Atheris.
"""
import atexit
import random
import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts"))

# Tokens that exercise cfg keyword boundaries, comments, strings, escapes, Unicode adjacency and set nesting.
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
    "é",
    "WF_x",
    "SF_x",
    "MODULE",
    "Spec",
    "TRUE",
)

VALID_VALUES = (
    "1",
    "TRUE",
    "{w1,w2}",
    "{INVARIANT,A}",
    "INVARIANT",
    '"ok"',
    '{"a","b"}',
    "{1,2,3}",
    "A",
)
BAD_VALUES = (
    "1+INVARIANT",
    "INVARIANT+1",
    "{1+INVARIANT}",
    "éINVARIANT",
    "1\\*comment",
    "1(*comment*)",
    '"unclosed',
    '"a\\b"',
    '{A,"x\\y"}',
    "CHECK_DEADLOCK=FALSE",
)
VALID_NAMES = ("N", "S", "Workers", "Label")
BAD_NAMES = ("INVARIANT", "MODULE", "WF_x", "123", "bad-name")
VALID_CHECKS = ("Safe", "InWindow", "Bound")
BAD_CHECKS = ("CHECK_DEADLOCK", "MODULE", "123", "bad-name")
DIRECTIVES = ("spec", "check", "reach", "symmetry", "unfired", "run")

SAFE_LINE = re.compile(r"^[^\r\n]*$")
IDENT_RE = re.compile(r"^[A-Za-z0-9_]*[A-Za-z][A-Za-z0-9_]*$")
REACH_INV_RE = re.compile(r"^INVARIANT Reach[0-9a-f]{32}Negated$")

_WORK_ROOT = Path(tempfile.mkdtemp(prefix="fuzz-tlc-matrix-"))
atexit.register(shutil.rmtree, _WORK_ROOT, True)
(_WORK_ROOT / "Model.tla").write_text("---- MODULE Model ----\nVARIABLE x\nSpec == x = 0 /\\ [][x' = x]_x\n====\n", encoding="utf-8")
_MATRIX_FILE = _WORK_ROOT / "Test.matrix"
_RUN_WORK = _WORK_ROOT / "runs"
_RUN_WORK.mkdir()


class _CapturingChecker:
    """Fake engine passed to production tlc.run_task() to capture the exact cfg text it builds."""

    name = "TLC"
    limit = "60m"
    workers = "1"

    def __init__(self):
        self.captured = []

    def run(self, directory, module, config, reach, workers=None, progress_label="", options=()):
        self.captured.append((module, config, reach))
        return 0, "Model checking completed. No error has been found.\n1 distinct states found.\n", False


def _is_ascii_word(ch):
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _verify_value_independently(value, cfg_keywords):
    """Independently check strings, comments, newlines and ASCII cfg-keyword boundaries without reusing tlc.value_problem."""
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
        elif _is_ascii_word(ch):
            start = i
            while i < n and _is_ascii_word(value[i]):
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


def _parse_and_verify_cfg(tlc, cfg, reach):
    """Parse and independently validate the exact cfg text produced by production tlc.run_task()."""
    raw_lines = cfg.split("\n")
    assert raw_lines[-1] == "", raw_lines
    lines = [line for line in raw_lines[:-1] if line != ""]
    for line in lines:
        assert SAFE_LINE.fullmatch(line), line
        assert "(*" not in line and "\\*" not in line, line

    assert lines[0] == "CONSTANTS", lines
    idx = 1
    bindings = []
    while idx < len(lines) and lines[idx].startswith("  "):
        name, sep, value = lines[idx][2:].partition(" = ")
        assert sep == " = ", lines[idx]
        _verify_ident(name, tlc.CFG_KEYWORDS, tlc.RESERVED_WORDS)
        _verify_value_independently(value, tlc.CFG_KEYWORDS)
        bindings.append((name, value))
        idx += 1

    assert idx < len(lines) and lines[idx] == "SPECIFICATION Spec", lines
    idx += 1

    symmetry = ""
    if idx < len(lines) and lines[idx].startswith("SYMMETRY "):
        symmetry = lines[idx].removeprefix("SYMMETRY ")
        _verify_ident(symmetry, tlc.CFG_KEYWORDS, tlc.RESERVED_WORDS)
        idx += 1

    if idx < len(lines) and lines[idx] == "CHECK_DEADLOCK FALSE":
        idx += 1

    checks = []
    if reach:
        assert idx == len(lines) - 1 and REACH_INV_RE.fullmatch(lines[idx]), lines
    else:
        while idx < len(lines):
            parts = lines[idx].split()
            assert len(parts) >= 2 and parts[0] in tlc.CHECK_KINDS, lines[idx]
            for op in parts[1:]:
                _verify_ident(op, tlc.CFG_KEYWORDS, tlc.RESERVED_WORDS)
            checks.append((parts[0], tuple(parts[1:])))
            idx += 1

    return {"bindings": tuple(bindings), "symmetry": symmetry, "checks": tuple(checks)}


def _run_production_matrix(tlc, text):
    """Run production tlc.MatrixPlan + tlc.run_task on text and validate every captured cfg."""
    _MATRIX_FILE.write_text(text, encoding="utf-8")
    try:
        plan = tlc.MatrixPlan(_MATRIX_FILE)
    except tlc.MatrixError as error:
        assert error.problems, "MatrixError raised with no problems"
        return {"rejected": len(error.problems), "captured": [], "nonempty_runs": 0, "checks": 0}

    checker = _CapturingChecker()
    parsed_cfgs = []
    nonempty_runs = 0
    check_lines = 0
    for item in plan:
        if isinstance(item, tlc.Task):
            before = len(checker.captured)
            tlc.run_task(checker, _WORK_ROOT, item, _RUN_WORK)
            for _module, cfg, reach in checker.captured[before:]:
                summary = _parse_and_verify_cfg(tlc, cfg, reach)
                parsed_cfgs.append(summary)
                if not reach:
                    if summary["bindings"]:
                        nonempty_runs += 1
                    check_lines += len(summary["checks"])
    return {"rejected": 0, "captured": parsed_cfgs, "nonempty_runs": nonempty_runs, "checks": check_lines}


def _build_skeleton_matrix(data):
    """Build a valid matrix skeleton (with input-derived expectations) or apply one targeted adversarial mutation."""
    lines = ["spec Model.tla"]
    if not data:
        return "\n".join(lines) + "\n", []
    # Bit pattern in byte 0 decides whether this matrix stays clean (expected to pass) or gets a targeted mutation.
    mutate_mode = data[0] & 7  # 0..3 clean; 4 bad check; 5 bad symmetry; 6 bad name; 7 bad value
    pos = 1
    expected_checks = []
    expected_symmetry = ""
    post_symmetry = ""

    if pos < len(data) and (data[pos] & 1):
        kind = "INVARIANTS" if (data[pos] & 2) else "INVARIANT"
        first = BAD_CHECKS[(data[pos] >> 2) % len(BAD_CHECKS)] if mutate_mode == 4 else VALID_CHECKS[(data[pos] >> 2) % len(VALID_CHECKS)]
        second = VALID_CHECKS[(data[pos] >> 5) % len(VALID_CHECKS)]
        lines.append(f"check {kind} {first} {second}")
        expected_checks.append((kind, (first, second)))
        pos += 1
    elif mutate_mode == 4:
        lines.append(f"check INVARIANTS {BAD_CHECKS[data[0] % len(BAD_CHECKS)]}")

    if pos < len(data) and (data[pos] & 1):
        sym_name = BAD_NAMES[(data[pos] >> 2) % len(BAD_NAMES)] if mutate_mode == 5 else VALID_NAMES[(data[pos] >> 2) % len(VALID_NAMES)]
        expected_symmetry = sym_name
        if data[pos] & 2:
            post_symmetry = f"symmetry {sym_name}"
        else:
            lines.append(f"symmetry {sym_name}")
        pos += 1
    elif mutate_mode == 5:
        lines.append(f"symmetry {BAD_NAMES[data[0] % len(BAD_NAMES)]}")

    expected_runs = []
    run_index = 0
    while pos < len(data) and run_index < 2:
        binding_count = (data[pos] % 3) + 1
        pos += 1
        bindings = []
        pairs = []
        for idx in range(binding_count):
            if pos >= len(data):
                break
            b = data[pos]
            pos += 1
            if mutate_mode == 6 and run_index == 0 and idx == 0:
                name = BAD_NAMES[b % len(BAD_NAMES)]
            else:
                name = VALID_NAMES[b % len(VALID_NAMES)]
            v = data[pos] if pos < len(data) else 0
            if pos < len(data):
                pos += 1
            if mutate_mode == 7 and run_index == 0 and idx == 0:
                val = BAD_VALUES[v % len(BAD_VALUES)]
            else:
                val = VALID_VALUES[v % len(VALID_VALUES)]
            bindings.append(f"{name}={val}")
            pairs.append((name, val))
        if bindings:
            lines.append(f"run case{run_index} | " + " ".join(bindings))
            expected_runs.append({
                "bindings": tuple(pairs),
                "symmetry": expected_symmetry,
                "checks": tuple(expected_checks),
            })
            run_index += 1
    if not expected_runs and mutate_mode in (6, 7):
        if mutate_mode == 6:
            lines.append(f"run case0 | {BAD_NAMES[data[0] % len(BAD_NAMES)]}=1")
        else:
            lines.append(f"run case0 | N={BAD_VALUES[data[0] % len(BAD_VALUES)]}")
    if post_symmetry:
        lines.append(post_symmetry)
    return "\n".join(lines) + "\n", (expected_runs if mutate_mode < 4 else None)


def _build_arbitrary_matrix(data):
    """Turn arbitrary bytes into directives assembled directly from adversarial tokens."""
    lines = ["spec Model.tla"]
    pos = 0
    while pos < len(data) and len(lines) < 12:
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
    return "\n".join(lines) + "\n"


def check_matrix(data, *, tlc=None):
    if tlc is None:
        import tlc

    raw_text = data.decode("utf-8", errors="replace")
    s1 = _run_production_matrix(tlc, raw_text)
    skeleton_text, expected = _build_skeleton_matrix(data)
    s2 = _run_production_matrix(tlc, skeleton_text)
    if expected is None:
        assert s2["rejected"] >= 1 and s2["captured"] == [], (skeleton_text, s2)
    else:
        assert s2["rejected"] == 0, (skeleton_text, s2)
        assert s2["captured"] == expected, (skeleton_text, s2["captured"], expected)
    s3 = _run_production_matrix(tlc, _build_arbitrary_matrix(data))
    return {
        "nonempty_runs": s1["nonempty_runs"] + s2["nonempty_runs"] + s3["nonempty_runs"],
        "rejected": s1["rejected"] + s2["rejected"] + s3["rejected"],
        "checks": s1["checks"] + s2["checks"] + s3["checks"],
    }


def _check_expected_seeds(tlc):
    # Positive seeds assert exact input-derived bindings, checks, and symmetry (including symmetry declared after run).
    positive = [
        (
            'spec Model.tla\ncheck INVARIANTS Safe InWindow\nrun ok | N=1 S={INVARIANT,A} Label="ok"\nsymmetry Perm\n',
            [{
                "bindings": (("N", "1"), ("S", "{INVARIANT,A}"), ("Label", '"ok"')),
                "symmetry": "Perm",
                "checks": (("INVARIANTS", ("Safe", "InWindow")),),
            }],
        ),
        (
            "spec Model.tla\nrun kw | N=INVARIANT\n",
            [{
                "bindings": (("N", "INVARIANT"),),
                "symmetry": "",
                "checks": (),
            }],
        ),
    ]
    for text, expected_cfgs in positive:
        result = _run_production_matrix(tlc, text)
        assert result["rejected"] == 0, (text, result)
        assert result["captured"] == expected_cfgs, (text, result["captured"], expected_cfgs)

    negative = [
        "spec Model.tla\nrun bad | N=1\\*comment\n",
        "spec Model.tla\nrun bad | N=1(*comment*)\n",
        'spec Model.tla\nrun bad | S="unclosed\n',
        'spec Model.tla\nrun bad | S="a\\b"\n',
        "spec Model.tla\nrun bad | A=1+INVARIANT\n",
        "spec Model.tla\nrun bad | A=INVARIANT+1\n",
        "spec Model.tla\nrun bad | S={1+INVARIANT}\n",
        "spec Model.tla\nrun bad | A=éINVARIANT\n",
        "spec Model.tla\ncheck INVARIANTS Safe CHECK_DEADLOCK\n",
        "spec Model.tla\nsymmetry INVARIANT\n",
    ]
    for text in negative:
        result = _run_production_matrix(tlc, text)
        assert result["rejected"] >= 1, (text, result)
        assert result["captured"] == [], (text, result)


def run_smoke(iterations=250):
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
    assert totals["nonempty_runs"] >= 40, f"too few nonempty accepted bindings fuzzed: {totals}"
    assert totals["rejected"] >= 50, f"too few rejected directives fuzzed: {totals}"
    assert totals["checks"] >= 20, f"too few accepted check directives fuzzed: {totals}"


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
