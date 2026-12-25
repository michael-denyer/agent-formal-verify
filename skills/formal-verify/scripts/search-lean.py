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
import re
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout, suppress
from pathlib import Path
from types import SimpleNamespace

# Avoid caches in the installed copy before loading local modules.
sys.dont_write_bytecode = True
import runner  # isort: skip -- first, since it stops a Python that cannot load the others
import lean
import lean_mutations
import mutate
import processes
import refute
import storage

DEFAULT_LIMIT = 256
MAX_LIMIT = 4096
DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
SCREEN_MARKER = "AFV_SEARCH "
HIT_FILES = ("candidate.json", "refutation.json", "domain.json")
MISS_FILES = ("finite-certificate.lean", "finite-rows.json", "domain.json")
HIT_SCOPE = "The selected tuple refutes the frozen theorem under this exact edit."
MISS_SCOPE = "The replayed propositions cover only the requested finite domain under this exact edit."
REPLAY_PASSED = {"audit": "pass", "kernel_replay": "pass"}
COMPLETED_FIELDS = {
    "kind",
    "version",
    "status",
    "request",
    "target",
    "mutation_file",
    "max_tuples",
    "proposed",
    "screened",
    "replayed",
    "digests",
    "statement_sha256",
    "edit",
    "toolchain",
    "scope",
    "evidence",
    "evidence_sha256",
    "original_compilation_sha256",
}
MISS_FIELDS = {
    "certificate_sha256",
    "rows_sha256",
    "certificate_replay",
    "certificate_compilation_sha256",
}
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
    except (ValueError, UnicodeError, RecursionError) as error:
        raise refute.BadInput(f"invalid search JSON: {error}") from error


def nat_range(bounds):
    if (
        not isinstance(bounds, list)
        or len(bounds) != 2
        or any(type(bound) is not int or bound < 0 for bound in bounds)
        or bounds[0] > bounds[1]
    ):
        raise refute.BadInput(
            "expected an inclusive [start, stop] range of natural numbers"
        )
    return tuple(bounds)


def parse_domain(document):
    if (
        not isinstance(document, dict)
        or set(document) != {"version", "mutation", "theorem", "inputs"}
        or type(document["version"]) is not int
        or not isinstance(document["inputs"], list)
        or any(not isinstance(document[key], str) for key in ("mutation", "theorem"))
    ):
        raise refute.BadInput(
            "expected a versioned search request with an inputs array"
        )
    try:
        document["mutation"].encode("utf-8")
    except UnicodeError as error:
        raise refute.BadInput("mutation label must be valid Unicode") from error
    # The existing candidate schema checks the common version, label and name.
    refute.load_candidate(json.dumps({**document, "inputs": []}))
    result = []
    for argument in document["inputs"]:
        if isinstance(argument, list) and (
            not argument or isinstance(argument[0], list)
        ):
            result.append([nat_range(bounds) for bounds in argument])
        else:
            result.append(nat_range(argument))
    return result


def canonical_rows(domain, limit):
    dimensions = [
        bounds
        for argument in domain
        for bounds in (argument if isinstance(argument, list) else [argument])
    ]
    count = math.prod(stop - start + 1 for start, stop in dimensions)
    if count > limit:
        raise refute.Rejected(f"domain has more than {limit} tuples")
    for row in itertools.product(
        *(range(start, stop + 1) for start, stop in dimensions)
    ):
        values = iter(row)
        yield [
            [next(values) for _ in argument]
            if isinstance(argument, list)
            else next(values)
            for argument in domain
        ]


def analysis_json(prepared, operation, *args, library=None, stdin=None):
    return json.loads(
        refute.analysis_tool(
            prepared.pin, operation, *args, library=library, stdin=stdin
        ),
        object_pairs_hook=refute.unique_object,
    )


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode(
        "utf-8"
    )


def is_sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def checked_identity(prepared):
    return {
        "target": str(prepared.model),
        "mutation_file": str(prepared.mutation_path),
        "digests": prepared.before,
        "statement_sha256": refute.digest(prepared.statement.encode()),
        "edit": edit_identity(prepared.edit),
        "toolchain": {
            "pin": prepared.pin,
            "version": prepared.version,
            "executables": prepared.tool_inputs,
        },
    }


