# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Construct the native Claude Code command used by evidence-first evaluations."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import evidence
import grade
import isolated_trial
import judging
import matched
import processes
import rehearse
import run
import transcript
import trial_evidence


def command(binary, plugin, case_text, model, *, spend_micros=None):
    fields = rehearse.yaml_fields(rehearse.run.execution_block(case_text), 2)
    turns = fields.get("max_turns", "")
    if not re.fullmatch(r"[1-9][0-9]*", turns):
        raise ValueError("a native trial requires a positive max_turns")
    tool_name = r"[A-Za-z][a-zA-Z0-9_:-]*"
    allowed = rehearse.yaml_inline_list(
        fields.get("allowed_tools", ""), "allowed tools", tool_name
    )
    disallowed = rehearse.yaml_inline_list(
        fields.get("disallowed_tools", ""), "disallowed tools", tool_name
    )
    args = [
        str(binary),
        "--print",
        "--verbose",
        "--output-format",
        "stream-json",
        "--no-session-persistence",
        "--plugin-dir",
        str(plugin),
        "--model",
        model,
        "--max-turns",
        turns,
    ]
    if allowed:
        args.extend(("--tools", ",".join(allowed), "--allowedTools", ",".join(allowed)))
    if disallowed:
        args.extend(("--disallowedTools", ",".join(disallowed)))
    if spend_micros is not None:
        if type(spend_micros) is not int or spend_micros < 1:
            raise ValueError("native execution needs a positive agent spend limit")
        whole, fraction = divmod(spend_micros, 1_000_000)
        args.extend(("--max-budget-usd", f"{whole}.{fraction:06d}"))
    return [*args, "--", rehearse.run.case_prompt(case_text).rstrip("\n")]


def native_graders(case_text):
    """Read the validated native criteria for use after execution attribution."""
    rows = rehearse.yaml_section(case_text.splitlines(), "graders")
    for lines in rehearse.yaml_grader_blocks(rows):
        fields = rehearse.yaml_fields(lines, 4)
        name = fields["name"].strip("'\"")
        kind = fields["type"].strip("'\"")
        yield name, kind, fields, lines


def scalar(raw, lines, field):
    """Read the simple YAML scalars accepted for the reviewed native graders."""
    if raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1].replace("''", "'")
    if raw.startswith('"') and raw.endswith('"'):
        value = json.loads(raw)
        if isinstance(value, str):
            return value
    if raw in (">", "|"):
        marker = next(
            index
            for index, line in enumerate(lines)
            if line.startswith(f"    {field}:")
        )
        body = []
        for line in lines[marker + 1 :]:
            if line.startswith("      "):
                body.append(line[6:].rstrip())
            elif line.strip():
                break
        if not body or any(not line or line[0].isspace() for line in body):
            raise ValueError("unsupported wrapped native grader text")
        return (" " if raw == ">" else "\n").join(body)
    if rehearse.yaml_text_value(raw):
        return raw
    raise ValueError("unsupported native grader scalar")


def target(fields, field, trace, reply, workspace):
    scope = fields.get(field, "last_message").strip("'\"")
    if scope == "trace":
        return "trace", trace
    if scope in {"reply", "last_message"}:
        return "reply", reply or None
    if not rehearse.yaml_scope(scope):
        raise ValueError("unsupported native grader target")
    path = re.search(r"path:\s*(['\"]?)([^'\"}]+)\1\s*}", scope)[2].strip()
    try:
        file = evidence.source_path(workspace, path)
        return f"file:{path}", file.read_text(encoding="utf8")
    except (OSError, ValueError):
        return f"file:{path}", None


