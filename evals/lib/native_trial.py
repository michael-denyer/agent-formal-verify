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
from dataclasses import asdict
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import case_definition
import eval_json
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


class SpendReceiptError(ValueError):
    """A paid-capable process did not prove it stayed within its reservation."""


def record_spend(path, result, model, limit):
    if not isinstance(result, dict) or result.get("type") != "result":
        raise SpendReceiptError(
            "the native subprocess did not provide a terminal spend receipt"
        )
    try:
        matched.save_document(path, result)
    except OSError as error:
        raise SpendReceiptError(
            "the native spend receipt could not be saved"
        ) from error
    except (TypeError, ValueError) as error:
        raise SpendReceiptError("the native spend receipt is malformed") from error
    try:
        confirm_model([result], model)
    except (ValueError, TypeError, KeyError) as error:
        raise SpendReceiptError(str(error)) from error
    usage = result.get("modelUsage")
    if (
        not isinstance(usage, dict)
        or set(usage) != {model}
        or not isinstance(usage[model], dict)
    ):
        raise SpendReceiptError(
            "the native spend receipt does not identify the reserved model"
        )
    amounts = (result.get("total_cost_usd"), usage[model].get("costUSD"))
    micros_values = []
    for amount in amounts:
        if type(amount) not in (int, float):
            raise SpendReceiptError(
                "the native spend receipt does not identify both costs"
            )
        cost = Decimal(str(amount))
        if not cost.is_finite() or cost.is_signed():
            raise SpendReceiptError("the native spend receipt contains an invalid cost")
        micros_values.append(
            (cost * 1_000_000).to_integral_value(rounding=ROUND_CEILING)
        )
    micros, model_micros = micros_values
    if micros != model_micros:
        raise SpendReceiptError(
            "the native spend receipt reports conflicting total and model costs"
        )
    if micros > limit:
        raise SpendReceiptError(
            f"native spend {micros} micros exceeded the reserved {limit} micros"
        )
    return result


def hold_spend(ledger, attempt, reason):
    matched.save_document(
        ledger.root / "native-spend-hold.json",
        {
            "row": attempt.row,
            "attempt": attempt.number,
            "trial": attempt.trial,
            "reason": reason,
        },
    )


def dollars(micros):
    whole, fraction = divmod(micros, 1_000_000)
    return f"{whole}.{fraction:06d}"