def edit_identity(edit):
    return {
        "offset": len(edit.original[: edit.start].encode("utf-8")),
        "before_sha256": refute.digest(edit.old.encode("utf-8")),
        "after_sha256": refute.digest(edit.new.encode("utf-8")),
    }


def screen(work, prepared, theorem, plan, expected):
    data = analysis_json(
        prepared,
        "search-screen-terms",
        prepared.module,
        theorem,
        library=prepared.library,
        stdin=json_bytes(plan),
    )
    if not isinstance(data, list) or any(
        not isinstance(item, list)
        or len(item) != 2
        or not isinstance(item[1], str)
        or not item[1]
        for item in data
    ):
        raise refute.Rejected("invalid declaration-derived search terms")
    verify_rows([item[0] for item in data], expected)
    terms = [
        f'{json.dumps("[" + json.dumps(row) + ",")} ++ toString (decide ({term})) ++ "]"'
        for row, term in data
    ]
    checks = []
    for start in range(0, len(terms), 64):
        # Short lists keep Lean's code generator within its recursion limit.
        body = ",\n  ".join(terms[start : start + 64])
        checks.append(
            f'\n\n#eval IO.println ("{SCREEN_MARKER}[" ++ String.intercalate "," [\n  {body}\n] ++ "]")\n'
        )
    screening = work / "screen"
    screening.mkdir()
    check = screening / "Screen.lean"
    check.write_bytes(prepared.mutant_source + "".join(checks).encode("utf-8"))
    result = processes.run_captured(
        ["elan", "run", prepared.pin, "lean", check.name],
        cwd=screening,
        timeout=MAX_TIMEOUT,
    )
    if result.returncode:
        output = result.stdout + result.stderr
        raise refute.Rejected(
            f"Lean screening did not complete (exit {result.returncode})"
            + (f": {output}" if output else "")
        )
    # Lean prints warnings and other messages on stdout too.
    batches = [
        line.removeprefix(SCREEN_MARKER)
        for line in result.stdout.splitlines()
        if line.startswith(SCREEN_MARKER)
    ]
    if len(batches) != len(checks):
        raise refute.Rejected("Lean screen did not return every batch")
    rows = []
    for line in batches:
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
    if not isinstance(values, list) or any(
        not isinstance(item, list) or len(item) != 2 or type(item[1]) is not bool
        for item in values
    ):
        raise refute.Rejected(
            "Lean screen did not report a Boolean for every domain row"
        )
    verify_rows([item[0] for item in values], rows)
    return next((row for row, hit in values if hit), None)


def negative_terms(prepared, theorem, rows):
    data = analysis_json(
        prepared,
        "search-negative-terms",
        prepared.module,
        theorem,
        library=prepared.library,
        stdin=json_bytes(rows),
    )
    if not isinstance(data, list) or any(
        not isinstance(item, list)
        or len(item) != 3
        or any(not isinstance(term, str) or not term for term in item[1:])
        for item in data
    ):
        raise refute.Rejected("invalid declaration-derived negative propositions")
    verify_rows([item[0] for item in data], rows, "Lean negative propositions")
    return data


def finite_source(source, data):
    terms = "".join(
        f"\n\ntheorem search_no_refutation_{index} : {item[1]} := by decide"
        for index, item in enumerate(data)
    )
    return source + (terms + "\n").encode("utf-8")


def compilation_digest(library):
    files = {
        str(path.relative_to(library)): value
        for path, value in refute.compiled_files(library).items()
    }
    if not files:
        raise refute.Rejected("missing staged Lean compilation")
    return refute.digest(json_bytes(files))


def verify_finite_keys(prepared, library, data):
    names = [f"search_no_refutation_{index}" for index in range(len(data))]
    expected = [entry[2] for entry in data]
    actual = analysis_json(
        prepared,
        "search-keys",
        prepared.module,
        library=library,
        stdin=json_bytes(names),
    )
    if actual != expected:
        raise refute.Rejected(
            "kernel-replayed propositions differ from the selected finite domain"
        )