def attributed(row, checks, observation, events_path, journal_path):
    required = {
        check["name"] for check in checks if check["kind"] in grade.TRIAL_CHECKS
    }
    observed = observation.get("checks", [])
    if (
        observation.get("row") != row["id"]
        or row["checks_digest"] != matched.digest(checks)
        or not required
        or len(observed) != len(required)
        or {item["name"] for item in observed} != required
        or any(item["status"] != grade.PASS for item in observed)
    ):
        return False
    trial_evidence.verify_journal(
        journal_path,
        observation["trial"],
        events_path,
        evidence.file_sha256(events_path),
        observation,
        row,
    )
    return True


def confirm_loaded(events, plugin, model):
    """Bind the native stream to the selected plugin copy and resolved model."""
    (init,) = [
        event
        for event in events
        if (event.get("type"), event.get("subtype")) == ("system", "init")
    ]
    manifest = evidence.strict_object(
        (plugin / ".claude-plugin/plugin.json").read_text(encoding="utf8")
    )
    loaded = [item for item in init["plugins"] if item["path"] != "builtin"]
    if (
        len(loaded) != 1
        or loaded[0]["path"] != str(plugin)
        or loaded[0]["name"] != manifest["name"]
        or loaded[0]["version"] != manifest["version"]
        or init["model"] != model
        or not {
            f"{manifest['name']}:{skill.parent.name}"
            for skill in (plugin / "skills").glob("*/SKILL.md")
        }
        <= set(init["skills"])
    ):
        raise ValueError(
            "native stream does not identify the scheduled plugin and model"
        )


def score(
    case_text,
    checks,
    workspace,
    events_path,
    journal_path,
    row,
    observation,
    judge,
    *,
    node,
):
    """Retain native transcript grades and gate all native explanation calls on evidence."""
    trace = events_path.read_text(encoding="utf8")
    lines = trace.splitlines()
    terminal, _ = run.stream_status("claude", lines, strict=True)
    if terminal != "completed":
        return {name: grade.SKIP for name, _, _, _ in native_graders(case_text)}
    events = [evidence.strict_object(line) for line in lines]
    (last,) = [event for event in events if event.get("type") == "result"]
    reply = last.get("result")
    tools = {
        block.get("name")
        for event in events
        if event.get("type") == "assistant"
        for block in event["message"]["content"]
        if block.get("type") == "tool_use"
    }
    results = {}
    regexes = {}
    explanations = {}
    for name, kind, fields, block in native_graders(case_text):
        if kind == "tool_used":
            results[name] = (
                grade.PASS
                if scalar(fields["tool"], block, "tool") in tools
                else grade.FAIL
            )
        elif kind == "regex":
            _, subject = target(fields, "target", trace, reply, workspace)
            if subject is None:
                results[name] = grade.SKIP
            else:
                regexes[name] = [scalar(fields["pattern"], block, "pattern"), subject]
        elif kind == "llm":
            focus, subject = target(fields, "focus", trace, reply, workspace)
            explanations[name] = (
                focus,
                subject,
                scalar(fields["criteria"], block, "criteria"),
            )
        else:
            raise ValueError(f"unsupported native grader {kind}")
    if regexes:
        program = (
            "const input = JSON.parse(require('fs').readFileSync(0));"
            "process.stdout.write(JSON.stringify(Object.fromEntries(Object.entries(input).map("
            "([name, [pattern, subject]]) => [name, new RegExp(pattern).test(subject)]))));"
        )
        done = processes.run_captured(
            [node, "-e", program],
            input=json.dumps(regexes).encode("utf8"),
            encoding="utf8",
            timeout=15,
        )
        if done.returncode:
            raise ValueError("native regex grading failed")
        results.update(
            {
                name: grade.PASS if value else grade.FAIL
                for name, value in json.loads(done.stdout).items()
            }
        )
    may_judge = judge is not None and attributed(
        row, checks, observation, events_path, journal_path
    )
    for name, (focus, subject, criterion) in explanations.items():
        results[name] = (
            judging.evaluate(judge, {"criteria": criterion, "focus": focus}, subject)[0]
            if may_judge and subject
            else grade.SKIP
        )
    return results


