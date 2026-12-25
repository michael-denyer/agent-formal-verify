# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""TLC and everystate execution, progress and search summaries."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import processes
import runner
import storage
from surface import STRING
from tla_snapshot import copy_modules
from tla_source import IDENTIFIER, read_module

# One step of TLC's coverage statistics. The whole of step tells it apart from every other: its name, the place TLC
# files it under, and the line of the expression TLC splits off when the step is not a whole definition.
TLC_COVERAGE = re.compile(
    r"<(?P<step>(?P<name>\S+) line (?P<line>\d+), col (?P<column>\d+) to line \d+, col \d+ of module (?P<module>[^ >]+)"
    r"(?: \((?P<split>\d+) \d+ \d+ \d+\))?)>: [\d,]+:(?P<generated>[\d,]+)"
)
# TLC's -tool output puts a marker with a message code and a severity before each message. The code 2772 is the
# coverage of a next-state step, apart from 2773 for the initial predicate's, and the severity 1 is an error.
TLC_NEXT_STEP = re.compile(r"^@!@!@STARTMSG 2772:\d+ @!@!@\r?\n(.*)", re.MULTILINE)
TLC_ERROR = re.compile(r"^@!@!@STARTMSG \d+:1 @!@!@\r?\n", re.MULTILINE)
# Both engines can print the success banner even when a model stops with states left to explore.
# The final stats start with the number generated, unlike periodic Progress(...) lines.
SEARCH_SUCCESS = re.compile(
    r"^Model checking completed\. No error has been found\.\r?$", re.MULTILINE
)
STATE_COUNT = r"[0-9]+(?:,[0-9]{3})*"
SEARCH_STATS = re.compile(
    rf"^{STATE_COUNT} states generated, ({STATE_COUNT}) distinct states found, "
    rf"({STATE_COUNT}) states left on queue\.\r?$",
    re.MULTILINE,
)
# What an engine says of a cfg that gives no specification, once it has accepted each invariant the cfg names.
NO_SPECIFICATION = (
    "Error: The configuration file did not specify the initial state predicate."
)
# The start of an unnamed INSTANCE statement, or of a definition such as I(y) == INSTANCE M.
STATEMENT_HEAD = re.compile(r"INSTANCE\b|[A-Za-z0-9_]+\s*(?:\([^)]*\))?\s*==")
EXISTS = re.compile(r"\\(?:E|exists)(?![A-Za-z0-9_])")
CLOSERS = {"(": ")", "[": "]", "{": "}", "<<": ">>"}
# One edge of a dot dump with action labels, whose label is the action's name and any arguments.
DOT_EDGE = re.compile(r'-?\d+ -> -?\d+ \[label="((?:[^"\\]|\\.)*)"')


DEFAULT_TIMEOUT = "60m"
PROGRESS_DELAY = 15.0
PROGRESS_INTERVAL = 30.0


def _read_progress(log_path, offset, partial):
    """Read newly written complete lines from tlc.log and return (new_offset, new_partial, latest_progress)."""
    latest = ""
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as stream:
            stream.seek(offset)
            chunk = stream.read()
            new_offset = stream.tell()
    except OSError:
        return offset, partial, ""
    if not chunk:
        return new_offset, partial, ""
    text = partial + chunk
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        new_partial = lines.pop()
    else:
        new_partial = ""
    for line in lines:
        stripped = line.strip()
        if "Progress(" in stripped:
            latest = stripped
    return new_offset, new_partial, latest


EVERYSTATE_VERSION = re.compile(r"^everystate (\d+)\.(\d+)\.(\d+)$")


@dataclass(frozen=True)
class Step:
    """One step an engine's listing splits Next into, named after the operator around it.

    module and line say where it stands. seen_as is what an exploration reports when the step fires, so steps that
    share it cannot be told apart; place then keeps them distinct. quantified marks a step that starts at an
    existential quantifier, and merged one that TLC counts together with every other step its INSTANCE brings in.
    """

    name: str
    module: str
    line: int
    seen_as: str
    place: str = ""
    quantified: bool = False
    merged: bool = False


@dataclass(frozen=True)
class Exploration:
    """How an engine run without checks ended, and what it showed about the actions.

    listed holds the Step objects of a listing. fired holds the seen_as of each step an exploration saw taken.
    """

    status: int
    log: str
    timed_out: bool
    listed: frozenset = frozenset()
    fired: frozenset = frozenset()