def prove_miss(work, prepared, theorem, rows):
    data = negative_terms(prepared, theorem, rows)
    replay = work / "finite"
    proof = finite_source(prepared.mutant_source, data)
    model = refute.copy_project(prepared.baseline, replay, prepared.model.name, proof)
    refute.checked(replay, model)
    library = replay / ".lake/build/lib/lean"
    compiled = compilation_digest(library)
    refute.require_compiled_environment(replay, model, prepared.mutant_env)
    verify_finite_keys(prepared, library, data)
    if model.read_bytes() != proof or compilation_digest(library) != compiled:
        raise refute.Rejected("staged finite certificate changed during checking")
    return proof, compiled


def validate_explicit(report, candidate, identity, domain_path):
    request = refute.load_candidate(candidate)
    expected = {
        "kind": "lean_refutation",
        "version": 1,
        "status": "counterexample_checked",
        "mutation": request["mutation"],
        "theorem": request["theorem"],
        "inputs": request["inputs"],
        "target": identity["target"],
        "mutation_file": identity["mutation_file"],
        "statement_sha256": identity["statement_sha256"],
        "toolchain": identity["toolchain"],
        "edit": {
            "byte_offset": identity["edit"]["offset"],
            "old_sha256": identity["edit"]["before_sha256"],
            "new_sha256": identity["edit"]["after_sha256"],
        },
        "scope": "one tuple in the original and exactly selected mutated Lean model; no production claim",
    }
    fields = {*expected, "candidate", "digests", "paths", "evidence"}
    if (
        not isinstance(report, dict)
        or set(report) != fields
        or any(
            json_bytes(report.get(key)) != json_bytes(value)
            for key, value in expected.items()
        )
    ):
        raise refute.Rejected(
            "the proposed tuple did not independently replay on the same inputs"
        )
    paths = {
        name: fingerprint
        for name, fingerprint in identity["digests"].items()
        if name != domain_path
    }
    evidence = report.get("evidence")
    locations = report["paths"]
    if (
        not isinstance(report["candidate"], str)
        or report["candidate"] in paths
        or not isinstance(locations, dict)
        or any(
            locations.get(name) != str(Path(name).resolve())
            for name in (report["candidate"], report["target"], report["mutation_file"])
        )
        or report.get("digests")
        != {**paths, report["candidate"]: refute.digest(candidate)}
        or not isinstance(evidence, dict)
        or set(evidence) != {"original_opposite", "mutant", "unsatisfied"}
        or evidence["unsatisfied"] is not None
    ):
        raise refute.Rejected(
            "the explicit replay did not return the checked candidate and evidence"
        )
    for kind in ("original_opposite", "mutant"):
        proof = evidence[kind]
        if (
            not isinstance(proof, dict)
            or set(proof) != {*REPLAY_PASSED, "proposition", "source_sha256"}
            or any(proof[key] != value for key, value in REPLAY_PASSED.items())
            or not isinstance(proof["proposition"], str)
            or not proof["proposition"].strip()
            or not is_sha256(proof["source_sha256"])
        ):
            raise refute.Rejected("the explicit replay lacks a complete certificate")


def bind_explicit_proofs(prepared, report, theorem, values):
    result = analysis_json(
        prepared,
        "derive",
        prepared.module,
        theorem,
        json.dumps(values),
        library=prepared.library,
    )
    if (
        not isinstance(result, list)
        or len(result) != 2
        or any(not isinstance(item, str) or not item for item in result)
    ):
        raise refute.Rejected("invalid declaration-derived replay propositions")
    for kind, source, proposition in zip(
        ("original_opposite", "mutant"),
        (prepared.original_source, prepared.mutant_source),
        result,
    ):
        proof = report["evidence"][kind]
        expected_source = refute.certificate_source(source, proposition)
        if proof["proposition"] != proposition or proof[
            "source_sha256"
        ] != refute.digest(expected_source):
            raise refute.Rejected(
                "the explicit replay certificate differs from its selected proposition and model"
            )


