# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run independent probes on explicitly trusted workspace files."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts")
)
import eval_json
import evidence
import kani
import processes
import runner
import tlc_engines
import tlc_tasks
from tlc_results import Outcome

DRIVERS = Path(__file__).resolve().with_suffix("")
FRAME_MANIFEST = (
    DRIVERS.parents[1] / "kani-frame-size/commits/2-check-frame-size/Cargo.toml"
)
INPUTS = {
    "receive-window": ("window.py",),
    "frame-arithmetic": (evidence.RUST_SOURCE,),
    "mailbox-close": ("src/mailbox.c", "src/mailbox.h"),
    "mailbox-witness": (evidence.MODEL, evidence.MATRIX),
    "record-offset": (evidence.RUST_SOURCE,),
}
MAILBOX_CLOSE_ENCODINGS = (
    ("closed", "FALSE", ("TRUE",), "~closed"),
    ("closedBy", '"open"', ('"producer"', '"consumer"'), 'closedBy = "open"'),
)


class ProbeUnavailable(ValueError):
    pass


@dataclass(frozen=True)
class ResultProbe:
    """A case-owned command and input set. None of these come from a transcript."""

    argv: tuple
    files: tuple
    kind: str
    statuses: dict
    target: str
    target_field: str
    fields: tuple
    oracle_argv: tuple
    capture_argv: tuple = ()
    checker_files: tuple = ()
    timeout: int = 60
    read_only: bool = False
    artifacts: tuple = ()
    reference_inputs: tuple = ()

    capture_only: bool = False

    def agent_commands(self):
        """Only commands whose output can satisfy this recipe's evidence contract."""
        direct = () if self.capture_only else (self.argv,)
        return direct + ((self.capture_argv,) if self.capture_argv else ())

    def snapshot(self, workspace):
        root = Path(workspace).resolve()
        files = {name: evidence.source_path(root, name) for name in self.files}
        if (
            len(files) != len(self.files)
            or self.target not in files
            or any(
                file.relative_to(root).as_posix() != name
                for name, file in files.items()
            )
        ):
            raise ValueError(
                "verification inputs must be unique workspace-relative paths including the target"
            )
        return {
            name: hashlib.sha256(file.read_bytes()).hexdigest()
            for name, file in files.items()
        }

    def checkers(self):
        if not self.checker_files:
            raise ValueError("verification probe must identify the checker files")
        return {
            str(Path(name).resolve(strict=True)): hashlib.sha256(
                Path(name).read_bytes()
            ).hexdigest()
            for name in self.checker_files
        }

    def capture(self, workspace, *, env=None, wrap=None):
        """Run the fixed checker, capturing its real exit and parsed stdout together."""
        root = Path(workspace).resolve()
        before = self.snapshot(root)
        checkers = self.checkers()
        try:
            command = wrap(self.argv) if wrap is not None else self.argv
            done = processes.run_captured(
                command,
                cwd=root,
                env=env,
                timeout=self.timeout,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="strict",
            )
        except subprocess.TimeoutExpired as error:
            raise ProbeUnavailable("verification recheck timed out") from error
        except FileNotFoundError as error:
            raise ProbeUnavailable(
                "verification recheck executable is unavailable"
            ) from error
        if self.snapshot(root) != before or self.checkers() != checkers:
            raise ValueError("verification inputs changed during capture")
        if done.returncode in (3, 4):
            raise ProbeUnavailable(
                "verification recheck is unavailable or inconclusive"
            )
        if not done.stdout.strip():
            raise ValueError(
                f"verification recheck returned no receipt: {done.stderr.strip()[-500:]}"
            )
        return {
            "kind": "verification-process",
            "version": 1,
            "exit": done.returncode,
            "argv": list(self.argv),
            "workspace": str(root),
            "inputs": before,
            "checkers": checkers,
            "report": eval_json.strict_object(done.stdout),
        }

    def validate_capture(self, receipt, workspace):
        expected = {
            "kind": "verification-process",
            "version": 1,
            "argv": list(self.argv),
            "workspace": str(Path(workspace).resolve()),
            "inputs": self.snapshot(workspace),
            "checkers": self.checkers(),
        }
        if (
            set(receipt) != {*expected, "exit", "report"}
            or type(receipt.get("version")) is not int
            or any(receipt.get(key) != value for key, value in expected.items())
        ):
            raise ValueError(
                "verification capture does not match the reviewed command and inputs"
            )
        return self.signature(
            receipt["report"], receipt["exit"], workspace, captured=True
        )

    def signature(self, report, exit_code, workspace, *, captured=False):
        status = evidence.verification_report(
            report, self.kind, exit_code, self.statuses
        )
        target = evidence.source_path(workspace, self.target)
        expected = self.snapshot(workspace)
        if (
            report.get(self.target_field) != str(target)
            or report.get("input_digests") != expected
        ):
            raise ValueError(
                "verification report does not match the target and current declared inputs"
            )
        checkers = report.get("checker_digests")
        if (
            not captured or checkers is not None or "checker_digests" in report
        ) and checkers != self.checkers():
            raise ValueError("verification report does not match the checker bytes")
        if any(field not in report for field in self.fields):
            raise ValueError("verification report lacks case evidence")
        return status, json.dumps(
            [report[field] for field in self.fields], sort_keys=True, allow_nan=False
        )

    def recheck(self, workspace, *, reference=None):
        """Run the case's independent reference command in a fresh root."""
        if not self.oracle_argv or self.oracle_argv == self.argv:
            raise ValueError("verification probe needs a separate reference command")
        oracle = replace(self, argv=self.oracle_argv)
        expected = self.snapshot(workspace)
        artifacts = self.artifact_snapshot(workspace)
        if expected.keys() & artifacts.keys():
            raise ValueError("verification evidence overlaps case inputs")
        with tempfile.TemporaryDirectory(prefix="verification-result-") as directory:
            work = Path(directory).resolve()
            for name in (*self.files, *self.artifacts):
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(evidence.source_path(workspace, name), path)
            if (
                self.snapshot(work) != expected
                or self.artifact_snapshot(work) != artifacts
            ):
                raise ValueError("verification inputs changed during staging")
            if reference is None:
                env = probe_env(work)
                elan_home = os.environ.get("ELAN_HOME") or Path.home() / ".elan"
                env["ELAN_HOME"] = str(Path(elan_home).expanduser().resolve())
                receipt = oracle.capture(work, env=env)
            else:
                receipt = reference(oracle, work)
            answer = oracle.validate_capture(receipt, work)
            if self.artifact_snapshot(work) != artifacts:
                raise ValueError("staged verification artifacts changed during recheck")
        if (
            self.snapshot(workspace) != expected
            or self.artifact_snapshot(workspace) != artifacts
        ):
            raise ValueError("verification inputs or artifacts changed during recheck")
        return answer

    def artifact_snapshot(self, workspace):
        root = Path(workspace).resolve()
        files = {name: evidence.source_path(root, name) for name in self.artifacts}
        if len(files) != len(self.artifacts) or any(
            file.relative_to(root).as_posix() != name for name, file in files.items()
        ):
            raise ValueError(
                "verification artifacts must be unique workspace-relative paths"
            )
        return {
            name: hashlib.sha256(file.read_bytes()).hexdigest()
            for name, file in files.items()
        }


