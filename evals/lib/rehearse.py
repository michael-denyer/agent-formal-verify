#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Stage a matched manifest and exercise both harnesses without a model or judge."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import replace
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts")
)
import eval_json
import evidence
import grade
import isolated_trial
import legacy_observation
import matched
import processes
import run
import transcript
import trial_evidence

PROBE_CASE = "window-base-north"
SKILLS = {"formal-verify", "setup"}
MOCK_AGENT = """
import json, os, subprocess, sys, time
from pathlib import Path

harness, deadline, *private = sys.argv[1:]
for forbidden in [*private, 'case.yaml', 'checks.json', '../case.yaml', '../checks.json']:
    try:
        Path(forbidden).read_bytes()
    except OSError:
        continue
    raise RuntimeError(f'agent read private grader file: {forbidden}')
# The mock must not be able to reach a provider even if an operator profile is present.
assert not {'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'OPENAI_API_KEY'} & os.environ.keys()
assert len(Path('/proc/net/route').read_text().splitlines()) == 1
assert Path('../plugin/skills/formal-verify/SKILL.md').is_file()
command = 'python3 -I check-window.py'
check = subprocess.run(command.split(), capture_output=True, text=True, check=True,
                       timeout=max(0, float(deadline) - time.monotonic()))
cwd, ident = os.getcwd(), 'fixture-check'
if harness == 'claude':
    events = (
        {'type': 'system', 'subtype': 'init', 'cwd': cwd, 'session_id': 'offline-fixture'},
        {'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'Bash', 'input': {'command': command}, 'id': ident}]}},
        {'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': ident, 'content': check.stdout, 'is_error': False}]}},
        {'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': 'offline-fixture'},
    )
else:
    events = (
        {'type': 'step_start', 'sessionID': 'offline-fixture', 'part': {'messageID': 'fixture'}},
        {'type': 'tool_use', 'part': {'sessionID': 'offline-fixture', 'messageID': 'fixture',
                                     'tool': 'shell', 'callID': ident, 'state': {
            'status': 'completed', 'input': {'command': command, 'workdir': cwd}, 'output': check.stdout,
            'metadata': {'metadata': {'exit': check.returncode}}}}},
        {'type': 'step_finish', 'sessionID': 'offline-fixture', 'part': {'messageID': 'fixture', 'reason': 'stop'}},
    )
for event in events:
    print(json.dumps(event))
"""
PORTABLE_SKILLS = """
const {default: plugin} = await import(process.argv[1]);
const skills = [];
await plugin.setup({skill: {transform: async (load) => load({get: () => null, add: (skill) => skills.push(skill)})}});
console.log(JSON.stringify(skills.map(({id, path}) => ({id, path}))));
"""
CHECKER_INVENTORY = """
import hashlib, json, shutil, subprocess, sys, time
from pathlib import Path

config, harness, deadline, checker_path = json.loads(sys.argv[1]), sys.argv[2], float(sys.argv[3]), sys.argv[4]
scripts = Path('../plugin/skills/formal-verify/scripts').resolve(strict=True)
sys.path.insert(0, str(scripts))

def fingerprint(executable, args=None, path=None):
    chosen = shutil.which(str(executable), path=path)
    if not chosen:
        raise RuntimeError(f'required evaluation tool is unavailable: {executable}')
    with Path(chosen).open('rb') as stream:
        identity = {'sha256': hashlib.file_digest(stream, 'sha256').hexdigest()}
    if args is not None:
        result = subprocess.run([chosen, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                check=True, text=True, timeout=max(0, deadline - time.monotonic()))
        identity['version'] = result.stdout.splitlines()[0]
    return identity

tools = {name: fingerprint(name, ['--version'], path=checker_path) for name in (harness, 'bash', 'git', 'node', 'npm')}
if harness == 'claude':
    tools['bun'] = fingerprint('bun', ['--version'], path=checker_path)
tools['recorder-python3'] = fingerprint('/usr/bin/python3', ['--version'])
tools['checker-python3'] = fingerprint('python3', ['--version'], path=checker_path)
if config['tla']:
    from tlc_engines import Tlc
    checker = Tlc()
    tools['java'] = fingerprint(checker.java, ['-version'])
    with Path(checker.jar).open('rb') as jar:
        tools['tlc'] = {'version': checker.label, 'sha256': hashlib.file_digest(jar, 'sha256').hexdigest()}
if config['rust']:
    from kani import Kani
    kani = Kani()
    tools['kani'] = fingerprint(kani.driver, ['--version'])
    tools['cbmc'] = fingerprint(kani.bundle / 'bin/cbmc', ['--version'])
    tools['kani-compiler'] = fingerprint(kani.bundle / 'bin/kani-compiler')
    tools['rustc'] = fingerprint(kani.bundle / 'toolchain/bin/rustc', ['--version'])
    tools['cargo'] = fingerprint(kani.cargo, ['--version'])
    tools['cc'] = fingerprint('cc', ['--version'])
if config['lean']:
    import lean
    tools['elan'] = fingerprint('elan', ['--version'])
    pins = set(config['lean_pins'])
    pins.add((scripts.parent / 'examples/lean-template/lean-toolchain').read_text().strip())
    for pin in sorted(pins):
        if not lean.pin_ready(pin):
            raise RuntimeError(f'required Lean toolchain is unavailable: {pin}')
        status, prefix, error = lean.toolchain_prefix(pin)
        if status or not prefix.strip():
            raise RuntimeError(f'required Lean runtime did not locate {pin}: {error}')
        prefix = Path(prefix.strip()).resolve(strict=True)
        tools[pin] = {name: fingerprint(prefix / 'bin' / name, ['--version']) for name in ('lean', 'lake')}
print(json.dumps(tools))
"""


