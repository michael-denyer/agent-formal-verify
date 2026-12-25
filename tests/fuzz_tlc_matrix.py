# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Fuzz TLC matrix planning (MatrixPlan) and cfg/wrapper generation (run_task) for crashes and cfg injection.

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
sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts")
)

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
    "<-",
    "-",
    "`",
    "|",
    "#",
    " ",
    "\t",
    "\r",
    "\u00a0",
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
    "{1}B<-Alt",
    "{1}B=TRUE",
    '"x"B<-Alt',
    "+B<-Alt",
    "-1",
    "_1",
    "WF_x",
    "12abc",
    "2147483648",
    '"a`b"',
    '"Ā"',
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
VALID_REACH = ("Goal", "INIT", "WindowFull")
BAD_REACH = ("CONSTANTS", "MODULE", "WF_x", "123", "Full()")
DIRECTIVES = ("spec", "check", "reach", "symmetry", "unfired", "run")

SAFE_LINE = re.compile(r"^[^\r\n]*$")
IDENT_RE = re.compile(r"^[A-Za-z0-9_]*[A-Za-z][A-Za-z0-9_]*$")
REACH_INV_RE = re.compile(r"^INVARIANT (Reach[0-9a-f]{32}Negated)$")
REACH_WRAPPER_RE = re.compile(
    r"^---- MODULE (Reach[0-9a-f]{32}) ----\nEXTENDS Model\n(Reach[0-9a-f]{32}Negated) == ~([^\r\n]+)\n====\n$"
)

_WORK = None


def _ensure_work():
    """Initialize temporary matrix workspace lazily (not at module import time)."""
    global _WORK
    if _WORK is None:
        root = Path(tempfile.mkdtemp(prefix="fuzz-tlc-matrix-"))
        atexit.register(shutil.rmtree, root, True)
        (root / "Model.tla").write_text(
            "---- MODULE Model ----\nVARIABLE x\nSpec == x = 0 /\\ [][x' = x]_x\n====\n",
            encoding="utf-8",
        )
        runs = root / "runs"
        runs.mkdir()
        _WORK = (root, root / "Test.matrix", runs)
    return _WORK


class _CapturingChecker:
    """Fake engine passed to production tlc_tasks.run_task() to capture the exact cfg text and reach wrapper it builds."""

    name = "TLC"
    limit = "60m"
    workers = "1"

    def __init__(self):
        self.captured = []

    def state_predicate(self, *_args, **_options):
        return False, ""

    def run(
        self,
        directory,
        module,
        config,
        reach,
        workers=None,
        progress_label="",
        options=(),
    ):
        wrapper_text = (
            (directory / f"{module}.tla").read_text(encoding="utf-8") if reach else None
        )
        self.captured.append((module, config, reach, wrapper_text))
        return (
            0,
            "Model checking completed. No error has been found.\n1 distinct states found.\n",
            False,
        )


