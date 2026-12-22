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
from itertools import combinations
from pathlib import Path
from threading import Lock

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts")
)
import eval_json
import evidence
import processes
import shell
import transcript

HISTORICAL_VIEW_BYTES = 8000
HISTORICAL_OUTPUT_LIMIT = 16 * 1024 * 1024
HISTORICAL_RECEIPT = "Checker receipt {}"
STORAGE_ADVISORY = re.compile(
    r"WARN low free space on temp dir [^\r\n]+: [0-9]+\.[0-9] GiB free "
    r"\(< [0-9]+ GiB\); set TMPDIR=<dir> to use another volume\."
    r"(?:\nWARN candidate volume [^\r\n]+ \([0-9]+\.[0-9] GiB free; "
    r"suggested TMPDIR=[^\r\n]+\))*"
)
KANI_PROGRESS = re.compile(
    r"\[kani\] (?:[A-Za-z_][A-Za-z_0-9]*::)*[A-Za-z_][A-Za-z_0-9]*: [0-9]+s elapsed"
)
EXIT_ECHO = re.compile(
    r"(?P<command>[^\n]+?)[ \t]*;[ \t]*echo (?P<quote>\"?)"
    r"(?P<label>(?:[A-Za-z_]+ )*[A-Za-z_]*[=:]? ?)\$\?(?P=quote)"
)


def without_exit_echo(call):
    """Read `command; echo LABEL $?` as the command alone, with the exit status that it echoed.

    Agents add this one echo because a harness may not show them the exit status. Any other call, or a reply that
    does not end with the echoed line, comes back unchanged.
    """
    echo = EXIT_ECHO.fullmatch(call.command.strip()) if call.kind == "shell" else None
    if (
        echo is None
        or not call.ok
        or call.exit_code not in (None, 0)
        or call.invalid_reply
        or call.background_reader is not None
    ):
        return call
    line = re.compile(
        rf"(?P<output>(?:.*\n)?){re.escape(echo['label'])}(?P<exit>[0-9]{{1,3}})\s*",
        re.DOTALL,
    )
    reply = line.fullmatch(call.output)
    stdout = (
        reply if call.reported_stdout is None else line.fullmatch(call.reported_stdout)
    )
    if reply is None or stdout is None or reply["exit"] != stdout["exit"]:
        return call
    status = int(reply["exit"])
    return replace(
        call,
        command=echo["command"],
        output=reply["output"],
        reported_stdout=None if call.reported_stdout is None else stdout["output"],
        exit_code=status,
        ok=status == 0,
    )


def historical_view(
    stdout,
    stderr,
    *,
    storage_advisory_first=False,
    kani_progress_first=False,
    receipt=None,
):
    """Show the checker summary and tail in harnesses with a short reply limit."""
    stderr = stderr or ""
    diagnostics = stderr.strip()
    if kani_progress_first:
        diagnostics = "\n".join(
            line
            for line in diagnostics.split("\n")
            if not KANI_PROGRESS.fullmatch(line)
        )
    # Put known progress and storage notices before a completed checker report.
    if (storage_advisory_first and STORAGE_ADVISORY.fullmatch(diagnostics)) or (
        kani_progress_first and stderr.strip() and not diagnostics
    ):
        display = f"{stderr.rstrip()}\n{stdout}"
    else:
        display = stdout + stderr
    output = display.strip().encode("utf8")
    prefix = "" if receipt is None else HISTORICAL_RECEIPT.format(receipt) + "\n"
    if len(prefix) + len(output) <= HISTORICAL_VIEW_BYTES:
        return (prefix + output.decode("utf8")).rstrip()
    return (
        prefix
        + output[:5200].decode("utf8", errors="ignore")
        + "\n[Full checker output retained in the trial journal]\n"
        + output[-2600:].decode("utf8", errors="ignore")
    )


def historical_call_output(call, *, receipt=None):
    output = call.output.strip()
    if call.name == "Bash" and call.exit_code is not None and call.exit_code > 0:
        output = output.removeprefix(f"Exit code {call.exit_code}\n")
    if receipt is None:
        return output
    stamp = HISTORICAL_RECEIPT.format(receipt)
    return "" if output == stamp else output.removeprefix(stamp + "\n")


def historical_reply_matches(call, display, status):
    return (
        call.ok == (status == 0)
        and call.exit_code in (None, status)
        and historical_call_output(call) == display
        and (call.reported_stdout is None or call.reported_stdout.strip() == display)
    )


def historical_argv(call, workspace):
    if (
        call.kind != "shell"
        or call.cwd is None
        or Path(call.cwd).resolve() != workspace
    ):
        return None
    try:
        return tuple(shlex.split(call.command))
    except ValueError:
        return None


def historical_direct_calls(run, workspace):
    return [
        (call, argv)
        for call in run.calls
        if call.background_reader is None
        and (argv := historical_argv(call, workspace)) is not None
    ]


def valid_historical_reply(call):
    return (
        call.answered is not None
        and call.issued is not None
        and call.result_count == 1
        and not call.invalid_reply
        and bool(call.tool_id)
    )


