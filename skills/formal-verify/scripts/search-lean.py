#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Search a finite domain for a refutation of a frozen Lean theorem.

The version 1 request uses the argument shape of refute.py. Each Nat is
replaced by an inclusive [start, stop] range in theorem binder order.

Exit 0 reports a replayed counterexample. Exit 1 reports a checked finite
miss. Exits 2, 3 and 4 mean invalid input, an unavailable prerequisite and
an inconclusive search respectively. Only exits 0 and 1 save evidence.
"""

import argparse
import itertools
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout, suppress
from pathlib import Path

# Avoid caches in the installed copy before loading local modules.
sys.dont_write_bytecode = True
import lean
import lean_mutations
import mutate
import processes
import refute
import runner

DEFAULT_LIMIT = 256
MAX_LIMIT = 4096
DEFAULT_TIMEOUT = 120
HIT_FILES = ("candidate.json", "refutation.json", "domain.json")
MISS_FILES = ("finite-certificate.lean", "finite-rows.json", "domain.json")
STATUSES = {
    "counterexample_checked": 0,
    "finite_domain_checked": 1,
    "invalid_input": 2,
    "unavailable": 3,
    "inconclusive": 4,
}


def read_document(raw):
    try:
        return json.loads(raw, object_pairs_hook=refute.unique_object)
    except (ValueError, UnicodeError) as error:
        raise refute.BadInput(f"invalid search JSON: {error}") from error


def nat_range(bounds):
    if (not isinstance(bounds, list) or len(bounds) != 2
            or any(type(bound) is not int or bound < 0 for bound in bounds)
            or bounds[0] > bounds[1]):
        raise refute.BadInput("expected an inclusive [start, stop] range of natural numbers")
    return tuple(bounds)


def parse_domain(document):
    if not isinstance(document, dict) or not isinstance(document.get("inputs"), list):
        raise refute.BadInput("expected a versioned search request with an inputs array")
    # The existing candidate schema checks the common version, label and name.
    refute.load_candidate(json.dumps({**document, "inputs": []}))
    result = []
    for argument in document["inputs"]:
        if isinstance(argument, list) and (not argument or isinstance(argument[0], list)):
            result.append([nat_range(bounds) for bounds in argument])
        else:
            result.append(nat_range(argument))
    return result


def canonical_rows(domain, limit):
    dimensions = [bounds for argument in domain
                  for bounds in (argument if isinstance(argument, list) else [argument])]
    count = math.prod(stop - start + 1 for start, stop in dimensions)
    if count > limit:
        raise refute.Rejected(f"domain has more than {limit} tuples")
    for row in itertools.product(*(range(start, stop + 1) for start, stop in dimensions)):
        values = iter(row)
        yield [[next(values) for _ in argument] if isinstance(argument, list) else next(values)
               for argument in domain]


def analysis_json(prepared, operation, *args, library=None, stdin=None):
    return json.loads(refute.analysis_tool(prepared.pin, operation, *args, library=library, stdin=stdin),
                      object_pairs_hook=refute.unique_object)


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def screen(work, prepared, theorem, plan, expected):
    data = analysis_json(prepared, "search-screen-terms", prepared.module, theorem,
                         library=prepared.library, stdin=json_bytes(plan))
    if (not isinstance(data, list) or any(
        not isinstance(item, list) or len(item) != 2 or not isinstance(item[1], str)
        or not item[1] for item in data
    )):
        raise refute.Rejected("invalid declaration-derived search terms")
    verify_rows([item[0] for item in data], expected)
    terms = [
        f'{json.dumps("[" + json.dumps(row) + ",")} ++ toString (decide ({term})) ++ "]"'
        for row, term in data
    ]
    checks = []
    for start in range(0, len(terms), 64):
        # Short lists keep Lean's code generator within its recursion limit.
        body = ",\n  ".join(terms[start:start + 64])
        checks.append(f'\n\n#eval IO.println ("[" ++ String.intercalate "," [\n  {body}\n] ++ "]")\n')
    check = work / "Screen.lean"
    check.write_bytes(prepared.mutant_source + "".join(checks).encode("utf-8"))
    result = processes.run_captured(["elan", "run", prepared.pin, "lean", check.name],
                                    cwd=work, timeout=DEFAULT_TIMEOUT, encoding="utf-8")
    if result.returncode:
        raise refute.Rejected(f"Lean screening did not complete: {result.stdout}{result.stderr}")
    rows = []
    for line in result.stdout.splitlines():
        batch = json.loads(line)
        if not isinstance(batch, list):
            raise refute.Rejected("Lean screen returned a malformed batch")
        rows.extend(batch)
    return rows


def verify_rows(reported, expected, stage="Lean screen"):
    # JSON comparison also rejects Boolean values masquerading as Nat 0 or 1.
    if json.dumps(reported) != json.dumps(expected):
        raise refute.Rejected(f"{stage} did not enumerate the exact domain in order")


def check_screen(values, rows):
    if (not isinstance(values, list) or any(
        not isinstance(item, list) or len(item) != 2 or type(item[1]) is not bool for item in values
    )):
        raise refute.Rejected("Lean screen did not report a Boolean for every domain row")
    verify_rows([item[0] for item in values], rows)
    return next((row for row, hit in values if hit), None)


def prove_miss(work, prepared, theorem, rows):
    data = analysis_json(prepared, "search-negative-terms", prepared.module, theorem,
                         library=prepared.library, stdin=json_bytes(rows))
    if not isinstance(data, list) or any(
        not isinstance(item, list) or len(item) != 3
        or any(not isinstance(term, str) or not term for term in item[1:]) for item in data
    ):
        raise refute.Rejected("invalid declaration-derived negative propositions")
    verify_rows([item[0] for item in data], rows, "Lean negative propositions")
    names = [f"search_no_refutation_{index}" for index in range(len(rows))]
    theorems = "".join(f"\n\ntheorem {name} : {item[1]} := by decide"
                       for name, item in zip(names, data, strict=True))
    replay = work / "finite"
    proof = prepared.mutant_source + (theorems + "\n").encode("utf-8")
    model = refute.copy_project(prepared.baseline, replay, prepared.model.name, proof)
    refute.checked(replay, model)
    library = replay / ".lake/build/lib/lean"
    compiled = refute.compiled_files(library)
    refute.require_compiled_environment(replay, model, prepared.mutant_env)
    expected = [entry[2] for entry in data]
    actual = analysis_json(prepared, "search-keys", prepared.module,
                           library=library, stdin=json_bytes(names))
    if actual != expected:
        raise refute.Rejected("kernel-replayed propositions differ from the selected finite domain")
    if model.read_bytes() != proof or refute.compiled_files(library) != compiled:
        raise refute.Rejected("staged finite certificate changed during checking")
    return proof


def replay_hit(work, prepared, document, first, deadline):
    candidate_path = work / "replay-candidate.json"
    candidate = json_bytes({**document, "inputs": first})
    candidate_path.write_bytes(candidate)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise refute.Rejected("deadline before independent counterexample replay")
    command = [sys.executable, "-E", "-S", "-B", str(refute.HERE / "refute.py"),
               str(prepared.mutation_path), str(candidate_path), "--json", "--timeout", str(remaining)]
    # refute.py has its own child worker and clean build directory. It receives
    # the remaining time from the search, never a fresh deadline.
    result = processes.run_captured(command, timeout=remaining, encoding="utf-8")
    report = json.loads(result.stdout, object_pairs_hook=refute.unique_object)
    if (result.returncode != 0 or report["status"] != "counterexample_checked"
            or report["kind"] != "lean_refutation" or report["version"] != 1
            or report["inputs"] != first or report["theorem"] != document["theorem"]
            or report["mutation"] != document["mutation"]
            or report["statement_sha256"] != refute.digest(prepared.statement.encode())
            or report["digests"].get(str(candidate_path.resolve())) != refute.digest(candidate)
            or candidate_path.read_bytes() != candidate
            or report["evidence"]["original_opposite"]["kernel_replay"] != "pass"
            or report["evidence"]["mutant"]["kernel_replay"] != "pass"
            or report["toolchain"]["executables"] != prepared.tool_inputs
            or any(report["digests"].get(path) != digest for path, digest in prepared.before.items()
                   if path != str(prepared.request_path))):
        raise refute.Rejected("the proposed tuple did not independently replay on the same inputs")
    return candidate, report


def search(mutations, request, work, limit, deadline):
    try:
        raw = request.read_bytes()
    except OSError as error:
        raise refute.BadInput(f"cannot read search request: {error}") from error
    document = read_document(raw)
    domain = parse_domain(document)
    rows = list(canonical_rows(domain, limit))
    prepared = refute.prepare(mutations, request, document, raw, work)
    shapes = analysis_json(prepared, "search-signature", prepared.module, document["theorem"],
                           library=prepared.library)
    actual = [len(argument) if isinstance(argument, list) else None for argument in domain]
    if json.dumps(shapes) != json.dumps(actual):
        raise refute.BadInput("domain shape differs from the selected theorem's arguments")
    values = screen(work, prepared, document["theorem"], document["inputs"], rows)
    first = check_screen(values, rows)
    report = {
        "kind": "lean_search", "version": 1, "request": document,
        "target": str(prepared.model), "mutation_file": str(mutations), "max_tuples": limit,
        "proposed": len(rows), "screened": len(values), "digests": prepared.before,
        "statement_sha256": refute.digest(prepared.statement.encode()),
        "edit": {"offset": len(prepared.edit.original[:prepared.edit.start].encode("utf-8")),
                 "before_sha256": refute.digest(prepared.edit.old.encode("utf-8")),
                 "after_sha256": refute.digest(prepared.edit.new.encode("utf-8"))},
        "toolchain": {"pin": prepared.pin, "version": prepared.version, "executables": prepared.tool_inputs},
    }
    if first is not None:
        candidate, replay = replay_hit(work, prepared, document, first, deadline)
        files = {"candidate.json": candidate, "refutation.json": json_bytes(replay)}
        report.update(status="counterexample_checked", replayed=1,
                      scope="The selected tuple refutes the frozen theorem under this exact edit.")
    else:
        # Rebuild the domain independently of the Lean enumeration and Boolean output.
        rows = list(canonical_rows(parse_domain(read_document(raw)), limit))
        verify_rows([item[0] for item in values], rows)
        proof = prove_miss(work, prepared, document["theorem"], rows)
        row_bytes = json_bytes(rows)
        files = {"finite-certificate.lean": proof, "finite-rows.json": row_bytes}
        report.update(status="finite_domain_checked", replayed=len(rows),
                      certificate_sha256=refute.digest(proof), rows_sha256=refute.digest(row_bytes),
                      scope="The replayed propositions cover only the requested finite domain under this exact edit.")
    files["domain.json"] = raw
    for filename, data in files.items():
        (work / filename).write_bytes(data)
    report["evidence"] = list(files)
    report["evidence_sha256"] = {filename: refute.digest(data) for filename, data in files.items()}
    prepared.verify_unchanged()
    return report


def incomplete(status, reason):
    return {"kind": "lean_search", "version": 1, "status": status, "reason": str(reason)}


def worker(mutations, request, work, limit, deadline):
    try:
        with processes.deadline_until(deadline):
            return search(mutations, request, work, limit, deadline)
    except refute.BadInput as error:
        return incomplete("invalid_input", error)
    except mutate.Stopped as error:
        return incomplete("invalid_input", error.reason)
    except runner.Unavailable as error:
        return incomplete("unavailable", error)
    except (ValueError, OSError, subprocess.TimeoutExpired, KeyError, TypeError,
            lean.CheckError, lean_mutations.AnalysisError, lean_mutations.AnalysisTimeout) as error:
        return incomplete("inconclusive", error)


def publish(destination, work, report, deadline):
    destination.mkdir(mode=0o700)
    created = []
    try:
        for filename in report["evidence"]:
            data = (work / filename).read_bytes()
            if refute.digest(data) != report["evidence_sha256"][filename]:
                raise refute.Rejected(f"staged evidence changed before publication: {filename}")
            path = destination / filename
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)
        if time.monotonic() >= deadline:
            raise refute.Rejected("deadline before evidence could be saved")
        runner.atomic_write(destination / "result.json", json.dumps(report, sort_keys=True) + "\n")
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        with suppress(OSError):
            destination.rmdir()
        raise


def validate_worker_report(report, code):
    if (not isinstance(report, dict) or report.get("kind") != "lean_search"
            or type(report.get("version")) is not int or report["version"] != 1
            or report.get("status") not in STATUSES or STATUSES[report["status"]] != code):
        raise refute.Rejected("worker did not return a complete versioned search result")
    if code in (0, 1):
        files = HIT_FILES if code == 0 else MISS_FILES
        fingerprints = report.get("evidence_sha256")
        if (report.get("evidence") != list(files) or not isinstance(fingerprints, dict)
                or set(fingerprints) != set(files)
                or not isinstance(report.get("digests"), dict) or not report["digests"]
                or any(type(report.get(key)) is not int or report[key] < 1
                       for key in ("proposed", "screened", "replayed"))
                or report["proposed"] != report["screened"]
                or report["replayed"] != (1 if code == 0 else report["screened"])
                or (code == 1 and (
                    report.get("certificate_sha256") != fingerprints["finite-certificate.lean"]
                    or report.get("rows_sha256") != fingerprints["finite-rows.json"]
                ))):
            raise refute.Rejected("worker reported completion without complete checked evidence")


def run_search(args, deadline):
    inputs = [args.mutations.absolute(), args.domain.absolute()]
    lexical = [*inputs, *(path.resolve() for path in inputs)]
    for mutation in (inputs[0], inputs[0].resolve()):
        model = mutation.with_suffix(".lean")
        lexical.extend((model, model.with_suffix(".statements")))
        project = mutate.project_root(model, "lean-toolchain")
        if project is not None:
            lexical.extend(project / name for name in (*refute.PROJECT_FILES, "lakefile.lean"))
    locations = {str(path): str(path.resolve()) for path in lexical}
    with tempfile.TemporaryDirectory(prefix="afv-lean-search-") as temporary:
        env = {key: value for key, value in os.environ.items() if not key.startswith(("LEAN_", "LAKE_"))}
        env["TMPDIR"] = temporary
        env["LEAN_ANALYSIS_CACHE"] = str(Path(temporary) / "analysis")
        command = [sys.executable, "-E", "-S", "-B", str(Path(__file__).resolve()), "--worker",
                   *(locations[str(path)] for path in inputs), temporary, str(args.max_tuples), str(deadline)]
        done = processes.run_captured(command, timeout=max(0, deadline - time.monotonic()), env=env, encoding="utf-8")
        if done.stderr:
            print(done.stderr, end="", file=sys.stderr)
        report = json.loads(done.stdout, object_pairs_hook=refute.unique_object)
        validate_worker_report(report, done.returncode)
        if any(str(path.resolve()) != locations[str(path)] for path in lexical):
            raise refute.Rejected("lexical launch paths changed during search")
        if done.returncode in (0, 1):
            mutation_path, request_path = (Path(locations[str(path)]) for path in inputs)
            model = mutation_path.with_suffix(".lean")
            project = mutate.project_root(model, "lean-toolchain")
            if project is None or report["digests"] != refute.snapshot(project, model, mutation_path, request_path):
                raise refute.Rejected("inputs changed before evidence could be saved")
            if report["evidence_sha256"]["domain.json"] != report["digests"][str(request_path)]:
                raise refute.Rejected("saved domain differs from the checked request")
            report["paths"] = locations
            publish(args.out, Path(temporary), report, deadline)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mutations", type=Path)
    parser.add_argument("domain", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="new directory for completed search evidence")
    parser.add_argument("--max-tuples", type=int, default=DEFAULT_LIMIT,
                        help=f"maximum tuples (default {DEFAULT_LIMIT}, ceiling {MAX_LIMIT})")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help=f"end-to-end deadline in seconds (default and ceiling {DEFAULT_TIMEOUT})")
    args = parser.parse_args()
    if not 1 <= args.max_tuples <= MAX_LIMIT or not 0 < args.timeout <= DEFAULT_TIMEOUT:
        report = incomplete("invalid_input", f"require 1 to {MAX_LIMIT} tuples and a timeout up to {DEFAULT_TIMEOUT}s")
    elif args.out.exists() or args.out.is_symlink():
        report = incomplete("invalid_input", "evidence output must be a new directory")
    else:
        try:
            report = run_search(args, time.monotonic() + args.timeout)
        except (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            report = incomplete("inconclusive", error)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return STATUSES[report["status"]]


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        with processes.signal_cleanup(), redirect_stdout(sys.stderr):
            report = worker(*(Path(value) for value in sys.argv[2:5]), int(sys.argv[5]), float(sys.argv[6]))
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        sys.exit(STATUSES[report["status"]])
    runner.run(main)
