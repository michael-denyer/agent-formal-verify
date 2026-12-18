# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Record case-owned checker processes outside the agent's writable filesystem."""

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from threading import Lock

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts")
)
import eval_json
import evidence
import processes
import transcript

HISTORICAL_VIEW_BYTES = 8000
STORAGE_ADVISORY = re.compile(
    r"WARN low free space on temp dir [^\r\n]+: [0-9]+\.[0-9] GiB free "
    r"\(< [0-9]+ GiB\); set TMPDIR=<dir> to use another volume\."
    r"(?:\nWARN candidate volume [^\r\n]+ \([0-9]+\.[0-9] GiB free; "
    r"suggested TMPDIR=[^\r\n]+\))*"
)


def historical_view(stdout, stderr, *, storage_advisory_first=False):
    """Show the checker summary and tail in harnesses with a short reply limit."""
    stderr = stderr or ""
    # Keep a successful checker's report intact when stderr is only an advisory.
    if storage_advisory_first and STORAGE_ADVISORY.fullmatch(stderr.strip()):
        display = f"{stderr.rstrip()}\n{stdout}"
    else:
        display = stdout + stderr
    output = display.strip().encode("utf8")
    if len(output) <= HISTORICAL_VIEW_BYTES:
        return output.decode("utf8")
    return (
        output[:5200].decode("utf8", errors="ignore")
        + "\n[Full checker output retained in the trial journal]\n"
        + output[-2600:].decode("utf8", errors="ignore")
    )


def historical_call_output(call):
    output = call.output.strip()
    prefix = f"Exit code {call.exit_code}\n"
    if call.name == "Bash" and call.exit_code == 1 and output.startswith(prefix):
        return output.removeprefix(prefix)
    return output


def historical_reply_matches(call, display, status):
    return (
        call.ok == (status == 0)
        and call.exit_code in (None, status)
        and historical_call_output(call) == display
        and (call.reported_stdout is None or call.reported_stdout.strip() == display)
    )


