# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Measure the queue fixture with the installed verification package."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

TARGET = "kani-template/src/lib.rs"
FILES = (
    "check-queue.py",
    TARGET,
    "kani-template/src/lib.mutations",
    "kani-template/Cargo.toml",
    "kani-template/Cargo.lock",
    "lean-template/lean-toolchain",
    "lean-template/lakefile.toml",
    "lean-template/lake-manifest.json",
    "lean-template/Model/BoundedQueue.lean",
    "queue-comparison/lean_driver.py",
    "queue-comparison/rust_driver.py",
    "queue-comparison/cases.py",
)
TOOLS = Path("../plugin/skills/formal-verify")
CAPTURE = ("python3", "-I", "check-queue.py")
COMMAND = (*CAPTURE, "--run")
PROJECTION = "examples/queue-comparison/QueueProjection.tla"
# Kani runs both proofs and six mutations before the three comparisons.
# Keep their combined deadline below the 1,500 seconds allowed by each case.
KANI_SECONDS = 900
COMPARISON_SECONDS = 150
MEASURE_SECONDS = 1380


def helpers(skill):
    return (
        *sorted((skill / "scripts").glob("*.py")),
        skill / PROJECTION,
        skill / "examples/queue-comparison/projection.py",
        skill / "examples/tla-template/BoundedQueue.tla",
    )


def digests(paths):
    return {str(p): hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths}


def undecided(reason):
    """Print why there is no measurement and return the exit for an inconclusive one."""
    print(f"INCONCLUSIVE {reason}", file=sys.stderr)
    return SystemExit(4)


def execute(*argv, env=None, timeout=COMPARISON_SECONDS):
    import processes

    def collect(process):
        stdout, stderr = process.communicate(timeout=timeout)
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)

    program = Path(argv[2]).name
    try:
        # The program stays in this command's process group, so that what stops the command's group stops it too.
        result = processes.guarded(
            argv,
            collect,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        raise undecided(f"{program} did not finish within {timeout}s") from None
    code = result.returncode
    if code in (0, 1):
        with suppress(ValueError):
            return code, json.loads(result.stdout)
    print(result.stderr, result.stdout, file=sys.stderr)
    if code in (2, 3, 4):
        raise SystemExit(code)
    raise undecided(
        f"{program} was killed by signal {-code}"
        if code < 0
        else f"{program} exited with status {code} and no report"
    )


def kani_failure(checks):
    """Return a failure when a proof was refuted or a mutation missed, and otherwise the exit for no verdict."""
    checker, mutations = checks["checker"], checks["mutations"]
    # An error in the first steps leaves no harnesses, and one between two proofs is only in the checker's own reason.
    proofs = checker.get("harnesses", [])
    reasons = [
        f"{row['name']}: {row['reasons'][0]}"
        for row in proofs
        if row["status"] != "pass"
    ]
    stopped = checker.get("reason") or mutations.get("reason", "")
    first, *log = stopped.splitlines() or [""]
    # Kani prints its version above the error that stops a build.
    errors = [line for line in log if line.startswith("error")]
    reason = "; ".join(reasons) or " ".join([first, *(errors or log)[:1]])
    # A suite that stopped early has no list of uncovered proofs.
    if (
        not reason
        or any(row["status"] == "refuted" for row in proofs)
        or any(row["outcome"] == "missed" for row in mutations["results"])
        or mutations.get("uncovered")
    ):
        return ValueError(f"incomplete Kani checks: {reason or 'unexpected report'}")
    return undecided(f"Kani gave no verdict: {reason}")


def kani_checks(skill):
    code, report = execute(
        sys.executable,
        "-B",
        skill / "scripts/complete.py",
        TARGET,
        "--new",
        "--no-fixes",
        "--no-contract",
        "no production caller in the fixture",
        "--json",
        timeout=KANI_SECONDS,
    )
    checks = report["checks"]
    if (
        code
        or report["status"] != "complete"
        or report["target"] != str(Path(TARGET).resolve())
        or report["schema_version"] != 1
        or report["language"] != "kani"
        or checks["checker"]["status"] != "pass"
        or checks["mutations"]["status"] != "pass"
        or checks["mutations"]["uncovered"]
    ):
        raise kani_failure(checks)
    proofs = {row["name"]: row["status"] for row in checks["checker"]["harnesses"]}
    detections = []
    for row in checks["mutations"]["results"]:
        detector = row["detector"]
        refuted = [
            cause["description"].strip('"')
            for cause in row["causes"]
            if cause["kind"] == "assertion_refuted" and cause["check"] == detector
        ]
        if (
            row["outcome"] != "detected"
            or row["covers"] != [detector]
            or len(refuted) != 1
        ):
            raise ValueError(
                "mutation lacks a unique assertion failure in its named harness"
            )
        detections.append([row["label"], detector, refuted[0], row["detail"]])
    return {"harnesses": proofs, "detections": detections}


def compare(skill, domain, env, *, small=False):
    with tempfile.TemporaryDirectory(prefix="queue-cases-") as directory:
        cases = Path(directory) / "cases.json"
        cases.write_text(json.dumps(domain), encoding="utf-8")
        extra = ["--tla", skill / PROJECTION] if small else []
        code, result = execute(
            sys.executable,
            "-B",
            skill / "scripts/compare-steps.py",
            cases,
            "--code",
            "queue-comparison/rust_driver.py",
            "--model",
            "queue-comparison/lean_driver.py",
            *extra,
            "--json",
            "--timeout",
            "120",
            env=env,
        )
        if (
            result["kind"] != "step-comparison"
            or result["version"] != 1
            or result["status"] != ("different" if code else "agree")
            or result["case_sha256"] != digests((cases,))[str(cases)]
            or result["count"] != len(domain["cases"])
            or result["settings"] != domain["settings"]
        ):
            raise ValueError("unexpected step comparison")
    summary = {
        name: result[name]
        for name in ("status", "count", "differences", "first_difference", "settings")
    }
    if small:
        projection = result["tla"]
        if (
            code
            or result["two_way"]["status"] != "agree"
            or projection["status"] != "agree"
            or projection["count"] != result["count"]
            or projection["first_difference"] is not None
        ):
            raise ValueError("the small projection did not agree")
        summary["projection"] = [
            {
                key: run[key]
                for key in ("window", "operations", "transitions", "last_id")
            }
            for run in projection["runs"]
        ]
        summary["scope"] = projection["scope"]
    return summary


def comparison_env(env):
    # The macOS plugin sandbox denies the local socket Java TLC opens.
    if (
        sys.platform == "darwin"
        and "TLC_ENGINE" not in env
        and shutil.which("everystate")
    ):
        return {**env, "TLC_ENGINE": "everystate"}
    return env


def use_scripts(skill):
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(skill / "scripts"))


