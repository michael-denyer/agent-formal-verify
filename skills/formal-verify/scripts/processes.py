# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run checkers so that a signal or an error stops each one and every process it started."""

from __future__ import annotations

import fcntl
import os
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from io import TextIOWrapper

_capture_deadline = ContextVar("capture_deadline", default=None)
_checker_group: ContextVar[int | None] = ContextVar("checker_group", default=None)

# While guarded starts a process, the signals that signal_cleanup catches wait here until the process can be stopped.
_deferred = None
# Bounds on one stop: how long its ps listings of the checker's descendants may take together,
# and how many it takes before signalling what it found, in case a process keeps starting others.
PS_TIMEOUT = 5
MAX_LISTINGS = 50
# How long each ps call may take that checks which of the signalled processes still run.
SURVIVOR_PS_TIMEOUT = 5
# The termination signals that signal_cleanup converts and that a stop holds back until it finishes.
HANDLED = (
    signal.SIGINT,
    signal.SIGTERM,
    *((signal.SIGHUP,) if hasattr(signal, "SIGHUP") else ()),
)
# A labelled command reports its elapsed time on stderr after this many seconds, then at this interval, as TLC runs do.
PROGRESS_DELAY = 15.0
PROGRESS_INTERVAL = 30.0


class SignalTerminated(BaseException):
    """Raised on handled termination signals so context managers and finally blocks still clean up."""

    def __init__(self, signum):
        self.signum = signum
        self.status = 128 + signum
        super().__init__(f"terminated by signal {signum}")

    def exit(self):
        """End the process by the signal itself, so a calling shell stops as it would without the cleanup."""
        with suppress(OSError):
            sys.stdout.flush()
            sys.stderr.flush()
        signal.signal(self.signum, signal.SIG_DFL)
        os.kill(os.getpid(), self.signum)
        sys.exit(self.status)


class _Output(TextIOWrapper):
    """An output stream that sends its text to the null device once nobody reads it, as after `| head`.

    It does so above the buffer. Below it, a signal could come between a write and its count, and the buffer would then
    write the same text again.
    """

    def write(self, text):
        try:
            return super().write(text)
        except BrokenPipeError:
            _redirect_to_null(self.fileno())
            return len(text)

    def flush(self):
        try:
            super().flush()
        except BrokenPipeError:
            _redirect_to_null(self.fileno())
            super().flush()


def unread(descriptor):
    """Say whether nobody reads an output descriptor any more, so that a write there fails."""
    # Linux lets an empty write succeed and answers in poll. macOS refuses the write, and its poll misses a named pipe.
    try:
        os.write(descriptor, b"")
    except OSError:
        return True
    poll = select.poll()
    poll.register(descriptor, select.POLLOUT)
    return any(events & (select.POLLERR | select.POLLHUP) for _, events in poll.poll(0))


def _redirect_to_null(descriptor):
    """Open the null device at an output descriptor, so that children have it too."""
    null = os.open(os.devnull, os.O_WRONLY)
    # os.open takes the lowest free descriptor. That is another one when stdin is closed too or this one is in use.
    if null != descriptor:
        os.dup2(null, descriptor)
        os.close(null)
    os.set_inheritable(descriptor, True)


def replace_output():
    """Replace stdout and stderr with streams that go on without a reader, so that the exit status stays the check's.

    A stream that the caller closed is None: its methods fail, and print sends text for stderr to stdout. In a command
    that Bash 5 runs, a closed stderr is instead a stream that can only be read: Bash opens its script at the free
    descriptor 2 and leaves it there.
    """
    for descriptor, name in ((1, "stdout"), (2, "stderr")):
        stream = getattr(sys, name)
        if stream is None or _read_only(stream):
            _redirect_to_null(descriptor)
        unbuffered = getattr(stream, "write_through", False)  # as with python3 -u
        output = _Output(
            os.fdopen(descriptor, "wb", 0 if unbuffered else -1, closefd=False),
            encoding=getattr(stream, "encoding", "utf-8"),
            errors="backslashreplace",
            line_buffering=getattr(stream, "line_buffering", False),
            write_through=unbuffered,
        )
        setattr(sys, name, output)