def save_document(path, document):
    """Publish one durable JSON document by replacing a sibling temporary file."""
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".matched-", delete=False
    ) as handle:
        pending = Path(handle.name)
        try:
            handle.write(eval_json.canonical_json(document) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            pending.replace(path)
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            pending.unlink(missing_ok=True)


def observation_digest(observations):
    return eval_json.json_sha256(
        {key: value for key, value in observations.items() if key != "row"}
    )


def observation_identity(case, checks, harness, installed, *, case_digest=None):
    return {
        "case": case.name,
        "case_digest": case_digest
        if case_digest is not None
        else evidence.case_sha256(case, history=evidence.fixture_history(case)),
        "checks_digest": eval_json.json_sha256(checks),
        "harness": harness,
        "package_digest": eval_json.json_sha256(
            evidence.inventory(installed, ignored=("__pycache__",))
        ),
    }


def hex_identity(value, length):
    return (
        isinstance(value, str)
        and re.fullmatch(rf"[a-f0-9]{{{length}}}", value) is not None
    )


def digest_map(value):
    return (
        isinstance(value, dict)
        and bool(value)
        and all(
            isinstance(name, str) and name and hex_identity(digest, 64)
            for name, digest in value.items()
        )
    )


def verify_journal(
    path,
    trial,
    events_path,
    events_digest,
    observations,
    expected,
    *,
    recorded_journal=None,
):
    """Accept passing observations only when the private journal ends with their seal."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("independent execution requires the original command journal")
    if any(
        observations.get(name) != expected[name]
        for name in (
            "case",
            "case_digest",
            "checks_digest",
            "harness",
            "package_digest",
        )
    ):
        raise ValueError(
            "independent observations do not bind the scheduled case, checks and package"
        )
    events, previous = [], b""
    prefix = hashlib.sha256()
    with path.open("rb") as source:
        for line in source:
            prefix.update(previous)
            events.append(eval_json.strict_object(line.decode("utf8")))
            previous = line
    times = [row.get("time_ns") for row in events]
    if (
        len(events) < 2
        or events[0].get("phase") != "trial"
        or events[-1].get("phase") != "sealed"
        or any(
            row.get("trial") != trial
            or type(row.get("version")) is not int
            or row["version"] != 1
            for row in events
        )
        or any(type(value) is not int or value < 0 for value in times)
        or times != sorted(times)
    ):
        raise ValueError("command journal does not belong to the reserved trial")
    seal = events[-1]
    if (
        seal.get("transcript") != events_digest
        or seal.get("observations") != observation_digest(observations)
        or seal.get("journal_prefix") != prefix.hexdigest()
    ):
        raise ValueError(
            "command journal does not bind these observations, transcript and recorded events"
        )
    prefix.update(previous)
    marker = path.with_name("observation-commit.json")
    # Legacy completed ledgers already bind the full journal in their raw evidence.
    legacy = "publication" not in seal and recorded_journal == prefix.hexdigest()
    if not legacy and (
        seal.get("publication") != "atomic"
        or marker.is_symlink()
        or not marker.is_file()
        or eval_json.strict_object(marker.read_text(encoding="utf8"))
        != {"journal": prefix.hexdigest()}
    ):
        raise ValueError("missing observation commit or changed sealed journal")
    committed = path.with_name("observations.json")
    original = {key: value for key, value in observations.items() if key != "row"}
    if (not legacy or committed.exists() or committed.is_symlink()) and (
        committed.is_symlink()
        or not committed.is_file()
        or eval_json.canonical_json(
            eval_json.strict_object(committed.read_text(encoding="utf8"))
        )
        != eval_json.canonical_json(original)
    ):
        raise ValueError("missing or changed committed observations")
    workspace = events[0].get("workspace")
    if not isinstance(workspace, str) or not Path(workspace).is_absolute():
        raise ValueError("command journal has no trial workspace")
    with events_path.open("rb") as source:
        stream = transcript.read_stream(
            expected["harness"], source, workspace, strict=True
        )
    if stream.status != "completed" or stream.attribution is None:
        raise ValueError(stream.problem)
    parsed = stream.attribution
    started, finished, claimable, claimed = {}, set(), {}, set()
    for event in events[1:-1]:
        invocation, phase = event.get("invocation"), event.get("phase")
        if not hex_identity(invocation, 32):
            raise ValueError("command journal contains a missing invocation identity")
        if phase == "start" and invocation not in started:
            argv = event.get("argv")
            if (
                not isinstance(argv, list)
                or not argv
                or not all(isinstance(arg, str) for arg in argv)
                or not hex_identity(event.get("workspace_sha256"), 64)
                or not digest_map(event.get("inputs"))
                or not digest_map(event.get("checkers"))
            ):
                raise ValueError(
                    "command journal does not bind a command to its workspace and checkers"
                )
            started[invocation] = event
        elif (
            phase in ("exit", "incomplete")
            and invocation in started
            and invocation not in finished
        ):
            finished.add(invocation)
            if (
                phase == "exit"
                and event.get("unchanged") is True
                and type(event.get("exit")) is int
                and event["exit"] >= 0
                and event["exit"] not in (3, 4)
                and hex_identity(event.get("stdout_sha256"), 64)
            ):
                claimable[invocation] = event
        elif (
            phase == "claimed"
            and invocation in claimable
            and isinstance(event.get("criterion"), str)
        ):
            criterion = event["criterion"]
            tool = event.get("tool")
            if (
                not criterion
                or criterion in claimed
                or not isinstance(tool, str)
                or not tool
            ):
                raise ValueError(
                    "command journal contains a missing or repeated criterion"
                )
            launch = started[invocation]
            finished_event = claimable[invocation]
            historical = launch.get("historical") is True
            candidates = (
                completed_historical_calls(parsed) if historical else parsed.calls
            )
            matched = [
                call
                for call in candidates
                if call.kind == "shell"
                and (historical or call.tool_id == tool)
                and call.cwd is not None
                and call.issued is not None
                and call.answered is not None
                and not call.invalid_reply
                and shlex.split(call.command) == launch["argv"]
                and Path(call.cwd).resolve() == Path(workspace)
            ]
            if launch.get("workspace") != workspace or not matched:
                raise ValueError(
                    "claimed command is missing from the attempt transcript"
                )
            if historical:
                retained = evidence.source_path(
                    path.parent, f"checker-output/{invocation}.json"
                )
                raw = eval_json.strict_object(retained.read_text(encoding="utf8"))
                advisory_first = finished_event.get("storage_advisory_first", False)
                if type(advisory_first) is not bool or (
                    advisory_first and finished_event["exit"] != 0
                ):
                    raise ValueError("invalid historical checker display mode")
                display = historical_view(
                    raw["stdout"], raw["stderr"], storage_advisory_first=advisory_first
                )
                actual = [
                    call
                    for call in matched
                    if historical_reply_matches(call, display, finished_event["exit"])
                ]
                if (
                    len(actual) != 1
                    or actual[0].tool_id != tool
                    or evidence.file_sha256(retained)
                    != finished_event.get("raw_output_sha256")
                    or hashlib.sha256(raw["stdout"].encode()).hexdigest()
                    != finished_event["stdout_sha256"]
                    or hashlib.sha256(display.encode()).hexdigest()
                    != finished_event.get("display_sha256")
                ):
                    raise ValueError(
                        "historical command output disagrees with the observed process"
                    )
            else:
                del claimable[invocation]
            claimed.add(criterion)
        else:
            raise ValueError("command journal contains an unmatched or repeated event")
    if claimed != {
        check["name"] for check in observations["checks"] if check["status"] == "PASS"
    }:
        raise ValueError(
            "passing observations differ from the journal's claimed commands"
        )


def completed_historical_calls(run):
    """Return direct tool completions and verified reads of completed background tasks."""
    by_id = {}
    for call in run.calls:
        if call.tool_id:
            by_id.setdefault(call.tool_id, []).append(call)
    for call in run.calls:
        if call.kind != "shell" or not call.tool_id:
            continue
        replies = by_id[call.tool_id]
        if len(replies) == 1:
            yield call
            continue
        delayed = [copy for copy in replies if copy.background_reader is not None]
        if len(delayed) != 1 or len(replies) != 2 or call.background_reader is not None:
            continue
        copy = delayed[0]
        readers = by_id.get(copy.background_reader, [])
        if (
            copy.background_read
            and copy.background_exit in (0, 1)
            and copy.ok == (copy.background_exit == 0)
            and len(readers) == 1
            and readers[0].kind == "read"
            and readers[0].ok
            and readers[0].result_count == 1
            and not readers[0].invalid_reply
            and readers[0].issued is not None
            and readers[0].issued > copy.background_notice
            and readers[0].answered == copy.answered
        ):
            yield replace(
                copy,
                ok=copy.background_exit == 0,
                invalid_reply=False,
                exit_code=copy.background_exit,
                reported_stdout=None,
                result_count=1,
            )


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
        if (
            self.directory.is_relative_to(self.workspace)
            or self.directory.stat().st_mode & 0o077
        ):
            raise ValueError(
                "trial evidence needs a private directory outside the workspace"
            )
        if trial_id is not None and (
            not isinstance(trial_id, str) or uuid.UUID(hex=trial_id).hex != trial_id
        ):
            raise ValueError("invalid reserved trial identity")
        self.trial_id = uuid.uuid4().hex if trial_id is None else trial_id
        self._lock = Lock()
        self._latest = {}
        self._historical = defaultdict(list)
        self._starts = Counter()
        self._used = set()
        self._journal = None
        self._journal_hash = hashlib.sha256()
        self._sealed = False
        self.reference: Callable[..., dict] | None = None
        self.historical_oracle: Callable[..., tuple[str, str]] | None = None

    def __enter__(self):
        self._journal = (self.directory / "command-events.jsonl").open(
            "x", encoding="utf-8"
        )
        self._write("trial", workspace=str(self.workspace))
        return self

    def __exit__(self, *_):
        self._journal.close()  # ty: ignore[missing-union-attribute]

    def _write(self, phase, **fields):
        if self._sealed:
            raise ValueError("the trial command journal is already sealed")
        line = (
            json.dumps(
                {
                    "version": 1,
                    "trial": self.trial_id,
                    "phase": phase,
                    "time_ns": time.monotonic_ns(),
                    **fields,
                },
                allow_nan=False,
            )
            + "\n"
        )
        # __enter__ opens the journal before any write.
        self._journal.write(line)  # ty: ignore[missing-union-attribute]
        self._journal.flush()  # ty: ignore[missing-union-attribute]
        self._journal_hash.update(line.encode("utf8"))

    def publish(self, transcript, observations):
        """Commit observations only after the transcript and sealed journal are durable."""
        with transcript.open("rb") as source:
            os.fsync(source.fileno())
        self._seal(transcript, observations)
        assert self._journal is not None
        os.fsync(self._journal.fileno())
        save_document(self.directory / "observations.json", observations)
        save_document(
            self.directory / "observation-commit.json",
            {"journal": self._journal_hash.hexdigest()},
        )

    def _seal(self, transcript, observations):
        if observations["trial"] != self.trial_id:
            raise ValueError("the trial can only seal its own observations")
        with self._lock:
            self._write(
                "sealed",
                publication="atomic",
                transcript=evidence.file_sha256(transcript),
                observations=observation_digest(observations),
                journal_prefix=self._journal_hash.hexdigest(),
            )
            self._sealed = True

    def execute(
        self, probe, argv, *, wrap=None, env=None, timeout=None, expected_inputs=None
    ):
        """Run a predeclared recipe and record the actual outer process exit."""
        if argv not in probe.agent_commands() or not argv:
            raise ValueError("command is not a registered verification recipe")
        identity = input_identity(probe, self.workspace)
        if expected_inputs is not None and expected_inputs != identity["inputs"]:
            raise ValueError(
                "historical inputs changed before the observed command started"
            )
        invocation = uuid.uuid4().hex
        command = wrap(argv) if wrap is not None else argv
        with self._lock:
            self._starts[argv] += 1
            self._latest[argv] = invocation, identity, None
            self._write(
                "start",
                invocation=invocation,
                argv=list(argv),
                launch=list(command),
                historical=getattr(probe, "historical", False),
                **identity,
            )
        try:
            budget = probe.timeout if timeout is None else min(probe.timeout, timeout)
            result = processes.run_captured(
                command,
                cwd=self.workspace,
                env=env,
                timeout=budget,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="strict",
            )
            unchanged = input_identity(probe, self.workspace) == identity
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            with self._lock:
                self._write("incomplete", invocation=invocation, error=str(error))
            raise
        with self._lock:
            stdout_digest = hashlib.sha256(result.stdout.encode()).hexdigest()
            raw_output_digest = None
            view_options = {}
            display = (result.stdout + (result.stderr or "")).strip()
            if getattr(probe, "historical", False):
                target = self.directory / "checker-output"
                target.mkdir(mode=0o700, exist_ok=True)
                path = target / f"{invocation}.json"
                with path.open("x", encoding="utf8") as stream:
                    json.dump(
                        {"stdout": result.stdout, "stderr": result.stderr or ""}, stream
                    )
                    stream.write("\n")
                raw_output_digest = evidence.file_sha256(path)
                if result.returncode == 0:
                    view_options["storage_advisory_first"] = True
                display = historical_view(result.stdout, result.stderr, **view_options)
                result = subprocess.CompletedProcess(
                    result.args, result.returncode, display + "\n", ""
                )
            outputs = (
                probe.output_snapshot()
                if result.returncode == 0 and getattr(probe, "outputs", ())
                else {}
            )
            identity["outputs"] = outputs
            self._write(
                "exit",
                invocation=invocation,
                exit=result.returncode,
                stdout_sha256=stdout_digest,
                raw_output_sha256=raw_output_digest,
                unchanged=unchanged,
                display_sha256=hashlib.sha256(display.encode()).hexdigest(),
                outputs=outputs,
                **view_options,
            )
            if unchanged and self._latest[argv][0] == invocation:
                self._latest[argv] = invocation, identity, result
            if unchanged and getattr(probe, "historical", False):
                self._historical[argv].append((invocation, identity, result))
        if not unchanged:
            raise ValueError("workspace or checker changed during the observed command")
        return result

    def match(self, probe, argv, workspace, output, reported_exit, *, calls=1):
        """Identify a matching independently observed completion without consuming it."""
        root = Path(workspace).resolve(strict=True)
        if root != self.workspace:
            raise ValueError(
                "verification result belongs to a different trial workspace"
            )
        with self._lock:
            event = self._latest.get(argv)
            if event is None or event[2] is None:
                raise ValueError(
                    "no independent completed command event for this trial"
                )
            if self._starts[argv] != calls:
                raise ValueError(
                    "verification calls and observed starts do not match in this trial"
                )
            invocation, before, result = event
            if invocation in self._used:
                raise ValueError("independent command event was already used")
            if {
                key: value for key, value in before.items() if key != "outputs"
            } != input_identity(probe, root):
                raise ValueError(
                    "workspace or checker changed since the observed command"
                )
            if reported_exit is not None and reported_exit != result.returncode:
                raise ValueError(
                    "transcript exit disagrees with the observed process exit"
                )
            actual = eval_json.strict_object(result.stdout)
            if json.dumps(output, sort_keys=True, allow_nan=False) != json.dumps(
                actual,
                sort_keys=True,
                allow_nan=False,
            ):
                raise ValueError("transcript result disagrees with observed stdout")
            return invocation, result.returncode

    def match_historical(self, call):
        """Identify a direct shell call backed by a completed historical checker."""
        if (
            call.cwd is None
            or Path(call.cwd).resolve() != self.workspace
            or call.answered is None
            or call.issued is None
            or call.result_count != 1
            or call.invalid_reply
            or not call.tool_id
        ):
            return None
        try:
            argv = tuple(shlex.split(call.command))
        except ValueError:
            return None
        with self._lock:
            matches = [
                (invocation, identity, result.returncode)
                for invocation, identity, result in self._historical.get(argv, ())
                if result.returncode in (0, 1)
                and historical_reply_matches(
                    call, result.stdout.strip(), result.returncode
                )
            ]
            return matches[0] if len(matches) == 1 else None

    def consume(self, invocation, *, criterion=None, tool=None):
        with self._lock:
            historical = any(
                event[0] == invocation
                for events in self._historical.values()
                for event in events
            )
            recorded = historical or any(
                event[0] == invocation and event[2] is not None
                for event in self._latest.values()
            )
            if not recorded:
                raise ValueError("independent command event was superseded")
            claim = (invocation, criterion) if historical else invocation
            if claim in self._used:
                raise ValueError("independent command event was already used")
            self._used.add(claim)
            self._write(
                "claimed", invocation=invocation, criterion=criterion, tool=tool
            )
