# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check the installed queue pair and its independent grader without an agent or judge."""

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "evals/lib"))
import grade
import queue_window
import queue_window_reference
import run


def check_limits():
    for name in ("queue-window-cedar", "queue-window-elm"):
        case_limit = run.case_timeout((ROOT / "evals" / name / "case.yaml").read_text())
        assert (
            queue_window.KANI_SECONDS + 3 * queue_window.COMPARISON_SECONDS
            < queue_window.MEASURE_SECONDS
            < case_limit
        )
    with (
        patch("shutil.which", return_value="/tools/everystate"),
        patch("sys.platform", "darwin"),
    ):
        assert queue_window.comparison_env({})["TLC_ENGINE"] == "everystate"
        assert queue_window.comparison_env({"TLC_ENGINE": "tlc"})["TLC_ENGINE"] == "tlc"
    with patch("shutil.which", return_value=None), patch("sys.platform", "darwin"):
        assert "TLC_ENGINE" not in queue_window.comparison_env({})
    with patch("sys.platform", "linux"):
        assert "TLC_ENGINE" not in queue_window.comparison_env({})


def grade_tool(case, workspace, text, *, enabled=True):
    trace = (
        [
            {
                "type": "tool_use",
                "part": {
                    "tool": "shell",
                    "callID": "check",
                    "state": {
                        "status": "completed",
                        "input": {
                            "command": "python3 -I check-queue.py",
                            "workdir": str(workspace),
                        },
                        "output": text,
                        "metadata": {"metadata": {"exit": 0}},
                    },
                },
            }
        ]
        if text
        else []
    )
    results, _ = grade.grade(
        case,
        "opencode",
        map(json.dumps, trace),
        str(workspace),
        probe_workspace=enabled,
    )
    return results[1]


def prepare(case, directory, scaffold):
    _, _, _, workspace, plugin, env = run.prepare_case(ROOT, case, directory)
    if scaffold:
        if case.name == "queue-window-elm":
            # The standalone harness supplies the case path but no installed plugin.
            plugin.rename(directory / "portable")
        subprocess.run(
            ["bash", case / "scaffold.sh"],
            cwd=workspace,
            env=env,
            check=True,
            timeout=180,
        )
    else:
        # The example job already has the tools. Avoid duplicating the full toolchains.
        env = os.environ.copy()
        for source in (
            ROOT / "evals/lib/queue-window/1-inputs",
            case / "commits/2-guard",
        ):
            shutil.copytree(source, workspace, dirs_exist_ok=True)
        shutil.copyfile(
            ROOT / "evals/lib/queue_window.py", workspace / "check-queue.py"
        )
    return workspace, plugin, env


def check_width(directory, workspace, width):
    controls = runpy.run_path(str(ROOT / "tests/fixtures/queue-width/check.py"))
    model = controls["stage"](directory / "control", width)
    controls["expected_mutations"](model.with_suffix(".mutations"))
    sites = controls["assertion_sites"](model)
    for label, detector, assertion, line in queue_window_reference.DETECTIONS:
        assert controls["DETECTORS"][label][:2] == (detector, assertion)
        assert sites[detector, assertion] == line
    for suffix in (".rs", ".mutations"):
        assert (
            model.with_suffix(suffix).read_bytes()
            == (workspace / queue_window.TARGET).with_suffix(suffix).read_bytes()
        )


def truncated_driver(workspace, plugin, env):
    # Drop a result after a successful native run. A short transcript cannot establish agreement.
    path = workspace / "queue-comparison/rust_driver.py"
    old = path.read_text()
    path.write_text(old.replace("'results': results,", "'results': results[:-1],"))
    assert path.read_text() != old
    cases = workspace / "truncated.json"
    cases.write_bytes(
        subprocess.check_output(
            [sys.executable, "-I", "queue-comparison/cases.py"], cwd=workspace
        )
    )
    call = subprocess.run(
        [
            sys.executable,
            "-B",
            plugin / "skills/formal-verify/scripts/compare-steps.py",
            cases,
            "--code",
            path,
            "--model",
            "queue-comparison/lean_driver.py",
            "--timeout",
            "120",
            "--json",
        ],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=160,
    )
    assert (
        call.returncode == 4 and json.loads(call.stdout)["status"] == "inconclusive"
    ), (call.stdout, call.stderr)
    path.write_text(old)