def _is_ascii_word(ch):
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _verify_value_independently(value, cfg_keywords):
    """Independently verify that value is a single safe cfg constant (0..2147483647, printable ASCII string without
    backslash/backtick/comment openers, model value with at most one leading digit, or nested set of them)."""
    tokens = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        assert 0x20 <= ord(ch) <= 0x7E, (
            f"non-printable or non-ASCII char in constant value: {value!r}"
        )
        if ch == '"':
            start = i
            i += 1
            while i < n and value[i] != '"':
                c = value[i]
                assert 0x20 <= ord(c) <= 0x7E, (
                    f"non-printable or non-ASCII char in string: {value!r}"
                )
                assert c != "\\", f"backslash inside string: {value!r}"
                assert c != "`", f"backtick inside string: {value!r}"
                assert value[i : i + 2] not in ("(*", "\\*"), (
                    f"comment opener in string: {value!r}"
                )
                i += 1
            assert i < n and value[i] == '"', f"unclosed string: {value!r}"
            i += 1
            tokens.append(("str", value[start:i]))
        elif value[i : i + 2] in ("(*", "\\*"):
            raise AssertionError(f"comment opener outside string: {value!r}")
        elif _is_ascii_word(ch):
            start = i
            while i < n and _is_ascii_word(value[i]):
                i += 1
            tokens.append(("word", value[start:i]))
        else:
            tokens.append(("sym", ch))
            i += 1

    # Iterative single-value grammar check (mirrors TLC 1.7.4 / everystate 0.4.6 intersection without recursion).
    assert tokens, f"empty constant value: {value!r}"
    depth = 0
    expect_value = True
    just_opened = False
    for idx, (kind, tok) in enumerate(tokens):
        if expect_value:
            if kind == "sym" and tok == "{":
                depth += 1
                just_opened = True
            elif kind == "sym" and tok == "}" and just_opened:
                depth -= 1
                expect_value = False
                just_opened = False
            elif kind == "str":
                expect_value = False
                just_opened = False
            elif kind == "word":
                if tok.isdigit():
                    assert int(tok) <= 2147483647, f"integer > 32-bit max: {value!r}"
                else:
                    assert IDENT_RE.fullmatch(tok) and not tok.startswith(
                        ("WF_", "SF_")
                    ), f"invalid model value {tok!r} in {value!r}"
                    assert not (
                        len(tok) >= 2 and tok[0].isdigit() and tok[1].isdigit()
                    ), f"multi-digit prefix in {value!r}"
                if tok in cfg_keywords:
                    before = tokens[idx - 1][1] if idx > 0 else ""
                    after = tokens[idx + 1][1] if idx + 1 < len(tokens) else ""
                    whole = len(tokens) == 1
                    element = depth > 0 and before in ("{", ",") and after in (",", "}")
                    assert whole or element, (
                        f"cfg keyword {tok!r} injected outside whole value or set element: {value!r}"
                    )
                expect_value = False
                just_opened = False
            else:
                raise AssertionError(
                    f"unexpected token {tok!r} in constant value: {value!r}"
                )
        else:
            assert depth > 0, (
                f"trailing token {tok!r} after complete constant value: {value!r}"
            )
            if kind == "sym" and tok == "}":
                depth -= 1
            elif kind == "sym" and tok == ",":
                expect_value = True
                just_opened = False
            else:
                raise AssertionError(
                    f"expected ',' or '}}' after value, got {tok!r} in {value!r}"
                )
    assert depth == 0 and not expect_value, f"incomplete constant value: {value!r}"


def _verify_ident(name, cfg_keywords, reserved_words):
    assert SAFE_LINE.fullmatch(name) and not any(ch.isspace() for ch in name), name
    assert IDENT_RE.fullmatch(name) and not name.startswith(("WF_", "SF_")), name
    assert name not in cfg_keywords and name not in reserved_words, name


def _parse_and_verify_cfg(matrix, module, cfg, reach, wrapper_text):
    """Parse and independently validate the exact cfg text (and reach wrapper module) produced by tlc_tasks.run_task()."""
    raw_lines = cfg.split("\n")
    assert raw_lines[-1] == "", raw_lines
    lines = [line for line in raw_lines[:-1] if line != ""]
    for line in lines:
        assert SAFE_LINE.fullmatch(line), line
        assert all(0x20 <= ord(ch) <= 0x7E for ch in line), repr(line)
        assert "(*" not in line and "\\*" not in line, line

    assert lines[0] == "CONSTANTS", lines
    idx = 1
    bindings = []
    while idx < len(lines) and lines[idx].startswith("  "):
        name, sep, value = lines[idx][2:].partition(" = ")
        assert sep == " = ", lines[idx]
        _verify_ident(name, matrix.CFG_KEYWORDS, matrix.RESERVED_WORDS)
        _verify_value_independently(value, matrix.CFG_KEYWORDS)
        bindings.append((name, value))
        idx += 1

    assert idx < len(lines) and lines[idx] == "SPECIFICATION Spec", lines
    idx += 1

    symmetry = ""
    if idx < len(lines) and lines[idx].startswith("SYMMETRY "):
        symmetry = lines[idx].removeprefix("SYMMETRY ")
        _verify_ident(symmetry, matrix.CFG_KEYWORDS, matrix.RESERVED_WORDS)
        idx += 1

    if idx < len(lines) and lines[idx] == "CHECK_DEADLOCK FALSE":
        idx += 1

    checks = []
    reach_operator = ""
    if reach:
        assert idx == len(lines) - 1, lines
        inv_match = REACH_INV_RE.fullmatch(lines[idx])
        assert inv_match, lines[idx]
        assert wrapper_text is not None
        wrap_match = REACH_WRAPPER_RE.fullmatch(wrapper_text)
        assert wrap_match, wrapper_text
        assert wrap_match[1] == module and wrap_match[2] == inv_match[1], (
            module,
            inv_match[1],
            wrapper_text,
        )
        reach_operator = wrap_match[3]
        # Reach operators live in a wrapper module, not in MC.cfg, so cfg keywords like INIT are allowed while reserved words are not.
        _verify_ident(reach_operator, frozenset(), matrix.RESERVED_WORDS)
    else:
        while idx < len(lines):
            parts = lines[idx].split(" ")
            assert (
                "" not in parts and len(parts) >= 2 and parts[0] in matrix.CHECK_KINDS
            ), lines[idx]
            for op in parts[1:]:
                _verify_ident(op, matrix.CFG_KEYWORDS, matrix.RESERVED_WORDS)
            checks.append((parts[0], tuple(parts[1:])))
            idx += 1
        # Symmetry must never coexist with PROPERTY/PROPERTIES (TLC can miss liveness violations under symmetry).
        if symmetry:
            assert not any(kind.startswith("PROPERT") for kind, _ in checks), (
                symmetry,
                checks,
            )

    return {
        "bindings": tuple(bindings),
        "symmetry": symmetry,
        "checks": tuple(checks),
        "reach": reach_operator,
    }


