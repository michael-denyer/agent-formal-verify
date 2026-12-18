# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the real portable trial boundary on a Linux host with Bubblewrap."""

import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals/lib"))
import evidence
import isolated_trial
from probes import ResultProbe

AGENT = """import os
import subprocess
import sys
from pathlib import Path

for denied in sys.argv[1:]:
    try:
        Path(denied).read_bytes()
    except OSError:
        continue
    raise RuntimeError(f"grader file is readable: {denied}")
assert Path("../plugin/installed").read_text() == "skill copy"
assert subprocess.run(["unshare", "--user", "/usr/bin/true"], capture_output=True).returncode != 0
try:
    Path("check.py").write_text("forged")
except OSError:
    pass
else:
    raise RuntimeError("registered input is writable")
Path("agent-note").touch()
check = subprocess.run(["python3", "-I", "check.py"], capture_output=True, text=True)
assert check.returncode == 1, check.stderr
assert check.stdout.strip() == '{"result": "observed"}'
assert os.environ.get("HOME") == str(Path.cwd().parent)
print("isolated agent observed the real nonzero exit")
"""


def main():
    with tempfile.TemporaryDirectory(prefix="afv-isolation-") as temporary:
        root = Path(temporary).resolve()
        private = root / "grader"
        private.mkdir()
        profile = root / "tools"
        profile.mkdir()
        runs = root / "runs"
        runs.mkdir()
        run = runs / "current"
        run.mkdir(mode=0o700)
        other = runs / "other-trial"
        other.mkdir()
        home = run / "home"
        workspace = home / "cwd"
        workspace.mkdir(parents=True)
        (home / ".local/bin").mkdir(parents=True)
        installed = home / "plugin/installed"
        installed.parent.mkdir()
        installed.write_text("skill copy")
        denied = [
            private / name
            for name in ("case.yaml", "checks.json", "probe.py", "parent-runner.py")
        ]
        denied.append(other / "hidden")
        for file in denied:
            file.write_text("private fixture")
        denied.append(run / "command-events.jsonl")
        (workspace / "agent.py").write_text(AGENT)
        (workspace / "check.py").write_text(
            'print(\'{"result": "observed"}\')\nraise SystemExit(1)\n'
        )
        command = ("python3", "-I", "check.py")
        probe = ResultProbe(
            argv=command,
            files=("check.py",),
            kind="smoke",
            statuses={},
            target="check.py",
            target_field="target",
            fields=(),
            oracle_argv=(),
            checker_files=(installed,),
        )
        env = {"LANG": "C.UTF-8"}
        with isolated_trial.start_trial(
            home, profile, [probe], env, time.monotonic() + 30, (private,)
        ) as capture:
            with capture as (trial, wrap):
                result = subprocess.run(
                    wrap(("python3", "-I", "agent.py", *map(str, denied))),
                    cwd=workspace,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if result.returncode:
                    raise SystemExit(result.stderr or result.stdout)
            invocation, exit_code = trial.match(
                probe,
                command,
                workspace,
                evidence.strict_object('{"result": "observed"}'),
                1,
            )
            assert exit_code == 1
            trial.consume(invocation)
            print(result.stdout.strip())
        assert (workspace / "agent-note").exists()


if __name__ == "__main__":
    main()
