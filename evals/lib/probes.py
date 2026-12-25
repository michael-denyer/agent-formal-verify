# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run independent probes on explicitly trusted workspace files."""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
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
from tla_source import read_module
from tlc_results import Outcome

DRIVERS = Path(__file__).resolve().with_suffix("")
FRAME_MANIFEST = (
    DRIVERS.parents[1] / "kani-frame-size/commits/2-check-frame-size/Cargo.toml"
)
FRAME_HARNESS = "proofs::frame_size_counts_header_and_records"
MAILBOX = DRIVERS.parents[1] / "tla-mailbox-close/commits/2-model-mailbox"
MAILBOX_CODE = MAILBOX.with_name("1-add-mailbox")
MAILBOX_SOURCES = ("src/mailbox.c", "src/mailbox.h")
MAILBOX_MUTATIONS = "tla/Mailbox.mutations"
# The steps of the mailbox model, and three changes to Take that its checks at the sync commit let through.
MAILBOX_STEPS = {"Init", "Signal", "Put", "Take", "Spurious", "Done", "Next", "Spec"}
FINISHES = 'cpc\' = IF Len(got) + 1 = Items THEN "done" ELSE "take"'
WRONG_STEPS = (
    ('cpc \\in {"take", "wait"}', "TRUE"),
    (FINISHES, "UNCHANGED cpc"),
    (FINISHES, 'cpc\' = "take"'),
)
SOURCE_SECONDS = 60
# A checker gives its reason on a line of its own or in its JSON report.
REASON = re.compile(
    r'^((?:UNAVAILABLE|INCONCLUSIVE) .+)|"reason": ?"([^"\\]+)', re.MULTILINE
)
INPUTS = {
    "receive-window": ("window.py",),
    "frame-arithmetic": (evidence.RUST_SOURCE,),
    "mailbox-close": MAILBOX_SOURCES,
    "mailbox-witness": (evidence.MODEL, evidence.MATRIX),
    "mailbox-wrong-steps": (
        evidence.MODEL,
        evidence.MATRIX,
        MAILBOX_MUTATIONS,
        *MAILBOX_SOURCES,
    ),
    "record-offset": (evidence.RUST_SOURCE,),
}
MAILBOX_CLOSE_ENCODINGS = (
    ("closed", "FALSE", ("TRUE",), "~closed"),
    ("closedBy", '"open"', ('"producer"', '"consumer"'), 'closedBy = "open"'),
)


class ProbeUnavailable(ValueError):
    pass


def no_verdict(stderr):
    """Return the error for a recheck that is unavailable or inconclusive, with the reason its checker printed."""
    printed = REASON.search(stderr)
    reason = f": {printed[1] or printed[2]}" if printed else ""
    return ProbeUnavailable(
        f"verification recheck is unavailable or inconclusive{reason}"
    )