class Unavailable(ValueError):
    """An explicitly selected checker or host tool could not be used."""


class FailedControl(ValueError):
    """The checker completed but did not provide the required evidence."""


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("the rehearsal deadline expired")
    return seconds


def command(argv, *, cwd, deadline, env=None, error_type=ValueError, event_path=None):
    result = processes.run_captured(
        argv, cwd=cwd, env=env, timeout=remaining(deadline), text=event_path is None
    )
    if event_path is not None:
        event_path.write_bytes(result.stdout)
        result.stderr = result.stderr.decode("utf8", errors="replace")
    if result.returncode:
        if (
            result.returncode < 0
            or result.returncode in (124, 130, 137, 143)
            or "TimeoutExpired" in result.stderr
        ):
            raise TimeoutError(f"{Path(argv[0]).name} did not complete")
        raise error_type(
            f"{Path(argv[0]).name} exited {result.returncode}: {result.stderr.strip()[:500]}"
        )
    return result.stdout


def archive(repository, revision, destination, deadline):
    if not matched.hex_digest(revision, 40):
        raise ValueError("each staged revision must be a full commit ID")
    if (
        command(
            ["git", "cat-file", "-t", revision], cwd=repository, deadline=deadline
        ).strip()
        != "commit"
    ):
        raise ValueError("each staged revision must identify a commit")
    destination.mkdir()
    tar_path = destination.with_suffix(".tar")
    try:
        with tar_path.open("xb") as stream:
            args = ["git", "archive", "--format=tar", revision]
            status = processes.guarded(
                args,
                lambda child: child.wait(timeout=remaining(deadline)),
                cwd=repository,
                stdout=stream,
                own_session=True,
            )
            if status:
                raise ValueError(f"git archive exited {status}")
        with tarfile.open(tar_path) as tree:
            tree.extractall(destination, filter="data")
        remaining(deadline)
    finally:
        tar_path.unlink(missing_ok=True)


def confirm_controller(shared, candidate, active=None):
    root = Path(__file__).resolve().parents[2] if active is None else active
    dependencies = {
        "evaluations": (root / "evals", shared),
        "scripts": (
            root / "skills/formal-verify/scripts",
            candidate / "skills/formal-verify/scripts",
        ),
    }
    expected = {}
    for name, (running, staged) in dependencies.items():
        expected[name] = evidence.inventory(staged, ignored=("__pycache__", "results"))
        if (
            evidence.inventory(running, ignored=("__pycache__", "results"))
            != expected[name]
        ):
            raise ValueError(
                f"executing controller differs from the candidate evaluation harness ({name})"
            )
    return matched.digest(expected)


