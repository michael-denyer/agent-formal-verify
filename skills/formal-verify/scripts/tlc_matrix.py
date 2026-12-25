# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Validate matrix directives and resolve tasks, including mutation selections, without starting an engine."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

from runner import misleading_link, read_raw
from tla_source import reached

CHECK_KINDS = ("INVARIANT", "INVARIANTS", "PROPERTY", "PROPERTIES")
REACH = re.compile(r"([^\s|]+)\s*\|\s*(.*\S)\s*")
# The words that start a cfg statement: TLC's (tla2tools 1.7.4, with ALIAS and POSTCONDITION from later TLC) and everystate's.
CFG_KEYWORDS = frozenset(
    {
        "ACTION_CONSTRAINT",
        "ACTION_CONSTRAINTS",
        "ALIAS",
        "CHECK_DEADLOCK",
        "CONSTANT",
        "CONSTANTS",
        "CONSTRAINT",
        "CONSTRAINTS",
        "INIT",
        "INVARIANT",
        "INVARIANTS",
        "NEXT",
        "POSTCONDITION",
        "POSTCONDITIONS",
        "PROPERTIES",
        "PROPERTY",
        "SPECIFICATION",
        "SYMMETRY",
        "TYPE",
        "TYPE_CONSTRAINT",
        "VIEW",
        "_PERIODIC",
        "_POSSIBLE",
        "_RL_REWARD",
    }
)
# TLA+'s reserved words. IDENTIFIER rejects the prefixes WF_ and SF_.
RESERVED_WORDS = frozenset(
    {
        "ACTION",
        "ASSUME",
        "ASSUMPTION",
        "AXIOM",
        "BY",
        "CASE",
        "CHOOSE",
        "CONSTANT",
        "CONSTANTS",
        "COROLLARY",
        "DEF",
        "DEFINE",
        "DEFS",
        "DOMAIN",
        "ELSE",
        "ENABLED",
        "EXCEPT",
        "EXTENDS",
        "HAVE",
        "HIDE",
        "IF",
        "IN",
        "INSTANCE",
        "LAMBDA",
        "LEMMA",
        "LET",
        "LOCAL",
        "MODULE",
        "NEW",
        "OBVIOUS",
        "OMITTED",
        "ONLY",
        "OTHER",
        "PICK",
        "PROOF",
        "PROPOSITION",
        "PROVE",
        "QED",
        "RECURSIVE",
        "STATE",
        "SUBSET",
        "SUFFICES",
        "TAKE",
        "TEMPORAL",
        "THEN",
        "THEOREM",
        "UNCHANGED",
        "UNION",
        "USE",
        "VARIABLE",
        "VARIABLES",
        "WITH",
        "WITNESS",
    }
)
IDENTIFIER = re.compile(r"(?!WF_|SF_)[A-Za-z0-9_]*[A-Za-z][A-Za-z0-9_]*")
# Single non-string cfg atoms accepted identically by TLC 1.7.4 and everystate 0.4.6:
# unsigned 32-bit decimal integers (0..2147483647) and model values with at most one leading digit (everystate splits >=2).
CFG_INT = re.compile(r"[0-9]+")
CFG_INT_MAX = 2147483647
CFG_MODEL_VALUE = re.compile(r"(?!WF_|SF_|[0-9]{2})[A-Za-z0-9_]*[A-Za-z][A-Za-z0-9_]*")
# A constant's value split as both engines' cfg readers split it here: a closed string, a word, or one other character.
VALUE_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[A-Za-z0-9_]+|.', re.DOTALL)
COMMENT_OPENERS = ("(*", "\\*")
# An action as an engine names it, such as Claim or Instance!Step.
ACTION_NAME = re.compile(r"[A-Za-z0-9_]+(?:![A-Za-z0-9_]+)*")
# Text whose every double quote opens a string that a later quote closes, where a backslash escapes the next character.
CLOSED_STRINGS = re.compile(r'(?:[^"]|"(?:[^"\\]|\\.)*")*')


@dataclass(frozen=True)
class Spec:
    path: str


