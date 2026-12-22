# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run a portable agent and its registered checks without the grader's filesystem."""

import json
import os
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

import eval_json
import evidence
import legacy_observation
import legacy_routes
import probes
import processes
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
TOOL_DIRECTORIES = (
    ("ELAN_HOME", "elan"),
    ("RUSTUP_HOME", "rustup"),
    ("KANI_HOME", "kani"),
    ("TLC_CACHE", "tlc"),
)


def tool_search_path(tools):
    return f"{tools / 'bin'}:/usr/local/bin:/usr/bin:/bin"


def tool_environment(tools):
    return {
        "PATH": tool_search_path(tools),
        **{
            variable: str(tools / relative)
            for variable, relative in TOOL_DIRECTORIES
            if (tools / relative).is_dir()
        },
    }


def java_settings(tools):
    """Return the paths outside the selected JDK that its own links point to.

    Ubuntu keeps java.security and a JDK's other settings under /etc and links to them from the JDK's folder.
    """
    launcher = shutil.which("java", path=tool_search_path(tools))
    if launcher is None:
        return set()
    home = Path(launcher).resolve().parents[1]
    # A java script has no runtime image beside it, so the folder above it is not a JDK.
    if not (home / "lib/modules").is_file():
        return set()
    targets = {
        Path(os.path.normpath(link.parent / os.readlink(link)))
        for link in home.rglob("*")
        if link.is_symlink() and link.exists()
    }
    return {path for path in targets if not path.is_relative_to(home)}


class Sandbox:
    def __init__(self, home, tools, runner_roots, frozen=()):
        binary = shutil.which("bwrap")
        if sys.platform != "linux" or binary is None:
            raise ValueError(
                "isolated evidence requires Linux and an installed Bubblewrap executable"
            )
        mounts = [Path(path) for path in SYSTEM_PATHS if Path(path).exists()]
        settings = sorted(
            path
            for path in java_settings(tools)
            if not any(path.is_relative_to(shared) for shared in (*mounts, tools))
        )
        mounts += settings
        if any(
            root.is_relative_to(path.resolve())
            for root in runner_roots
            for path in (*mounts, tools)
        ):
            raise ValueError("a sandbox mount would expose the runner or another trial")
        if any(
            path.resolve().is_relative_to(root)
            for root in runner_roots
            for path in (tools, *settings)
        ):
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
        self.empty_jail = tuple(self.prefix)
        self.prefix += ["--bind", str(home), str(home)]
        for path in (home / "plugin", *frozen):
            self.prefix += ["--ro-bind", str(path), str(path)]
        self.prefix += ["--chdir", str(home / "cwd")]

    def command(self, argv, *, socket_dir=None, share_network=True, inputs=()):
        extra = (
            ["--ro-bind", str(socket_dir), "/run/afv"] if socket_dir is not None else []
        )
        if socket_dir is not None and share_network:
            extra.append("--share-net")
        for saved, target in inputs:
            extra.extend(("--ro-bind", str(saved), str(target)))
        return [*self.prefix, *extra, "--", *argv]

    def reference(self, oracle, work, tools, deadline):
        if deadline <= time.monotonic():
            raise probes.ProbeUnavailable(
                "the independent verification exceeded the trial deadline"
            )
        source = Path(__file__).resolve().parents[2]
        trusted = (
            source / "evals/lib",
            source / "skills/formal-verify/scripts",
            Path(oracle.argv[-1]).resolve(strict=True),
            *oracle.reference_inputs,
        )
        runner = [*self.empty_jail, "--bind", str(work), str(work)]
        for directory in trusted:
            runner.extend(("--ro-bind", str(directory), str(directory)))

        def wrap(argv):
            return [*runner, "--chdir", str(work), "--", "/usr/bin/python3", *argv[1:]]

        env = {"HOME": str(work), "TMPDIR": "/tmp", **tool_environment(tools)}
        with processes.deadline_until(deadline):
            return oracle.capture(work, env=env, wrap=wrap)


