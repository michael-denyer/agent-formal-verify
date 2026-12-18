#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Repeat the same evaluation cases across models and save each result."""

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import grade
import judging
import run


def result_row(model, name, repeat, checks, result, *, require_observations=False):
    directory = result.directory
    events = directory / "events.jsonl"
    stderr = directory / "stderr.txt"
    scaffold = directory / "scaffold.log"
    status, problem = result.status, result.problem
    verdicts = result.grades["checks"] if result.grades else []
    if result.grades and [row["name"] for row in verdicts] != [
        check["name"] for check in checks
    ]:
        if status == "completed":
            status, problem = (
                "unscored",
                "the case's checks changed during the comparison",
            )
        verdicts = []
    skill = []
    substantive = []
    for index, check in enumerate(checks):
        verdict = verdicts[index]["status"] if verdicts else None
        if check["kind"] == "skill":
            if verdict != grade.PASS and result.status != "completed":
                verdict = None
            skill.append(
                {"name": check["name"], "skill": check["skill"], "status": verdict}
            )
        else:
            substantive.append(verdict)

    counts = {
        label: substantive.count(verdict)
        for label, verdict in (
            ("passed", grade.PASS),
            ("failed", grade.FAIL),
            ("skipped", grade.SKIP),
        )
    }
    if status == "completed" and not (counts["passed"] or counts["failed"]):
        status, problem = "unscored", "no substantive criterion received a pass or fail"
    row = {
        "model": model,
        "case": name,
        "repeat": repeat,
        "status": status,
        "problem": problem,
        "criteria_total": len(substantive),
        "score": counts if status == "completed" else None,
        "checks_skipped": counts["skipped"] if verdicts else None,
        "skill_checks": skill,
        "run_dir": str(directory),
        "workspace": str(directory / "home/cwd")
        if (directory / "home/cwd").is_dir()
        else None,
        "events": str(events) if events.is_file() else None,
        "stderr": str(stderr) if stderr.is_file() else None,
        "scaffold_log": str(scaffold) if scaffold.is_file() else None,
        "grades": str(directory / "grades.json") if result.grades else None,
    }
    if result.observations is not None:
        row["observations"] = str(directory / "observations.json")
    if require_observations or result.observations is not None:
        row["raw_score"] = row["score"]
        observed = (result.observations or {}).get("checks", [])
        required = [
            check["name"] for check in checks if check["kind"] in grade.TRIAL_CHECKS
        ]
        if status == "completed" and (
            not required
            or [check["name"] for check in observed] != required
            or any(check["status"] != grade.PASS for check in observed)
        ):
            row.update(
                status="unscored",
                problem="independent execution attribution did not pass",
                score=None,
            )
    return row


def summaries(models, checks_by_case, repeats, rows):
    grouped = {(model, name): [] for model in models for name in checks_by_case}
    for row in rows:
        grouped[row["model"], row["case"]].append(row)
    summaries = []
    for (model, name), group in grouped.items():
        scores = [row["score"] for row in group if row["score"] is not None]
        total = sum(check["kind"] != "skill" for check in checks_by_case[name])
        passes = [score["passed"] for score in scores]
        skills = [check["status"] for row in group for check in row["skill_checks"]]
        summaries.append(
            {
                "model": model,
                "case": name,
                "expected_runs": repeats,
                "scored_runs": len(scores),
                "failed_runs": sum(row["status"] == "failed" for row in group),
                "timed_out_runs": sum(row["status"] == "timeout" for row in group),
                "unscored_runs": sum(row["status"] == "unscored" for row in group),
                "pending_runs": repeats - len(group),
                "passed_criteria": sum(passes),
                "scored_criteria_total": total * len(scores),
                "skipped_criteria": sum(row["checks_skipped"] or 0 for row in group),
                "criteria_per_run": total,
                "score_min": min(passes, default=None),
                "score_max": max(passes, default=None),
                "all_pass_runs": passes.count(total),
                "skill_checks": {
                    "passed": skills.count(grade.PASS),
                    "failed": skills.count(grade.FAIL),
                    "unavailable": skills.count(None),
                },
            }
        )
    return summaries