@dataclass(frozen=True)
class Check:
    line: str
    kind: str
    names: tuple


@dataclass(frozen=True)
class Reach:
    operator: str
    match: str


@dataclass(frozen=True)
class Symmetry:
    operator: str


@dataclass(frozen=True)
class Unfired:
    action: str


@dataclass(frozen=True)
class Run:
    label: str
    bindings: tuple[tuple[str, str], ...]

    @property
    def constants(self):
        return " ".join(f"{name}={value}" for name, value in self.bindings)


@dataclass(frozen=True)
class Malformed:
    message: str

    @property
    def diagnostic(self):
        return f"FAIL {self.message}"


@dataclass(frozen=True)
class Rejected:
    """A matrix line whose name or value could change the cfg beyond itself."""

    line: int
    message: str


class MatrixError(ValueError):
    """A matrix holds lines that could change the cfg beyond themselves; each problem names its file and line."""

    def __init__(self, problems):
        super().__init__("\n".join(problems))
        self.problems = tuple(problems)


def operator_problem(name):
    """Return why a name cannot name a TLA+ operator, or None."""
    if not IDENTIFIER.fullmatch(name):
        return "is not a TLA+ identifier"
    if name in RESERVED_WORDS:
        return "is a TLA+ reserved word"
    return None


def name_problem(name):
    """Return why a name cannot go into a cfg statement, or None for a TLA+ identifier that no engine reads as a keyword."""
    return "is a cfg keyword" if name in CFG_KEYWORDS else operator_problem(name)


def _is_single_cfg_value(tokens):
    """Iteratively verify that tokens form one cfg constant value (integer, string, model value, or nested set of them)."""
    if not tokens:
        return False
    depth = 0
    expect_value = True
    just_opened = False
    for tok in tokens:
        if expect_value:
            if tok == "{":
                depth += 1
                just_opened = True
            elif tok == "}" and just_opened:
                depth -= 1
                expect_value = False
                just_opened = False
            elif (
                tok.startswith('"')
                or CFG_INT.fullmatch(tok)
                or CFG_MODEL_VALUE.fullmatch(tok)
            ):
                expect_value = False
                just_opened = False
            else:
                return False
        else:
            if depth == 0:
                return False
            if tok == "}":
                depth -= 1
            elif tok == ",":
                expect_value = True
                just_opened = False
            else:
                return False
    return depth == 0 and not expect_value


def value_problem(value):
    """Return why a constant's value could end early and start a cfg statement, hide the ones after it, or give
    TLC and everystate different models, or None.

    TLC 1.7.4 and everystate 0.4.6 read a closed string as one token, and a cfg keyword that is the whole value or
    a whole set element as a model value, so a keyword counts only in any other place. Outside those, only a single
    unsigned 32-bit integer, printable ASCII string without backslash or backtick, model value with at most one leading
    digit, or nested set of them is accepted, preventing unspaced multi-token CONSTANTS assignments or replacements
    (such as `{1}B<-Alt` or `{1}B=TRUE`) and TLC/everystate lexer divergences.
    """
    raw_tokens = VALUE_TOKEN.findall(value)
    tokens = ["", *raw_tokens, ""]
    depth = 0
    for before, token, after in zip(tokens, tokens[1:], tokens[2:]):
        depth += (token == "{") - (token == "}")
        whole = before == after == ""
        element = depth > 0 and before in ("{", ",") and after in (",", "}")
        if token in CFG_KEYWORDS and not (whole or element):
            return f"holds the cfg keyword {token} outside a whole value or set element"
    opener = next((opener for opener in COMMENT_OPENERS if opener in value), None)
    if opener:
        return f"holds the comment opener {opener}"
    if not CLOSED_STRINGS.fullmatch(value):
        return "opens a string that it does not close"
    # TLC 1.7.4 keeps a string's backslash and the character after it, and everystate 0.4.6 reads the pair as one escape.
    if any(token.startswith('"') and "\\" in token for token in raw_tokens):
        return "holds a backslash inside a string, which TLC and everystate read differently"
    # TLC 1.7.4's cfg lexer treats a backtick as starting a delimited segment closed by an apostrophe, merging bindings.
    if any(token.startswith('"') and "`" in token for token in raw_tokens):
        return "holds a backtick inside a string, which TLC's cfg lexer reads as a delimiter"
    # TLC 1.7.4's cfg lexer fails on some non-ASCII characters (e.g. U+0100, emoji) depending on encoding.
    if any(token.startswith('"') and not token.isascii() for token in raw_tokens):
        return "holds a non-ASCII character inside a string, which TLC and everystate read differently"
    if not _is_single_cfg_value(raw_tokens):
        return "is not a single cfg constant value (integer, string, model value, or set of them)"
    # int() raises on more than 4300 digits, so read only the first 11 significant ones: more than 10 are over the limit.
    if any(
        CFG_INT.fullmatch(token) and int(token.lstrip("0")[:11] or "0") > CFG_INT_MAX
        for token in raw_tokens
    ):
        return f"holds an integer outside TLC's 32-bit range (0..{CFG_INT_MAX})"
    return None