def _coverage(log):
    """Return the match of each step in TLC's coverage statistics."""
    return [match for match in map(TLC_COVERAGE.match, log.split("\n")) if match]


def _source_at(source, line, column):
    """Return the module's text from line and column on, or None for a module it cannot read.

    Both engines count a tab as reaching the next eighth column.
    """
    if not source.is_file():
        return None
    text = source.read_text(encoding="utf-8", errors="replace").split("\n")
    return text[line - 1].expandtabs(8)[column - 1 :] if line <= len(text) else None


def _quantified(source, line, column):
    """Whether the module at source holds an existential quantifier at line and column; False for a module it cannot read."""
    return (_source_at(source, line, column) or "").startswith(("\\E", "\\exists"))


def _index(text, column):
    """Return the index in a line of text of the column that both engines count, a tab reaching the next eighth one."""
    at = 1
    for index, char in enumerate(text):
        if at == column:
            return index
        at = (at - 1) // 8 * 8 + 9 if char == "\t" else at + 1
    return None


def _names(text):
    """Return the identifiers in TLA+ text, leaving out strings and the words of operators such as \\in."""
    return set(IDENTIFIER.findall(re.sub(r"\\[A-Za-z]+", " ", STRING.sub('""', text))))


def _bounds(source, line, column):
    """Return the bounds of the existential quantifier at line and column of the module at source, as `x \\in S`.

    None stands for a module it cannot read or whose definitions it cannot place, for a place where no quantifier
    starts or no colon outside every bracket ends its bounds, and for bounds that share a name with what the
    definition holding the quantifier writes before it. Every parameter, LET definition and bound name around the
    quantifier is written there, and a wrapper would read such a name as what the module defines under it.
    """
    if not source.is_file():
        return None
    raw = source.read_text(encoding="utf-8", errors="replace")
    try:
        module = read_module(raw)
    except ValueError:
        return None
    lines = raw.split("\n")
    if (
        module.conservative
        or line > len(lines)
        or (index := _index(lines[line - 1], column)) is None
    ):
        return None
    code = module.code
    start = (
        sum(len(text) + 1 for text in lines[: line - 1])
        + index
        - (len(raw) - len(module.source))
    )
    holder = next(
        (
            found
            for found in module.declarations
            if found.definition and found.start <= start < found.end
        ),
        None,
    )
    if holder is None or (head := EXISTS.match(code, start)) is None:
        return None
    closing = []
    at = head.end()
    while at < holder.end:
        pair = code[at : at + 2]
        if code[at] == '"':
            # TLC has already parsed the module, so every string is closed.
            at = cast(re.Match, STRING.match(code, at)).end()
        elif (opener := "<<" if pair == "<<" else code[at]) in CLOSERS:
            closing.append(CLOSERS[opener])
            at += len(opener)
        elif (closer := ">>" if pair == ">>" else code[at]) in CLOSERS.values():
            if not closing or closing.pop() != closer:
                return None
            at += len(closer)
        elif (
            code[at] == ":"
            and not closing
            and code[at - 1] != ":"
            and code[at + 1 : at + 2] not in (":", ">", "=")
        ):
            bounds = code[head.end() : at].strip()
            return (
                bounds
                if bounds and not _names(bounds) & _names(code[holder.start : start])
                else None
            )
        else:
            at += 1
    return None


def _reached(directory, module):
    """Follow EXTENDS and INSTANCE edges once per module in this snapshot."""
    reached = [module]
    for name in reached:
        source = directory / f"{name}.tla"
        if not source.is_file():
            continue
        try:
            parsed = read_module(runner.read_raw(source))
        except ValueError:
            continue
        for found in (*parsed.extends, *parsed.instances):
            if found not in reached:
                reached.append(found)
    return reached


def _defines_spec(path):
    if not path.is_file():
        return False
    try:
        parsed = read_module(runner.read_raw(path))
    except ValueError:
        return False
    return any(
        declaration.depth == 1
        and declaration.name == "Spec"
        and re.match(
            r"[ \t]*Spec\s*(?:==|≜)", parsed.code[declaration.start : declaration.end]
        )
        for declaration in parsed.declarations
    )


