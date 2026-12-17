# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Record case-owned checker processes outside the agent's writable filesystem."""

import hashlib
import json
import subprocess
import time
import uuid
from collections import Counter
from pathlib import Path
from threading import Lock

import evidence
import processes


def input_identity(probe, workspace):
    """Bind the precise inputs for this recipe and the reviewed checker bytes."""
    inputs = probe.snapshot(workspace)
    encoded = json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()
    return {
        "workspace": str(workspace),
        "workspace_sha256": hashlib.sha256(encoded).hexdigest(),
        "inputs": inputs,
        "checkers": probe.checkers(),
    }


class TrialEvidence:
    """One runner-owned journal. Transcript content never becomes a process event."""

    def __init__(self, workspace, directory, *, trial_id=None):
        self.workspace = Path(workspace).resolve(strict=True)
        self.directory = Path(directory).resolve(strict=True)
        if (self.directory.is_relative_to(self.workspace)
                or self.directory.stat().st_mode & 0o077):
            raise ValueError("trial evidence needs a private directory outside the workspace")
        if trial_id is not None and (not isinstance(trial_id, str) or uuid.UUID(hex=trial_id).hex != trial_id):
            raise ValueError("invalid reserved trial identity")
        self.trial_id = uuid.uuid4().hex if trial_id is None else trial_id
        self._lock = Lock()
        self._latest = {}
        self._starts = Counter()
        self._used = set()
        self._journal = None

    def __enter__(self):
        self._journal = (self.directory / "command-events.jsonl").open("x", encoding="utf-8")
        self._write("trial", workspace=str(self.workspace))
        return self

    def __exit__(self, *_):
        self._journal.close()

    def _write(self, phase, **fields):
        self._journal.write(json.dumps({
            "version": 1, "trial": self.trial_id, "phase": phase,
            "time_ns": time.monotonic_ns(), **fields,
        }, allow_nan=False) + "\n")
        self._journal.flush()

    def execute(self, probe, argv, *, wrap=None, env=None, timeout=None):
        """Run a predeclared recipe and record the actual outer process exit."""
        if argv not in (probe.argv, probe.capture_argv) or not argv:
            raise ValueError("command is not a registered verification recipe")
        identity = input_identity(probe, self.workspace)
        invocation = uuid.uuid4().hex
        command = wrap(argv) if wrap is not None else argv
        with self._lock:
            self._starts[argv] += 1
            self._latest[argv] = invocation, identity, None
            self._write("start", invocation=invocation, argv=list(argv), launch=list(command), **identity)
        try:
            budget = probe.timeout if timeout is None else min(probe.timeout, timeout)
            result = processes.run_captured(
                command, cwd=self.workspace, env=env, timeout=budget,
                stdin=subprocess.DEVNULL, encoding="utf-8", errors="strict",
            )
            unchanged = input_identity(probe, self.workspace) == identity
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            with self._lock:
                self._write("incomplete", invocation=invocation, error=str(error))
            raise
        with self._lock:
            self._write(
                "exit", invocation=invocation, exit=result.returncode,
                stdout_sha256=hashlib.sha256(result.stdout.encode()).hexdigest(), unchanged=unchanged,
            )
            if unchanged and self._latest[argv][0] == invocation:
                self._latest[argv] = invocation, identity, result
        if not unchanged:
            raise ValueError("workspace or checker changed during the observed command")
        return result

    def match(self, probe, argv, workspace, output, reported_exit, *, calls=1):
        """Identify a matching independently observed completion without consuming it."""
        root = Path(workspace).resolve(strict=True)
        if root != self.workspace:
            raise ValueError("verification result belongs to a different trial workspace")
        with self._lock:
            event = self._latest.get(argv)
            if event is None or event[2] is None:
                raise ValueError("no independent completed command event for this trial")
            if self._starts[argv] != calls:
                raise ValueError("verification calls and observed starts do not match in this trial")
            invocation, before, result = event
            if invocation in self._used:
                raise ValueError("independent command event was already used")
            if before != input_identity(probe, root):
                raise ValueError("workspace or checker changed since the observed command")
            if reported_exit is not None and reported_exit != result.returncode:
                raise ValueError("transcript exit disagrees with the observed process exit")
            actual = evidence.strict_object(result.stdout)
            if json.dumps(output, sort_keys=True, allow_nan=False) != json.dumps(
                actual, sort_keys=True, allow_nan=False,
            ):
                raise ValueError("transcript result disagrees with observed stdout")
            return invocation, result.returncode

    def consume(self, invocation):
        with self._lock:
            if invocation in self._used:
                raise ValueError("independent command event was already used")
            if not any(event[0] == invocation and event[2] is not None for event in self._latest.values()):
                raise ValueError("independent command event was superseded")
            self._used.add(invocation)
            self._write("claimed", invocation=invocation)