def _binding_problem(label, name, value):
    problem = name_problem(name)
    if problem:
        return f"constant name '{name}' in run '{label}' {problem}"
    problem = value_problem(value)
    if problem:
        return f"constant '{name}={value}' in run '{label}' {problem}"
    return None


def _parse_run(number, label, constants):
    bindings = []
    for token in constants.split():
        name, _, value = token.partition("=")
        if not name or not value:
            yield Malformed(
                f"malformed constant {token!r} in run {label!r}: expected Name=Value"
            )
            return
        bindings.append((name, value))
    problems = [_binding_problem(label, name, value) for name, value in bindings]
    names = [name for name, _ in bindings]
    repeated = dict.fromkeys(
        name for index, name in enumerate(names) if name in names[:index]
    )
    problems += [
        f"constant name '{name}' in run '{label}' is set more than once"
        for name in repeated
    ]
    yield from [Rejected(number, problem) for problem in problems if problem] or [
        Run(label, tuple(bindings))
    ]


def _bad_whitespace_or_control(line):
    """Return the first control character or non-ASCII whitespace on a matrix line (outside ASCII space/tab), or None."""
    for ch in line:
        if ch in (" ", "\t"):
            continue
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            return ch
    return None


def _directives(lines):
    """Yield each directive of a matrix in file order, with a Malformed or Rejected in place of a line it rejects."""
    seen_spec = False
    for number, raw in enumerate(lines, 1):
        # Allow standard CRLF line endings while rejecting embedded CR or other control/non-ASCII whitespace.
        line = raw.removesuffix("\r").split("#", 1)[0]
        bad = _bad_whitespace_or_control(line)
        if bad is not None:
            yield Rejected(
                number, f"line holds control or non-ASCII whitespace U+{ord(bad):04X}"
            )
            continue
        if not line.strip():
            continue
        keyword, rest = (line.split(None, 1) + [""])[:2]
        rest = rest.strip()
        if keyword == "spec":
            seen_spec = bool(rest)
            yield Spec(rest)
        elif keyword == "check":
            kind, names = (rest.split(None, 1) + ["", ""])[:2]
            if not seen_spec:
                yield Malformed(f"check '{rest}' before any spec line")
            elif kind not in CHECK_KINDS or not names.strip():
                yield Malformed(f"malformed check '{rest}'")
            else:
                parsed_names = tuple(names.split())
                problems = [(name, name_problem(name)) for name in parsed_names]
                yield from (
                    [
                        Rejected(number, f"check name '{name}' {problem}")
                        for name, problem in problems
                        if problem
                    ]
                    or [Check(f"{kind} {' '.join(parsed_names)}", kind, parsed_names)]
                )
        elif keyword == "reach":
            match = REACH.fullmatch(rest)
            if not seen_spec:
                yield Malformed(f"reach '{rest}' before any spec line")
            elif not match:
                yield Malformed(
                    f"malformed reach '{rest}': expected reach <Operator> | <label-substring>"
                )
            else:
                # The reach check names its operator in a wrapper module, not in the cfg.
                problem = operator_problem(match[1])
                yield (
                    Rejected(number, f"reach operator '{match[1]}' {problem}")
                    if problem
                    else Reach(match[1], match[2])
                )
        elif keyword == "symmetry":
            if not seen_spec:
                yield Malformed(f"symmetry '{rest}' before any spec line")
            elif not rest:
                yield Malformed("malformed symmetry '': expected symmetry <Operator>")
            else:
                problem = name_problem(rest)
                yield (
                    Rejected(number, f"symmetry operator '{rest}' {problem}")
                    if problem
                    else Symmetry(rest)
                )
        elif keyword == "unfired":
            # The name only picks an action out of the engine's own list, so it never reaches the cfg.
            if not seen_spec:
                yield Malformed(f"unfired '{rest}' before any spec line")
            elif not ACTION_NAME.fullmatch(rest):
                yield Malformed(
                    f"malformed unfired '{rest}': expected unfired <Action>"
                )
            else:
                yield Unfired(rest)
        elif keyword == "run":
            label, bar, constants = rest.partition("|")
            if not bar:
                yield Malformed(f"run '{rest}' has no | before its constants")
            elif not seen_spec:
                yield Malformed(f"run '{label.rstrip()}' before any spec line")
            else:
                yield from _parse_run(number, label.rstrip(), constants)
        else:
            yield Malformed(f"unknown directive: {line}")