def _written_in(directory, module, line, column):
    """Return the module that writes a step of module's Spec at line and column, and whether a quantifier starts there.

    The step stands in module or in one that module extends or instances. Spec may only name a formula of another of
    them, so each is searched for a quantifier. Finding one in any counts, which can note a step but never pass it.
    """
    reached = _reached(directory, module)
    quantifiers = [
        name for name in reached if _quantified(directory / f"{name}.tla", line, column)
    ]
    holders = quantifiers or [
        name for name in reached if _defines_spec(directory / f"{name}.tla")
    ]
    return holders[0] if len(holders) == 1 else module, bool(quantifiers)


def _merged(directory, step):
    """Whether TLC filed the step of a coverage match away from its definition, as it does for what an INSTANCE brings in.

    TLC files all of those at the INSTANCE statement, under the name of one of them. Action is TLC's own name for a
    step that no operator surrounds, which is filed at its formula and so starts neither a definition nor a statement.
    """
    name = step["name"]
    text = _source_at(
        directory / f"{step['module']}.tla", int(step["line"]), int(step["column"])
    )
    if name == "Action":
        return bool(text and STATEMENT_HEAD.match(text))
    return (
        "!" in name
        or text is None
        or not re.match(re.escape(name) + r"(?![A-Za-z0-9_])", text)
    )


def require_task_modules(directory, expected):
    modules = [path for path in directory.iterdir() if path.suffix.lower() == ".tla"]
    actual = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in modules
        if not path.is_symlink() and path.is_file()
    }
    if actual != expected or len(actual) != len(modules):
        raise ValueError("TLA modules supplied to the engine changed")


def run_engine(checker, directory, module, cfg, expected, **options):
    if expected is not None:
        require_task_modules(directory, expected)
    result = checker.run(directory, module, cfg, **options)
    if expected is not None:
        require_task_modules(directory, expected)
        config_path = directory / "MC.cfg"
        if (
            config_path.is_symlink()
            or not config_path.is_file()
            or config_path.read_bytes() != cfg.encode("utf-8")
        ):
            raise ValueError("TLA configuration supplied to the engine changed")
    return result