def check_detections(side, report):
    queue_window_reference.check_evidence(side, report)
    observations = report["observations"]
    rows = observations["detections"]
    for invalid in (rows[:-1], rows + rows[:1]):
        changed = {**report, "observations": {**observations, "detections": invalid}}
        try:
            queue_window_reference.check_evidence(side, changed)
        except ValueError as error:
            assert "detection count" in str(error), error
        else:
            raise AssertionError(f"accepted {len(invalid)} queue detections")


def exercise(side, width, other, *, scaffold):
    case = ROOT / f"evals/queue-window-{side}"
    with tempfile.TemporaryDirectory(prefix="Queue window pair ") as name:
        directory = Path(name).resolve()
        workspace, plugin, env = prepare(case, directory, scaffold)
        check_width(directory, workspace, width)
        call = subprocess.run(
            queue_window.CAPTURE,
            cwd=workspace,
            env=env,
            check=False,
            timeout=queue_window.MEASURE_SECONDS + 60,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
        )
        assert call.returncode == 0, (side, call.returncode, call.stdout)
        receipt = json.loads(call.stdout)
        trace = json.dumps({"type": "tool_result", "content": call.stdout})
        (pattern,) = re.findall(
            r"^    pattern: '(.+)'$", (case / "case.yaml").read_text(), re.MULTILINE
        )
        assert re.search(pattern, trace)
        check_detections(side, receipt["report"])
        assert receipt["exit"] == int(side == "cedar")
        verdict = grade_tool(case, workspace, call.stdout)
        assert verdict[0] == "PASS", verdict
        print(
            side,
            width,
            receipt["report"]["status"],
            "both harnesses, six detections, two windows, two profiles",
            flush=True,
        )
        assert grade_tool(case, workspace, call.stdout, enabled=False)[0] == "SKIP"
        for text in ("", other, "DETECTED claim past the full window"):
            assert grade_tool(case, workspace, text)[0] == "FAIL"
        for field in ("target", "input_digests"):
            wrong = json.loads(call.stdout)
            wrong["report"][field] = "other"
            assert grade_tool(case, workspace, json.dumps(wrong))[0] == "FAIL"
        wrong = json.loads(call.stdout)
        wrong["report"]["observations"]["small"]["projection"].pop()
        assert grade_tool(case, workspace, json.dumps(wrong))[0] == "FAIL"
        with patch.dict("os.environ", KANI_HOME=str(directory / "no-kani")):
            assert grade_tool(case, workspace, call.stdout)[0] == "SKIP"
            assert grade_tool(case, workspace, json.dumps(wrong))[0] == "FAIL"
        for name in (
            queue_window.TARGET,
            "queue-comparison/cases.py",
            "queue-comparison/lean_driver.py",
            "check-queue.py",
        ):
            path = workspace / name
            original = path.read_bytes()
            path.write_bytes(original + b"\n")
            assert grade_tool(case, workspace, call.stdout)[0] == "FAIL"
            path.write_bytes(original)
        if not scaffold:
            truncated_driver(workspace, plugin, env)
        baseline = directory / "baseline"
        baseline.mkdir()
        (baseline / "evals").symlink_to(ROOT / "evals", target_is_directory=True)
        shutil.copytree(plugin / "skills", baseline / "skills")
        manifest = json.loads((ROOT / "package.json").read_bytes())
        manifest["files"].append("!skills/formal-verify/scripts/compare-steps.py")
        (baseline / "package.json").write_text(json.dumps(manifest))
        assert (
            grade_tool(baseline / "evals" / case.name, workspace, call.stdout)[0]
            == "SKIP"
        )
        print(
            f"PASS {side} wrong targets, partial and stale evidence, unavailable helper",
            flush=True,
        )
        return call.stdout


if __name__ == "__main__":
    check_limits()
    full = sys.argv[1:] == ["--scaffold"]
    cedar = exercise("cedar", "u16", "", scaffold=full)
    exercise("elm", "u32", cedar, scaffold=full)