def packaged_helpers(installed, reference, helpers, what):
    """Return the installed helpers after checking they match the evaluated package byte for byte."""

    def inventory(root, paths):
        result = {}
        for path in paths:
            if not evidence.resolves_to_itself(path) or not path.is_file():
                raise ValueError(f"{what} must be a regular file at {path}")
            result[path.relative_to(root)] = path.read_bytes()
        return result

    files = helpers(installed)
    if inventory(installed, files) != inventory(reference, helpers(reference)):
        raise ValueError(f"{what} differs from the evaluated package")
    return files


def probe_env(work):
    """Stage a dedicated cwd, HOME and TMPDIR, and copy only host tool lookup settings."""
    path = os.pathsep.join(
        entry for entry in os.get_exec_path() if Path(entry).is_absolute()
    )
    env = {"PATH": path, "HOME": str(work), "TMPDIR": str(work)}
    rustup = os.environ.get("RUSTUP_HOME") or Path.home() / ".rustup"
    kani_home = os.environ.get("KANI_HOME") or Path.home() / ".kani"
    env["RUSTUP_HOME"] = str(Path(rustup).expanduser().resolve())
    env["KANI_HOME"] = str(Path(kani_home).expanduser().resolve())
    env["TLC_CACHE"] = str(tlc_engines.Tlc.cached_jar().parent.expanduser().resolve())
    if jar := os.environ.get("TLC_JAR"):
        env["TLC_JAR"] = str(Path(jar).expanduser().resolve())
    if java := os.environ.get("JAVA"):
        env["JAVA"] = str(Path(java).expanduser().resolve()) if "/" in java else java
    if everystate := os.environ.get("EVERYSTATE"):
        env["EVERYSTATE"] = (
            str(Path(everystate).expanduser().resolve())
            if "/" in everystate
            else everystate
        )
    native = everystate or shutil.which("everystate", path=path)
    env["TLC_ENGINE"] = os.environ.get("TLC_ENGINE") or (
        "everystate" if native else "tlc"
    )
    return env


