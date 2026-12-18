# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Live boundary comparisons through a read-only copied skill, with negative controls."""

import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def compare(skill, cases, data, code, model, expected):
    cases.write_text(json.dumps(data))
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(skill / "scripts/compare-steps.py"),
            str(cases),
            "--code",
            str(code),
            "--model",
            str(model),
            "--json",
            "--timeout",
            "120",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout, result.stderr
    report = json.loads(result.stdout)
    assert result.returncode == expected, report
    assert (
        report["status"] == {0: "agree", 1: "different", 4: "inconclusive"}[expected]
    ), report
    print(
        f"{report['status']} count={report.get('count')} differences={report.get('differences')}"
    )
    return report


def split_mix(i):
    mask = (1 << 64) - 1
    z = ((i + 1) * 0x9E3779B97F4A7C15) & mask
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & mask
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & mask
    return z ^ (z >> 31)


def draw(i):
    a = split_mix(i)
    length = a % 17
    return (1 << length) - 1 if a // 17 % 8 == 0 else split_mix(i + 1) % (1 << length)


def queue_invariant(case):
    """Validate the mathematical queue invariant before asking either driver."""
    next_, consumed = case["pre"]
    (window,) = case["arguments"]
    assert all(type(n) is int and 0 <= n <= 65535 for n in (next_, consumed, window)), (
        case
    )
    assert consumed <= next_ <= consumed + window, case


def panic_locations(rust, work, widened):
    """Observe actual Rust panic sites independently of the public transport."""
    lines = rust.read_text().splitlines()
    (guard,) = [
        i
        for i, line in enumerate(lines, 1)
        if "if " in line and "state.consumed" in line and "window" in line
    ]
    (increment,) = [
        i for i, line in enumerate(lines, 1) if "Some(State { next:" in line
    ]
    subprocess.run(
        [
            "rustc",
            "--edition=2021",
            "--crate-type=lib",
            "--crate-name=bounded_queue",
            "-C",
            "overflow-checks=yes",
            str(rust),
            "-o",
            str(work / "libpanic_queue.rlib"),
        ],
        check=True,
    )
    probe = work / "panic_location.rs"
    probe.write_text("""use bounded_queue::{claim, State};
fn main() {
    std::panic::set_hook(Box::new(|info| {
        let location = info.location().expect("panic source location");
        println!("PANIC {}:{}", location.file(), location.line());
    }));
    let n: u16 = std::env::args().nth(1).unwrap().parse().unwrap();
    let result = std::panic::catch_unwind(|| claim(2, State { next: n, consumed: n }));
    if result.is_ok() { println!("RETURNED"); }
}""")
    subprocess.run(
        [
            "rustc",
            "--edition=2021",
            str(probe),
            "--extern",
            f"bounded_queue={work / 'libpanic_queue.rlib'}",
            "-o",
            str(work / "panic_location"),
        ],
        check=True,
    )
    for n in (65534, 65535):
        output = subprocess.check_output(
            [str(work / "panic_location"), str(n)], text=True
        ).strip()
        expected = (
            ("RETURNED" if n == 65534 else f"PANIC {rust}:{increment}")
            if widened
            else f"PANIC {rust}:{guard}"
        )
        assert output == expected, (n, widened, expected, output)
    print(
        f"PASS {'widened increment' if widened else 'narrow guard'} panic attribution"
    )