def module_identity(module):
    """Return how evidence records name a module: its resolved spec path and the path as the matrix gives it."""
    return {"spec": str(module.resolve()), "module_path": str(module)}


@dataclass(frozen=True)
class Task:
    spec: str
    module: Path
    run: Run
    checks: tuple = ()
    reach: Reach | None = None
    check_deadlock: bool = True
    symmetry: str = ""

    @property
    def name(self):
        return self.module.name.removesuffix(".tla")

    @property
    def under_symmetry(self):
        return f" under symmetry {self.symmetry}" if self.symmetry else ""

    @property
    def identity(self):
        identity = {
            **module_identity(self.module),
            "run": self.run.label,
            "constants": self.run.constants,
        }
        if self.symmetry:
            identity["symmetry"] = self.symmetry
        return identity


@dataclass(frozen=True)
class Unresolved:
    """A reach with no matching run has no executable task."""

    module: Path
    reach: Reach

    @property
    def diagnostic(self):
        name = self.module.name.removesuffix(".tla")
        return f"FAIL {name} reach {self.reach.operator}: no run matching '{self.reach.match}'"


class _Section:
    """A spec occurrence owns its declared checks and the runs to which each applies."""

    def __init__(self, spec, module, directives):
        self.spec = spec
        self.module = module
        self.properties = set()
        self.reaches = set()
        self.unfired = []
        self.tasks = []
        checks, reaches, runs, symmetries = [], [], [], []
        for directive in directives:
            if isinstance(directive, Unfired):
                self.unfired.append(directive.action)
            elif isinstance(directive, Check):
                checks.append(directive)
                self.properties.update(directive.names)
            elif isinstance(directive, Reach):
                reaches.append(directive)
                self.reaches.add(f"reach:{directive.operator}")
            elif isinstance(directive, Symmetry):
                symmetries.append(directive.operator)
            elif isinstance(directive, Run):
                runs.append(directive)
                self.tasks.append(Task(spec, module, directive, tuple(checks)))
            else:
                self.tasks.append(directive)
        for reach in reaches:
            run = next((run for run in runs if reach.match in run.label), None)
            if run is None:
                self.tasks.append(Unresolved(module, reach))
            else:
                self.tasks.append(Task(spec, module, run, reach=reach))
        if not symmetries:
            return
        liveness = [check.line for check in checks if check.kind.startswith("PROPERT")]
        if len(symmetries) > 1:
            refusal = f"symmetry lines {', '.join(symmetries)} in one {spec} section, which runs without symmetry; give it one symmetry line"
        elif liveness:
            refusal = (
                f"symmetry {symmetries[0]} in the {spec} section, which checks {'; '.join(liveness)}: TLC can miss "
                "a liveness violation under symmetry, so the section runs without it; check the properties in a section without symmetry"
            )
        else:
            self.tasks = [
                replace(task, symmetry=symmetries[0])
                if isinstance(task, Task)
                else task
                for task in self.tasks
            ]
            return
        self.tasks.insert(0, Malformed(refusal))