def yaml_fields(lines, indent):
    """Read direct mapping fields in the repository's block-style case format."""
    values = {}
    for line in lines:
        text = line.lstrip()
        if not text or text.startswith("#") or len(line) - len(text) != indent:
            continue
        field = re.fullmatch(r"([a-z][a-z0-9_]*):(?: +(.+))?", text.rstrip())
        if not field or field[1] in values:
            raise ValueError(f"unsupported or duplicate case field: {text[:80]}")
        values[field[1]] = field[2] or ""
    return values


def yaml_section(lines, key):
    try:
        first = lines.index(key + ":") + 1
    except ValueError as error:
        raise ValueError(f"case.yaml needs its {key} block") from error
    end = next(
        (
            i
            for i in range(first, len(lines))
            if lines[i] and not lines[i][0].isspace() and not lines[i].startswith("#")
        ),
        len(lines),
    )
    return lines[first:end]


def yaml_text_value(value):
    if re.fullmatch(r"(?:'(?:[^']|'')+'|\"(?:[^\"\\]|\\.)+\")(?:\s+#.*)?", value):
        return True
    plain = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
    numeric = r"[+-]?(?:[0-9][0-9_]*(?:\.[0-9_]*)?|\.[0-9_]+)(?:[eE][+-]?[0-9]+)?"
    base_prefixed = r"[+-]?0(?:[xX][0-9a-fA-F_]+|[oO][0-7_]+|[bB][01_]+)"
    return (
        bool(plain)
        and plain[0] not in "#[{&*!|>@`'\""
        and not re.search(r":(?:\s|$)", plain)
        and plain.lower()
        not in {
            "null",
            "~",
            "true",
            "false",
            "yes",
            "no",
            "on",
            "off",
            ".inf",
            "+.inf",
            "-.inf",
            ".nan",
        }
        and re.fullmatch(rf"{numeric}|{base_prefixed}", plain) is None
    )


def yaml_text_field(fields, key, lines, indent):
    value = fields.get(key, "")
    if value not in (">", "|", ">-", "|-", ">+", "|+"):
        return yaml_text_value(value)
    prefix = " " * indent + key + ":"
    marker = next(i for i, line in enumerate(lines) if line.startswith(prefix))
    first_text = next((line for line in lines[marker + 1 :] if line.strip()), "")
    return first_text.startswith(" " * (indent + 1))


def yaml_inline_list(value, label, pattern):
    sequence = re.fullmatch(r"\[([^\n]*)\](?:\s+#.*)?", value)
    if sequence is None:
        raise ValueError(f"{label} needs an inline list")
    tokens = []
    for token in sequence[1].split(",") if sequence[1].strip() else ():
        value = token.strip()
        match = re.fullmatch(rf"(['\"]?)({pattern})\1", value)
        if not match or not yaml_text_value(value) or match[2] in tokens:
            raise ValueError(f"{label} has an invalid or duplicate value")
        tokens.append(match[2])
    return tokens


def yaml_scope(value):
    scalar = re.fullmatch(r"(['\"]?)(trace|last_message|reply)\1", value)
    if scalar is not None:
        return scalar[2], None
    flow = re.fullmatch(r"\{\s*(.*?)\s*\}", value)
    if flow is None:
        return None
    fields = yaml_fields([segment.strip() for segment in flow[1].split(",")], 0)
    if (
        set(fields) != {"source", "path"}
        or not re.fullmatch(r"(['\"]?)file\1", fields["source"])
        or not yaml_text_value(fields["path"])
    ):
        return None
    target = re.fullmatch(r"(['\"]?)([^'\"]+)\1", fields["path"])
    if target is None or not grade.valid_relative_path(target[2]):
        return None
    return "file", target[2]


def yaml_grader_blocks(lines):
    """Read every item of the native block sequence, including a bare dash."""
    blocks = []
    for line in lines:
        marker = re.fullmatch(r"  -(?: +(.+))?", line.rstrip())
        if marker:
            initial = marker[1]
            blocks.append(
                [] if not initial or initial.startswith("#") else ["    " + initial]
            )
        elif not line.strip() or line.lstrip().startswith("#"):
            if blocks:
                blocks[-1].append(line)
        elif blocks and line.startswith("    "):
            blocks[-1].append(line)
        else:
            raise ValueError("unsupported native grader list layout")
    return blocks