def _read_only(stream):
    return (
        isinstance(stream, TextIOWrapper)
        and fcntl.fcntl(stream, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
    )


def write_utf8(*streams, errors="surrogateescape"):
    """Make the streams write UTF-8 whatever the locale.

    A character that the locale cannot encode would end the script in a traceback, without its verdict.
    """
    for stream in streams:
        if isinstance(stream, TextIOWrapper):  # None when the caller closed it
            stream.reconfigure(encoding="utf-8", errors=errors)


@contextmanager
def signal_cleanup():
    """Convert non-ignored termination signals into SignalTerminated on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    state = {"caught": False}
    previous = {}

    def handle(signum, _frame):
        if state["caught"]:
            return
        state["caught"] = True
        if _deferred is not None:
            _deferred.append(signum)
            return
        raise SignalTerminated(signum)

    for signum in HANDLED:
        current = signal.getsignal(signum)
        if current is signal.SIG_IGN:
            continue
        previous[signum] = current
        signal.signal(signum, handle)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _listing(columns, timeout):
    """Return each process's fields for the ps columns, in one snapshot, or None when ps fails or takes too long."""
    try:
        process = subprocess.Popen(
            ["ps", "-A", "-o", columns],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None
    try:
        stdout = process.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        stdout = None
    finally:
        if process.returncode is None:
            process.kill()
            # A ps in uninterruptible sleep cannot die until its read returns, so it is left behind, not waited for.
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=1)
    if stdout is None or process.returncode:
        return None
    return [line.split() for line in stdout.splitlines()]


def _descendants(pid, timeout, *, own_session=False):
    """List descendants and any other members of the owned session, or return None when ps fails."""
    listing = _listing("pid=,ppid=", timeout)
    if listing is None:
        return None
    children = {}
    for fields in listing:
        if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
            children.setdefault(int(fields[1]), []).append(int(fields[0]))
    found, pending = [], [pid]
    while pending:
        below = children.get(pending.pop(), [])
        found += below
        pending += below
    reparented = []
    if own_session:
        known = {pid, *found}
        for siblings in children.values():
            for member in siblings:
                if member not in known and _in_session(member, pid):
                    reparented.append(member)
    return found, reparented


def _in_session(pid, session):
    with suppress(OSError):
        return os.getsid(pid) == session
    return False


def _signal_session_member(pid, session, signum):
    with suppress(OSError):
        if _in_session(pid, session):
            os.kill(pid, signum)


@contextmanager
def _block_termination_signals():
    # Save the mask before blocking: a handler that runs inside the blocking call can raise, and must leave it restored.
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, HANDLED)
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)


def stop_process(process):
    """Terminate a spawned subprocess and the processes it started, keeping them in the caller's process group.

    The termination signals that signal_cleanup handles are blocked for the whole stop, so a signal that arrives
    meanwhile is raised once every process is gone and no step of the stop is cut short.
    """
    if process.poll() is not None:
        return
    with _block_termination_signals():
        _stop(process)


class _SessionProcess(subprocess.Popen):
    """A timed capture owns a session whose leader stays unreaped until its output is drained or its group is stopped."""

    def wait(self, timeout=None):
        if timeout is None:
            return super().wait()
        deadline = time.monotonic() + timeout
        while True:
            # communicate waits only after draining the pipes. Block signals across each nonblocking reap so that
            # cleanup can distinguish a leader that still reserves the group ID from one that has been reaped.
            with _block_termination_signals():
                status = self.poll()
            if status is not None:
                return status
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(self.args, timeout)
            time.sleep(min(0.05, remaining))

    def stop(self):
        with _block_termination_signals():
            if self.returncode is None:
                _stop(self, own_session=True)