class _Engine:
    """Shared timeout, worker, disk-warning and watched-run logic for TLA+ engines."""

    run: Callable[..., Any]

    name = "TLC"
    log_tag = "tlc"
    summary_suffix = ""
    label = ""
    ready_line = ""
    # The most distinct states a run may hold for the runner to explore it again for its actions, or None for any number.
    explore_limit = None

    def __init__(self, *, isolated=False):
        self._isolated = isolated
        self._process_options = {}
        if isolated:
            ambient = {
                "JAVA_TOOL_OPTIONS",
                "JDK_JAVA_OPTIONS",
                "_JAVA_OPTIONS",
                "CLASSPATH",
                "TLA_LIBRARY",
                "TLA_PATH",
            }
            self._process_options["env"] = {
                name: value for name, value in os.environ.items() if name not in ambient
            }
        timeout_raw = os.environ.get("TLC_TIMEOUT", "").strip() or DEFAULT_TIMEOUT
        self.limit, self.timeout_seconds = runner.parse_limit(
            "TLC_TIMEOUT", timeout_raw, "run time limit", "sixty minutes"
        )
        self.workers = os.environ.get("TLC_WORKERS", "").strip() or "auto"
        if self.workers != "auto" and not (
            re.fullmatch(r"[1-9][0-9]{0,9}", self.workers) and int(self.workers) < 2**31
        ):
            raise runner.Unavailable(
                f"UNAVAILABLE TLC_WORKERS={self.workers!r} is not a worker count; set auto or a whole "
                "number from 1 to 2147483647, or unset it for auto"
            )
        self._warned_disk = False
        self._state_predicates = {}

    def _executable(self, name):
        if not self._isolated:
            return name
        located = shutil.which(name)
        return (
            str(Path(located or name).absolute()) if located or os.sep in name else name
        )

    def _run_listing(
        self,
        directory,
        module,
        config,
        token,
        definitions,
        progress_label,
        options=(),
        *,
        expected_modules=None,
    ):
        """Run module through a wrapper named token whose state constraint nothing satisfies, so it explores no further than Init.

        definitions are more lines of the wrapper, which may use the operators of the TLC module under the name TLC<token>.
        """
        wrapper = f"{token}.tla"
        source = (
            f"---- MODULE {token} ----\nEXTENDS {module}\nLOCAL TLC{token} == INSTANCE TLC\n"
            # "=" needs no module, where "<" would need Naturals, which the spec may not extend. Levels start at 1.
            f'NoStates{token} == TLC{token}!TLCGet("level") = 0\n{definitions}====\n'
        ).encode()
        if expected_modules is not None:
            if wrapper in expected_modules:
                raise ValueError("TLA coverage wrapper conflicts with a checked module")
            expected_modules = {
                **expected_modules,
                wrapper: hashlib.sha256(source).hexdigest(),
            }
        (directory / wrapper).write_bytes(source)
        return run_engine(
            self,
            directory,
            token,
            f"{config}CONSTRAINT NoStates{token}\n",
            expected_modules,
            reach=True,
            workers=self.workers,
            progress_label=progress_label,
            options=options,
        )

    def quantifier_empty(
        self, step, directory, module, config, progress_label, *, expected_modules=None
    ):
        """Return whether the quantifier that a listed step starts at ranges over no value under config, or None.

        An ASSUME of a wrapper that extends module evaluates the bounds, and sees names as module's own definitions
        do. So it reads only a quantifier written in module, where no module that module reaches holds one at the same
        place, since a step of Spec could stand for either. None stands for any other quantifier, and for bounds that
        name a variable, a LOCAL definition or a bound name, which the ASSUME cannot see.
        """
        if expected_modules is not None:
            require_task_modules(directory, expected_modules)
        source, _, column = step.place.rpartition(" ")
        if source != module or not column.isdigit():
            return None
        holders = [
            name
            for name in _reached(directory, module)
            if _quantified(directory / f"{name}.tla", step.line, int(column))
        ]
        if (
            holders != [module]
            or (bounds := _bounds(directory / f"{module}.tla", step.line, int(column)))
            is None
        ):
            return None
        token = f"Bound{uuid.uuid4().hex}"
        _, log, _ = self._run_listing(
            directory,
            module,
            config,
            token,
            f'ASSUME TLC{token}!PrintT(<<"{token}", \\E {bounds} : TRUE>>)\n',
            progress_label,
            expected_modules=expected_modules,
        )
        printed = re.search(
            rf'^<<\s*"{token}",\s*(TRUE|FALSE)\s*>>$', log, re.MULTILINE
        )
        return printed[1] == "FALSE" if printed else None

    def state_predicate(self, task, name, work, *, expected_modules=None):
        """Return whether the operator name of task's module is a state predicate, or None and what the engine said instead.

        Both engines refuse a temporal formula as an invariant, so a cfg that names it as one and gives no
        specification tells the two apart without a search.
        """
        # A run can bind the name of a definition, which gives every formula that uses it another level.
        key = task.module, name, frozenset(bound for bound, _ in task.run.bindings)
        if key not in self._state_predicates:
            with run_directory(task.module, work, "level.") as directory:
                status, log, _ = run_engine(
                    self,
                    directory,
                    task.name,
                    f"{constants(task)}INVARIANT {name}\n",
                    expected_modules,
                    reach=False,
                    workers="1",
                    progress_label=f"{task.name} {name}",
                )
            errors = [line for line in log.splitlines() if line.startswith("Error:")]
            refused = f"Error: The invariant {name} is not a state predicate"
            if any(line.startswith(refused) for line in errors):
                self._state_predicates[key] = False
            # everystate 0.4.6 searches nothing and reports success where TLC and later releases miss the specification.
            elif NO_SPECIFICATION in errors or completed_search(log) is not None:
                self._state_predicates[key] = True
            else:
                return None, errors[0] if errors else f"{self.name} exited {status}"
        return self._state_predicates[key], ""

    def preflight(self):
        """Check, before setup reports the engine ready, what its version probe cannot show; nothing by default."""

    def _run_watched(self, command, log, progress_label=""):
        if not self._warned_disk:
            self._warned_disk = True
            storage.warn_runtime()
        start = time.monotonic()
        deadline = start + self.timeout_seconds

        def watch(process):
            """Wait for the checker, report its progress and stop it at the deadline; return its status and whether it timed out."""
            next_report = start + PROGRESS_DELAY
            offset, partial, latest = 0, "", ""
            while True:
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    processes.stop_process(process)
                    return process.returncode, True
                if now >= next_report:
                    offset, partial, found = _read_progress(log, offset, partial)
                    if found:
                        latest = found
                    elapsed = int(now - start)
                    prefix = (
                        f"[{self.log_tag}] {progress_label}: "
                        if progress_label
                        else f"[{self.log_tag}] "
                    )
                    body = (
                        f"{elapsed}s elapsed: {latest}"
                        if latest
                        else f"{elapsed}s elapsed"
                    )
                    processes.report_progress(f"{prefix}{body}")
                    next_report = now + PROGRESS_INTERVAL
                wait_for = min(remaining, max(0.05, next_report - time.monotonic()))
                try:
                    process.wait(timeout=wait_for)
                    return process.returncode, False
                except subprocess.TimeoutExpired:
                    continue

        with log.open("w", encoding="utf-8") as stream:
            options = (
                {**self._process_options, "cwd": log.parent} if self._isolated else {}
            )
            returncode, timed_out = processes.guarded(
                command, watch, stdout=stream, stderr=subprocess.STDOUT, **options
            )
        return returncode, runner.read_raw(log), timed_out