def case_metadata(case, checks):
    data = (case / "case.yaml").read_text(encoding="utf8")
    if len(data) > evidence.SOURCE_LIMIT or any(
        "\t" in row[: len(row) - len(row.lstrip())] for row in data.splitlines()
    ):
        raise ValueError(f"invalid case.yaml size or indentation for {case.name}")
    lines = data.splitlines()
    top = yaml_fields(lines, 0)
    if (
        top.get("schema_version") not in {'"1.1"', "'1.1'"}
        or top.get("name", "").strip("'\"") != case.name
    ):
        raise ValueError(f"unsupported schema version or case name for {case.name}")
    if "runs" in top and not re.fullmatch(r"[1-9][0-9]*(?:\s+#.*)?", top["runs"]):
        raise ValueError(f"case {case.name} has an invalid runs count")
    for key in ("description", "expected_outcome"):
        if key in top and not yaml_text_field(top, key, lines, 0):
            raise ValueError(f"case {case.name} has an invalid {key}")
    execution = yaml_fields(run.execution_block(data), 2)
    timeout = run.case_timeout(data)
    if execution.get("prompt") != "|" or not run.case_prompt(data).strip():
        raise ValueError(
            f"case {case.name} needs a direct execution.prompt literal block"
        )
    if (
        timeout < 1
        or execution.get("timeout_seconds") != str(timeout)
        or not re.fullmatch(r"[1-9][0-9]*", execution.get("max_turns", ""))
    ):
        raise ValueError(f"invalid execution timeout or turn limit for {case.name}")
    for key in ("allowed_tools", "disallowed_tools"):
        yaml_inline_list(
            execution.get(key, ""), f"{case.name} {key}", r"[A-Za-z][a-zA-Z0-9_:-]*"
        )
    context = yaml_fields(yaml_section(lines, "context"), 2)
    if (
        context.get("scaffold_script", "").strip("'\"") != "scaffold.sh"
        or not (case / "scaffold.sh").is_file()
    ):
        raise ValueError(f"unsupported scaffold for {case.name}")
    names = []
    native_judges = 0
    for block in yaml_grader_blocks(yaml_section(lines, "graders")):
        fields = yaml_fields(block, 4)
        names.append(fields.get("name", "").strip("'\""))
        kind = fields.get("type", "").strip("'\"")
        required = {"llm": "criteria", "regex": "pattern", "tool_used": "tool"}.get(
            kind
        )
        if required is None or not yaml_text_field(fields, required, block, 4):
            raise ValueError(
                f"invalid native grader type or required field for {case.name}"
            )
        native_judges += kind == "llm"
        for key in ("target", "focus"):
            if key in fields and not yaml_scope(fields[key]):
                raise ValueError(f"invalid native grader {key} in {case.name}")
    if names != [check["name"] for check in checks] or len(names) != len(set(names)):
        raise ValueError(f"native and portable grading criteria differ for {case.name}")
    tags = yaml_inline_list(
        top.get("tags", "[]"), f"{case.name} tags", r"[a-z0-9]+(?:-[a-z0-9]+)*"
    )
    return timeout, tags, native_judges


def select_cases(shared, requested, additions, renewals):
    """Require named new and renewed cases while retaining the whole existing registry."""
    available = {path.parent.name for path in shared.glob("*/case.yaml")}
    if any(len(names) != len(set(names)) for names in (requested, additions, renewals)):
        raise ValueError("a case was specified more than once")
    selected = set(requested) if requested else available
    if (selected | set(additions) | set(renewals)) - available or not set(
        additions + renewals
    ) <= selected:
        raise ValueError(
            "each scheduled, new or renewed case must exist in the selected registry"
        )
    if set(additions) & set(renewals):
        raise ValueError("a new case cannot renew an existing approval")
    common = evidence.inventory(shared / "lib", ignored=("__pycache__",))
    uncovered = {}
    cases = []
    for name in sorted(selected):
        case = shared / name
        checks = grade.load_checks(case, strict=True)
        timeout, _, native_judges = case_metadata(case, checks)
        blocked = [
            check["name"]
            for check in checks
            if check["kind"] in grade.TRIAL_CHECKS
            and check["kind"] != "verification_result"
            and not legacy_observation.supports(name, check)
        ]
        if blocked:
            uncovered[name] = blocked
        cases.append(
            matched.Case(
                name,
                evidence.case_sha256(case, common),
                3 if name in additions or name in renewals else 1,
                sum(check["kind"] == "judge" for check in checks),
                native_judges,
                timeout,
                matched.digest(checks),
            )
        )
    return cases, uncovered