def execute(reservation, attempt, checkout, tools, provider_env, *, spend_micros):
    """Run one reserved native agent and seal independent observations before grading."""
    record = reservation.record_for(attempt)
    row = reservation.rows[attempt.row]
    if (
        row["harness"] != "claude"
        or record["outcome"] is not None
        or record["charge"]["agent_sessions"] != 1
        or type(spend_micros) is not int
        or not 0 < spend_micros <= record["charge"]["usd_micros"]
    ):
        raise ValueError("native execution needs an unused native attempt reservation")
    if not set(provider_env) <= {
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
    }:
        raise ValueError("unsupported native provider environment")
    case = checkout / "evals" / row["case"]
    checks = grade.load_checks(case, strict=True)
    if (
        evidence.case_sha256(case) != row["case_digest"]
        or matched.digest(checks) != row["checks_digest"]
    ):
        raise ValueError("native evaluation criteria changed after scheduling")
    deadline = min(time.monotonic() + row["timeout_seconds"], attempt_deadline(record))
    home = attempt.directory / "home"
    workspace = home / "cwd"
    plugin = home / "plugin"
    workspace.mkdir(parents=True)
    (home / ".local/bin").mkdir(parents=True)
    rehearse.stage_package(checkout, plugin, "claude", workspace, deadline)
    if matched.digest(evidence.inventory(plugin)) != row["package_digest"]:
        raise ValueError("native package changed after scheduling")
    env = run.agent_env(home)
    env["PATH"] = isolated_trial.tool_search_path(tools)
    rehearse.command(
        ["bash", str(case / "scaffold.sh")], cwd=workspace, env=env, deadline=deadline
    )
    recipes = run.trial_recipes(case, workspace, plugin)
    events_path = attempt.directory / "events.jsonl"
    with isolated_trial.start_trial(
        home, tools, recipes, env, deadline, (checkout, case), trial_id=attempt.trial
    ) as (trial, wrap, finish):
        cases = [
            matched.Case(**item) for item in reservation.manifest["inputs"]["cases"]
        ]
        inventory = rehearse.required_checkers(checkout / "evals", cases)
        checkers = [
            "/usr/bin/python3",
            "-I",
            "-c",
            rehearse.CHECKER_INVENTORY,
            json.dumps(inventory),
            "claude",
            str(deadline),
            isolated_trial.tool_search_path(tools),
        ]
        actual = evidence.strict_object(
            rehearse.command(wrap(checkers), cwd=workspace, env=env, deadline=deadline)
        )
        if matched.digest(actual) != row["tools_digest"]:
            raise ValueError("native checker inventory changed after scheduling")
        args = command(
            tools / "bin/claude",
            plugin,
            (case / "case.yaml").read_text(encoding="utf8"),
            row["model"],
            spend_micros=spend_micros,
        )
        status, reason = run.launch(
            wrap(args),
            {**env, **provider_env},
            workspace,
            events_path,
            attempt.directory / "stderr.txt",
            rehearse.remaining(deadline),
        )
        finish()
        lines = events_path.read_text(encoding="utf8").splitlines()
        if status == "completed":
            status, reason = run.stream_status("claude", lines, strict=True)
        if status == "completed":
            confirm_loaded(
                [evidence.strict_object(line) for line in lines], plugin, row["model"]
            )
        parsed = transcript.read_claude(lines, str(workspace))
        observations = grade.trial_observations(
            case,
            parsed,
            workspace,
            trial,
            completed=status == "completed",
            harness="claude",
        )
        trial.seal(events_path, observations)
    observations["row"] = row["id"]
    return status, reason, observations


PORTABLE_GRADING = """
import json
import sys
from pathlib import Path

case, source, events, workspace, completed = sys.argv[1:]
sys.path.insert(0, str(Path(source) / "evals/lib"))
import grade

with Path(events).open(encoding="utf8") as stream:
    grades, run = grade.grade(
        case, "claude", stream, workspace, probe_workspace=True,
        executable_checks=completed == "yes",
    )
print(json.dumps(grade.document("claude", grades, run)))
"""