def replay_hit(work, prepared, document, first, deadline):
    candidate_path = work / "replay-candidate.json"
    candidate = json_bytes({**document, "inputs": first})
    candidate_path.write_bytes(candidate)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise refute.Rejected("deadline before independent counterexample replay")
    command = [
        sys.executable,
        "-E",
        "-S",
        "-B",
        str(refute.HERE / "refute.py"),
        str(prepared.mutation_path),
        str(candidate_path),
        "--json",
        "--timeout",
        str(remaining),
    ]
    if (group := processes.checker_group()) is not None:
        command.extend(("--shared-checker-group", str(group)))
    # refute.py has its own child worker and clean build directory. It receives
    # the remaining time from the search, never a fresh deadline.
    result = processes.run_captured(command, timeout=remaining)
    if result.returncode != 0:
        try:
            reason = json.loads(result.stdout).get("reason", "")
        except ValueError:
            reason = result.stderr.strip()
        raise refute.Rejected(
            "the proposed tuple did not independently replay on the same inputs: "
            f"refute.py exited {result.returncode}" + (f": {reason}" if reason else "")
        )
    report = json.loads(result.stdout, object_pairs_hook=refute.unique_object)
    if (
        candidate_path.read_bytes() != candidate
        or not isinstance(report, dict)
        or report.get("candidate") != str(candidate_path.resolve())
    ):
        raise refute.Rejected(
            "the proposed tuple did not independently replay on the same inputs"
        )
    validate_explicit(
        report, candidate, checked_identity(prepared), str(prepared.request_path)
    )
    bind_explicit_proofs(prepared, report, document["theorem"], first)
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
    shapes = analysis_json(
        prepared,
        "search-signature",
        prepared.module,
        document["theorem"],
        library=prepared.library,
    )
    actual = [
        len(argument) if isinstance(argument, list) else None for argument in domain
    ]
    if json.dumps(shapes) != json.dumps(actual):
        raise refute.BadInput(
            "domain shape differs from the selected theorem's arguments"
        )
    values = screen(work, prepared, document["theorem"], document["inputs"], rows)
    first = check_screen(values, rows)
    report = {
        "kind": "lean_search",
        "version": 1,
        "request": document,
        "max_tuples": limit,
        "proposed": len(rows),
        "screened": len(values),
        **checked_identity(prepared),
        "original_compilation_sha256": compilation_digest(prepared.library),
    }
    if first is not None:
        candidate, replay = replay_hit(work, prepared, document, first, deadline)
        files = {"candidate.json": candidate, "refutation.json": json_bytes(replay)}
        report.update(status="counterexample_checked", replayed=1, scope=HIT_SCOPE)
    else:
        # Rebuild the domain independently of the Lean enumeration and Boolean output.
        rows = list(canonical_rows(parse_domain(read_document(raw)), limit))
        verify_rows([item[0] for item in values], rows)
        proof, compiled = prove_miss(work, prepared, document["theorem"], rows)
        row_bytes = json_bytes(rows)
        files = {"finite-certificate.lean": proof, "finite-rows.json": row_bytes}
        report.update(
            status="finite_domain_checked",
            replayed=len(rows),
            certificate_sha256=refute.digest(proof),
            rows_sha256=refute.digest(row_bytes),
            certificate_replay=REPLAY_PASSED,
            certificate_compilation_sha256=compiled,
            scope=MISS_SCOPE,
        )
    files["domain.json"] = raw
    for filename, data in files.items():
        (work / filename).write_bytes(data)
    report["evidence"] = list(files)
    report["evidence_sha256"] = {
        filename: refute.digest(data) for filename, data in files.items()
    }
    prepared.verify_unchanged()
    return report


def incomplete(status, reason):
    return {
        "kind": "lean_search",
        "version": 1,
        "status": status,
        "reason": str(reason),
    }


def worker(mutations, request, work, limit, deadline):
    try:
        with processes.deadline_until(deadline):
            return search(mutations, request, work, limit, deadline)
    except refute.BadInput as error:
        status, reason = "invalid_input", str(error)
    except mutate.Stopped as error:
        status, reason = "invalid_input", error.reason
    except runner.Unavailable as error:
        status, reason = "unavailable", str(error)
    except (
        ValueError,
        OSError,
        RuntimeError,
        subprocess.TimeoutExpired,
        KeyError,
        TypeError,
        lean.CheckError,
        lean_mutations.AnalysisError,
        lean_mutations.AnalysisTimeout,
    ) as error:
        status, reason = "inconclusive", str(error)
    return incomplete(status, refute.name_sources(reason, mutations, work))


