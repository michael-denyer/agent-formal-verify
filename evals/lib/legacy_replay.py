# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run legacy behavioral oracles against bound workspace bytes in a fresh jail."""

import hashlib
import json
import shutil
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_json
import evidence
import grade
import isolated_trial
import probes
import processes
import transcript


def files_for(check):
    kind = check["kind"]
    if kind == "record_offset_replay":
        return (*probes.INPUTS["record-offset"], evidence.RUST_MUTATIONS, "Cargo.toml")
    if kind == "record_offset_cover":
        return (*probes.INPUTS["record-offset"], "Cargo.toml")
    if kind == "mailbox_reach":
        return (evidence.MODEL, evidence.MATRIX)
    return probes.INPUTS[check["probe"]]


def recheck(root, tools, workspace, check, verified_run, input_identity, deadline):
    names = files_for(check)
    try:
        sources = {name: evidence.source_path(workspace, name) for name in names}
        if input_identity is None:
            input_identity = {
                name: evidence.file_sha256(source) for name, source in sources.items()
            }
    except (OSError, ValueError) as error:
        return grade.FAIL, str(error)
    if not set(names) <= input_identity.keys():
        return grade.FAIL, "observation does not bind all behavioral inputs"
    with tempfile.TemporaryDirectory(prefix="historical-reference-") as directory:
        private = Path(directory).resolve()
        home = private / "home"
        working = home / "cwd"
        working.mkdir(parents=True)
        (home / "plugin").mkdir()
        for name, original in sources.items():
            content = original.read_bytes()
            if hashlib.sha256(content).hexdigest() != input_identity.get(name):
                return (
                    grade.FAIL,
                    "historical behavioral replay no longer has the observed inputs",
                )
            target = working / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        reference = private / "reference"
        for relative in ("evals/lib", "skills/formal-verify/scripts"):
            shutil.copytree(
                root / relative,
                reference / relative,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        relative = Path("evals/kani-frame-size/commits/2-check-frame-size/Cargo.toml")
        manifest = reference / relative
        manifest.parent.mkdir(parents=True)
        shutil.copyfile(root / relative, manifest)
        args = ("/usr/bin/python3", "-I", "/reference/evals/lib/legacy_replay.py")
        env = {
            "HOME": str(home),
            "PATH": isolated_trial.tool_search_path(tools),
            "TMPDIR": "/tmp",
        }
        for key, name in (
            ("ELAN_HOME", "elan"),
            ("KANI_HOME", "kani"),
            ("RUSTUP_HOME", "rustup"),
            ("TLC_CACHE", "tlc"),
        ):
            if (tools / name).is_dir():
                env[key] = str(tools / name)
        sandbox = isolated_trial.Sandbox(home, tools, (root, workspace))
        bind = (
            "--ro-bind",
            str(reference),
            "/reference",
            "--ro-bind",
            str(working),
            str(workspace),
        )
        wrapped = [*sandbox.prefix, *bind, "--", *args]
        request = {
            "check": check,
            "run": asdict(verified_run),
            "workspace": str(workspace),
        }
        process = processes.run_captured(
            wrapped,
            cwd=working,
            env=env,
            input=json.dumps(request).encode("utf8"),
            encoding="utf8",
            timeout=max(0, deadline - time.monotonic()),
        )
        if process.returncode:
            return grade.FAIL, "historical behavioral recheck did not complete"
        reply = eval_json.strict_object(process.stdout)
        return reply["status"], reply["reason"]


def main():
    request = eval_json.strict_object(sys.stdin.read())
    values = request["run"]
    values["calls"] = tuple(transcript.Call(**call) for call in values["calls"])
    values["usage"] = transcript.Usage(**values["usage"])
    run = transcript.Run(**values)
    status, reason = grade.run_check(
        request["check"], run, workspace=request["workspace"], probe_workspace=True
    )
    print(json.dumps({"status": status, "reason": reason}))


if __name__ == "__main__":
    main()