class Tlc(_Engine):
    """The pinned TLC, checked once. Nothing here downloads it."""

    version = "v1.7.4"
    sha256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
    release = f"https://github.com/tlaplus/tlaplus/releases/tag/{version}"

    @classmethod
    def cached_jar(cls):
        """Return the path where the pinned JAR must be saved, under TLC_CACHE."""
        return (
            Path(os.environ.get("TLC_CACHE") or Path.home() / ".cache/tla")
            / f"tla2tools-{cls.version}.jar"
        )

    def __init__(self, *, isolated=False):
        super().__init__(isolated=isolated)
        self.java = self._executable(os.environ.get("JAVA") or "java")
        try:
            # The JVM prints in the platform encoding, which need not be UTF-8.
            probe = processes.run_captured(
                [self.java, "-version"], errors="replace", **self._process_options
            )
            status = probe.returncode
            said = f"{self.java} -version exited {status}\n{probe.stdout}{probe.stderr}"
        except FileNotFoundError:
            status, said = 127, ""
        except OSError as error:
            status, said = 127, str(error)
        if status:
            raise runner.Unavailable(
                f"UNAVAILABLE {self.java} has no runtime; install a JDK and set JAVA to its java binary\n{said}".rstrip()
            )
        # A JAR the user supplies is trusted; the cached one must match the pin.
        supplied = os.environ.get("TLC_JAR")
        self.jar = supplied or str(self.cached_jar())
        if isolated:
            self.jar = str(Path(self.jar).absolute())
        if not supplied:
            self._check_pinned_jar()
        elif not Path(supplied).is_file():
            raise runner.Unavailable(
                f"UNAVAILABLE supplied TLC_JAR {supplied} does not exist"
            )
        try:
            probe = processes.run_captured(
                [self.java, "-cp", self.jar, "tlc2.TLC", "-help"],
                errors="replace",
                **self._process_options,
            )
            status, output = probe.returncode, probe.stdout + probe.stderr
        except OSError as error:
            status, output = 127, str(error)
        if status and "TLC - provides model checking" not in output:
            raise runner.Unavailable(
                f"UNAVAILABLE tlc2.TLC cannot run from {self.jar}; save a working JAR from {self.release} "
                f"or set TLC_JAR\n{output.rstrip()}"
            )
        # The TLC version in the help banner and the tla2tools release tag use different numbering.
        banner = re.search(
            r"^\s*(?:TLC - provides model checking[^\n]*? - Version |TLC2 Version )([0-9][\w.+-]*)",
            output,
            re.MULTILINE,
        )
        checker = f"TLC {banner[1]}" if banner else "TLC"
        jar_source = "custom JAR" if supplied else f"tla2tools {self.version}"
        if supplied and not banner:
            jar_source += f", version unreported, sha256 {self._jar_digest()}"
        self.label = f"{checker} ({jar_source})"
        self.ready_line = f"READY TLC {self.jar}"

    def _jar_digest(self):
        try:
            return hashlib.sha256(Path(self.jar).read_bytes()).hexdigest()
        except OSError as error:
            raise runner.Unavailable(
                f"UNAVAILABLE cannot read {self.jar}; check its permissions"
            ) from error

    def _check_pinned_jar(self):
        if not Path(self.jar).is_file():
            raise runner.Unavailable(
                f"UNAVAILABLE {self.jar} is missing; save tla2tools.jar from {self.release} there, or set TLC_JAR"
            )
        got = self._jar_digest()
        if got != self.sha256:
            raise runner.Unavailable(
                f"UNAVAILABLE {self.jar} has sha256 {got}, want {self.sha256}"
            )

    def preflight(self):
        """Check a one-state model, which Java and TLC can fail even when their version and help commands work."""
        with tempfile.TemporaryDirectory(dir=storage.ensure_temp_root()) as work:
            directory = Path(work)
            (directory / "Preflight.tla").write_text(
                "---- MODULE Preflight ----\nVARIABLE x\nInit == x = 0\nNext == UNCHANGED x\n====\n",
                encoding="utf-8",
            )
            # Setup reports free space after this, so the run's own low-space warning would repeat it.
            self._warned_disk = True
            status, log, timed_out = self.run(
                directory,
                "Preflight",
                "INIT Init\nNEXT Next\n",
                reach=False,
                workers="1",
            )
        if timed_out:
            raise runner.Unavailable(
                f"UNAVAILABLE TLC did not finish a one-state model within {self.limit}; set TLC_TIMEOUT to change the limit"
            )
        if status or completed_search(log) is None:
            raise runner.Unavailable(
                f"UNAVAILABLE TLC did not complete a one-state model with {self.java} and {self.jar}\n"
                + (log.rstrip() or f"TLC exited {status}")
            )

    def list_actions(
        self, directory, module, config, progress_label, *, expected_modules=None
    ):
        """List module's next-state steps under config, which holds no checks. TLC lists no step quantified over an empty set.

        Only -tool output tells them from the conjuncts of the initial predicate, which TLC counts one by one.
        """
        status, log, timed_out = self._run_listing(
            directory,
            module,
            config,
            f"Actions{uuid.uuid4().hex}",
            "",
            progress_label,
            options=("-tool", "-coverage", "1"),
            expected_modules=expected_modules,
        )
        log = TLC_ERROR.sub("Error: ", log)
        listed = frozenset(
            Step(
                step["name"],
                step["module"],
                int(step["split"] or step["line"]),
                seen_as=step["step"],
                merged=_merged(directory, step),
            )
            for step in _coverage("\n".join(TLC_NEXT_STEP.findall(log)))
        )
        return Exploration(status, log, timed_out, listed=listed)

    def fired_actions(
        self, directory, module, config, progress_label, *, expected_modules=None
    ):
        """Explore module's states under config, which holds no checks, and return the steps that fired."""
        status, log, timed_out = run_engine(
            self,
            directory,
            module,
            config,
            expected_modules,
            reach=True,
            workers=self.workers,
            progress_label=progress_label,
            options=("-coverage", "1"),
        )
        fired = frozenset(
            step["step"] for step in _coverage(log) if step["generated"].strip("0,")
        )
        return Exploration(status, log, timed_out, fired=fired)

    def run(
        self,
        directory,
        module,
        config,
        reach,
        workers=None,
        progress_label="",
        options=(),
    ):
        """Run TLC on module in directory with config; return (exit_status, log, timed_out)."""
        log = directory / "tlc.log"
        (directory / "MC.cfg").write_text(config, encoding="utf-8")
        chosen_workers = (
            workers if workers is not None else ("1" if reach else self.workers)
        )
        # TLC unpacks its standard modules into java.io.tmpdir and deletes them on exit, so concurrent runs must not share it.
        java_tmp = directory / "java"
        java_tmp.mkdir(exist_ok=True)
        command = [
            self.java,
            "-XX:+UseParallelGC",
            f"-Djava.io.tmpdir={java_tmp}",
            "-cp",
            self.jar,
            "tlc2.TLC",
            "-workers",
            chosen_workers,
            *(["-deadlock"] if reach else []),
            "-cleanup",
            "-metadir",
            str(directory / "states"),
            *options,
            "-config",
            str(directory / "MC.cfg"),
            str(directory / f"{module}.tla"),
        ]
        status, output, timed_out = self._run_watched(command, log, progress_label)
        # TLC's fingerprint set is an RMI object, so every run exports it on a local port, even on one machine.
        if "java.rmi.server.ExportException: Listen failed on port" in output:
            raise runner.Unavailable(
                "UNAVAILABLE TLC could not listen on a local port (java.rmi.server.ExportException), which it needs even on one machine; "
                "run the check where processes may listen on localhost, such as outside a sandbox that denies network binding, "
                "or with TLC_ENGINE=everystate, which opens no port"
            )
        return status, output, timed_out