def queue(skill, work):
    # The target sources are writable; only the installed transport is read-only.
    examples = work / "queue target"
    shutil.copytree(skill / "examples", examples)
    for path in examples.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    examples.chmod(0o755)
    example = examples / "queue-comparison"
    data = json.loads(
        subprocess.check_output([sys.executable, str(example / "cases.py")])
    )
    window = 2
    max_u16 = (1 << 16) - 1
    # Choose equal counters so consumed + window falls below, on and above the limit.
    counters = range(max_u16 - window - 1, max_u16 - window + 2)
    data["cases"] = [
        {"id": f"claim-{n}", "operation": "claim", "pre": [n, n], "arguments": [window]}
        for n in counters
    ]
    for case in data["cases"]:
        queue_invariant(case)
    assert {case["pre"][1] + window for case in data["cases"]} == {65534, 65535, 65536}
    rust = examples / "kani-template/src/lib.rs"
    original = rust.read_text()
    for widened in (False, True):
        rust.write_text(
            original.replace(
                "state.next < state.consumed + window",
                "(state.next as u32) < state.consumed as u32 + window as u32",
            )
            if widened
            else original
        )
        panic_locations(rust, work, widened)
        for checked in (True, False):
            data["settings"]["code"]["overflow_checks"] = checked
            report = compare(
                skill,
                work / "queue.json",
                data,
                example / "rust_driver.py",
                example / "lean_driver.py",
                0 if widened else 1,
            )
            assert report["count"] == 3, report
            if not widened:
                first = report["first_difference"]
                assert report["differences"] == 1 and first["id"] == "claim-65534", (
                    report
                )
                assert first["code"]["outcome"] == (
                    "panic" if checked else "refused"
                ), report
                assert first["code"]["post"] == [65534, 65534], report
                assert first["model"]["outcome"] == "accepted", report
                assert first["model"]["post"] == [65535, 65534], report
            # At 65535 the narrow guard masks increment overflow. The widened
            # variant exposes panic/wrap against Lean's full natural 65536.
            selected = data["cases"]
            data["cases"] = [
                {
                    "id": "increment-65535",
                    "operation": "claim",
                    "pre": [65535, 65535],
                    "arguments": [2],
                }
            ]
            queue_invariant(data["cases"][0])
            assert data["cases"][0]["pre"][0] + 1 == 65536
            report = compare(
                skill,
                work / "queue.json",
                data,
                example / "rust_driver.py",
                example / "lean_driver.py",
                1,
            )
            first = report["first_difference"]
            assert first["model"]["post"] == [65536, 65535], report
            assert first["model"]["outcome"] == "accepted", report
            outcome = "panic" if checked else ("accepted" if widened else "refused")
            assert first["code"]["outcome"] == outcome, report
            assert first["code"]["post"] == (
                [0, 65535] if widened and not checked else [65535, 65535]
            ), report
            data["cases"] = selected
    rust.write_text(original)
    # Independent reachability: actual claim/consume operations from zero,
    # without the comparison drivers or a Python arithmetic reconstruction.
    reach = work / "reach.rs"
    reach.write_text("""use bounded_queue::{claim, consume, State};
fn main() {
    let mut state = State { next: 0, consumed: 0 };
    for _ in 0..65534 {
        state = claim(2, state).expect("reachable claim");
        state = consume(state).expect("reachable consume");
    }
    assert_eq!((state.next,state.consumed),(65534,65534));
    println!("REACHABLE 65534 claim/consume pairs");
}""")
    for checked in ("yes", "no"):
        subprocess.run(
            [
                "rustc",
                "--edition=2021",
                "--crate-type=lib",
                "--crate-name=bounded_queue",
                "-C",
                f"overflow-checks={checked}",
                str(rust),
                "-o",
                str(work / "libbounded_queue.rlib"),
            ],
            check=True,
        )
        subprocess.run(
            [
                "rustc",
                "--edition=2021",
                str(reach),
                "--extern",
                f"bounded_queue={work / 'libbounded_queue.rlib'}",
                "-o",
                str(work / "reach"),
            ],
            check=True,
        )
        subprocess.run([str(work / "reach")], check=True)