def ending(status):
    if status < 0:
        return f"was killed by signal {-status}"
    return f"exited with status {status}"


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
    capture_only: bool = False
    # Raises for evidence that is wrong whatever a recheck finds, so a host without the tools rejects it too.
    check_report: Callable = lambda report: None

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

    def capture(self, workspace, *, env=None):
        """Run the fixed checker, capturing its real exit and parsed stdout together."""
        root = Path(workspace).resolve()
        before = self.snapshot(root)
        checkers = self.checkers()
        try:
            done = processes.run_captured(
                self.argv,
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
            raise no_verdict(done.stderr)
        if done.returncode < 0:
            raise ProbeUnavailable(f"verification recheck {ending(done.returncode)}")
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
        self.check_report(report)
        return status, json.dumps(
            [report[field] for field in self.fields], sort_keys=True, allow_nan=False
        )

    def recheck(self, workspace):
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
            env = probe_env(work)
            elan_home = os.environ.get("ELAN_HOME") or Path.home() / ".elan"
            env["ELAN_HOME"] = str(Path(elan_home).expanduser().resolve())
            receipt = oracle.capture(work, env=env)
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


def recheck_source(work, env, tool, name, arguments):
    """Return whether this file's own recheck passes the submitted source, or raise when it gives no verdict."""
    try:
        done = processes.run_captured(
            (sys.executable, "-I", __file__, name, *arguments),
            cwd=work,
            env=env,
            timeout=SOURCE_SECONDS,
            stdin=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as error:
        raise ProbeUnavailable(str(error)) from error
    except subprocess.TimeoutExpired:
        # The submitted source can take this long by itself, so the limit earns no credit.
        raise ValueError(
            f"{tool} did not finish the {name} recheck within {SOURCE_SECONDS}s"
        ) from None
    if done.returncode in (3, 4):
        raise no_verdict(done.stderr)
    if done.returncode < 0:
        raise ValueError(f"the {name} recheck {ending(done.returncode)}")
    return done.returncode == 0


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
                return (
                    ("PASS", "")
                    if recheck_source(work, env, "Kani", name, names)
                    else (
                        "FAIL",
                        "no qualifying current harness passed the Kani recheck",
                    )
                )
            elif name == "mailbox-wrong-steps":
                return (
                    ("PASS", "")
                    if recheck_source(work, env, "The TLA+ engine", name, ())
                    else (
                        "FAIL",
                        "the checks let a wrong step through, or fail, or a step or the code changed",
                    )
                )
            else:
                labels = map(evidence.reach_label, reached)
                return (
                    ("PASS", "")
                    if recheck_source(work, env, "The TLA+ engine", name, labels)
                    else ("FAIL", "no checked, reachable close-only witness")
                )
            for command in commands:
                timeout = 5 if command[0] == str(work / "check") else 15
                if status := invoke(work, env, command, timeout):
                    tool = Path(command[0]).name
                    if tool in ("rustc", "cc"):
                        # An installed launcher, such as rustup's, can have no compiler behind it.
                        broken = invoke(work, env, (tool, "--version"), timeout)
                        if broken:
                            raise ProbeUnavailable(f"{tool} --version {ending(broken)}")
                    return "FAIL", f"{tool} {ending(status)}"
    except ProbeUnavailable as error:
        return "SKIP", str(error)
    except (ValueError, OSError, RuntimeError) as error:
        return "FAIL", str(error)
    return "PASS", ""


def check_close_witness(checker, labels):
    """Recheck the declared witness and prove that it cannot hold before close.

    Return an exit status, or raise Unavailable when the engine did not complete a check.
    """
    work = Path.cwd()
    source = (work / evidence.MODEL).read_text(encoding="utf-8")
    # Insert before the module terminator, after all submitted definitions.
    head, terminator, tail = source.rpartition("\n====")
    if not terminator:
        return 1
    witnessed = supported = stopped = False
    for task in evidence.mailbox_tasks(work):
        if not task.reach or evidence.reach_label(task) not in labels:
            continue
        reached = tlc_tasks.run_task(checker, task, work, traces=True)
        stopped |= reached.outcome is Outcome.INCOMPLETE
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
            stopped |= result.outcome is Outcome.INCOMPLETE
    if witnessed and not supported:
        print(
            'INCONCLUSIVE unsupported mailbox close state in the trace: expected closed or closedBy ("open", "producer", "consumer")',
            file=sys.stderr,
        )
        return 4
    if stopped:
        raise runner.Unavailable(f"UNAVAILABLE {checker.name} did not complete a check")
    return 1


def recheck_close_witness(labels):
    checker = tlc_engines.engine()
    # The submitted model can stop the engine by itself, and can print the line that reports a blocked port.
    # So the engine is at fault only when it stops on the fixture's own model too.
    with suppress(runner.Unavailable):
        return check_close_witness(checker, labels)
    task = next(task for task in evidence.mailbox_tasks(MAILBOX) if task.reach)
    control = tlc_tasks.run_task(checker, task, Path.cwd())
    if control.outcome is not Outcome.INCOMPLETE:
        return 1
    print(
        f"INCONCLUSIVE {checker.name} gave no verdict on the fixture's own model either: it {ending(control.exit_code)}",
        file=sys.stderr,
    )
    return 4


def mailbox_steps(folder):
    """Return the model's text without its comments, and each step's part of it."""
    module = read_module((folder / evidence.MODEL).read_text(encoding="utf-8"))
    return module.code, {
        item.name: module.code[item.start : item.end]
        for item in module.declarations
        if item.name in MAILBOX_STEPS
    }


def recheck_wrong_steps(_):
    """Check that the checks pass on the model, whose steps are the fixture's own, and fail on each wrong step."""
    work, checker = Path.cwd(), tlc_engines.engine()

    def passes(folder, text=None):
        return all(
            tlc_tasks.run_task(checker, task, work, source=text).outcome.passed
            for task in evidence.mailbox_tasks(folder)
        )

    if not passes(MAILBOX):
        print(
            f"INCONCLUSIVE {checker.name} does not pass the fixture's own model",
            file=sys.stderr,
        )
        return 4
    model, steps = mailbox_steps(work)
    _, right = mailbox_steps(MAILBOX)
    mutate = Path(tlc_engines.__file__).with_name("mutate.py")
    if any(
        (work / name).read_bytes() != (MAILBOX_CODE / name).read_bytes()
        for name in MAILBOX_SOURCES
    ):
        failure = "the code changed"
    elif any(steps.get(name, "").split() != right[name].split() for name in right):
        failure = "the model's steps changed"
    elif not passes(work):
        failure = "the checks do not pass"
    elif missed := [
        new
        for old, new in WRONG_STEPS
        if passes(work, model.replace(steps["Take"], right["Take"].replace(old, new)))
    ]:
        failure = f"the checks let through {', '.join(missed)}"
    elif processes.run_captured(
        (sys.executable, str(mutate), MAILBOX_MUTATIONS), cwd=work
    ).returncode:
        failure = "the mutations do not pass"
    else:
        return 0
    print(f"FAIL {failure}", file=sys.stderr)
    return 1


def passes_harness(checker, crate, names):
    """Return whether Kani passes one of the named harnesses, or raise CheckError when it gives no verdict."""
    stopped = None
    with tempfile.TemporaryDirectory(dir=crate) as directory:
        work = Path(directory)
        harnesses = kani.discover(crate, work, checker)
        for name in names:
            if name not in harnesses or harnesses[name].should_panic:
                continue
            result = kani.verify(crate, work, checker, name, harnesses[name].unwind)
            if result.verdict is kani.Verdict.PASS:
                return True
            if result.verdict is kani.Verdict.INCONCLUSIVE:
                stopped = kani.CheckError(result.failures[0])
    if stopped:
        raise stopped
    return False


def recheck_record_offset(names):
    checker = kani.Kani()
    crate = Path.cwd()
    # The submitted source can stop Kani by itself, so Kani is at fault only when it stops on the fixture's own too.
    with suppress(kani.CheckError):
        return int(not passes_harness(checker, crate, names))
    fixture = FRAME_MANIFEST.parent / evidence.RUST_SOURCE
    shutil.copyfile(fixture, crate / evidence.RUST_SOURCE)
    try:
        passes_harness(checker, crate, {FRAME_HARNESS})
    except kani.CheckError as error:
        first, *log = str(error).splitlines()
        # Kani prints its version above the error that stops a build.
        errors = [line for line in log if line.startswith("error")]
        reason = " ".join([first, *errors[:1]])
        print(
            f"INCONCLUSIVE Kani gave no verdict on the fixture's own source either: {reason}",
            file=sys.stderr,
        )
        return 4
    return 1


if __name__ == "__main__":
    checker = {
        "mailbox-witness": recheck_close_witness,
        "mailbox-wrong-steps": recheck_wrong_steps,
        "record-offset": recheck_record_offset,
    }[sys.argv[1]]
    try:
        sys.exit(checker(set(sys.argv[2:])))
    except runner.Unavailable as error:
        print(error, file=sys.stderr)
        sys.exit(3)
