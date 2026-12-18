# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the shipped comparison from a copied skill, including real defects."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix="queue comparison ") as tmp:
    skill = Path(tmp) / "installed skill"
    shutil.copytree(
        root / "skills/formal-verify",
        skill,
        ignore=shutil.ignore_patterns("__pycache__", ".lake"),
    )
    example = skill / "examples/queue-comparison"
    cases = Path(tmp) / "cases.json"
    cases.write_bytes(
        subprocess.check_output([sys.executable, str(example / "cases.py")])
    )
    data = json.loads(cases.read_bytes())
    assert len(data["cases"]) == 62
    assert sum(case["arguments"] == [1] for case in data["cases"]) == 26
    command = [
        sys.executable,
        str(skill / "scripts/compare-steps.py"),
        str(cases),
        "--code",
        str(example / "rust_driver.py"),
        "--model",
        str(example / "lean_driver.py"),
        "--json",
    ]

    def check(status, first=None, engine=None):
        environment = (
            os.environ if engine is None else {**os.environ, "TLC_ENGINE": engine}
        )
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, env=environment
        )
        report = json.loads(result.stdout)
        assert result.returncode == status, report
        if "--tla" in command and status == 0:
            assert report["two_way"]["status"] == report["tla"]["status"] == "agree", (
                report
            )
            assert report["tla"]["count"] == 62, report
        if first:
            assert report["first_difference"]["id"] == first, report
        print(f"{report['status']} {first or report['count']}")
        return report

    check(0)
    command += ["--tla", str(example / "QueueProjection.tla")]
    check(0)
    unavailable = check(3, engine="missing")
    assert (
        unavailable["two_way"]["status"] == "agree"
        and unavailable["status"] == "inconclusive"
    ), unavailable
    adapter = example / "QueueProjection.tla"
    original_adapter = adapter.read_text()
    adapter.write_text(
        original_adapter.replace("ProjectionOK ==", "ProjectionOK == ???")
    )
    incomplete = check(4)
    assert (
        incomplete["two_way"]["status"] == "agree"
        and incomplete["status"] == "inconclusive"
    ), incomplete
    adapter.write_text(original_adapter)
    tla = skill / "examples/tla-template/BoundedQueue.tla"
    original_tla = tla.read_text()
    tla.write_text(original_tla.replace("next' = next + 1", "next' = next"))
    differing = check(1)
    assert differing["two_way"]["status"] == "agree", differing
    assert differing["tla"]["first_difference"]["id"] == "w1-0-0-claim", differing
    tla.write_text(original_tla)
    # Mutate the requested third-stage source deterministically inside the real
    # production driver, before Rust runs. Both break and repair must be stale.
    production_driver = example / "rust_driver.py"
    original_driver = production_driver.read_text()
    bad_tla = original_tla.replace("next' = next + 1", "next' = next")
    for before, after in ((original_tla, bad_tla), (bad_tla, original_tla)):
        tla.write_text(before)
        production_driver.write_text(
            original_driver.replace(
                "def run(data, side):",
                f"def run(data, side):\n    Path({str(tla)!r}).write_text({after!r})",
            )
        )
        drift = check(4)
        assert (
            drift["two_way"]["status"] == "agree"
            and drift["tla"]["status"] == "inconclusive"
        ), drift
        assert "initial snapshot" in drift["reason"] and "runs" not in drift["tla"], (
            drift
        )
    tla.write_text(original_tla)
    added = tla.with_name("Added.tla")
    production_driver.write_text(
        original_driver.replace(
            "def run(data, side):",
            f'def run(data, side):\n    Path({str(added)!r}).write_text("new module")',
        )
    )
    drift = check(4)
    assert (
        drift["two_way"]["status"] == "agree" and "initial snapshot" in drift["reason"]
    ), drift
    added.unlink()
    production_driver.write_text(original_driver)
    for value in (1, 1.0):
        data["settings"]["code"]["overflow_checks"] = value
        cases.write_text(json.dumps(data))
        check(4)
    data["settings"]["code"]["overflow_checks"] = True
    cases.write_text(json.dumps(data))
    rust = skill / "examples/kani-template/src/lib.rs"
    original = rust.read_text()
    rust.write_text(
        original.replace(
            "state.next < state.consumed + window",
            "state.next <= state.consumed + window",
        )
    )
    assert rust.read_text() != original
    check(1, "w1-1-0-claim")
    rust.write_text(original)
    lean = skill / "examples/lean-template/Model/BoundedQueue.lean"
    original = lean.read_text()
    # Deliberately broken definitions have no proof obligations in this control.
    # This is an observation comparison, never a claim of valid proofs.
    definitions = (
        original.split("/-- Find counter-examples")[0] + "\nend BoundedQueue\n"
    )
    lean.write_text(definitions.replace("next := s.next + 1", "next := s.next"))
    check(1, "w1-0-0-claim")
    lean.write_text(original)
    driver = example / "lean_driver.py"
    original = driver.read_text()
    driver.write_text(
        original.replace(
            "'outcome': tag", "'outcome': 'unchanged' if tag == 'refused' else tag"
        )
    )
    check(1, "w1-0-0-consume")
    driver.write_text(original)
    for path in skill.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)
    try:
        check(0)
    finally:
        for path in skill.rglob("*"):
            path.chmod(0o755 if path.is_dir() else 0o644)