def _stop(process, *, own_session=False):
    # Freeze the tree before signalling it: a stopped process cannot start another or leave its children orphaned.
    frozen = [process.pid]
    frozen_reparented = set()
    listing_deadline = time.monotonic() + PS_TIMEOUT
    try:
        if own_session:
            # The leader may have exited while children kept the pipes open. Freeze the group without reaping it.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGSTOP)
        else:
            with suppress(ProcessLookupError):
                process.send_signal(signal.SIGSTOP)
        if process.returncode is not None:
            return
        for _ in range(MAX_LISTINGS):
            listed = _descendants(
                process.pid,
                max(0, listing_deadline - time.monotonic()),
                own_session=own_session,
            )
            if listed is None:
                sys.stderr.write(
                    "WARN ps cannot list the processes that the checker started; they may still be running\n"
                )
                break
            descendants, reparented = listed
            new = [pid for pid in descendants if pid not in frozen]
            new_reparented = set(reparented) - frozen_reparented
            if not new and not new_reparented:
                break
            frozen += new
            for pid in new:
                with suppress(OSError):
                    os.kill(pid, signal.SIGSTOP)
            frozen_reparented.update(new_reparented)
            for pid in new_reparented:
                _signal_session_member(pid, process.pid, signal.SIGSTOP)
        else:
            sys.stderr.write(
                f"WARN the checker kept starting processes through {MAX_LISTINGS} ps listings; "
                "processes it started later may still be running\n"
            )
    finally:
        # An error in the listings, such as a warning that cannot be written, must not leave the frozen tree suspended.
        # send_signal reaps a checker that exited since poll and signals nothing; its pid is then free for reuse.
        if process.returncode is not None:
            frozen.remove(process.pid)
        for signum in (signal.SIGTERM, signal.SIGCONT):
            for pid in frozen:
                with suppress(OSError):
                    os.kill(pid, signum)
        if own_session:
            # An orphan can belong to another group in the session. Recheck membership before signalling it.
            for pid in frozen_reparented:
                _signal_session_member(pid, process.pid, signal.SIGKILL)
            # The unreaped leader still reserves the session and group IDs. On macOS, a group whose members
            # have already exited can return EPERM instead of ESRCH.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
    survivors = [pid for pid in (*frozen, *frozen_reparented) if pid != process.pid]
    deadline = time.monotonic() + 2
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=2)
    while survivors and time.monotonic() < deadline:
        survivors = _running(survivors)
        if survivors:
            time.sleep(0.05)
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
        process.wait()
    # A descendant that ignores SIGTERM, as one that inherits an ignored SIGTERM does, gets SIGKILL as the checker does.
    # An orphan has had it, and another process may have its pid by now.
    survivors = [pid for pid in survivors if pid not in frozen_reparented]
    if survivors:
        for pid in _running(survivors):
            with suppress(OSError):
                os.kill(pid, signal.SIGKILL)


def _running(pids):
    """Return the pids that still run. A zombie has exited, though a parent that never reaps keeps its pid."""
    listing = _listing("pid=,stat=", SURVIVOR_PS_TIMEOUT)
    if listing is None:
        return [pid for pid in pids if _exists(pid)]
    running = {
        int(fields[0])
        for fields in listing
        if len(fields) == 2 and fields[0].isdigit() and not fields[1].startswith("Z")
    }
    return [pid for pid in pids if pid in running]