def evidence_files(work, report):
    data = {}
    for name in report["evidence"]:
        path = work / name
        if not path.is_file() or path.is_symlink():
            raise refute.Rejected(f"expected a regular staged evidence file: {name}")
        payload = path.read_bytes()
        if not payload or refute.digest(payload) != report["evidence_sha256"][name]:
            raise refute.Rejected(f"staged evidence changed before publication: {name}")
        data[name] = payload
    return data


def publish(destination, files, report, deadline, verify_inputs):
    destination.mkdir(mode=0o700)
    created = []
    try:
        for filename, data in files.items():
            path = destination / filename
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)
        verify_inputs()
        evidence_files(destination, report)
        if time.monotonic() >= deadline:
            raise refute.Rejected("deadline before evidence could be saved")
        runner.atomic_write(
            destination / "result.json", json.dumps(report, sort_keys=True) + "\n"
        )
    except BaseException:
        for path in created:
            with suppress(OSError):
                path.unlink(missing_ok=True)
        with suppress(OSError):
            destination.rmdir()
        raise


def validate_worker_report(report, code):
    if (
        not isinstance(report, dict)
        or report.get("kind") != "lean_search"
        or type(report.get("version")) is not int
        or report["version"] != 1
        or report.get("status") not in STATUSES
        or STATUSES[report["status"]] != code
    ):
        raise refute.Rejected(
            "worker did not return a complete versioned search result"
        )
    if code not in (0, 1):
        return
    fields = COMPLETED_FIELDS if code == 0 else COMPLETED_FIELDS | MISS_FIELDS
    if set(report) != fields:
        raise refute.Rejected(
            "worker reported completion without complete checked evidence"
        )
    files = HIT_FILES if code == 0 else MISS_FILES
    fingerprints = report["evidence_sha256"]
    if (
        report["evidence"] != list(files)
        or not isinstance(fingerprints, dict)
        or set(fingerprints) != set(files)
        or not all(map(is_sha256, fingerprints.values()))
        or not isinstance(report["digests"], dict)
        or not report["digests"]
        or any(
            type(report[key]) is not int or report[key] < 1
            for key in ("proposed", "screened", "replayed", "max_tuples")
        )
        or report["proposed"] != report["screened"]
        or report["replayed"] != (1 if code == 0 else report["screened"])
        or report["scope"] != (HIT_SCOPE if code == 0 else MISS_SCOPE)
    ):
        raise refute.Rejected("worker reported inconsistent checked evidence")
    if code == 1 and (
        report["certificate_sha256"] != fingerprints["finite-certificate.lean"]
        or report["rows_sha256"] != fingerprints["finite-rows.json"]
        or not is_sha256(report["certificate_compilation_sha256"])
        or report["certificate_replay"] != REPLAY_PASSED
    ):
        raise refute.Rejected(
            "worker reported inconsistent finite certificate evidence"
        )
    validate_identity(report)


def validate_identity(report):
    if not is_sha256(report["statement_sha256"]) or not is_sha256(
        report["original_compilation_sha256"]
    ):
        raise refute.Rejected("worker did not identify the frozen statement")
    edit = report["edit"]
    if (
        not isinstance(edit, dict)
        or set(edit) != {"offset", "before_sha256", "after_sha256"}
        or type(edit["offset"]) is not int
        or edit["offset"] < 0
        or not is_sha256(edit["before_sha256"])
        or not is_sha256(edit["after_sha256"])
        or edit["before_sha256"] == edit["after_sha256"]
    ):
        raise refute.Rejected("worker did not identify the exact edit")
    toolchain = report["toolchain"]
    if (
        not isinstance(toolchain, dict)
        or set(toolchain) != {"pin", "version", "executables"}
        or any(
            not isinstance(toolchain[name], str) or not toolchain[name].strip()
            for name in ("pin", "version")
        )
        or not isinstance(toolchain["executables"], dict)
        or set(toolchain["executables"]) != {"lean", "lake", "leanchecker"}
        or not all(map(is_sha256, toolchain["executables"].values()))
    ):
        raise refute.Rejected("worker did not identify the exact Lean toolchain")


