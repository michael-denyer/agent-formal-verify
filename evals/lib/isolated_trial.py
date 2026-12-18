# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run a portable agent and its registered checks without the grader's filesystem."""

import json
import shutil
import socketserver
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Thread
from typing import cast

import evidence
from trial_evidence import TrialEvidence

SYSTEM_PATHS = (
    "/usr",
    "/bin",
    "/lib",
    "/lib64",
    "/etc/ssl",
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nsswitch.conf",
    "/etc/localtime",
)
CAPTURE_CLIENT = Path(__file__).with_name("agent_capture.py")


def tool_search_path(tools):
    return f"{tools / 'bin'}:/usr/local/bin:/usr/bin:/bin"


class Sandbox:
    def __init__(self, home, tools, runner_roots, frozen=()):
        binary = shutil.which("bwrap")
        if sys.platform != "linux" or binary is None:
            raise ValueError(
                "isolated evidence requires Linux and an installed Bubblewrap executable"
            )
        mounts = [Path(path) for path in SYSTEM_PATHS if Path(path).exists()]
        if any(
            root.is_relative_to(path.resolve())
            for root in runner_roots
            for path in (*mounts, tools)
        ):
            raise ValueError("a sandbox mount would expose the runner or another trial")
        if any(tools.is_relative_to(root) for root in runner_roots):
            raise ValueError(
                "provision the trial tools outside the runner and trial directories"
            )
        self.prefix = [
            binary,
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--cap-drop",
            "ALL",
            "--die-with-parent",
            "--new-session",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--dir",
            "/run",
        ]
        for path in (*mounts, tools):
            self.prefix += ["--ro-bind", str(path), str(path)]
        self.prefix += ["--bind", str(home), str(home)]
        for path in (home / "plugin", *frozen):
            self.prefix += ["--ro-bind", str(path), str(path)]
        self.prefix += ["--chdir", str(home / "cwd")]

    def command(self, argv, *, socket_dir=None, share_network=True):
        extra = (
            ["--ro-bind", str(socket_dir), "/run/afv"] if socket_dir is not None else []
        )
        if socket_dir is not None and share_network:
            extra.append("--share-net")
        return [*self.prefix, *extra, "--", *argv]


class Broker(socketserver.UnixStreamServer):
    """Resolve agent requests against trusted case recipes before launching a process."""

    def __init__(self, socket_path, trial, recipes, wrap, env, deadline):
        self.trial = trial
        allowed = [
            (argv[1:], (recipe, argv))
            for recipe in recipes
            for argv in (recipe.argv, recipe.capture_argv)
            if argv and argv[0] == "python3"
        ]
        self.recipes = dict(allowed)
        if len(self.recipes) != len(allowed):
            raise ValueError("verification recipes must have distinct command lines")
        self.wrap = wrap
        self.env = env
        self.deadline = deadline
        super().__init__(str(socket_path), CaptureRequest)

    def capture(self, request):
        if (
            not isinstance(request, dict)
            or set(request) != {"args", "cwd"}
            or not isinstance(request["args"], list)
            or any(not isinstance(arg, str) for arg in request["args"])
            or not isinstance(request["cwd"], str)
        ):
            raise ValueError("invalid verification request")
        if request["cwd"] != str(self.trial.workspace):
            return None
        if (recipe_args := self.recipes.get(tuple(request["args"]))) is None:
            return None
        recipe, argv = recipe_args
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        result = self.trial.execute(
            recipe, argv, wrap=self.wrap, env=self.env, timeout=remaining
        )
        return {
            "exit": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr or "",
        }


class CaptureRequest(socketserver.StreamRequestHandler):
    timeout = 10

    def handle(self):
        try:
            data = self.rfile.readline(16384)
            if not data.endswith(b"\n"):
                raise ValueError("incomplete or oversized verification request")
            result = cast(Broker, self.server).capture(
                evidence.strict_object(data.decode("utf-8"))
            )
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            result = {
                "exit": 4,
                "stdout": "",
                "stderr": f"trial verification incomplete: {error}\n",
            }
        try:
            self.wfile.write(json.dumps(result).encode() + b"\n")
        except OSError:
            # The agent may have exited while its checker was still running.
            pass


@contextmanager
def start_trial(
    home,
    tools,
    recipes,
    env,
    deadline,
    private_roots,
    *,
    agent_network=True,
    trial_id=None,
):
    """Keep the journal open across the agent capture and subsequent grading."""
    home, tools = (Path(path).resolve(strict=True) for path in (home, tools))
    if not tools.is_dir():
        raise ValueError("isolated tools path must be a directory")
    trial = TrialEvidence(home / "cwd", home.parent, trial_id=trial_id)
    for recipe in recipes:
        recipe.snapshot(trial.workspace)
    paths = {trial.workspace / name for recipe in recipes for name in recipe.files}
    client = home / ".local/bin/python3"
    client.write_bytes(CAPTURE_CLIENT.read_bytes())
    client.chmod(0o755)
    private = (
        *[Path(path).resolve(strict=True) for path in private_roots],
        home.parent.parent,
        Path(__file__).resolve().parents[2],
    )
    sandbox = Sandbox(home, tools, private, (*sorted(paths), client))
    clean_path = tool_search_path(tools)
    env.update(HOME=str(home), TMPDIR="/tmp")
    for variable, subdirectory in (
        ("ELAN_HOME", "elan"),
        ("RUSTUP_HOME", "rustup"),
        ("KANI_HOME", "kani"),
        ("TLC_CACHE", "tlc"),
    ):
        if (tools / subdirectory).is_dir():
            env[variable] = str(tools / subdirectory)
    checker_env = {**env, "PATH": clean_path}
    env["PATH"] = f"{client.parent}:{clean_path}"

    with ExitStack() as stack:
        stack.enter_context(trial)
        capability = Path(
            stack.enter_context(tempfile.TemporaryDirectory(prefix="afv-observer-"))
        )
        broker = stack.enter_context(
            Broker(
                capability / "capture.sock",
                trial,
                recipes,
                sandbox.command,
                checker_env,
                deadline,
            )
        )

        def wrap(argv):
            return sandbox.command(
                argv, socket_dir=capability, share_network=agent_network
            )

        yield capture_agent(broker, trial, wrap)


@contextmanager
def capture_agent(broker, trial, wrap):
    """Join even an in-flight request before the caller grades the open journal."""
    worker = Thread(target=broker.serve_forever, kwargs={"poll_interval": 0.05})
    worker.start()
    try:
        yield trial, wrap
    finally:
        broker.shutdown()
        worker.join()
