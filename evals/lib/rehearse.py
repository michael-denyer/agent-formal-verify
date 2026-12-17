#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Stage a matched manifest and exercise both harnesses without a model or judge."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import evidence
import grade
import isolated_trial
import matched
import run
import transcript
from eval_package import copy_package

PROBE_CASE = "window-base-north"
SKILLS = {"formal-verify", "setup"}
MOCK_AGENT = """
import json, os, subprocess, sys
from pathlib import Path

harness, *private = sys.argv[1:]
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
check = subprocess.run(command.split(), capture_output=True, text=True, check=True, timeout=15)
cwd, ident = os.getcwd(), 'fixture-check'
if harness == 'claude':
    events = (
        {'type': 'system', 'subtype': 'init', 'cwd': cwd},
        {'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'Bash', 'input': {'command': command}, 'id': ident}]}},
        {'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': ident, 'content': check.stdout, 'is_error': False}]}},
        {'type': 'result', 'subtype': 'success', 'is_error': False},
    )
else:
    events = (
        {'type': 'step_start', 'part': {'messageID': 'fixture'}},
        {'type': 'tool_use', 'part': {'messageID': 'fixture', 'tool': 'shell', 'callID': ident, 'state': {
            'status': 'completed', 'input': {'command': command, 'workdir': cwd}, 'output': check.stdout,
            'metadata': {'metadata': {'exit': check.returncode}}}}},
        {'type': 'step_finish', 'part': {'messageID': 'fixture', 'reason': 'stop'}},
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


def command(argv, *, cwd, env=None, timeout=30):
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=timeout)
    if result.returncode:
        raise ValueError(f"{Path(argv[0]).name} exited {result.returncode}: {result.stderr.strip()[:500]}")
    return result.stdout


def archive(repository, revision, destination):
    if not matched.hex_digest(revision, 40):
        raise ValueError("each staged revision must be a full commit ID")
    if command(["git", "cat-file", "-t", revision], cwd=repository).strip() != "commit":
        raise ValueError("each staged revision must identify a commit")
    destination.mkdir()
    tar_path = destination.with_suffix(".tar")
    try:
        with tar_path.open("xb") as stream:
            subprocess.run(["git", "archive", "--format=tar", revision], cwd=repository, stdout=stream,
                           check=True, timeout=60)
        with tarfile.open(tar_path) as tree:
            tree.extractall(destination, filter="data")
    finally:
        tar_path.unlink(missing_ok=True)


def inventory(directory):
    entries = []
    for path in sorted(directory.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"unexpected installed entry {path.relative_to(directory)}")
        if path.is_file():
            entries.append({"path": path.relative_to(directory).as_posix(), "sha256": bytes_digest(path),
                            "executable": bool(path.stat().st_mode & stat.S_IXUSR)})
    if not entries:
        raise ValueError(f"empty file inventory in {directory}")
    return entries


def bytes_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def select_cases(shared, requested, additions, renewals):
    """Require named new and renewed cases while retaining the whole existing registry."""
    available = {path.parent.name for path in shared.glob("*/case.yaml")}
    if any(len(names) != len(set(names)) for names in (requested, additions, renewals)):
        raise ValueError("a case was specified more than once")
    selected = set(requested) if requested else available
    if (selected | set(additions) | set(renewals)) - available or not set(additions + renewals) <= selected:
        raise ValueError("each scheduled, new or renewed case must exist in the selected registry")
    if set(additions) & set(renewals):
        raise ValueError("a new case cannot renew an existing approval")
    common = inventory(shared / "lib")
    uncovered = {}
    cases = []
    for name in sorted(selected):
        case = shared / name
        checks = grade.load_checks(case)
        blocked = [check["name"] for check in checks
                   if check["kind"] in grade.TRIAL_CHECKS and check["kind"] != "verification_result"]
        if blocked:
            uncovered[name] = blocked
        cases.append(matched.Case(name, matched.digest({"case": inventory(case), "shared": common}),
                                  3 if name in additions or name in renewals else 1,
                                  sum(check["kind"] == "judge" for check in checks),
                                  run.case_timeout((case / "case.yaml").read_text(encoding="utf8"))))
    return cases, uncovered


def tool_inventory(root, tools):
    safe_path = str(tools / "bin") + ":/usr/local/bin:/usr/bin:/bin"
    env = {"HOME": str(Path.home()), "PATH": safe_path, "LANG": "C.UTF-8", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    commands = {"bwrap": ("--version",), "python3": ("--version",), "git": ("--version",),
                "bash": ("--version",), "node": ("--version",), "npm": ("--version",),
                "java": ("-version",), "elan": ("toolchain", "list"),
                "claude": ("--version",), "opencode": ("--version",)}
    versions = {}
    for name, flags in commands.items():
        exe = shutil.which(name, path=safe_path)
        if not exe:
            raise ValueError(f"required evaluation tool is unavailable: {name}")
        tool_env = env if name == "elan" else {**env, "HOME": str(root)}
        if name == "java":
            result = subprocess.run([exe, *flags], env=tool_env, capture_output=True, text=True, timeout=15, check=True)
            output = result.stderr
        else:
            output = command([exe, *flags], cwd=root, env=tool_env, timeout=15)
        if not output.strip():
            raise ValueError(f"required evaluation tool did not identify itself: {name}")
        versions[name] = {"version": output.strip(), "sha256": bytes_digest(Path(exe))}
    scripts = Path(__file__).resolve().parents[2] / "skills/formal-verify/scripts"
    for name in ("tla", "rust"):
        actual = command(["bash", str(scripts / "setup.sh"), name], cwd=root, env=env)
        versions[name] = {"version": actual.splitlines()[0]}
    return versions


def stage_package(source, plugin, harness):
    if harness == "opencode":
        copy_package(source, plugin)
    else:
        plugin.mkdir()
        for name in (".claude-plugin", "skills"):
            shutil.copytree(source / name, plugin / name, symlinks=True)
        for name in ("LICENSE", "README.md", "CHANGES.md"):
            shutil.copy2(source / name, plugin / name)
    if {path.parent.name for path in (plugin / "skills").glob("*/SKILL.md")} != SKILLS:
        raise ValueError("the staged package did not contain the expected skill entries")


def confirm_package(harness, sandbox, tools, workspace, plugin, env):
    if harness == "claude":
        args = [str(tools / "bin/claude"), "plugin", "validate", "--strict", "--json", str(plugin)]
        result = evidence.strict_object(command(sandbox.command(args), cwd=workspace, env=env))
        names = {name.split(":", 1)[1] for name in result["provides"]["skills"]}
        if result["success"] is not True or names != SKILLS:
            raise ValueError("native CLI did not validate the staged plugin skills")
    else:
        run.opencode_env(env, workspace.parent, plugin, workspace.parent)
        args = [str(tools / "bin/opencode"), "debug", "config", "--standalone"]
        layers = json.loads(command(sandbox.command(args), cwd=workspace, env=env), object_pairs_hook=evidence.unique_fields)
        policies = [layer["info"] for layer in layers if layer["type"] == "document"]
        plugins = [uri for policy in policies for uri in policy.get("plugins", [])]
        permission = {rule["action"]: rule["effect"] for policy in policies for rule in policy.get("permissions", [])
                      if rule["resource"] == "*"}
        if plugins != [plugin.as_uri()] or any(permission.get(tool) != "deny" for tool in run.OPENCODE_DENIED):
            raise ValueError("portable CLI did not select the staged plugin and expected tool policy")
        load = ["node", "--input-type=module", "--eval", PORTABLE_SKILLS, (plugin / "opencode.mjs").as_uri()]
        skills = json.loads(command(sandbox.command(load), cwd=workspace, env=env))
        if {item["id"]: item["path"] for item in skills} != {
                name: str(plugin / "skills" / name / "SKILL.md") for name in SKILLS}:
            raise ValueError("the portable plugin did not load the staged skill files")
    return sorted(SKILLS)


def rehearse_runner(source, harness, tools, scratch, private_roots):
    case = source / "evals" / PROBE_CASE
    scratch.mkdir(mode=0o700)
    home = scratch / "home"
    workspace, plugin = home / "cwd", home / "plugin"
    workspace.mkdir(parents=True)
    (home / ".local/bin").mkdir(parents=True)
    stage_package(source, plugin, harness)
    installed = inventory(plugin)
    env = run.agent_env(home)
    env.update({"PATH": str(tools / "bin") + ":/usr/local/bin:/usr/bin:/bin", "TMPDIR": "/tmp",
                "OPENCODE_DISABLE_AUTOUPDATE": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    command(["bash", str(case / "scaffold.sh")], cwd=workspace, env=env)
    hidden = (case / "case.yaml", case / "checks.json")
    for path in hidden:
        if not path.read_bytes():
            raise ValueError("private fixture criteria must be readable by the controller")
        if (workspace / path.name).exists() or (home / path.name).exists():
            raise ValueError("scaffold copied private criteria into the agent's home")
    sandbox = isolated_trial.Sandbox(home, tools, private_roots)
    confirmed = confirm_package(harness, sandbox, tools, workspace, plugin, env)
    recipes = run.trial_recipes(case, workspace, plugin)
    with isolated_trial.start_trial(home, tools, recipes, env, time.monotonic() + 30,
                                    (*private_roots, *hidden), agent_network=False) as (trial, wrap, finish):
        mock = ["/usr/bin/python3", "-I", "-c", MOCK_AGENT, harness, *map(str, hidden)]
        events = command(wrap(mock), cwd=workspace, env=env)
        finish()
        lines = events.splitlines()
        if harness == "opencode" and run.stream_status(harness, lines, strict=True)[0] != "completed":
            raise ValueError("mocked portable stream did not complete")
        parsed = transcript.READERS[harness](lines, str(workspace))
        observations = grade.trial_observations(case, parsed, workspace, trial, completed=True)
        if not observations["checks"] or any(check["status"] != grade.PASS for check in observations["checks"]):
            raise ValueError(f"independent fixture observation failed for {harness}: {observations['checks']}")
    return {"package_inventory": matched.digest(installed), "skills": confirmed, "observations": observations["checks"],
            "private_criteria": "readable by controller, denied to mock agent", "agent_network": "disabled"}


def dry_run(repository, revisions, tools, out, models, requested, additions, renewals):
    tools = Path(tools).resolve(strict=True)
    if sys.platform != "linux" or not tools.is_dir():
        raise ValueError("the offline rehearsal needs a dedicated Linux tool directory")
    out = Path(out)
    out.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="afv-rehearsal-") as temporary:
        root = Path(temporary).resolve(strict=True)
        for name in matched.REVISIONS:
            archive(repository, revisions[name], root / name)
        shared = (root / "candidate/evals").rename(root / "criteria")
        (root / "baseline/evals").rename(root / "baseline-criteria")
        for name in matched.REVISIONS:
            (root / name / "evals").symlink_to(shared, target_is_directory=True)
        cases, uncovered = select_cases(shared, requested, additions, renewals)
        tools_seen = tool_inventory(root, tools)
        installed = {harness: {} for harness in matched.HARNESSES}
        for harness in matched.HARNESSES:
            for revision in matched.REVISIONS:
                installed[harness][revision] = rehearse_runner(
                    root / revision, harness, tools, root / f"{harness}-{revision}", (root, out.resolve()),
                )
        inventories = {harness: {revision: info["package_inventory"] for revision, info in packages.items()}
                       for harness, packages in installed.items()}
        tools_by_harness = {harness: matched.digest({name: info for name, info in tools_seen.items()
                                                     if name == harness or name not in matched.HARNESSES})
                            for harness in matched.HARNESSES}
        manifest = matched.build_schedule(revisions, inventories, models, tools_by_harness, cases)
        matched.save_document(out / "manifest.json", manifest)
        matched.save_document(out / "preflight.json", {"model_calls": 0, "judge_calls": 0, "tools": tools_seen,
                                                       "installed": installed, "unattributed_execution": uncovered,
                                                       "independent_coverage_complete": not uncovered,
                                                       "manifest_digest": matched.digest(manifest)})
    return manifest["counts"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--tools", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--claude-model", required=True)
    parser.add_argument("--opencode-model", required=True)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--new-case", action="append", default=[])
    parser.add_argument("--renew-case", action="append", default=[])
    args = parser.parse_args()
    try:
        revisions = {"baseline": args.baseline, "candidate": args.candidate}
        models = {"claude": args.claude_model, "opencode": args.opencode_model}
        counts = dry_run(args.repository, revisions, args.tools, args.out, models,
                         args.case, args.new_case, args.renew_case)
    except (grade.UsageError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError) as error:
        parser.exit(2, f"could not rehearse matched evaluations: {error}\n")
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