class Everystate(_Engine):
    """The native everystate engine, checked once. Nothing here downloads it."""

    name = "everystate"
    log_tag = "everystate"
    # everystate builds a dump in memory: at 458,000 distinct states it took 2 GB and 24 times the run's own time.
    explore_limit = 500_000
    min_version = (0, 4, 6)
    min_version_text = "0.4.6"
    release = "https://github.com/mattzcarey/everystate/releases/tag/v0.4.6"
    remedy = (
        f"install everystate {min_version_text} or later from {release} "
        "(or with Homebrew, Cargo or npm) and set EVERYSTATE if it is not on PATH"
    )

    def __init__(self, *, isolated=False):
        super().__init__(isolated=isolated)
        self.binary = self._executable(
            os.environ.get("EVERYSTATE", "").strip() or "everystate"
        )
        try:
            probe = processes.run_captured(
                [self.binary, "--version"], errors="replace", **self._process_options
            )
            status, stdout, stderr = probe.returncode, probe.stdout, probe.stderr
        except OSError as error:
            raise runner.Unavailable(
                f"UNAVAILABLE {self.binary} cannot run: {error}; {self.remedy}"
            ) from error
        output = (stdout + stderr).strip()
        if status:
            detail = f"\n{output}" if output else ""
            raise runner.Unavailable(
                f"UNAVAILABLE {self.binary} --version failed (exit {status}); {self.remedy}{detail}"
            )
        first_line = next(
            (line.strip() for line in stdout.splitlines() if line.strip()), ""
        )
        match = EVERYSTATE_VERSION.fullmatch(first_line)
        if not match:
            detail = f"\n{output}" if output else ""
            raise runner.Unavailable(
                f"UNAVAILABLE {self.binary} did not report an everystate version; {self.remedy}{detail}"
            )
        parsed = tuple(int(part) for part in match.groups())
        self.version = ".".join(match.groups())
        if parsed < self.min_version:
            raise runner.Unavailable(
                f"UNAVAILABLE {self.binary} is everystate {self.version}, want {self.min_version_text} or later; {self.remedy}"
            )
        self.resolved_binary = shutil.which(self.binary) or self.binary
        self.label = f"everystate {self.version}"
        self.summary_suffix = f" ({self.label})"
        self.ready_line = f"READY everystate {self.version} {self.resolved_binary}"

    def list_actions(
        self, directory, module, config, progress_label, *, expected_modules=None
    ):
        """List module's actions under config, which holds no checks, as a postcondition prints TLCGet("spec").actions.

        everystate lists a step quantified over an empty set at the quantifier itself, under the name of the operator around it.
        For a step written in Spec it names the root module, here the wrapper, in place of the one that writes it.
        """
        token = f"Actions{uuid.uuid4().hex}"
        tuples = f'<<a.name, a.location.beginLine, a.location.beginColumn, a.location.module>> : a \\in TLC{token}!TLCGet("spec").actions'
        definitions = (
            f'Listed{token} == TLC{token}!PrintT(<<"{token}", {{{tuples}}}>>)\n'
        )
        status, log, timed_out = self._run_listing(
            directory,
            module,
            f"{config}POSTCONDITION Listed{token}\n",
            token,
            definitions,
            progress_label,
            expected_modules=expected_modules,
        )
        # The releases print the set on one line; main wraps a long value as TLC does, so any space in it may be a newline.
        printed = re.search(
            rf'^<<\s*"{token}",\s*\{{(.*?)\}}\s*>>$', log, re.MULTILINE | re.DOTALL
        )
        listed = []
        for name, number, at, found in re.findall(
            r'<<\s*"([^"]+)",\s*(\d+),\s*(\d+),\s*"([^"]+)"\s*>>',
            printed[1] if printed else "",
        ):
            line, column = int(number), int(at)
            source, quantified = (
                _written_in(directory, module, line, column)
                if found == token
                else (found, _quantified(directory / f"{found}.tla", line, column))
            )
            listed.append(
                Step(
                    name,
                    source,
                    line,
                    seen_as=name,
                    place=f"{source} {column}",
                    quantified=quantified,
                )
            )
        return Exploration(status, log, timed_out, listed=frozenset(listed))

    def fired_actions(
        self, directory, module, config, progress_label, *, expected_modules=None
    ):
        """Explore module's states under config, which holds no checks, and return the actions that fired.

        everystate counts no coverage, so the labels of a dump's edges name the actions that fired.
        """
        graph = directory / "graph.dot"
        status, log, timed_out = run_engine(
            self,
            directory,
            module,
            config,
            expected_modules,
            reach=True,
            workers=self.workers,
            progress_label=progress_label,
            options=("-dump", "dot,actionlabels", str(graph)),
        )
        fired = frozenset()
        if graph.is_file():
            with graph.open(encoding="utf-8", errors="replace") as stream:
                fired = frozenset(
                    match[1].partition("(")[0]
                    for match in map(DOT_EDGE.match, stream)
                    if match
                )
        return Exploration(status, log, timed_out, fired=fired)

    def run(
        self,
        directory,
        module,
        config,
        reach,
        workers=None,
        progress_label="",
        options=(),
    ):
        """Run everystate on module in directory with config; return (exit_status, log, timed_out)."""
        log = directory / "tlc.log"
        (directory / "MC.cfg").write_text(config, encoding="utf-8")
        chosen_workers = (
            workers if workers is not None else ("1" if reach else self.workers)
        )
        # -lncheck final checks temporal properties once on the complete graph instead of at periodic checkpoints.
        command = [
            self.binary,
            "-workers",
            chosen_workers,
            *(["-deadlock"] if reach else []),
            "-lncheck",
            "final",
            *options,
            "-config",
            str(directory / "MC.cfg"),
            str(directory / f"{module}.tla"),
        ]
        return self._run_watched(command, log, progress_label)