class MatrixPlan:
    """Compile a matrix once for execution, specification recording or mutation selection."""

    def __init__(self, path):
        """Read the matrix at path; raise MatrixError naming each line it rejects, after reading every line."""
        self.path = Path(path)
        self.directory = self.path.resolve().parent
        sections = []
        spec, body, rejected = None, [], []
        for directive in _directives(read_raw(self.path).split("\n")):
            if isinstance(directive, Rejected):
                rejected.append(f"{self.path}:{directive.line}: {directive.message}")
            elif isinstance(directive, Spec):
                sections.append((spec, body))
                spec, body = directive.path, []
            else:
                body.append(directive)
        if rejected:
            raise MatrixError(rejected)
        sections.append((spec, body))

        def pairs():
            for spec, _ in sections:
                if spec:
                    own, read = self.path.parent / spec, self.module_path(spec)
                    for module in reached(read.parent, read.stem):
                        name = f"{module}.tla"
                        yield own.parent / name, read.parent / name

        if problem := misleading_link(self.path, self.path.resolve(), pairs()):
            raise MatrixError([problem])
        self._sections = [
            _Section(spec, self.module_path(spec) if spec else None, body)
            for spec, body in sections
        ]

    def module_path(self, spec):
        """Resolve the directory of the entry module, keeping the path of any final spec link for its imports."""
        path = self.directory / spec
        return path.parent.resolve() / path.name

    def __iter__(self):
        for section in self._sections:
            yield from section.tasks

    @property
    def specs(self):
        return [section.spec for section in self._sections if section.spec is not None]

    @property
    def unfired(self):
        """The (spec, action) of each unfired line."""
        return [
            (section.spec, action)
            for section in self._sections
            for action in section.unfired
        ]

    def checked_tasks(self):
        """A baseline needs every task to be resolved, including every reach."""
        errors = [task.diagnostic for task in self if not isinstance(task, Task)]
        if errors:
            raise ValueError(f"{self.path}: {'; '.join(errors)}")
        if "" in self.specs:
            raise ValueError(f"{self.path}: spec line has no path")
        return iter(self)

    def mutations_for(self, spec):
        spec = Path(spec).resolve()
        problem = next((item for item in self if isinstance(item, Malformed)), None)
        if problem is not None:
            raise ValueError(f"{self.path}: {problem.message}")
        sections = [
            section
            for section in self._sections
            if section.module is not None and section.module.resolve() == spec
        ]
        return MutationPlan(sections)


class MutationPlan:
    """Run a named detector on exactly the tasks selected for a copied spec."""

    def __init__(self, sections):
        self.properties = {name for section in sections for name in section.properties}
        self.detectors = self.properties | {
            name for section in sections for name in section.reaches
        }
        self._tasks = [task for section in sections for task in section.tasks]

    def _select(self, detector):
        for task in self._tasks:
            if task.reach:
                if f"reach:{task.reach.operator}" == detector:
                    yield task
            else:
                checks = tuple(
                    Check(f"{check.kind} {detector}", check.kind, (detector,))
                    for check in task.checks
                    if detector in check.names
                )
                if checks:
                    yield replace(
                        task,
                        checks=checks,
                        check_deadlock=not any(
                            check.kind.startswith("PROPERT") for check in checks
                        ),
                    )

    def selected(self, detector, only):
        """Return the tasks that check a mutation naming detector and only; raise ValueError when none can."""
        tasks = list(self._select(detector))
        unresolved = [task.diagnostic for task in tasks if isinstance(task, Unresolved)]
        if unresolved:
            raise ValueError("\n".join(unresolved))
        tasks = [task for task in tasks if only in task.run.label]
        if not tasks:
            raise ValueError(f"no run matches '{only}' for '{detector}'")
        return tasks