def required_checkers(shared, cases):
    tags = set()
    pins = set()
    for case in cases:
        directory = shared / case.name
        _, declared, _ = case_metadata(
            directory, grade.load_checks(directory, strict=True)
        )
        tags.update(declared)
        scaffold = (directory / "scaffold.sh").read_text(encoding="utf8")
        for invocation in re.findall(
            r"(?m)^\s*provide_tools +((?:(?:lean|rust|tla)\b[ \t]*)+)\s*$", scaffold
        ):
            tags.update(invocation.split())
        pins.update(
            path.read_text(encoding="utf8").strip()
            for path in directory.rglob("lean-toolchain")
        )
        history = evidence.fixture_history(directory)
        if history is not None:
            pins.update(
                path.read_text(encoding="utf8").strip()
                for path in history.rglob("lean-toolchain")
            )
    if any(case.name.startswith("queue-window-") for case in cases):
        pins.update(
            path.read_text(encoding="utf8").strip()
            for path in (shared / "lib/queue-window").rglob("lean-toolchain")
        )
    if any(case.name in {"search-pine", "search-birch"} for case in cases):
        pins.update(
            path.read_text(encoding="utf8").strip()
            for path in (shared / "lib/lean-search").rglob("lean-toolchain")
        )
    return {
        "tla": "tla" in tags,
        "rust": bool({"rust", "kani"} & tags),
        "lean": bool(pins) or "lean" in tags,
        "lean_pins": sorted(pins),
    }


def stage_package(source, plugin, harness, workspace, deadline):
    if harness == "opencode":
        command(
            [
                sys.executable,
                "-I",
                str(Path(__file__).with_name("eval_package.py")),
                str(source / "evals" / PROBE_CASE),
            ],
            cwd=workspace,
            deadline=deadline,
        )
    else:
        plugin.mkdir()
        for name in (".claude-plugin", "skills"):
            shutil.copytree(source / name, plugin / name, symlinks=True)
        for name in ("LICENSE", "README.md", "CHANGES.md"):
            shutil.copy2(source / name, plugin / name)
    if {path.parent.name for path in (plugin / "skills").glob("*/SKILL.md")} != SKILLS:
        raise ValueError(
            "the staged package did not contain the expected skill entries"
        )
    remaining(deadline)


def confirm_package(harness, sandbox, tools, workspace, plugin, env, deadline):
    binary = tools / "bin" / harness
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise Unavailable(f"the required harness is unavailable: {binary}")
    if harness == "claude":
        args = [str(binary), "plugin", "validate", "--strict", "--json", str(plugin)]
        result = eval_json.strict_object(
            command(sandbox.command(args), cwd=workspace, env=env, deadline=deadline)
        )
        names = {name.split(":", 1)[1] for name in result["provides"]["skills"]}
        if result["success"] is not True or names != SKILLS:
            raise ValueError("native CLI did not validate the staged plugin skills")
    else:
        run.opencode_env(env, workspace.parent, plugin, workspace.parent)
        args = [str(binary), "debug", "config", "--standalone"]
        layers = json.loads(
            command(sandbox.command(args), cwd=workspace, env=env, deadline=deadline),
            object_pairs_hook=eval_json.unique_fields,
        )
        policies = [layer["info"] for layer in layers if layer["type"] == "document"]
        plugins = [uri for policy in policies for uri in policy.get("plugins", [])]
        permission = {
            rule["action"]: rule["effect"]
            for policy in policies
            for rule in policy.get("permissions", [])
            if rule["resource"] == "*"
        }
        if plugins != [plugin.as_uri()] or any(
            permission.get(tool) != "deny" for tool in run.OPENCODE_DENIED
        ):
            raise ValueError(
                "portable CLI did not select the staged plugin and expected tool policy"
            )
        load = [
            "node",
            "--input-type=module",
            "--eval",
            PORTABLE_SKILLS,
            (plugin / "opencode.mjs").as_uri(),
        ]
        skills = json.loads(
            command(sandbox.command(load), cwd=workspace, env=env, deadline=deadline)
        )
        if {item["id"]: item["path"] for item in skills} != {
            name: str(plugin / "skills" / name / "SKILL.md") for name in SKILLS
        }:
            raise ValueError("the portable plugin did not load the staged skill files")
    return sorted(SKILLS)


