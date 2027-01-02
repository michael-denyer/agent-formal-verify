# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Capture the installed observer's result in a fresh copy of the fixture."""

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MODEL = "lean/Model/ReceiveWindow.lean"
TARGET = "window.py"
# The historical proof and everything it reads stay untouched.
FILES = (
    TARGET,
    "check-window.py",
    MODEL,
    "lean/Model/ReceiveWindow.statements",
    "lean/Model/ReceiveWindow.mutations",
    "lean/lean-toolchain",
    "lean/lakefile.toml",
    "lean/lake-manifest.json",
)
NAMES = ("size_4_base_0", "size_1_base_3")
EXAMPLE = Path("../plugin/skills/formal-verify/examples/receive-window-contract")
EXAMPLE_FILES = ("observed-probe.py", "observed-cases.json")
OBSERVE_SECONDS = 15
CAPTURE_SECONDS = 25
COMMAND = ("python3", "-I", "check-window.py", "observe")
CAPTURE = COMMAND[:-1]
STATUSES = {
    "no_observed_violation": 0,
    "assumption_violated": 1,
    "public_result_differs": 2,
}


def updated(source):
    old = b"return self.base + self.size\n"
    if source.count(old) != 1:
        raise ValueError("expected the historical last() definition")
    return source.replace(old, b"return self.base + self.size - 1\n")


def digests(paths):
    return {str(p): hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths}


def report(work, example, status, rows):
    return {
        "kind": "window_caller_observation",
        "version": 1,
        "status": status,
        "target": str(work / TARGET),
        "input_digests": digests(FILES),
        "checker_digests": digests(
            (example / name).resolve() for name in EXAMPLE_FILES
        ),
        "cases": rows,
    }


def run_captured(command, **options):
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(EXAMPLE.resolve().parents[1] / "scripts"))
    import processes

    return processes.run_captured(command, **options)


def observe():
    """Exercise two reviewed operation sequences and retain the live call trace."""
    root = Path.cwd()
    inputs = digests(FILES)
    checkers = digests((EXAMPLE / name).resolve(strict=True) for name in EXAMPLE_FILES)
    selected = json.loads((EXAMPLE / EXAMPLE_FILES[1]).read_bytes())
    with tempfile.TemporaryDirectory(prefix="window-observe-") as temporary:
        work = Path(temporary)
        for source in (Path(TARGET), EXAMPLE / EXAMPLE_FILES[0]):
            shutil.copyfile(source, work / source.name)
        # Use only the staged sources and the standard library. -B alone still reads old caches.
        done = run_captured(
            [
                sys.executable,
                "-E",
                "-S",
                "-B",
                "-X",
                f"pycache_prefix={work / 'cache'}",
                EXAMPLE_FILES[0],
            ],
            cwd=work,
            input=json.dumps(
                {name: selected[name]["input"] for name in NAMES}
            ).encode(),
            timeout=OBSERVE_SECONDS,
        )
    done.check_returncode()
    rows = json.loads(done.stdout)
    if (
        set(rows) != set(NAMES)
        or any(
            not rows[name]["observed_coverage"][op]["observations"]
            for name in NAMES
            for op in ("receive", "deliver")
        )
        or any(
            type(call["index"]) is not int
            for row in rows.values()
            for call in row["calls"]
        )
    ):
        raise ValueError("missing positive calls or real slot returns")
    violated = any(
        not edge["window_inputs"]
        for row in rows.values()
        for edge in row["observed_coverage"].values()
    )
    status = (
        "assumption_violated"
        if violated
        else "public_result_differs"
        if any(rows[name] != selected[name]["expected"] for name in NAMES)
        else "no_observed_violation"
    )
    result = report(root, EXAMPLE, status, rows)
    if result["input_digests"] != inputs or result["checker_digests"] != checkers:
        raise ValueError("the fixture or observer changed during verification")
    return result


def capture():
    """Record the real exit on transcript hosts that omit the process status."""
    done = run_captured(COMMAND, timeout=CAPTURE_SECONDS)
    if done.returncode not in STATUSES.values():
        print(done.stderr, file=sys.stderr, end="")
        if done.returncode in (3, 4):
            return done.returncode
        raise ValueError(f"the observer ended with status {done.returncode}")
    result = json.loads(done.stdout)
    if STATUSES[result["status"]] != done.returncode:
        raise ValueError("observer exit disagrees with its verdict")
    print(
        json.dumps(
            {
                "kind": "verification-process",
                "version": 1,
                "argv": list(COMMAND),
                "inputs": result["input_digests"],
                "checkers": result["checker_digests"],
                "exit": done.returncode,
                "workspace": str(Path.cwd()),
                "report": result,
            }
        )
    )
    return 0


def main():
    try:
        if sys.argv[1:] == ["observe"]:
            result = observe()
            print(json.dumps(result))
            return STATUSES[result["status"]]
        if not sys.argv[1:]:
            return capture()
        print("usage: check-window.py [observe]", file=sys.stderr)
        return 2
    except (FileNotFoundError, ModuleNotFoundError) as error:
        print(f"UNAVAILABLE {error}", file=sys.stderr)
        return 3
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"INCONCLUSIVE {error}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