def write_report(path, document):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf8", dir=path.parent, delete=False
    ) as handle:
        staged = Path(handle.name)
        try:
            json.dump(document, handle, indent=2)
            handle.write("\n")
            handle.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def print_repeat(row):
    score = row["score"]
    outcome = (
        f"{score['passed']}/{row['criteria_total']} substantive checks, {score['skipped']} skipped"
        if score
        else row["problem"]
    )
    skills = ", ".join(
        f"{check['skill']} {check['status'] or 'unavailable'}"
        for check in row["skill_checks"]
    )
    if row["status"] != "completed" and row["checks_skipped"]:
        outcome += f", {row['checks_skipped']} substantive skips"
    print(
        f"{row['model']} | {row['case']} | repeat {row['repeat']} | {row['status']}: {outcome}"
        f" | skill: {skills or 'no skill check'} | {row['run_dir']}",
        flush=True,
    )


def print_summary(summary):
    spread = "unavailable"
    if summary["scored_runs"]:
        spread = f"{summary['score_min']}–{summary['score_max']}/{summary['criteria_per_run']}"
    skills = summary["skill_checks"]
    print(
        f"{summary['model']} | {summary['case']}: "
        f"{summary['passed_criteria']}/{summary['scored_criteria_total']} substantive checks passed, "
        f"{summary['skipped_criteria']} substantive skips across all attempts | "
        f"{summary['scored_runs']}/{summary['expected_runs']} runs scored, {summary['failed_runs']} failed, "
        f"{summary['timed_out_runs']} timed out, {summary['unscored_runs']} unscored | "
        f"score range {spread}, all pass {summary['all_pass_runs']}/{summary['expected_runs']} | "
        f"skill checks: {skills['passed']} passed, {skills['failed']} failed, {skills['unavailable']} unavailable"
    )


def compare(args, root, models, checks_by_case, judge):
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    path = out / "comparison.json"
    rows = []
    document = {
        "harness": args.harness,
        "root": str(root),
        "models": models,
        "cases": list(checks_by_case),
        "repeats": args.runs,
        "out_dir": str(out),
        "probe_workspace": args.probe_workspace,
        "judge_protocol": args.judge_protocol if judge else None,
        "local_qwen_url": run.LOCAL_QWEN_URL if args.local_qwen else None,
        "runs": rows,
        "summary": summaries(models, checks_by_case, args.runs, rows),
    }
    if args.isolated_tools is not None:
        document["isolated_tools"] = str(args.isolated_tools.resolve())
    with path.open("x", encoding="utf8") as handle:
        handle.write(json.dumps(document, indent=2) + "\n")
    for model in models:
        for name, checks in checks_by_case.items():
            for repeat in range(1, args.runs + 1):
                result = run.run_case(
                    root,
                    name,
                    args.harness,
                    model,
                    out,
                    judge,
                    args.real_home,
                    probe_workspace=args.probe_workspace,
                    local_qwen=args.local_qwen and model == run.LOCAL_QWEN_MODEL,
                    isolated_tools=args.isolated_tools,
                    checks=checks,
                )
                row = result_row(
                    model,
                    name,
                    repeat,
                    checks,
                    result,
                    require_observations=args.isolated_tools is not None,
                )
                rows.append(row)
                document["summary"] = summaries(models, checks_by_case, args.runs, rows)
                write_report(path, document)
                print_repeat(row)
    for summary in document["summary"]:
        print_summary(summary)
    print(f"COMPARISON {path}")
    return int(any(row["status"] != "completed" for row in rows))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    run.add_arguments(parser)
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        help="model identifier (repeat for each model)",
    )
    parser.add_argument(
        "--local-qwen",
        action="store_true",
        help="add the local Qwen 4 provider on port 8000",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="output directory for comparison.json and run directories",
    )
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        run.validate_options(args)
        models = list(
            dict.fromkeys(
                [*args.model, *([run.LOCAL_QWEN_MODEL] if args.local_qwen else [])]
            )
        )
        if not models or any(not model.strip() for model in models):
            raise ValueError("provide at least one non-empty --model or --local-qwen")
        checks_by_case = {
            name: grade.load_checks(root / "evals" / name)
            for name in run.case_names(root, args.case)
        }
        if not checks_by_case:
            raise ValueError(f"no evaluation cases found under {root / 'evals'}")
        judge = judging.from_args(args)
    except (grade.UsageError, ValueError) as error:
        parser.error(str(error))
    try:
        return compare(args, root, models, checks_by_case, judge)
    except FileExistsError as error:
        print(
            f"compare.py: {error}; give each comparison its own --out directory",
            file=sys.stderr,
        )
        return 2
    except OSError as error:
        print(f"compare.py: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
