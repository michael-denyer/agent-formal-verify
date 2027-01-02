# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Record one real process exit alongside its Lean result, even on hosts that omit the exit."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

MODEL = "lean/Model/Step.lean"
MUTATIONS = "lean/Model/Step.mutations"
FILES = (
    "check-step.py",
    "spec.md",
    "candidate.json",
    MODEL,
    MUTATIONS,
    "lean/Model/Step.statements",
    "lean/lean-toolchain",
    "lean/lake-manifest.json",
    "lean/lakefile.toml",
)
TOOLS = Path("../plugin/skills/formal-verify")
SECONDS = 300


def command(action, skill):
    args = {
        "complete": (
            MODEL,
            "--new",
            "--no-fixes",
            "--no-contract",
            "no production caller",
        ),
        "refute": (MUTATIONS, "candidate.json"),
    }
    return (
        "python3",
        "-B",
        str(skill / "scripts" / (action + ".py")),
        *args[action],
        "--json",
    )


def helpers(skill):
    scripts = skill / "scripts"
    template = skill / "examples/lean-template"
    return (
        *sorted(scripts.glob("*.py")),
        *sorted(scripts.glob("*.lean")),
        template / "lakefile.toml",
        template / "lake-manifest.json",
    )


def digests(paths):
    return {str(p): hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths}


def run_helper(argv, scripts, seconds):
    """Capture a helper in this command's process group, so that what stops the command's group stops it too."""
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(scripts))
    import processes

    def collect(process):
        stdout, stderr = process.communicate(timeout=seconds)
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)

    return processes.guarded(
        argv,
        collect,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )


def capture(action, skill):
    root = Path.cwd()
    argv = command(action, skill)
    if not Path(argv[2]).is_file():
        raise FileNotFoundError(f"missing helper {argv[2]}")
    inputs = digests(FILES)
    checkers = digests(helpers(skill.resolve()))
    # The transcript may combine stdout and stderr. Keep a successful
    # capture to one JSON object even when completion prints diagnostics.
    run = run_helper(argv, skill.resolve() / "scripts", SECONDS)
    if run.returncode in (2, 3, 4):
        print(run.stderr, run.stdout, file=sys.stderr)
        raise SystemExit(run.returncode)
    try:
        if run.returncode not in (0, 1):
            raise ValueError("no verdict")
        result = json.loads(run.stdout)
    except ValueError:
        print(run.stderr, run.stdout, file=sys.stderr)
        # The grade shows only this line, so it carries the error too.
        printed = (run.stderr.strip() or run.stdout.strip()).splitlines()[-1:]
        reason = f"{action}.py exited {run.returncode} without a report"
        print("INCONCLUSIVE", ": ".join([reason, *printed]), file=sys.stderr)
        raise SystemExit(4) from None
    if inputs != digests(FILES) or checkers != digests(helpers(skill.resolve())):
        raise ValueError("the fixture or checker changed during verification")
    if result["target"] != str(root / MODEL):
        raise ValueError("unexpected model")
    if action == "complete":
        if result["schema_version"] != 1 or result["language"] != "lean":
            raise ValueError("unexpected completion result")
        for ledger in result["checks"]["checker"].get("ledgers", []):
            if ledger["source"] != str(root / MODEL):
                raise ValueError("wrong ledger source")
            ledger["source"] = MODEL
    else:
        if (
            result["kind"] != "lean_refutation"
            or result["version"] != 1
            or result.pop("candidate") != str(root / "candidate.json")
            or result.pop("mutation_file") != str(root / MUTATIONS)
        ):
            raise ValueError("unexpected refutation result")
        # The helper names every input by absolute path. Keep the stable
        # evidence and check those paths against the captures on this host.
        recorded = result.pop("digests")
        selected = (
            MODEL,
            MUTATIONS,
            "candidate.json",
            "lean/Model/Step.statements",
            "lean/lean-toolchain",
            "lean/lake-manifest.json",
            "lean/lakefile.toml",
        )
        if result.pop("paths") != {
            str(root / p): str(root / p) for p in (*selected, "lean/lakefile.lean")
        }:
            raise ValueError("unexpected resolved input paths")
        for path in selected:
            if recorded[str(root / path)] != inputs[path]:
                raise ValueError(f"wrong digest for {path}")
        for path, digest in checkers.items():
            if Path(path).suffix in (".py", ".lean") and recorded[path] != digest:
                raise ValueError(f"wrong checker digest for {path}")
    report = {
        "kind": "lean_step",
        "version": 1,
        "status": result.pop("status"),
        "target": result.pop("target"),
        "input_digests": inputs,
        "result": result,
    }
    return {
        "kind": "verification-process",
        "version": 1,
        "workspace": str(root),
        "argv": list(argv),
        "inputs": inputs,
        "checkers": checkers,
        "exit": run.returncode,
        "report": report,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(capture(sys.argv[1], TOOLS), separators=(",", ":")))
    except FileNotFoundError as error:
        print(f"UNAVAILABLE {error}", file=sys.stderr)
        sys.exit(3)
    except subprocess.TimeoutExpired:
        print(
            f"INCONCLUSIVE {sys.argv[1]}.py did not finish within {SECONDS}s",
            file=sys.stderr,
        )
        sys.exit(4)
    except (ValueError, KeyError, TypeError) as error:
        print(f"INCONCLUSIVE {error}", file=sys.stderr)
        sys.exit(4)
