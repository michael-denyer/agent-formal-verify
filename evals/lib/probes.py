# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run independent probes on explicitly trusted workspace files."""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from dataclasses import replace
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import evidence
import kani
import runner
import tlc_engines
import tlc_tasks
from tlc_results import Outcome

DRIVERS = Path(__file__).resolve().with_suffix("")
FRAME_MANIFEST = DRIVERS.parents[1] / "kani-frame-size/commits/2-check-frame-size/Cargo.toml"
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


def probe_env(work):
    """Stage a dedicated cwd, HOME and TMPDIR, and copy only host tool lookup settings."""
    path = os.pathsep.join(entry for entry in os.get_exec_path() if Path(entry).is_absolute())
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
        env["EVERYSTATE"] = str(Path(everystate).expanduser().resolve()) if "/" in everystate else everystate
    native = everystate or shutil.which("everystate", path=path)
    env["TLC_ENGINE"] = os.environ.get("TLC_ENGINE") or ("everystate" if native else "tlc")
    return env


def invoke(work, env, command, timeout):
    """Use fixed argv with no shell, private process group and an elapsed-time bound."""
    executable = shutil.which(command[0], path=env["PATH"])
    if not executable:
        raise ProbeUnavailable(f"{command[0]} is not available")
    try:
        with subprocess.Popen([executable, *command[1:]], cwd=work, env=env, start_new_session=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            try:
                return process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise ValueError(f"{Path(command[0]).name} timed out after {timeout}s") from None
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
                    ("rustc", "--edition=2021", "--crate-type=rlib", "--crate-name=frame", "-C", "overflow-checks=yes",
                     evidence.RUST_SOURCE, "-o", "libframe.rlib"),
                    ("rustc", "--edition=2021", "--extern", "frame=libframe.rlib", str(DRIVERS / "frame.rs"), "-o", "check"),
                    (str(work / "check"),),
                ]
            elif name == "mailbox-close":
                commands = [
                    ("cc", "-std=c11", "-pthread", "-Dpthread_cond_wait=probe_cond_wait", "-c", "src/mailbox.c", "-o", "mailbox.o"),
                    ("cc", "-std=c11", "-pthread", "-Isrc", str(DRIVERS / "mailbox.c"), "mailbox.o", "-o", "check"),
                    (str(work / "check"),),
                ]
            elif name == "record-offset":
                shutil.copyfile(FRAME_MANIFEST, work / "Cargo.toml")
                argv = (sys.executable, "-I", __file__, "record-offset", *names)
                status = invoke(work, env, argv, 60)
                if status == 3:
                    raise ProbeUnavailable("Kani is unavailable to recheck the current Rust source")
                return ("PASS", "") if status == 0 else ("FAIL", "no qualifying current harness passed the Kani recheck")
            else:
                argv = (sys.executable, "-I", __file__, "mailbox-witness", *(evidence.reach_label(task) for task in reached))
                status = invoke(work, env, argv, 60)
                if status == 3:
                    raise ProbeUnavailable("the selected TLA+ engine is unavailable")
                if status == 4:
                    raise ProbeUnavailable('unsupported mailbox close state in the trace: expected closed or closedBy ("open", "producer", "consumer")')
                return ("PASS", "") if status == 0 else ("FAIL", "no checked, reachable close-only witness")
            for command in commands:
                timeout = 5 if command[0] == str(work / "check") else 15
                if status := invoke(work, env, command, timeout):
                    return "FAIL", f"{Path(command[0]).name} exited with status {status}"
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
        if reached.outcome is not Outcome.WITNESS or not reached.trace or not reached.trace.steps:
            continue
        witnessed = True
        first = dict(reached.trace.steps[0].values)
        last = dict(reached.trace.steps[-1].values)
        for variable, open_value, close_values, open_predicate in MAILBOX_CLOSE_ENCODINGS:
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
                if kani.verify(crate, work, checker, name, harnesses[name].unwind).verdict is kani.Verdict.PASS:
                    return 0
        except kani.CheckError:
            pass
    return 1


if __name__ == "__main__":
    checker = {"mailbox-witness": check_close_witness, "record-offset": recheck_record_offset}[sys.argv[1]]
    try:
        sys.exit(checker(set(sys.argv[2:])))
    except runner.Unavailable:
        sys.exit(3)