def live_model(report, mutation_path, request_path):
    model = mutation_path.with_suffix(".lean")
    project = mutate.project_root(model, "lean-toolchain")
    if project is None or report["digests"] != refute.snapshot(
        project, model, mutation_path, request_path
    ):
        raise refute.Rejected("inputs changed before evidence could be saved")
    return model, project


def verify_publication_inputs(report, mutation_path, request_path, locations, env):
    toolchain = report["toolchain"]
    pin = toolchain["pin"]
    if not lean.installed(pin):
        raise refute.Rejected("checked Lean toolchain disappeared before publication")
    status, prefix, errors = lean.step(
        ["elan", "run", pin, "lean", "--print-prefix"], merge=False, env=env
    )
    version_status, version, version_errors = lean.step(
        ["elan", "run", pin, "lean", "--version"], merge=False, env=env
    )
    if status or version_status:
        raise refute.Rejected(
            "cannot check the Lean toolchain before publication: "
            f"lean --print-prefix exited {status}, lean --version exited {version_status}\n"
            f"{errors}{version_errors}".rstrip()
        )
    if version.strip() != toolchain["version"] or any(
        refute.digest((Path(prefix.strip()) / "bin" / name).read_bytes()) != fingerprint
        for name, fingerprint in toolchain["executables"].items()
    ):
        raise refute.Rejected("checked Lean toolchain changed before publication")
    verify_locations(locations)
    live_model(report, mutation_path, request_path)


def verified_completion(work, report, code, mutation_path, request_path, limit):
    model, project = live_model(report, mutation_path, request_path)
    if (
        report["target"] != str(model)
        or report["mutation_file"] != str(mutation_path)
        or report["max_tuples"] != limit
        or report["toolchain"]["pin"] != lean.pin(project)
    ):
        raise refute.Rejected(
            "completed search does not identify the selected model, toolchain and limits"
        )
    files = evidence_files(work, report)
    raw = files["domain.json"]
    if refute.digest(raw) != report["digests"][str(request_path)]:
        raise refute.Rejected("saved domain differs from the checked request")
    document = read_document(raw)
    rows = list(canonical_rows(parse_domain(document), limit))
    if json_bytes(report["request"]) != json_bytes(document) or report[
        "screened"
    ] != len(rows):
        raise refute.Rejected("completed search does not cover the same finite request")
    checked = None
    if code == 0:
        candidate = refute.load_candidate(files["candidate.json"])
        if candidate != {**document, "inputs": candidate["inputs"]} or all(
            json_bytes(candidate["inputs"]) != json_bytes(row) for row in rows
        ):
            raise refute.Rejected(
                "saved candidate is outside the selected finite request"
            )
        explicit = read_document(files["refutation.json"])
        validate_explicit(explicit, files["candidate.json"], report, str(request_path))
        checked = explicit, candidate["inputs"]
    else:
        verify_rows(
            read_document(files["finite-rows.json"]),
            rows,
            "saved negative propositions",
        )
        names = re.findall(
            rb"(?m)^theorem search_no_refutation_([0-9]+) : ",
            files["finite-certificate.lean"],
        )
        if names != [str(index).encode("ascii") for index in range(len(rows))]:
            raise refute.Rejected(
                "saved certificate lacks a theorem for each finite row"
            )
    context = publication_context(work, report, model, document["mutation"])
    if checked is not None:
        explicit, values = checked
        bind_explicit_proofs(context, explicit, document["theorem"], values)
    else:
        verify_saved_miss(
            work / "finite",
            model.name,
            context,
            document["theorem"],
            rows,
            files["finite-certificate.lean"],
            report["certificate_compilation_sha256"],
        )
    if compilation_digest(context.library) != report["original_compilation_sha256"]:
        raise refute.Rejected(
            "staged original Lean compilation changed before publication"
        )
    return files