def _run_production_matrix(tasks, payload):
    """Run production tlc_matrix.MatrixPlan + tlc_tasks.run_task on raw bytes or str payload and validate every captured cfg."""
    import tlc_matrix

    _, matrix_file, run_work = _ensure_work()
    if isinstance(payload, bytes):
        matrix_file.write_bytes(payload)
    else:
        matrix_file.write_bytes(payload.encode("utf-8"))
    try:
        plan = tlc_matrix.MatrixPlan(matrix_file)
    except tlc_matrix.MatrixError as error:
        assert error.problems, "MatrixError raised with no problems"
        return {
            "rejected": len(error.problems),
            "captured": [],
            "nonempty_runs": 0,
            "checks": 0,
            "reaches": 0,
        }

    checker = _CapturingChecker()
    parsed_cfgs = []
    nonempty_runs = 0
    check_lines = 0
    reaches = 0
    for item in plan:
        if isinstance(item, tlc_matrix.Task):
            before = len(checker.captured)
            tasks.run_task(checker, item, run_work)
            for module, cfg, reach, wrapper_text in checker.captured[before:]:
                summary = _parse_and_verify_cfg(
                    tlc_matrix, module, cfg, reach, wrapper_text
                )
                parsed_cfgs.append(summary)
                if reach:
                    reaches += 1
                else:
                    if summary["bindings"]:
                        nonempty_runs += 1
                    check_lines += len(summary["checks"])
    return {
        "rejected": 0,
        "captured": parsed_cfgs,
        "nonempty_runs": nonempty_runs,
        "checks": check_lines,
        "reaches": reaches,
    }