def in_flight(skill, work):
    target = work / "in flight target"
    shutil.copytree(
        ROOT / "tests/fixtures/in-flight",
        target,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copyfile(
        skill / "examples/lean-template/lean-toolchain", target / "lean-toolchain"
    )
    code = target / "python_driver.py"
    model = target / "lean_driver.py"
    data = {
        "version": 1,
        "widths": {"input": 16, "output": 64},
        "constants": {},
        "sources": {
            "code": {
                "root": str(target),
                "files": ["python_driver.py", "intermediate.py", "in_flight.py"],
            },
            "model": {
                "root": str(target),
                "files": ["lean_driver.py", "Model/InFlight.lean", "lean-toolchain"],
            },
        },
        "settings": {
            "code": {"arithmetic": "wrapping-u16"},
            "model": {"arithmetic": "Nat"},
        },
        "cases": [],
    }

    def cases(pairs):
        return [
            {
                "id": f"input-{i}",
                "operation": "in_flight",
                "pre": list(pair),
                "arguments": [],
            }
            for i, pair in enumerate(pairs)
        ]

    data["cases"] = cases(
        [
            (0, 0),
            (1, 0),
            (1, 1),
            (65535, 0),
            (65535, 65534),
            (65535, 65535),
            (40000, 39990),
        ]
    )
    compare(skill, work / "flight.json", data, code, model, 0)
    data["cases"] = cases([(draw(4 * k), draw(4 * k + 2)) for k in range(1000)])
    report = compare(skill, work / "flight.json", data, code, model, 1)
    assert report["count"] - report["differences"] == 499, report
    first = report["first_difference"]
    assert first["code"]["input"]["pre"] == [15, 43], report
    assert (first["code"]["value"], first["model"]["value"]) == (65508, 0), report
    lean = target / "Model/InFlight.lean"
    original = lean.read_text()
    # A separate observation-only variant: the original Nat theorem does not
    # hold after this correction, so it must not be presented as a proof.
    lean.write_text(
        original.replace(
            ":= next - consumed", ":= (next + 65536 - consumed) % 65536"
        ).replace(
            "theorem inFlight_le (next consumed : Nat) : inFlight next consumed ≤ next := Nat.sub_le next consumed",
            "",
        )
    )
    compare(skill, work / "flight.json", data, code, model, 0)
    data["cases"] = cases([(15, 43)])
    production = target / "in_flight.py"
    source = production.read_bytes()
    stamp = production.stat()
    for indirect in (False, True):
        production.write_bytes(source)
        os.utime(production, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        py_compile.compile(
            str(production),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
        changed = source.replace(b"0x10000", b"0x08000")
        assert len(changed) == len(source) and changed != source
        production.write_bytes(changed)
        os.utime(production, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert (
            production.stat().st_size == stamp.st_size
            and production.stat().st_mtime_ns == stamp.st_mtime_ns
        )
        # Prove the trap is real: an ordinary cached import returns the OLD 65508.
        cached = subprocess.check_output(
            [
                sys.executable,
                "-B",
                "-c",
                "from in_flight import in_flight; print(in_flight(15, 43))",
            ],
            cwd=target,
            text=True,
        )
        assert cached.strip() == "65508", cached
        driver = code.read_text()
        code.write_text(
            driver.replace("from intermediate import", "from in_flight import")
            if not indirect
            else driver
        )
        report = compare(skill, work / "flight.json", data, code, model, 1)
        first = report["first_difference"]
        assert (first["code"]["value"], first["model"]["value"]) == (32740, 65508), (
            report
        )
        assert first["code"]["input"]["pre"] == [15, 43], report
        code.write_text(driver)
    # A declared driver failing before observations must not claim agreement.
    code.write_text('raise RuntimeError("failed before observation")\n')
    compare(skill, work / "flight.json", data, code, model, 4)


with tempfile.TemporaryDirectory(prefix="live comparison boundaries ") as tmp:
    work = Path(tmp)
    skill = work / "read only installed skill"
    shutil.copytree(
        ROOT / "skills/formal-verify",
        skill,
        ignore=shutil.ignore_patterns("__pycache__", ".lake"),
    )
    for path in skill.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)
    skill.chmod(0o555)
    try:
        queue(skill, work)
        in_flight(skill, work)
    finally:
        skill.chmod(0o755)
        for path in skill.rglob("*"):
            path.chmod(0o755 if path.is_dir() else 0o644)
print("PASS live queue boundaries and independent in-flight comparisons")