def publication_context(work, report, model, label):
    original = work / "original/Model" / model.name
    mutant = work / model.name
    library = work / "original/.lake/build/lib/lean"
    if (
        not original.is_file()
        or refute.digest(original.read_bytes()) != report["digests"][str(model)]
        or compilation_digest(library) != report["original_compilation_sha256"]
    ):
        raise refute.Rejected("staged original differs from the checked Lean model")
    mutation = work / "selected.mutations"
    if (
        not mutation.is_file()
        or refute.digest(mutation.read_bytes())
        != report["digests"][report["mutation_file"]]
    ):
        raise refute.Rejected("staged mutation differs from the checked edit")
    try:
        edit = refute.select_edit(original, mutation, label)
    except mutate.Stopped as error:
        raise refute.Rejected(
            f"staged mutation changed before publication: {error.reason}"
        ) from error
    if (
        edit_identity(edit) != report["edit"]
        or mutant.read_text(encoding="utf-8") != edit.apply()
    ):
        raise refute.Rejected("staged mutant differs from the checked edit")
    pin = report["toolchain"]["pin"]
    original_source, mutant_source = refute.check_projection(
        pin, original, mutant, edit
    )
    module = "Model." + model.stem
    observed = refute.analysis_tool(
        pin,
        "search-statement-key",
        module,
        report["request"]["theorem"],
        library=library,
    )
    if refute.digest(observed.encode()) != report["statement_sha256"]:
        raise refute.Rejected(
            "staged theorem differs from the frozen statement identity"
        )
    return SimpleNamespace(
        pin=pin,
        module=module,
        library=library,
        original_source=original_source,
        mutant_source=mutant_source,
    )


def verify_saved_miss(replay, filename, context, theorem, rows, certificate, compiled):
    library = replay / ".lake/build/lib/lean"
    staged = replay / "Model" / filename
    if not staged.is_file() or staged.read_bytes() != certificate:
        raise refute.Rejected(
            "saved certificate differs from the kernel-checked staged model"
        )
    data = negative_terms(context, theorem, rows)
    if certificate != finite_source(context.mutant_source, data):
        raise refute.Rejected("saved proof does not bind the exact finite domain")
    verify_finite_keys(context, library, data)
    if compilation_digest(library) != compiled or staged.read_bytes() != certificate:
        raise refute.Rejected(
            "kernel-checked staged certificate changed before publication"
        )


def new_output(path):
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            parent = path.parent.resolve(strict=True)
            if parent.is_dir():
                return parent / path.name
            raise refute.BadInput(
                "evidence output needs an existing directory as its parent"
            )
        raise refute.BadInput("evidence output must be a new directory")
    except (OSError, RuntimeError) as error:
        raise refute.BadInput(f"cannot resolve evidence output: {error}") from error


def launch_paths(args):
    inputs = [args.mutations.absolute(), args.domain.absolute()]
    output = new_output(args.out.absolute())
    try:
        resolved = [path.resolve(strict=True) for path in inputs]
        lexical = [*inputs, *resolved, args.out.absolute()]
        for mutation in (inputs[0], resolved[0]):
            model = mutation.with_suffix(".lean")
            lexical.extend((model, model.with_suffix(".statements")))
            project = mutate.project_root(model, "lean-toolchain")
            if project is not None:
                lexical.extend(
                    project / name for name in (*refute.PROJECT_FILES, "lakefile.lean")
                )
        locations = {str(path): str(path.resolve()) for path in lexical}
    except (OSError, RuntimeError) as error:
        raise refute.BadInput(f"cannot resolve search inputs: {error}") from error
    if problem := runner.misleading_link(
        inputs[0], resolved[0], lambda path: [path.with_suffix(".lean")]
    ):
        raise refute.BadInput(problem)
    return resolved, locations, output


def verify_locations(locations):
    try:
        observed = {name: str(Path(name).resolve()) for name in locations}
    except (OSError, RuntimeError) as error:
        raise refute.Rejected("lexical launch paths changed during search") from error
    if observed != locations:
        raise refute.Rejected("lexical launch paths changed during search")