def portable_grades(case, checkout, tools, events, workspace, status, judge, deadline):
    """Grade workspace code in a network-disabled jail and judge only from its completed stream."""
    home = workspace.parent
    sandbox = isolated_trial.Sandbox(home, tools, (checkout.parent, events.parent))
    env = {
        "HOME": str(home),
        "TMPDIR": "/tmp",
        "PATH": isolated_trial.tool_search_path(tools),
    }
    for variable, relative in (
        ("ELAN_HOME", "elan"),
        ("RUSTUP_HOME", "rustup"),
        ("KANI_HOME", "kani"),
        ("TLC_CACHE", "tlc"),
    ):
        if (tools / relative).is_dir():
            env[variable] = str(tools / relative)
    command = [
        *sandbox.prefix,
        "--ro-bind",
        str(home),
        str(home),
        "--ro-bind",
        str(checkout.parent),
        str(checkout.parent),
        "--ro-bind",
        str(events),
        "/trial-events",
        "--",
        "/usr/bin/python3",
        "-IB",
        "-c",
        PORTABLE_GRADING,
        str(case),
        str(checkout),
        "/trial-events",
        str(workspace),
        "yes" if status == "completed" else "no",
    ]
    output = rehearse.command(command, cwd=workspace, env=env, deadline=deadline)
    grades = evidence.strict_object(output)
    if judge is not None:
        with events.open(encoding="utf8") as stream:
            parsed = transcript.read_claude(stream, str(workspace))
        criteria = {
            check["name"]: check
            for check in grade.load_checks(case, strict=True)
            if check["kind"] == "judge"
        }
        for item in grades["checks"]:
            if item["name"] in criteria:
                item["status"], item["reason"] = grade.check_judge(
                    criteria[item["name"]], parsed, judge
                )
    return grades


