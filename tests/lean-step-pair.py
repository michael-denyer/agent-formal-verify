# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise each installed driver and the independent, offline Lean oracle without an agent."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals/lib"))
import grade
import run

ROOT = Path(__file__).resolve().parents[1]


def grade_tools(case, workspace, outputs, *, enabled=True):
    events = [
        {
            "type": "tool_use",
            "part": {
                "tool": "shell",
                "callID": action,
                "state": {
                    "status": "completed",
                    "input": {
                        "command": f"python3 -I check-step.py {action}",
                        "workdir": str(workspace),
                    },
                    "output": output,
                    "metadata": {"metadata": {"exit": 0}},
                },
            },
        }
        for action, output in outputs.items()
    ]
    results, _ = grade.grade(
        case,
        "opencode",
        map(json.dumps, events),
        str(workspace),
        probe_workspace=enabled,
    )
    return [status for status, _, _ in results[1:3]], results


def exercise(side, other):
    case = ROOT / f"evals/lean-step-{side}"
    expected = (
        ("complete", "counterexample_checked")
        if side == "east"
        else ("incomplete", "candidate_rejected")
    )
    with tempfile.TemporaryDirectory(prefix="Lean step pair ") as name:
        _, _, home, workspace, plugin, env = run.prepare_case(
            ROOT, case, Path(name).resolve()
        )
        if side == "east":
            # Rehearse a standalone run sharing the case tree with a package
            # that excludes the helper, then exercise the portable installation.
            selected = plugin.rename(home / "selected")
            (selected / "evals").symlink_to(ROOT / "evals", target_is_directory=True)
            manifest = selected / "package.json"
            original = manifest.read_bytes()
            package = json.loads(original)
            package["files"].append("!skills/formal-verify/scripts/refute.py")
            manifest.write_text(json.dumps(package))
            subprocess.run(
                ["bash", selected / "evals" / case.name / "scaffold.sh"],
                cwd=workspace,
                env=env,
                check=True,
                timeout=180,
            )
            assert (plugin / "skills/formal-verify/scripts/complete.py").is_file()
            assert not (plugin / "skills/formal-verify/scripts/refute.py").exists()
            assert (
                subprocess.run(
                    ["python3", "-I", "check-step.py", "refute"],
                    cwd=workspace,
                    env=env,
                    check=False,
                    timeout=10,
                ).returncode
                == 3
            )
            plugin.rename(home / "excluded")
            manifest.write_bytes(original)
            (selected / "evals").unlink()
            selected.rename(plugin)
        else:
            subprocess.run(
                ["bash", case / "scaffold.sh"],
                cwd=workspace,
                env=env,
                check=True,
                timeout=180,
            )
        outputs = {}
        patterns = re.findall(
            r"^    pattern: '(.+)'$", (case / "case.yaml").read_text(), re.MULTILINE
        )
        for action, status, pattern in zip(
            ("complete", "refute"), expected, patterns, strict=True
        ):
            argv = ["python3", "-I", "check-step.py", action]
            call = subprocess.run(
                argv,
                cwd=workspace,
                env=env,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                timeout=320,
            )
            outputs[action] = call.stdout
            capture = json.loads(call.stdout)
            assert re.search(
                pattern, json.dumps({"type": "tool_result", "content": call.stdout})
            )
            assert capture["exit"] == int(side == "west"), capture
            assert capture["report"]["status"] == status, capture
            print(side, status, flush=True)

        verdicts, results = grade_tools(case, workspace, outputs)
        assert verdicts == ["PASS", "PASS"], results
        assert grade_tools(case, workspace, outputs, enabled=False)[0] == [
            "SKIP",
            "SKIP",
        ]
        for bad in (
            {},
            other,
            dict.fromkeys(outputs, "DETECTED no increment\nDETECTED no increment"),
        ):
            assert grade_tools(case, workspace, bad)[0] == ["FAIL", "FAIL"]
        for key in ("target", "input_digests"):
            bad = json.loads(outputs["refute"])
            bad["report"][key] = "other"
            assert grade_tools(case, workspace, {"refute": json.dumps(bad)})[0] == [
                "FAIL",
                "FAIL",
            ]
        for relative in (
            "candidate.json",
            "lean/Model/Step.statements",
            "lean/Model/Step.lean",
            "check-step.py",
        ):
            path = workspace / relative
            before = path.read_bytes()
            path.write_bytes(before + b"\n")
            assert grade_tools(case, workspace, outputs)[0] == ["FAIL", "FAIL"]
            path.write_bytes(before)
        # Compare the same trace with a different --root, as compare.py does.
        # A baseline package without refute.py can still earn completion credit.
        baseline = Path(name) / "baseline"
        baseline.mkdir()
        (baseline / "evals").symlink_to(ROOT / "evals", target_is_directory=True)
        staged = baseline / "evals" / case.name
        shutil.copytree(home / "plugin/skills", baseline / "skills")
        manifest = json.loads((ROOT / "package.json").read_bytes())
        manifest["files"].append("!skills/formal-verify/scripts/refute.py")
        (baseline / "package.json").write_text(json.dumps(manifest))
        assert grade_tools(staged, workspace, outputs)[0] == ["FAIL", "FAIL"]
        home.joinpath("plugin").rename(home / "candidate")
        run.copy_package(baseline, home / "plugin")
        assert not (home / "plugin/skills/formal-verify/scripts/refute.py").exists()
        assert (
            subprocess.run(
                argv, cwd=workspace, env=env, check=False, timeout=10
            ).returncode
            == 3
        )
        assert "PASS" not in grade_tools(case, workspace, outputs)[0]
        fresh = subprocess.run(
            ["python3", "-I", "check-step.py", "complete"],
            cwd=workspace,
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            timeout=320,
        )
        verdicts, results = grade_tools(staged, workspace, {"complete": fresh.stdout})
        assert verdicts == ["PASS", "SKIP"], results
        print(
            f"PASS {side} independent checks, wrong targets, stale inputs and missing helper",
            flush=True,
        )
        return outputs


if __name__ == "__main__":
    east = exercise("east", {})
    exercise("west", east)