def kill_group(process):
    """Kill whatever still runs in the group that this process leads."""
    # macOS raises PermissionError when every process left in the group has exited but one is not reaped yet.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


def invoke(work, env, command, timeout):
    """Use fixed argv with no shell, private process group and an elapsed-time bound."""
    executable = shutil.which(command[0], path=env["PATH"])
    if not executable:
        raise ProbeUnavailable(f"{command[0]} is not available")
    try:
        with subprocess.Popen(
            [executable, *command[1:]],
            cwd=work,
            env=env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                return process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                kill_group(process)
                process.wait()
                raise ValueError(
                    f"{Path(command[0]).name} timed out after {timeout}s"
                ) from None
    except OSError as error:
        raise ProbeUnavailable(str(error)) from error


def probe(workspace, name, reached=(), names=()):
    try:
        with tempfile.TemporaryDirectory(prefix="afv-eval-probe-") as temporary:
            work = Path(temporary)
            env = probe_env(work)
            for relative in INPUTS[name]:
                dest = work / relative
                dest.parent.mkdir(exist_ok=True)
                shutil.copyfile(evidence.source_path(workspace, relative), dest)
            if name == "receive-window":
                commands = [(sys.executable, "-I", str(DRIVERS / "window.py"))]
            elif name == "frame-arithmetic":
                commands = [
                    (
                        "rustc",
                        "--edition=2021",
                        "--crate-type=rlib",
                        "--crate-name=frame",
                        "-C",
                        "overflow-checks=yes",
                        evidence.RUST_SOURCE,
                        "-o",
                        "libframe.rlib",
                    ),
                    (
                        "rustc",
                        "--edition=2021",
                        "--extern",
                        "frame=libframe.rlib",
                        str(DRIVERS / "frame.rs"),
                        "-o",
                        "check",
                    ),
                    (str(work / "check"),),
                ]
            elif name == "mailbox-close":
                commands = [
                    (
                        "cc",
                        "-std=c11",
                        "-pthread",
                        "-Dpthread_cond_wait=probe_cond_wait",
                        "-c",
                        "src/mailbox.c",
                        "-o",
                        "mailbox.o",
                    ),
                    (
                        "cc",
                        "-std=c11",
                        "-pthread",
                        "-Isrc",
                        str(DRIVERS / "mailbox.c"),
                        "mailbox.o",
                        "-o",
                        "check",
                    ),
                    (str(work / "check"),),
                ]
            elif name == "record-offset":
                shutil.copyfile(FRAME_MANIFEST, work / "Cargo.toml")
                argv = (sys.executable, "-I", __file__, "record-offset", *names)
                status = invoke(work, env, argv, 60)
                if status == 3:
                    raise ProbeUnavailable(
                        "Kani is unavailable to recheck the current Rust source"
                    )
                return (
                    ("PASS", "")
                    if status == 0
                    else (
                        "FAIL",
                        "no qualifying current harness passed the Kani recheck",
                    )
                )
            else:
                argv = (
                    sys.executable,
                    "-I",
                    __file__,
                    "mailbox-witness",
                    *(evidence.reach_label(task) for task in reached),
                )
                status = invoke(work, env, argv, 60)
                if status == 3:
                    raise ProbeUnavailable("the selected TLA+ engine is unavailable")
                if status == 4:
                    raise ProbeUnavailable(
                        'unsupported mailbox close state in the trace: expected closed or closedBy ("open", "producer", "consumer")'
                    )
                return (
                    ("PASS", "")
                    if status == 0
                    else ("FAIL", "no checked, reachable close-only witness")
                )
            for command in commands:
                timeout = 5 if command[0] == str(work / "check") else 15
                if status := invoke(work, env, command, timeout):
                    return (
                        "FAIL",
                        f"{Path(command[0]).name} exited with status {status}",
                    )
    except ProbeUnavailable as error:
        return "SKIP", str(error)
    except (ValueError, OSError, RuntimeError) as error:
        return "FAIL", str(error)
    return "PASS", ""


def check_close_witness(labels):
    """Recheck the declared witness and prove that it cannot hold before close."""
    try:
        checker = tlc_engines.engine()
    except runner.Unavailable:
        return 3
    work = Path.cwd()
    source = (work / evidence.MODEL).read_text(encoding="utf-8")
    # Insert before the module terminator, after all submitted definitions.
    head, terminator, tail = source.rpartition("\n====")
    if not terminator:
        return 1
    witnessed = supported = False
    for task in evidence.mailbox_tasks(work):
        if not task.reach or evidence.reach_label(task) not in labels:
            continue
        reached = tlc_tasks.run_task(checker, task, work, traces=True)
        if (
            reached.outcome is not Outcome.WITNESS
            or not reached.trace
            or not reached.trace.steps
        ):
            continue
        witnessed = True
        first = dict(reached.trace.steps[0].values)
        last = dict(reached.trace.steps[-1].values)
        for (
            variable,
            open_value,
            close_values,
            open_predicate,
        ) in MAILBOX_CLOSE_ENCODINGS:
            start, end = first.get(variable), last.get(variable)
            known = (open_value, *close_values)
            if start not in known or end not in known:
                continue
            supported = True
            if start != open_value or end not in close_values:
                continue
            guard = f"EvalWitnessWhileOpen{uuid.uuid4().hex}"
            guarded = replace(task, reach=replace(task.reach, operator=guard))
            guarded_source = f"{head}\n{guard} == {task.reach.operator} /\\ ({open_predicate}){terminator}{tail}"
            result = tlc_tasks.run_task(checker, guarded, work, source=guarded_source)
            if result.outcome is Outcome.UNREACHED:
                return 0
    return 4 if witnessed and not supported else 1


def recheck_record_offset(names):
    try:
        checker = kani.Kani()
    except runner.Unavailable:
        return 3
    crate = Path.cwd()
    with tempfile.TemporaryDirectory(dir=crate) as directory:
        work = Path(directory)
        try:
            harnesses = kani.discover(crate, work, checker)
            for name in names:
                if name not in harnesses or harnesses[name].should_panic:
                    continue
                if (
                    kani.verify(
                        crate, work, checker, name, harnesses[name].unwind
                    ).verdict
                    is kani.Verdict.PASS
                ):
                    return 0
        except kani.CheckError:
            pass
    return 1


if __name__ == "__main__":
    checker = {
        "mailbox-witness": check_close_witness,
        "record-offset": recheck_record_offset,
    }[sys.argv[1]]
    try:
        sys.exit(checker(set(sys.argv[2:])))
    except runner.Unavailable:
        sys.exit(3)