class Broker(socketserver.UnixStreamServer):
    """Resolve agent requests against trusted case recipes before launching a process."""

    def __init__(
        self, socket_path, trial, recipes, wrap, env, deadline, historical_case=None
    ):
        self.trial = trial
        self.historical_case = historical_case
        self.locked = {
            name: evidence.file_sha256(evidence.source_path(trial.workspace, name))
            for name in legacy_routes.locked_inputs(historical_case or "")
        }
        allowed = [
            (argv[1:], (recipe, argv))
            for recipe in recipes
            for argv in recipe.agent_commands()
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
            or set(request) not in ({"args", "cwd"}, {"args", "cwd", "tool"})
            or not isinstance(request["args"], list)
            or any(not isinstance(arg, str) for arg in request["args"])
            or not isinstance(request["cwd"], str)
            or request.get("tool", "python3") not in ("python3", "bash", "git")
        ):
            raise ValueError("invalid verification request")
        if request["cwd"] != str(self.trial.workspace):
            return None
        tool = request.get("tool", "python3")
        arguments = tuple(request["args"])
        recipe_args = self.recipes.get(arguments) if tool == "python3" else None
        if recipe_args is not None:
            recipe, argv = recipe_args
        elif self.historical_case is not None:
            recipe = legacy_observation.identify(
                self.historical_case,
                self.trial.workspace,
                self.trial.workspace.parent / "plugin",
                tool,
                arguments,
                self.env["PATH"],
                self.locked,
            )
            if recipe is None:
                return None
            argv = recipe.argv
        else:
            return None
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        if getattr(recipe, "historical", False):
            with tempfile.TemporaryDirectory(prefix="historical-inputs-") as directory:
                expected, files = legacy_observation.stage_inputs(
                    recipe, Path(directory)
                )
                result = self.trial.execute(
                    recipe,
                    argv,
                    wrap=lambda args: self.wrap(args, inputs=files),
                    env=self.env,
                    timeout=remaining,
                    expected_inputs=expected,
                )
        else:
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
                eval_json.strict_object(data.decode("utf-8"))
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
    historical_case=None,
):
    """Keep the journal open across the agent capture and subsequent grading."""
    home, tools = (Path(path).resolve(strict=True) for path in (home, tools))
    if not tools.is_dir():
        raise ValueError("isolated tools path must be a directory")
    trial = TrialEvidence(home / "cwd", home.parent, trial_id=trial_id)
    if historical_case in legacy_routes.ROUTES:
        from legacy_replay import recheck

        controller = Path(__file__).resolve().parents[2]

        def historical_oracle(check, verified_run, inputs=None):
            return recheck(
                controller,
                tools,
                trial.workspace,
                check,
                verified_run,
                inputs,
                deadline,
            )

        trial.historical_oracle = historical_oracle
    for recipe in recipes:
        recipe.snapshot(trial.workspace)
    paths = {trial.workspace / name for recipe in recipes for name in recipe.files}
    if historical_case in legacy_routes.ROUTES:
        paths.update(
            trial.workspace / name
            for name in legacy_routes.locked_inputs(historical_case)
        )
    if (
        historical_case in legacy_routes.ROUTES
        and "baseline.py" in legacy_routes.ROUTES[historical_case].helpers
    ):
        (home / legacy_routes.BASELINE_DIRECTORY).mkdir()
        paths.add(trial.workspace / ".git")
        env["GIT_OPTIONAL_LOCKS"] = "0"
    commands = (
        ("python3", "bash", "git")
        if historical_case in legacy_routes.ROUTES
        else ("python3",)
    )
    clients = [home / ".local/bin" / name for name in commands]
    for client in clients:
        client.write_bytes(CAPTURE_CLIENT.read_bytes())
        client.chmod(0o755)
    private = (
        *[Path(path).resolve(strict=True) for path in private_roots],
        home.parent.parent,
        Path(__file__).resolve().parents[2],
    )
    sandbox = Sandbox(home, tools, private, (*sorted(paths), *clients))
    prepared_tools = tool_environment(tools)
    clean_path = prepared_tools.pop("PATH")
    env.update(HOME=str(home), TMPDIR="/tmp", **prepared_tools)
    checker_env = {**env, "PATH": clean_path}
    env["PATH"] = f"{clients[0].parent}:{clean_path}"

    def reference(oracle, work):
        return sandbox.reference(oracle, work, tools, deadline)

    trial.reference = reference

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
                historical_case if historical_case in legacy_routes.ROUTES else None,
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