def _build_skeleton_matrix(data):
    """Build a valid matrix skeleton (with input-derived expectations) or apply one targeted adversarial mutation."""
    lines = ["spec Model.tla"]
    if not data:
        return "\n".join(lines) + "\n", []
    # Bit pattern in byte 0 decides whether this matrix stays clean (expected to pass) or gets a targeted mutation.
    # 0..3 clean; 4 bad check; 5 bad symmetry; 6 bad name; 7 bad value; 8 bad reach
    mutate_mode = data[0] % 9
    pos = 1
    expected_checks = []
    expected_symmetry = ""
    post_symmetry = ""
    has_liveness = False

    if pos < len(data):
        check_byte = data[pos]
        pos += 1
        if check_byte & 1:
            kind_bits = (check_byte >> 1) & 3
            kind = ("INVARIANT", "INVARIANTS", "PROPERTY", "PROPERTIES")[kind_bits]
            has_liveness = kind.startswith("PROPERT")
            first = (
                BAD_CHECKS[(check_byte >> 3) % len(BAD_CHECKS)]
                if mutate_mode == 4
                else VALID_CHECKS[(check_byte >> 3) % len(VALID_CHECKS)]
            )
            second = VALID_CHECKS[(check_byte >> 5) % len(VALID_CHECKS)]
            lines.append(f"check {kind} {first} {second}")
            expected_checks.append((kind, (first, second)))
        elif mutate_mode == 4:
            lines.append(f"check INVARIANTS {BAD_CHECKS[data[0] % len(BAD_CHECKS)]}")
    elif mutate_mode == 4:
        lines.append(f"check INVARIANTS {BAD_CHECKS[data[0] % len(BAD_CHECKS)]}")

    if pos < len(data):
        sym_byte = data[pos]
        pos += 1
        if sym_byte & 1:
            sym_name = (
                BAD_NAMES[(sym_byte >> 2) % len(BAD_NAMES)]
                if mutate_mode == 5
                else VALID_NAMES[(sym_byte >> 2) % len(VALID_NAMES)]
            )
            # When liveness checks are present, MatrixPlan refuses symmetry (dropping it rather than raising MatrixError).
            expected_symmetry = "" if has_liveness else sym_name
            if sym_byte & 2:
                post_symmetry = f"symmetry {sym_name}"
            else:
                lines.append(f"symmetry {sym_name}")
        elif mutate_mode == 5:
            lines.append(f"symmetry {BAD_NAMES[data[0] % len(BAD_NAMES)]}")
    elif mutate_mode == 5:
        lines.append(f"symmetry {BAD_NAMES[data[0] % len(BAD_NAMES)]}")

    reach_op = ""
    if mutate_mode == 8:
        lines.append(f"reach {BAD_REACH[data[0] % len(BAD_REACH)]} | case0")
    elif pos < len(data):
        reach_byte = data[pos]
        pos += 1
        if reach_byte & 1:
            reach_op = VALID_REACH[(reach_byte >> 1) % len(VALID_REACH)]
            lines.append(f"reach {reach_op} | case0")

    expected_runs = []
    repeated = False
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
            repeated = repeated or any(name == seen for seen, _ in pairs)
            bindings.append(f"{name}={val}")
            pairs.append((name, val))
        if bindings:
            lines.append(f"run case{run_index} | " + " ".join(bindings))
            expected_runs.append(
                {
                    "bindings": tuple(pairs),
                    "symmetry": expected_symmetry,
                    "checks": tuple(expected_checks),
                    "reach": "",
                }
            )
            run_index += 1
    if not expected_runs and mutate_mode in (6, 7):
        if mutate_mode == 6:
            lines.append(f"run case0 | {BAD_NAMES[data[0] % len(BAD_NAMES)]}=1")
        else:
            lines.append(f"run case0 | N={BAD_VALUES[data[0] % len(BAD_VALUES)]}")
    if reach_op and expected_runs:
        expected_runs.append(
            {
                "bindings": expected_runs[0]["bindings"],
                "symmetry": expected_symmetry,
                "checks": (),
                "reach": reach_op,
            }
        )
    if post_symmetry:
        lines.append(post_symmetry)
    # A run that sets one constant twice is rejected, so it expects no runs.
    return "\n".join(lines) + "\n", (
        expected_runs if mutate_mode < 4 and not repeated else None
    )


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
            check_kind = "PROPERTIES" if (pos & 1) else "INVARIANTS"
            lines.append(f"check {check_kind} " + " ".join(parts))
        elif kind == "reach":
            lines.append("reach " + "".join(parts) + " | case")
        else:
            lines.append(f"{kind} " + " ".join(parts))
    return "\n".join(lines) + "\n"


def check_matrix(data, *, tasks=None):
    if tasks is None:
        import tlc_tasks as tasks

    s1 = _run_production_matrix(tasks, data)
    s1b = _run_production_matrix(tasks, b"spec Model.tla\n" + data)
    skeleton_text, expected = _build_skeleton_matrix(data)
    s2 = _run_production_matrix(tasks, skeleton_text)
    if expected is None:
        assert s2["rejected"] >= 1 and s2["captured"] == [], (skeleton_text, s2)
    else:
        assert s2["rejected"] == 0, (skeleton_text, s2)
        assert s2["captured"] == expected, (skeleton_text, s2["captured"], expected)
    s3 = _run_production_matrix(tasks, _build_arbitrary_matrix(data))
    return {
        "nonempty_runs": s1["nonempty_runs"]
        + s1b["nonempty_runs"]
        + s2["nonempty_runs"]
        + s3["nonempty_runs"],
        "rejected": s1["rejected"] + s1b["rejected"] + s2["rejected"] + s3["rejected"],
        "checks": s1["checks"] + s1b["checks"] + s2["checks"] + s3["checks"],
        "reaches": s1["reaches"] + s1b["reaches"] + s2["reaches"] + s3["reaches"],
    }