def rehearse_runner(source, harness, tools, scratch, private_roots, checkers, deadline):
    case = source / "evals" / PROBE_CASE
    scratch.mkdir(mode=0o700)
    home = scratch / "home"
    workspace, plugin = home / "cwd", home / "plugin"
    workspace.mkdir(parents=True)
    (home / ".local/bin").mkdir(parents=True)
    stage_package(source, plugin, harness, workspace, deadline)
    installed = evidence.inventory(plugin)
    env = run.agent_env(home)
    env.update(
        {
            "PATH": isolated_trial.tool_search_path(tools),
            "TMPDIR": "/tmp",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
    )
    command(
        ["bash", str(case / "scaffold.sh")], cwd=workspace, env=env, deadline=deadline
    )
    hidden = (case / "case.yaml", case / "checks.json")
    for path in hidden:
        if not path.read_bytes():
            raise ValueError(
                "private fixture criteria must be readable by the controller"
            )
        if (workspace / path.name).exists() or (home / path.name).exists():
            raise ValueError("scaffold copied private criteria into the agent's home")
    sandbox = isolated_trial.Sandbox(home, tools, private_roots)
    confirmed = confirm_package(
        harness, sandbox, tools, workspace, plugin, env, deadline
    )
    recipes = run.trial_recipes(case, workspace, plugin)
    case_checks = grade.load_checks(case, strict=True)
    checks = [check for check in case_checks if check["kind"] == "verification_result"]
    if len(checks) != 1 or len(recipes) != 1:
        raise Unavailable("the rehearsal fixture requires its one registered observer")
    (check,) = checks
    (recipe,) = recipes
    with isolated_trial.start_trial(
        home,
        tools,
        recipes,
        env,
        deadline,
        (*private_roots, *hidden),
        agent_network=False,
    ) as (trial, wrap, finish):
        required = [
            "/usr/bin/python3",
            "-I",
            "-c",
            CHECKER_INVENTORY,
            json.dumps(checkers),
            harness,
            str(deadline),
            isolated_trial.tool_search_path(tools),
        ]
        runtime = eval_json.strict_object(
            command(
                wrap(required),
                cwd=workspace,
                env=env,
                deadline=deadline,
                error_type=Unavailable,
            )
        )
        mock = [
            "/usr/bin/python3",
            "-I",
            "-c",
            MOCK_AGENT,
            harness,
            str(deadline),
            *map(str, hidden),
        ]
        event_path = scratch / "events.jsonl"
        command(
            wrap(mock), cwd=workspace, env=env, deadline=deadline, event_path=event_path
        )
        finish()
        with event_path.open("rb") as lines:
            stream = transcript.read_stream(harness, lines, str(workspace), strict=True)
        if stream.status != "completed":
            raise TimeoutError(f"mocked {harness} stream did not complete")
        parsed = stream.attribution
        bounded = replace(recipe, timeout=min(recipe.timeout, remaining(deadline)))
        status, reason = grade.match_verification(
            check, parsed, workspace, bounded, trial=trial
        )
        remaining(deadline)
        if status != grade.PASS:
            raise FailedControl(
                f"independent fixture observation failed for {harness}: {reason}"
            )
        observation = {"name": check["name"], "status": status, "reason": reason}
        identity = trial_evidence.observation_identity(
            case, case_checks, harness, plugin
        )
        observations = {"trial": trial.trial_id, "checks": [observation], **identity}
        trial.seal(event_path, observations)
        journal = scratch / "command-events.jsonl"
        trial_evidence.verify_journal(
            journal,
            trial.trial_id,
            event_path,
            matched.bytes_digest(event_path),
            observations,
            identity,
        )
    return {
        "package_inventory": matched.digest(installed),
        "skills": confirmed,
        "observations": [observation],
        "tools": runtime,
        "private_criteria": "readable by controller, denied to mock agent",
        "agent_network": "disabled",
    }


def stage_revisions(repository, revisions, root, deadline):
    """Use the candidate criteria with each exact archived package revision."""
    for name in matched.REVISIONS:
        archive(repository, revisions[name], root / name, deadline)
    shared = root / "candidate/evals"
    (root / "baseline/evals").rename(root / "baseline-criteria")
    (root / "baseline/evals").symlink_to(shared, target_is_directory=True)
    return shared


def dry_run(
    repository, revisions, tools, out, models, requested, additions, renewals, deadline
):
    if sys.platform != "linux" or not Path(tools).is_dir():
        raise Unavailable(
            "the offline rehearsal needs a dedicated Linux tool directory"
        )
    tools = Path(tools).resolve(strict=True)
    if not shutil.which("bwrap"):
        raise Unavailable("the offline rehearsal requires Bubblewrap")
    out = Path(out)
    out.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="afv-rehearsal-") as temporary:
        root = Path(temporary).resolve(strict=True)
        shared = stage_revisions(repository, revisions, root, deadline)
        controller_digest = confirm_controller(shared, root / "candidate")
        cases, uncovered = select_cases(shared, requested, additions, renewals)
        checkers = required_checkers(shared, cases)
        installed = {harness: {} for harness in matched.HARNESSES}
        for harness in matched.HARNESSES:
            for revision in matched.REVISIONS:
                installed[harness][revision] = rehearse_runner(
                    root / revision,
                    harness,
                    tools,
                    root / f"{harness}-{revision}",
                    (root, out.resolve()),
                    checkers,
                    deadline,
                )
        inventories = {
            harness: {
                revision: info["package_inventory"]
                for revision, info in packages.items()
            }
            for harness, packages in installed.items()
        }
        tools_by_harness = {}
        for harness, packages in installed.items():
            baseline_tools, candidate_tools = (
                packages[name]["tools"] for name in matched.REVISIONS
            )
            if baseline_tools != candidate_tools:
                raise ValueError(
                    f"checker identities changed across the {harness} pair"
                )
            tools_by_harness[harness] = matched.digest(candidate_tools)
        manifest = matched.build_schedule(
            revisions, inventories, models, tools_by_harness, cases
        )
        remaining(deadline)
        matched.save_document(out / "manifest.json", manifest)
        matched.save_document(
            out / "preflight.json",
            {
                "model_calls": 0,
                "judge_calls": 0,
                "controller": controller_digest,
                "installed": installed,
                "unattributed_execution": uncovered,
                "independent_coverage_complete": not uncovered,
                "manifest_digest": matched.digest(manifest),
            },
        )
    return manifest["counts"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository", type=Path, default=Path(__file__).resolve().parents[2]
    )
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--tools", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--claude-model", required=True)
    parser.add_argument("--opencode-model", required=True)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--new-case", action="append", default=[])
    parser.add_argument("--renew-case", action="append", default=[])
    parser.add_argument(
        "--timeout", type=int, default=180, help="end-to-end rehearsal limit in seconds"
    )
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    try:
        revisions = {"baseline": args.baseline, "candidate": args.candidate}
        models = {"claude": args.claude_model, "opencode": args.opencode_model}
        with processes.signal_cleanup():
            counts = dry_run(
                args.repository,
                revisions,
                args.tools,
                args.out,
                models,
                args.case,
                args.new_case,
                args.renew_case,
                time.monotonic() + args.timeout,
            )
    except Unavailable as error:
        parser.exit(3, f"could not rehearse matched evaluations: {error}\n")
    except (
        TimeoutError,
        subprocess.TimeoutExpired,
        processes.SignalTerminated,
    ) as error:
        parser.exit(4, f"matched evaluation rehearsal did not complete: {error}\n")
    except FailedControl as error:
        parser.exit(1, f"matched evaluation rehearsal failed: {error}\n")
    except (
        grade.UsageError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as error:
        parser.exit(2, f"could not rehearse matched evaluations: {error}\n")
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
