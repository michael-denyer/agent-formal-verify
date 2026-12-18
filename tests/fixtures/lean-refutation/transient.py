# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""An edit restored before completion must not replace the snapshotted mutation."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

skill = Path(sys.argv[1]).resolve()
with tempfile.TemporaryDirectory(prefix="refute-transient-") as temporary:
    work = Path(temporary).resolve()
    project = work / "project"
    shutil.copytree(
        skill / "examples/lean-template",
        project,
        ignore=shutil.ignore_patterns(".lake", "__pycache__"),
    )
    scratch = work / "scratch"
    scratch.mkdir()
    mutation = project / "Model/BoundedQueue.mutations"
    original = mutation.read_bytes()
    old = "  if s.next ≤ s.consumed + w then"
    alternate = "  if s.next < s.consumed + w + 2 then"
    assert original.count(old.encode()) == 1
    candidate = project / "candidate.json"
    candidate.write_text(
        json.dumps(
            {
                "version": 1,
                "mutation": "claim one item past the window",
                "theorem": "BoundedQueue.claim_keeps_invariant",
                "inputs": [1, [1, 0], [2, 0]],
            }
        )
    )
    env = os.environ.copy()
    env["TMPDIR"] = str(scratch)
    with subprocess.Popen(
        [
            sys.executable,
            "-B",
            skill / "scripts/refute.py",
            mutation,
            candidate,
            "--json",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:

        def wait_for(pattern):
            deadline = time.monotonic() + 60
            while not list(scratch.glob(pattern)):
                assert process.poll() is None and time.monotonic() < deadline, (
                    f"worker never produced {pattern}"
                )
                time.sleep(0.02)

        wait_for("afv-refute-*/original/Model/BoundedQueue.lean")
        mutation.write_bytes(original.replace(old.encode(), alternate.encode()))
        wait_for("afv-refute-*/BoundedQueue.lean")
        mutation.write_bytes(original)
        stdout, stderr = process.communicate(timeout=180)
        assert process.returncode == 0, (stdout, stderr)
        report = json.loads(stdout)
        assert (
            report["edit"]["new_sha256"] == hashlib.sha256(old.encode()).hexdigest()
        ), (
            "checked a transient replacement, not the supplied mutation bytes",
            report["edit"],
        )
        assert report["digests"][str(mutation)] == hashlib.sha256(original).hexdigest()
    print(
        "PASS transient mutation: checked the initial immutable edit, with matching byte digests"
    )