def run_search(args, deadline):
    (mutation_path, request_path), locations, output = launch_paths(args)
    with tempfile.TemporaryDirectory(
        prefix="afv-lean-search-", dir=storage.ensure_temp_root()
    ) as temporary:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("LEAN_", "LAKE_"))
        }
        env["TMPDIR"] = temporary
        env["LEAN_ANALYSIS_CACHE"] = str(Path(temporary) / "analysis")
        command = [
            sys.executable,
            "-E",
            "-S",
            "-B",
            str(Path(__file__).resolve()),
            "--worker",
            str(mutation_path),
            str(request_path),
            temporary,
            str(args.max_tuples),
            str(deadline),
        ]
        done = processes.run_captured(
            command,
            timeout=max(0, deadline - time.monotonic()),
            env=env,
        )
        if done.stderr:
            errors = refute.name_sources(done.stderr, mutation_path, Path(temporary))
            print(errors, end="", file=sys.stderr)
        try:
            report = json.loads(done.stdout, object_pairs_hook=refute.unique_object)
        except json.JSONDecodeError as error:
            # A nested checker that reaches a time limit stops the worker's whole group, so no report arrives.
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(command, args.timeout) from error
            raise ValueError(
                f"the search worker exited {done.returncode} without a report before the deadline; "
                "a Lean step may have reached its own time limit"
            ) from error
        validate_worker_report(report, done.returncode)
        verify_locations(locations)
        if done.returncode in (0, 1):
            with processes.deadline_until(deadline):
                try:
                    files = verified_completion(
                        Path(temporary),
                        report,
                        done.returncode,
                        mutation_path,
                        request_path,
                        args.max_tuples,
                    )
                except refute.BadInput as error:
                    raise refute.Rejected(
                        f"invalid staged search evidence: {error}"
                    ) from error
                report["paths"] = locations
                publish(
                    output,
                    files,
                    report,
                    deadline,
                    lambda: verify_publication_inputs(
                        report, mutation_path, request_path, locations, env
                    ),
                )
    return report


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("mutations", type=Path)
    parser.add_argument("domain", type=Path)
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="new directory for completed search evidence",
    )
    parser.add_argument(
        "--max-tuples",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"maximum tuples (default {DEFAULT_LIMIT}, ceiling {MAX_LIMIT})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"end-to-end deadline in seconds (default {DEFAULT_TIMEOUT}, ceiling {MAX_TIMEOUT})",
    )
    args = parser.parse_args()
    if not 1 <= args.max_tuples <= MAX_LIMIT or not 0 < args.timeout <= MAX_TIMEOUT:
        report = incomplete(
            "invalid_input",
            f"require 1 to {MAX_LIMIT} tuples and a timeout up to {MAX_TIMEOUT}s",
        )
    else:
        try:
            deadline = time.monotonic() + args.timeout
            report = run_search(args, deadline)
        except refute.BadInput as error:
            report = incomplete("invalid_input", error)
        except subprocess.TimeoutExpired as error:
            report = incomplete(
                "inconclusive",
                f"the search did not finish within {args.timeout:g} seconds"
                if time.monotonic() >= deadline
                else f"a Lean step did not finish within its own {error.timeout:g} second limit",
            )
        except (
            ValueError,
            OSError,
            KeyError,
            TypeError,
            RuntimeError,
            lean.CheckError,
            runner.Unavailable,
            storage.TempDirError,
        ) as error:
            report = incomplete("inconclusive", error)
    print(json.dumps(report, sort_keys=True))
    return STATUSES[report["status"]]


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        # run_search reads the diagnostics as UTF-8.
        processes.write_utf8(sys.stderr, errors="backslashreplace")
        with (
            processes.signal_cleanup(),
            processes.keep_checker_group(),
            redirect_stdout(sys.stderr),
        ):
            report = worker(
                *(Path(value) for value in sys.argv[2:5]),
                int(sys.argv[5]),
                float(sys.argv[6]),
            )
        print(json.dumps(report, sort_keys=True))
        sys.exit(STATUSES[report["status"]])
    runner.run(main)