def command(binary, plugin, case_text, model, *, spend_micros=None):
    fields = case_definition.yaml_fields(case_definition.execution_block(case_text), 2)
    turns = fields.get("max_turns", "")
    if not re.fullmatch(r"[1-9][0-9]*", turns):
        raise ValueError("a native trial requires a positive max_turns")
    tool_name = r"[A-Za-z][a-zA-Z0-9_:-]*"
    allowed = case_definition.yaml_inline_list(
        fields.get("allowed_tools", ""), "allowed tools", tool_name
    )
    disallowed = case_definition.yaml_inline_list(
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
        args.extend(("--max-budget-usd", dollars(spend_micros)))
    return [*args, "--", case_definition.case_prompt(case_text).rstrip("\n")]


def native_graders(case_text):
    """Read the validated native criteria for use after execution attribution."""
    rows = case_definition.yaml_section(case_text.splitlines(), "graders")
    for lines in case_definition.yaml_grader_blocks(rows):
        fields = case_definition.yaml_fields(lines, 4)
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
    if case_definition.yaml_text_value(raw):
        return raw
    raise ValueError("unsupported native grader scalar")


def target(fields, field, trace, reply, workspace):
    parsed = case_definition.yaml_scope(fields.get(field, "last_message"))
    if parsed is None:
        raise ValueError("unsupported native grader target")
    scope, path = parsed
    if scope == "trace":
        return "trace", trace
    if scope in {"reply", "last_message"}:
        return "reply", reply or None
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
    manifest = eval_json.strict_object(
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


def terminal_reply(events):
    results = [event for event in events if event.get("type") == "result"]
    if (
        len(results) != 1
        or not isinstance(results[0].get("result"), str)
        or not results[0]["result"].strip()
    ):
        raise ValueError("native stream needs a terminal explanation text")
    return results[0]["result"]


def confirm_model(events, model):
    for event in events:
        if event.get("type") == "assistant":
            message = event.get("message")
            if not isinstance(message, dict):
                raise ValueError("native assistant message is malformed")
            actual = message.get("model")
            if actual not in (None, model, "<synthetic>"):
                raise ValueError("native response used an unscheduled model")
        if event.get("type") == "result" and "modelUsage" in event:
            usage = event["modelUsage"]
            if not isinstance(usage, dict) or set(usage) - {model}:
                raise ValueError(
                    "native terminal usage identifies an unscheduled model"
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
    regex_runtime,
    rationale=None,
):
    """Retain native transcript grades and gate all native explanation calls on evidence."""
    trace = events_path.read_text(encoding="utf8")
    with events_path.open("rb") as source:
        terminal, _ = run.stream_status("claude", source, strict=True)
        if terminal != "completed":
            return {name: grade.SKIP for name, _, _, _ in native_graders(case_text)}
        source.seek(0)
        events = list(transcript.strict_events(source))
    reply = terminal_reply(events)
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
            [regex_runtime, "-e", program],
            env={},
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
        verdict, reason = (
            judging.evaluate(judge, {"criteria": criterion, "focus": focus}, subject)
            if may_judge and subject
            else (grade.SKIP, "no judge, evidence or text for this explanation")
        )
        results[name] = verdict
        if rationale is not None:
            rationale[name] = {"status": verdict, "reason": reason}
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
    definition = case_definition.scheduled_case(case)
    if (definition.row.digest, definition.row.checks_digest) != (
        row["case_digest"],
        row["checks_digest"],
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
    recipes = run.trial_recipes(definition.checks, workspace, plugin)
    events_path = attempt.directory / "events.jsonl"
    with isolated_trial.start_trial(
        home,
        tools,
        recipes,
        env,
        deadline,
        (checkout, case),
        trial_id=attempt.trial,
        historical_case=row["case"],
    ) as capture:
        launched = False
        try:
            with capture as (trial, wrap):
                shared = checkout / "evals"
                names = [
                    item["name"] for item in reservation.manifest["inputs"]["cases"]
                ]
                definitions, _ = rehearse.select_cases(shared, names, [], [])
                inventory = rehearse.required_checkers(shared, definitions)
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
                actual = eval_json.strict_object(
                    rehearse.command(
                        wrap(checkers), cwd=workspace, env=env, deadline=deadline
                    )
                )
                if matched.digest(actual) != row["tools_digest"]:
                    raise ValueError(
                        "native checker inventory changed after scheduling"
                    )
                definition.validate_launch(case)
                args = command(
                    tools / "bin/claude",
                    plugin,
                    dict(definition.inputs)["case.yaml"].decode("utf8"),
                    row["model"],
                    spend_micros=spend_micros,
                )
                timeout = rehearse.remaining(deadline)
                matched.save_document(
                    attempt.directory / "native-agent-intent.json",
                    {"model": row["model"], "spend_micros": spend_micros},
                )
                launched = True
                status, reason = run.launch(
                    wrap(args),
                    {**env, **provider_env},
                    workspace,
                    events_path,
                    attempt.directory / "stderr.txt",
                    timeout,
                )
            with events_path.open("rb") as source:
                stream = list(transcript.strict_events(source))
                source.seek(0)
                lines = source.readlines()
            terminal = [event for event in stream if event.get("type") == "result"]
            record_spend(
                attempt.directory / "agent-usage.json",
                terminal[0] if len(terminal) == 1 else None,
                row["model"],
                spend_micros,
            )
        except SpendReceiptError:
            raise
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            subprocess.SubprocessError,
        ) as error:
            if not launched:
                raise
            raise SpendReceiptError(
                f"native agent usage could not be retained: {error}"
            ) from error
        if status == "completed":
            status, reason = run.stream_status("claude", lines, strict=True)
        if status == "completed":
            try:
                confirm_loaded(stream, plugin, row["model"])
                confirm_model(stream, row["model"])
                terminal_reply(stream)
            except (ValueError, TypeError, KeyError) as error:
                status, reason = "unscored", str(error)
        parsed = transcript.read_claude(lines, str(workspace))
        with processes.deadline_until(deadline):
            observations = grade.trial_observations(
                case,
                parsed,
                workspace,
                trial,
                completed=status == "completed",
                harness="claude",
                checks=definition.checks,
                case_digest=definition.row.digest,
            )
        trial.publish(events_path, observations)
    observations["row"] = row["id"]
    return status, reason, observations


PORTABLE_GRADING = """
import json
import sys
from pathlib import Path

case, source, events, workspace, completed = sys.argv[1:]
sys.path.insert(0, str(Path(source) / "evals/lib"))
import case_definition
import grade
import transcript

with Path(events).open("rb") as lines:
    stream = transcript.read_stream("claude", lines, workspace, strict=True)
grades, run = grade.grade(
    case, "claude", stream, workspace, probe_workspace=True,
    executable_checks=completed == "yes", matched=True,
    checks=case_definition.scheduled_case(Path(case)).checks,
)
print(json.dumps(grade.document("claude", grades, run)))
"""


def portable_grades(case, checkout, tools, events, workspace, status, deadline):
    """Grade workspace code in a network-disabled jail and judge only from its completed stream."""
    home = workspace.parent
    sandbox = isolated_trial.Sandbox(home, tools, (checkout.parent, events.parent))
    env = {
        "HOME": str(home),
        "TMPDIR": "/tmp",
        **isolated_trial.tool_environment(tools),
    }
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
    return eval_json.strict_object(output)


def judge_portable(case, events, workspace, grades, judge, *, harness):
    if judge is not None:
        with events.open("rb") as source:
            stream = transcript.read_stream(
                harness, source, str(workspace), strict=True
            )
        if stream.status != "completed" or stream.attribution is None:
            raise ValueError("portable judging requires a completed strict transcript")
        parsed = stream.attribution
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


def validate_charge(row, charge, agent_micros, judges):
    criteria = row["native_judge_criteria"] + row["portable_judge_criteria"]
    if (
        type(agent_micros) is not int
        or agent_micros < 1
        or charge["agent_sessions"] != 1
        or criteria * len(judges) > charge["judge_calls"]
        or agent_micros + criteria * sum(judge["usd_micros"] for judge in judges)
        > charge["usd_micros"]
    ):
        raise ValueError(
            "reservation must cover the agent and every possible judge retry"
        )


def judge_configuration(options):
    pairs = (
        (options.judge_model, options.judge_spend_micros),
        (options.judge_retry_model, options.judge_retry_spend_micros),
    )
    judges = []
    for model, micros in pairs:
        if model is None and micros is None:
            continue
        if (
            not model
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", model)
            or not micros
            or micros < 1
        ):
            raise ValueError(
                "each judge model needs a positive per-attempt spend limit"
            )
        judges.append({"model": model, "usd_micros": micros})
    if judges and options.judge_model is None:
        raise ValueError("a judge retry requires a primary judge")
    return judges


def bound_judge(attempt, tools, provider, judges, deadline):
    if not judges:
        return None
    home = attempt.directory / "judge-home"
    home.mkdir(mode=0o700)
    commands = [
        (
            str(tools / "bin/claude"),
            "--print",
            "--output-format",
            "json",
            "--model",
            spec["model"],
            "--tools",
            "",
            "--max-turns",
            "1",
            "--no-session-persistence",
            "--setting-sources",
            "",
            "--max-budget-usd",
            dollars(spec["usd_micros"]),
        )
        for spec in judges
    ]
    environment = {
        **run.agent_env(home),
        **provider,
        "CLAUDE_CODE_MAX_RETRIES": "0",
        "PATH": isolated_trial.tool_search_path(tools),
    }
    calls = 0

    def receipt(label, output):
        nonlocal calls
        calls += 1
        spec = judges[0] if label == "judge" else judges[1]
        try:
            parsed = eval_json.strict_object(output) if output else None
        except (ValueError, TypeError) as error:
            raise SpendReceiptError("malformed native judge spend receipt") from error
        result = record_spend(
            attempt.directory / f"judge-usage-{calls}.json",
            parsed,
            spec["model"],
            spec["usd_micros"],
        )
        if (
            result.get("subtype") != "success"
            or result.get("is_error") is not False
            or result.get("stop_reason") not in (None, "end_turn")
            or not isinstance(result.get("result"), str)
        ):
            return None
        return result["result"]

    return judging.Judge(
        commands[0],
        commands[1] if len(commands) == 2 else None,
        deadline=deadline,
        environment=environment,
        cwd=home,
        receipt=receipt,
    )


def bind_configuration(ledger, provider, judges, agent_spend_micros):
    try:
        ledger.ensure_spend_available()
    except ValueError as error:
        raise SpendReceiptError(str(error)) from error
    settings = {
        "endpoint": matched.digest(
            provider.get("ANTHROPIC_BASE_URL", "anthropic-default")
        ),
        "judges": judges,
        "agent_spend_micros": agent_spend_micros,
    }
    path = ledger.root / "native-configuration.json"
    if path.is_symlink():
        raise ValueError("native campaign configuration must be a private regular file")
    if path.exists():
        if matched.read_document(path) != settings:
            raise ValueError(
                "native campaign judge, endpoint or agent spend settings changed on resume"
            )
    else:
        if any(
            ledger.rows[record["row"]]["harness"] == "claude"
            for record in ledger.records
        ):
            raise ValueError(
                "native campaign configuration is missing after a prior reservation"
            )
        matched.save_document(path, settings)


def run_reserved(
    reservation,
    attempt,
    checkout,
    tools,
    provider_env,
    *,
    spend_micros,
    judges=(),
):
    """Execute, attribute and then grade a reserved native row."""
    record = reservation.record_for(attempt)
    row = reservation.rows[attempt.row]
    validate_charge(row, record["charge"], spend_micros, judges)
    try:
        status, reason, observations = execute(
            reservation,
            attempt,
            checkout,
            tools,
            provider_env,
            spend_micros=spend_micros,
        )
    except SpendReceiptError as error:
        hold_spend(reservation, attempt, str(error))
        reservation.complete(attempt, "unscored")
        return "unscored", str(error)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        reservation.complete(attempt, "failed")
        return "failed", str(error)
    regex_runtime = shutil.which("bun", path=isolated_trial.tool_search_path(tools))
    if regex_runtime is None:
        reservation.complete(attempt, "unscored", observations=observations)
        return (
            "unscored",
            "native grading requires the rehearsed JavaScriptCore runtime",
        )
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
        judge = (
            bound_judge(attempt, tools, provider_env, judges, deadline)
            if verified
            else None
        )
        rationale = {}
        with processes.deadline_until(deadline):
            portable = portable_grades(
                case, checkout, tools, events, workspace, status, deadline
            )
            matched.save_document(attempt.directory / "portable-grades.json", portable)
            portable = judge_portable(
                case, events, workspace, portable, judge, harness=row["harness"]
            )
            matched.save_document(attempt.directory / "portable-grades.json", portable)
            native = score(
                text,
                checks,
                workspace,
                events,
                journal,
                row,
                observations,
                judge,
                regex_runtime=regex_runtime,
                rationale=rationale,
            )
        matched.save_document(attempt.directory / "native-grades.json", native)
        matched.save_document(
            attempt.directory / "native-judge-evidence.json", rationale
        )
        reservation.complete(
            attempt,
            status,
            native=native,
            portable={item["name"]: item["status"] for item in portable["checks"]},
            observations=observations,
        )
    except SpendReceiptError as error:
        hold_spend(reservation, attempt, str(error))
        reservation.complete(attempt, "unscored", observations=observations)
        return "unscored", str(error)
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
    parser.add_argument("--judge-model")
    parser.add_argument("--judge-spend-micros", type=int)
    parser.add_argument("--judge-retry-model")
    parser.add_argument("--judge-retry-spend-micros", type=int)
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
        judges = judge_configuration(options)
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
                validate_charge(row, asdict(charge), options.agent_spend_micros, judges)
                bind_configuration(ledger, provider, judges, options.agent_spend_micros)
                attempt = ledger.reserve(row_id, charge, reason=options.reason)
                status, reason = run_reserved(
                    ledger,
                    attempt,
                    source / row["revision"],
                    options.tools.resolve(strict=True),
                    provider,
                    spend_micros=options.agent_spend_micros,
                    judges=judges,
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