def typed_argv(call):
    if call.kind != "shell":
        return None
    try:
        return tuple(shlex.split(shell.typed_command(call.command).command))
    except ValueError:
        return None


def only_typed(call, calls):
    """Read a foreground call as the command it typed, or return None when another call typed that command too."""
    argv = typed_argv(call)
    if (
        argv is None
        or call.background_reader is not None
        or not valid_historical_reply(call)
        or sum(typed_argv(other) == argv for other in calls) != 1
    ):
        return None
    return shell.typed_command(call.command)


def shows_only_run(call, calls, workspace, starts, display, status):
    """Whether the call typed the command that the journal saw start once, and shows that run's output and exit.

    The broker starts a registered command only from the trial workspace, so its run settles a directory that the
    reader lost. A run that failed behind tail does not match, because the call reports the exit of tail.
    """
    typed = only_typed(call, calls)
    if starts != 1 or typed is None:
        return False
    directory = typed.directory or call.cwd
    if directory and not os.path.isabs(directory):
        directory = call.cwd and os.path.join(call.cwd, directory)
    if directory and Path(directory).resolve() != workspace:
        return False
    if typed.lines is not None:
        display = "\n".join(display.split("\n")[-typed.lines :]).strip()
    return historical_reply_matches(call, display, status)


def conflicting_historical_calls(matches, *, direct=(), repeated=()):
    """Find repeated shell replies whose nonoverlapping order contradicts the broker."""
    by_command = defaultdict(list)
    for call, interval in matches:
        if interval is not None:
            by_command[tuple(shlex.split(call.command))].append((call, interval))
    conflicts = set()
    for command in repeated:
        reported = Counter(call.tool_id for call, argv in direct if argv == command)
        confirmed = Counter(call.tool_id for call, _ in by_command[command])
        if reported != confirmed:
            conflicts.update(call.tool_id for call, _ in by_command[command])
    for group in by_command.values():
        for (first, first_interval), (second, second_interval) in combinations(
            group, 2
        ):
            if (
                first.answered < second.issued
                and first_interval[1] >= second_interval[0]
                or second.answered < first.issued
                and second_interval[1] >= first_interval[0]
            ):
                conflicts.update((first.tool_id, second.tool_id))
    return conflicts


def historical_event_view(path, started, finished):
    retained = evidence.source_path(
        path.parent,
        f"checker-output/{started['invocation']}.json",
        limit=HISTORICAL_OUTPUT_LIMIT,
    )
    raw = eval_json.strict_object(
        retained.read_text(encoding="utf8"), limit=HISTORICAL_OUTPUT_LIMIT
    )
    advisory_first = finished.get("storage_advisory_first", False)
    if type(advisory_first) is not bool or (advisory_first and finished["exit"] != 0):
        raise ValueError("invalid historical checker display mode")
    progress_first = finished.get("kani_progress_first", False)
    if type(progress_first) is not bool or (progress_first and finished["exit"] != 0):
        raise ValueError("invalid historical checker progress display mode")
    has_receipt = finished.get("historical_receipt", False)
    if type(has_receipt) is not bool:
        raise ValueError("invalid historical checker receipt mode")
    display = historical_view(
        raw["stdout"],
        raw["stderr"],
        storage_advisory_first=advisory_first,
        kani_progress_first=progress_first,
        receipt=started["invocation"] if has_receipt else None,
    )
    if (
        evidence.file_sha256(retained) != finished.get("raw_output_sha256")
        or hashlib.sha256(raw["stdout"].encode()).hexdigest()
        != finished["stdout_sha256"]
        or hashlib.sha256(display.encode()).hexdigest()
        != finished.get("display_sha256")
    ):
        raise ValueError(
            "historical command output disagrees with the observed process"
        )
    return display


def historical_event_calls(calls, started, finished, display):
    argv = tuple(started["argv"])
    workspace = Path(started["workspace"]).resolve()
    return [
        call
        for call in calls
        if valid_historical_reply(call)
        and historical_argv(call, workspace) == argv
        and historical_reply_matches(call, display, finished["exit"])
    ]