def run_reserved(
    reservation,
    attempt,
    checkout,
    tools,
    provider_env,
    *,
    spend_micros,
    native_judge=None,
    portable_judge=None,
):
    """Execute, attribute and then grade a reserved native row."""
    record = reservation.record_for(attempt)
    row = reservation.rows[attempt.row]
    planned = sum(
        row[criteria] * (1 + int(judge.retry is not None))
        for criteria, judge in (
            ("native_judge_criteria", native_judge),
            ("portable_judge_criteria", portable_judge),
        )
        if judge is not None
    )
    if planned > record["charge"]["judge_calls"]:
        raise ValueError("native trial does not reserve all possible judge invocations")
    try:
        status, reason, observations = execute(
            reservation,
            attempt,
            checkout,
            tools,
            provider_env,
            spend_micros=spend_micros,
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        reservation.complete(attempt, "failed")
        return "failed", str(error)
    node = shutil.which("node", path=isolated_trial.tool_search_path(tools))
    if node is None:
        reservation.complete(attempt, "unscored", observations=observations)
        return "unscored", "native grading requires the rehearsed Node executable"
    case = checkout / "evals" / row["case"]
    text = (case / "case.yaml").read_text(encoding="utf8")
    checks = grade.load_checks(case, strict=True)
    events = attempt.directory / "events.jsonl"
    journal = attempt.directory / "command-events.jsonl"
    workspace = attempt.directory / "home/cwd"
    try:
        verified = status == "completed" and attributed(
            row, checks, observations, events, journal
        )
        deadline = attempt_deadline(record)
        with processes.deadline_until(deadline):
            portable = portable_grades(
                case,
                checkout,
                tools,
                events,
                workspace,
                status,
                portable_judge if verified else None,
                deadline,
            )
            native = score(
                text,
                checks,
                workspace,
                events,
                journal,
                row,
                observations,
                native_judge if verified else None,
                node=node,
            )
        matched.save_document(attempt.directory / "native-grades.json", native)
        matched.save_document(attempt.directory / "portable-grades.json", portable)
        reservation.complete(
            attempt,
            status,
            native=native,
            portable={item["name"]: item["status"] for item in portable["checks"]},
            observations=observations,
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        reservation.complete(attempt, "unscored", observations=observations)
        return "unscored", str(error)
    return status, reason


def attempt_deadline(record):
    elapsed = max(0, time.time_ns() - record["reserved_at_ns"]) / 1_000_000_000
    remaining = record["charge"]["seconds"] - elapsed
    if remaining <= 0:
        raise TimeoutError("native attempt ran out of reserved time")
    return time.monotonic() + remaining


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in (
        "manifest",
        "preflight",
        "budget",
        "charge",
        "tools",
        "out",
    ):
        parser.add_argument(f"--{option}", type=Path, required=True)
    parser.add_argument(
        "--repository", type=Path, default=Path(__file__).resolve().parents[2]
    )
    parser.add_argument("--agent-spend-micros", type=int, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--retry-row")
    parser.add_argument("--reason")
    judging.add_arguments(parser)
    options = parser.parse_args()
    try:
        manifest = matched.validated_manifest(matched.read_document(options.manifest))
        preflight = matched.read_document(options.preflight)
        if (
            preflight.get("manifest_digest") != matched.digest(manifest)
            or preflight.get("independent_coverage_complete") is not True
            or preflight.get("unattributed_execution") != {}
        ):
            raise ValueError(
                "native execution requires a matching preflight with complete independent coverage"
            )
        budget = matched.Budget(**matched.read_document(options.budget))
        charge = matched.Charge(**matched.read_document(options.charge))
        judge = judging.from_args(options)
        configured = {
            "ANTHROPIC_BASE_URL": os.environ.get("ANTHROPIC_BASE_URL"),
            "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY"),
            "ANTHROPIC_AUTH_TOKEN": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
        }
        provider = {name: value for name, value in configured.items() if value}
        if not ("ANTHROPIC_API_KEY" in provider or "ANTHROPIC_AUTH_TOKEN" in provider):
            raise ValueError(
                "native execution requires explicitly configured provider credentials"
            )
        revisions = manifest["inputs"]["revisions"]
        with (
            processes.signal_cleanup(),
            tempfile.TemporaryDirectory(prefix="afv-native-revisions-") as temporary,
        ):
            source = Path(temporary).resolve()
            shared = rehearse.stage_revisions(
                options.repository.resolve(strict=True),
                revisions,
                source,
                time.monotonic() + 120,
            )
            if (
                rehearse.confirm_controller(shared, source / "candidate")
                != preflight["controller"]
            ):
                raise ValueError(
                    "native controller differs from the rehearsed candidate"
                )
            with matched.Ledger(
                options.out, manifest, budget, resume=options.resume
            ) as ledger:
                remaining = ledger.missing()
                row_id = options.retry_row or (remaining[0] if remaining else None)
                if row_id is None:
                    return 0
                row = ledger.rows.get(row_id)
                if row is None or row["harness"] != "claude":
                    raise ValueError(
                        "the selected scheduled row does not use the native harness"
                    )
                attempt = ledger.reserve(row_id, charge, reason=options.reason)
                status, reason = run_reserved(
                    ledger,
                    attempt,
                    source / row["revision"],
                    options.tools.resolve(strict=True),
                    provider,
                    spend_micros=options.agent_spend_micros,
                    native_judge=judge,
                    portable_judge=judge,
                )
        print(
            json.dumps(
                {
                    "row": row_id,
                    "attempt": attempt.number,
                    "status": status,
                    "reason": reason,
                }
            )
        )
        return int(status != "completed")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        TimeoutError,
        subprocess.TimeoutExpired,
    ) as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