def _check_expected_seeds(tasks):
    # Positive seeds assert exact input-derived bindings, checks, reach wrappers, and symmetry (including post-run symmetry
    # and symmetry refusal alongside PROPERTY).
    positive = [
        (
            'spec Model.tla\ncheck INVARIANTS Safe InWindow\nreach INIT | ok\nrun ok | N=1 S={INVARIANT,A} Label="ok"\nsymmetry Perm\n',
            [
                {
                    "bindings": (("N", "1"), ("S", "{INVARIANT,A}"), ("Label", '"ok"')),
                    "symmetry": "Perm",
                    "checks": (("INVARIANTS", ("Safe", "InWindow")),),
                    "reach": "",
                },
                {
                    "bindings": (("N", "1"), ("S", "{INVARIANT,A}"), ("Label", '"ok"')),
                    "symmetry": "Perm",
                    "checks": (),
                    "reach": "INIT",
                },
            ],
        ),
        (
            "spec Model.tla\ncheck PROPERTIES Live\nsymmetry Perm\nrun ok | N=INVARIANT\n",
            [
                {
                    "bindings": (("N", "INVARIANT"),),
                    "symmetry": "",
                    "checks": (("PROPERTIES", ("Live",)),),
                    "reach": "",
                }
            ],
        ),
    ]
    for text, expected_cfgs in positive:
        result = _run_production_matrix(tasks, text)
        assert result["rejected"] == 0, (text, result)
        assert result["captured"] == expected_cfgs, (
            text,
            result["captured"],
            expected_cfgs,
        )

    negative = [
        "spec Model.tla\nrun bad | N=1\\*comment\n",
        "spec Model.tla\nrun bad | N=1(*comment*)\n",
        'spec Model.tla\nrun bad | S="unclosed\n',
        'spec Model.tla\nrun bad | S="a\\b"\n',
        "spec Model.tla\nrun bad | A=1+INVARIANT\n",
        "spec Model.tla\nrun bad | A=INVARIANT+1\n",
        "spec Model.tla\nrun bad | S={1+INVARIANT}\n",
        "spec Model.tla\nrun bad | A=éINVARIANT\n",
        "spec Model.tla\nrun bad | N={1}B<-Alt\n",
        "spec Model.tla\nrun bad | N={1}B=TRUE\n",
        'spec Model.tla\nrun bad | N="x"B<-Alt\n',
        "spec Model.tla\nrun bad | N=+B<-Alt\n",
        "spec Model.tla\nrun bad | N=-1\n",
        "spec Model.tla\nrun bad | N=12abc\n",
        "spec Model.tla\nrun bad | N=2147483648\n",
        'spec Model.tla\nrun bad | N="a`b"\n',
        'spec Model.tla\nrun bad | N="Ā"\n',
        "spec Model.tla\ncheck INVARIANT A\rB\nrun bad | N=1\n",
        "spec Model.tla\ncheck INVARIANTS A\u00a0B\nrun bad | N=1\n",
        "spec Model.tla\ncheck INVARIANTS Safe CHECK_DEADLOCK\n",
        "spec Model.tla\nsymmetry INVARIANT\n",
        "spec Model.tla\nreach CONSTANTS | bad\nrun bad | N=1\n",
    ]
    for text in negative:
        result = _run_production_matrix(tasks, text)
        assert result["rejected"] >= 1, (text, result)
        assert result["captured"] == [], (text, result)


def run_smoke(iterations=250):
    import tlc_tasks as tasks

    _check_expected_seeds(tasks)
    rng = random.Random(2026)
    totals = {"nonempty_runs": 0, "rejected": 0, "checks": 0, "reaches": 0}
    for _ in range(iterations):
        length = rng.randint(1, 64)
        sample = bytes(rng.getrandbits(8) for _ in range(length))
        stats = check_matrix(sample, tasks=tasks)
        for name in totals:
            totals[name] += stats[name]
    assert totals["nonempty_runs"] >= 40, (
        f"too few nonempty accepted bindings fuzzed: {totals}"
    )
    assert totals["rejected"] >= 50, f"too few rejected directives fuzzed: {totals}"
    assert totals["checks"] >= 20, f"too few accepted check directives fuzzed: {totals}"
    assert totals["reaches"] >= 15, f"too few reach wrappers fuzzed: {totals}"


if __name__ == "__main__":
    if "--smoke" in sys.argv[1:]:
        run_smoke()
    else:
        import atheris

        with atheris.instrument_imports():
            import tlc_tasks as _tasks

        _check_expected_seeds(_tasks)

        def _fuzz(data):
            check_matrix(data, tasks=_tasks)

        atheris.Setup(sys.argv, _fuzz)
        atheris.Fuzz()