def engine(*, isolated=False):
    """Return the selected TLA+ engine from TLC_ENGINE (default: tlc)."""
    raw = os.environ.get("TLC_ENGINE", "").strip()
    if not raw or raw == "tlc":
        return Tlc(isolated=isolated)
    if raw == "everystate":
        return Everystate(isolated=isolated)
    raise runner.Unavailable(
        f"UNAVAILABLE TLC_ENGINE={raw!r} is not supported; use 'tlc' or 'everystate'"
    )


@contextmanager
def run_directory(spec, work, prefix, source=None):
    """Yield a fresh directory under work that holds the modules beside spec, with source in place of spec's own text
    when given, and remove it afterwards."""
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=work))
    try:
        copy_modules(spec, directory, source)
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def constants(task):
    """Return the part of a task's cfg that gives its constants their values."""
    bindings = "".join(f"  {name} = {value}\n" for name, value in task.run.bindings)
    return f"CONSTANTS\n{bindings}"


def config(task):
    """Return the cfg of a task, without its checks."""
    config = f"{constants(task)}SPECIFICATION Spec\n"
    if task.symmetry:
        config += f"SYMMETRY {task.symmetry}\n"
    if not task.check_deadlock:
        config += "CHECK_DEADLOCK FALSE\n"
    return config


@dataclass(frozen=True)
class Search:
    """The summary of a search that an engine announced as complete.

    distinct is the distinct state count as the engine printed it, or "" when the final statistics are missing.
    problem says why the search is incomplete, or is "" when it is complete.
    """

    distinct: str
    problem: str

    @property
    def states(self):
        """The distinct state count, or None when the engine printed none."""
        return int(self.distinct.replace(",", "")) if self.distinct else None


def completed_search(log):
    """Read the announced search's summary, or None without a success banner."""
    if (completed := SEARCH_SUCCESS.search(log)) is None:
        return None
    summaries = SEARCH_STATS.findall(log, completed.end())
    if not summaries:
        return Search("", "final queue count is missing")
    states, queued = summaries[-1]
    queued_count = int(queued.replace(",", ""))
    return Search(
        states,
        f"{queued} state{'s' if queued_count != 1 else ''} left on queue"
        if queued_count
        else "",
    )