def _exists(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@contextmanager
def keep_checker_group(leader=None):
    """Keep nested checkers in the search worker's dedicated process group."""
    if leader is None:
        leader = os.getpid()
    if os.getsid(0) != leader or os.getpgrp() != leader:
        yield
        return
    token = _checker_group.set(leader)
    try:
        yield
    finally:
        _checker_group.reset(token)


def checker_group():
    """Return the process group this check's supervisor owns."""
    return _checker_group.get()


def guarded(command, body, *, own_session=False, **kwargs):
    """Start a command with Popen, return body(process), and stop the process if anything, a signal included, ends body early.

    A signal that arrives while Popen runs, which waits for the command to start, is raised only once the
    process exists. From then until body returns, every point where a signal handler can run is inside the
    try that stops the process, which a context manager's __enter__ could not guarantee.
    """
    global _deferred
    group = checker_group()
    own_session = own_session and group is None
    _deferred = deferred = []
    try:
        process = (
            _SessionProcess(command, start_new_session=True, **kwargs)
            if own_session
            else subprocess.Popen(command, **kwargs)
        )
    except BaseException:
        _deferred = None
        if not deferred:
            raise
        raise SignalTerminated(deferred[0]) from None
    try:
        _deferred = None
        if deferred:
            raise SignalTerminated(deferred[0])
        return body(process)
    except BaseException as error:
        if group is not None and isinstance(error, subprocess.TimeoutExpired):
            # The supervisor owns this group and removes the workspace. A
            # single signal also reaches nested checkers when ps is denied.
            os.killpg(group, signal.SIGKILL)
        if isinstance(process, _SessionProcess):
            process.stop()
        else:
            stop_process(process)
        raise


def report_progress(line):
    """Write a progress line if stderr is available, without changing the checker's exit status."""
    stream = sys.stderr
    if stream is None:
        return
    with suppress(OSError, ValueError):
        if isinstance(stream, TextIOWrapper):
            # Keep progress out of stderr's buffer: a failed flush there retries at shutdown and sets exit status 120.
            stream.flush()
            with open(
                stream.fileno(),
                "w",
                closefd=False,
                encoding=stream.encoding,
                errors=stream.errors,
            ) as progress:
                progress.write(line + "\n")
        else:
            print(line, file=stream, flush=True)


@contextmanager
def deadline_until(deadline):
    """Cap nested captures at the same monotonic deadline."""
    current = _capture_deadline.get()
    token = _capture_deadline.set(
        deadline if current is None else min(deadline, current)
    )
    try:
        yield
    finally:
        _capture_deadline.reset(token)


def communicate(process, label=None, *, timeout=None):
    """Capture output within the optional timeout, writing elapsed time to stderr when labelled."""
    cap = _capture_deadline.get()
    if cap is not None:
        remaining = max(0, cap - time.monotonic())
        timeout = remaining if timeout is None else min(timeout, remaining)
    if label is None or sys.stderr is None:
        return process.communicate(timeout=timeout)
    start = time.monotonic()
    deadline = start + timeout if timeout is not None else None
    next_report = start + PROGRESS_DELAY
    while True:
        now = time.monotonic()
        wait = max(0.05, next_report - now)
        if deadline is not None:
            wait = max(0, min(wait, deadline - now))
        try:
            return process.communicate(timeout=wait)
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise
            if now >= next_report:
                report_progress(f"{label}: {int(now - start)}s elapsed")
                next_report = now + PROGRESS_INTERVAL


def run_captured(
    command,
    *,
    label=None,
    timeout=None,
    input=None,
    text=True,
    stderr=subprocess.PIPE,
    **kwargs,
):
    """Capture a command's output and stop it and its descendants on interruption or timeout.

    With a label, report elapsed time on stderr. input is bytes for stdin, and text=False captures bytes. Text is read
    as UTF-8 whatever the locale, with U+FFFD for each byte that is not, unless kwargs set encoding or errors.
    """
    if text:
        kwargs = {"encoding": "utf-8", "errors": "replace"} | kwargs

    def collect(process):
        stdout, errors = communicate(process, label, timeout=timeout)
        return subprocess.CompletedProcess(command, process.returncode, stdout, errors)

    def capture(**options):
        return guarded(
            command,
            collect,
            own_session=timeout is not None,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=text,
            **options,
        )

    if input is None:
        return capture(**kwargs)
    # A progress deadline can interrupt communicate before stdin drains. Some Python
    # versions stop polling a partially written pipe on retry. Supply the complete
    # byte stream up front so every retry only needs to drain output.
    with tempfile.TemporaryFile() as stream:
        stream.write(input)
        stream.seek(0)
        return capture(stdin=stream, **kwargs)