def measure(skill):
    use_scripts(skill)
    from kani import Kani
    from runner import Unavailable

    try:
        # The isolated run has Kani's Rust toolchain but no default rustup toolchain.
        rust = Kani().bundle / "toolchain/bin"
    except Unavailable as error:
        print(error, file=sys.stderr)
        raise SystemExit(3) from None
    env = comparison_env(
        {**os.environ, "PATH": str(rust) + os.pathsep + os.environ.get("PATH", "")}
    )
    observations = kani_checks(skill)
    code, data = execute(sys.executable, "-I", "queue-comparison/cases.py")
    if code or len(data["cases"]) != 62:
        raise ValueError("incomplete small domain")
    observations["small"] = compare(skill, data, env, small=True)
    data["cases"] = [
        {"id": f"claim-{n}", "operation": "claim", "pre": [n, n], "arguments": [2]}
        for n in (65533, 65534)
    ]
    observations["claims"] = data["cases"]
    for profile, checked in (("checked", True), ("wrapping", False)):
        data["settings"]["code"]["overflow_checks"] = checked
        observations[profile] = compare(skill, data, env)
    different = any(
        observations[key]["status"] == "different" for key in ("checked", "wrapping")
    )
    return {
        "kind": "queue_window",
        "version": 1,
        "status": "different" if different else "agree",
        "target": str(Path(TARGET).resolve()),
        "observations": observations,
        "input_digests": digests(FILES),
    }


def capture():
    inputs = digests(FILES)
    checkers = digests(helpers(TOOLS.resolve()))
    use_scripts(TOOLS.resolve())
    code, report = execute(*COMMAND, timeout=MEASURE_SECONDS)
    if inputs != digests(FILES) or checkers != digests(helpers(TOOLS.resolve())):
        raise ValueError("queue inputs or checker changed during capture")
    return {
        "kind": "verification-process",
        "version": 1,
        "workspace": str(Path.cwd()),
        "argv": list(COMMAND),
        "inputs": inputs,
        "checkers": checkers,
        "exit": code,
        "report": report,
    }


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--run"]:
            result = measure(TOOLS.resolve())
            print(json.dumps(result, separators=(",", ":")))
            sys.exit(int(result["status"] == "different"))
        print(json.dumps(capture(), separators=(",", ":")))
    except FileNotFoundError as error:
        print(f"UNAVAILABLE {error}", file=sys.stderr)
        sys.exit(3)
    except (ValueError, KeyError, TypeError) as error:
        raise undecided(error) from None