def typed_event_calls(calls, events, started, finished, display):
    argv = tuple(started["argv"])
    workspace = Path(started["workspace"]).resolve()
    starts = sum(
        event.get("phase") == "start" and event.get("argv") == started["argv"]
        for event in events
    )
    return [
        call
        for call in calls
        if typed_argv(call) == argv
        and shows_only_run(call, calls, workspace, starts, display, finished["exit"])
    ]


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
    historical_calls = tuple(completed_historical_calls(parsed))
    historical_starts = Counter()
    historical_stamped = set()
    historical_events = defaultdict(list)
    claimed_historical = set()
    receipt_version = events[0].get("historical_receipts", 0)
    if type(receipt_version) is not int or receipt_version not in (0, 1):
        raise ValueError("invalid historical checker receipt version")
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
            if event.get("historical") is True:
                historical_starts[tuple(argv)] += 1
                if receipt_version == 1 and historical_starts[tuple(argv)] > 1:
                    historical_stamped.add(invocation)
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
                and hex_identity(event.get("stdout_sha256"), 64)
            ):
                if event["exit"] not in (3, 4):
                    claimable[invocation] = event
                launch = started[invocation]
                if launch.get("historical") is True:
                    if event.get("historical_receipt", False) is not (
                        invocation in historical_stamped
                    ):
                        raise ValueError("invalid historical checker receipt mode")
                    historical_events[tuple(launch["argv"])].append((launch, event))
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
            if launch.get("workspace") != workspace:
                raise ValueError(
                    "claimed command is missing from the attempt transcript"
                )
            if launch.get("historical") is True:
                if finished_event["exit"] not in (0, 1):
                    raise ValueError(
                        "a noncreditable checker exit cannot support a criterion"
                    )
                display = historical_event_view(path, launch, finished_event)
                actual = historical_event_calls(
                    historical_calls, launch, finished_event, display
                ) or typed_event_calls(
                    parsed.calls, events, launch, finished_event, display
                )
                if len(actual) != 1 or actual[0].tool_id != tool:
                    raise ValueError(
                        "historical command output disagrees with the observed process"
                    )
                claimed_historical.add(tuple(launch["argv"]))
            else:
                matched = [
                    call
                    for call in map(without_exit_echo, parsed.calls)
                    if call.kind == "shell"
                    and call.tool_id == tool
                    and call.cwd is not None
                    and call.issued is not None
                    and call.answered is not None
                    and not call.invalid_reply
                    and shlex.split(call.command) == launch["argv"]
                    and Path(call.cwd).resolve() == Path(workspace)
                ]
                if not matched:
                    raise ValueError(
                        "claimed command is missing from the attempt transcript"
                    )
                del claimable[invocation]
            claimed.add(criterion)
        else:
            raise ValueError("command journal contains an unmatched or repeated event")
    direct = historical_direct_calls(parsed, Path(workspace).resolve())
    for command, group in historical_events.items():
        if receipt_version == 0 or historical_starts[command] < 2:
            continue
        has_claim = command in claimed_historical
        matches = []
        for launch, completion in group:
            display = historical_event_view(path, launch, completion)
            # A mismatched reply can explain a failed criterion. Its raw receipt still
            # needs to verify, while reply chronology is required for positive claims.
            if has_claim:
                for call in historical_event_calls(
                    historical_calls, launch, completion, display
                ):
                    matches.append((call, (launch["time_ns"], completion["time_ns"])))
        if has_claim and conflicting_historical_calls(
            matches, direct=direct, repeated=(command,)
        ):
            raise ValueError(
                "historical checker reply order disagrees with the observed processes"
            )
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
        self._write("trial", workspace=str(self.workspace), historical_receipts=1)
        return self

    def __exit__(self, *_):
        self._journal.close()  # ty: ignore[missing-union-attribute]

    def _write(self, phase, **fields):
        if self._sealed:
            raise ValueError("the trial command journal is already sealed")
        timestamp = time.monotonic_ns()
        line = (
            json.dumps(
                {
                    "version": 1,
                    "trial": self.trial_id,
                    "phase": phase,
                    "time_ns": timestamp,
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
        return timestamp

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
            repeated = self._starts[argv] > 1
            self._latest[argv] = invocation, identity, None
            started_at = self._write(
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
                    view_options["kani_progress_first"] = True
                if repeated:
                    # Identical later replies must bind the invocation's own inputs.
                    view_options["historical_receipt"] = True
                display = historical_view(
                    result.stdout,
                    result.stderr,
                    storage_advisory_first=result.returncode == 0,
                    kani_progress_first=result.returncode == 0,
                    receipt=invocation if repeated else None,
                )
                result = subprocess.CompletedProcess(
                    result.args, result.returncode, display + "\n", ""
                )
            outputs = (
                probe.output_snapshot()
                if result.returncode == 0 and getattr(probe, "outputs", ())
                else {}
            )
            identity["outputs"] = outputs
            finished_at = self._write(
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
                identity["historical_interval"] = (started_at, finished_at)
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

    def match_historical(self, call, *, observed_exits=False, calls=()):
        """Identify a shell call backed by a completed historical checker.

        A call that is not the plain command can match only among all the calls of its run.
        """
        if not valid_historical_reply(call):
            return None
        argv = historical_argv(call, self.workspace)
        with self._lock:
            matches = [
                (invocation, identity, result.returncode)
                for invocation, identity, result in self._historical.get(argv, ())
                if (
                    result.returncode in (0, 1)
                    or observed_exits
                    and result.returncode >= 0
                )
                and historical_reply_matches(
                    call, result.stdout.strip(), result.returncode
                )
            ]
            if not matches and calls:
                argv = typed_argv(call)
                matches = [
                    (invocation, identity, result.returncode)
                    for invocation, identity, result in self._historical.get(argv, ())
                    if result.returncode in (0, 1)
                    and shows_only_run(
                        call,
                        calls,
                        self.workspace,
                        self._starts[argv],
                        result.stdout.strip(),
                        result.returncode,
                    )
                ]
            if len(matches) != 1:
                return None
            invocation, identity, status = matches[0]
            repeated = self._starts[argv] > 1
            return invocation, {**identity, "historical_repeated": repeated}, status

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
