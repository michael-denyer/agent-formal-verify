#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check an explicit candidate for one frozen Lean theorem and one named mutation.

Exit 0: replayed counterexample; 1: replayed rejection of this tuple; 2: invalid
input; 3: unavailable prerequisite; 4: unsupported or inconclusive. Ordinary
mutation and completion commands do not invoke this optional check.
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import nullcontext, redirect_stdout
from dataclasses import dataclass
from pathlib import Path

# An installed skill may be read-only.
sys.dont_write_bytecode = True

import runner  # isort: skip -- first, since it stops a Python that cannot load the others
import lean
import lean_mutations
import mutate
import processes
import storage
from lean_records import FORMAT, LEGACY_FORMAT, read_record, validate_record

HERE = Path(__file__).resolve().parent
PROJECT_FILES = ("lean-toolchain", "lakefile.toml", "lake-manifest.json")


class Rejected(ValueError):
    """A prerequisite or unsupported fragment prevents a verdict."""


class CertificateFailure(Rejected):
    """The requested certificate did not pass its full audit and replay."""


class BadInput(ValueError):
    """The request does not follow the versioned data protocol."""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def analysis_tool(pin, *args, library=None, stdin=None):
    env = os.environ.copy()
    env.pop("LEAN_PATH", None)
    env.pop("LEAN_SRC_PATH", None)
    if library is not None:
        env["LEAN_PATH"] = str(library)
    argv = ["elan", "run", pin, "lean", "--run", str(HERE / "lean-analysis.lean"), "refute-" + args[0], *map(str, args[1:])]
    result = processes.run_captured(argv, env=env, timeout=90, input=stdin)
    if result.returncode:
        output = result.stdout + result.stderr
        # Lean refuses an input with exit 1 and its own words.
        if result.returncode != 1 or not output.strip():
            output = f"Lean analysis refute-{args[0]} exited {result.returncode}\n{output}".rstrip()
        raise Rejected(output)
    return result.stdout.strip()


def copy_project(template, project, file, source):
    # mkdir without exist_ok rejects reuse of any old compiled project.
    project.mkdir()
    for name in PROJECT_FILES:
        shutil.copyfile(template / name, project / name)
    model = project / "Model" / file
    model.parent.mkdir()
    model.write_bytes(source)
    return model


def checked(project, model):
    output = []
    evidence = {}
    before = model.read_bytes()
    status = lean.check(str(project), [str(model)], False, output.append, require_replay=True, evidence=evidence)
    if model.read_bytes() != before:
        raise Rejected("staged model changed during checking")
    if status:
        error = CertificateFailure if evidence.get("proof", {}).get("lake_exit", 0) else Rejected
        raise error("\n".join(output))
    replay = [line for line in output if line == "REPLAYED 1 modules through the Lean kernel"]
    if len(replay) != 1:
        raise Rejected("the exact module was not replayed")


def select_edit(model, path, label):
    matches = [(name, directives) for name, directives in mutate.parse(path) if name == label]
    if len(matches) != 1:
        raise BadInput("mutation label must match exactly once")
    [(name, directives)] = matches
    try:
        return mutate.make_mutation(name, directives, model, model.read_text(encoding="utf-8"), mutate.LANGUAGES[".lean"])
    except ValueError as error:
        raise BadInput(str(error)) from error


def analyze(model, project, pin):
    return lean_mutations._analyze(model, project, pin, "feasibility", "90s", 90)


def require_attribution(original, mutant, edit, theorem, project, pin):
    before = analyze(original, project, pin)
    frozen = read_record(original.with_suffix(".statements"))
    names = {entry["name"] for entry in frozen["declarations"] if entry["kind"] == "theorem"}
    checks = lean_mutations.OriginalChecks(original, names, before, require_frozen_properties=True)
    label = "theorem " + theorem
    if label not in checks.targets:
        raise Rejected("target is not a frozen public theorem")
    after = analyze(mutant, project, pin)
    original_keys = [entry["type"] for entry in before["declarations"] if entry["name"] == theorem]
    mutant_keys = [entry["type"] for entry in after["declarations"] if entry["name"] == theorem]
    if len(original_keys) != 1 or mutant_keys != original_keys:
        raise Rejected("the mutation changes the theorem statement")
    result = mutate.check_lean(lambda mutation, _work: checks.broken_checks(
        mutation, mutant.read_text(encoding="utf-8"), mutant, after), edit, mutant.parent)
    if {"kind": "proof_sensitivity", "check": label} not in result.causes:
        raise Rejected("target has no proof sensitivity: " + result.detail)
    return original_keys[0]


def projection(pin, model):
    source = model.read_bytes()
    spans = json.loads(analysis_tool(pin, "retain", model))
    return [source[span["start"]:span["stop"]] for span in spans], spans


def check_projection(pin, original, mutant, edit):
    before, spans = projection(pin, original)
    after, _ = projection(pin, mutant)
    start = len(edit.original[:edit.start].encode("utf-8"))
    old, new = edit.old.encode("utf-8"), edit.new.encode("utf-8")
    affected = [i for i, span in enumerate(spans)
                if span["definition"] and span["start"] <= start and start + len(old) <= span["stop"]]
    if len(affected) != 1:
        raise Rejected("the edit is not inside a single retained command")
    [i] = affected
    offset = start - spans[i]["start"]
    if before[i][offset:offset + len(old)] != old:
        raise Rejected("retained edit bytes do not match the real mutation")
    expected = before.copy()
    expected[i] = before[i][:offset] + new + before[i][offset + len(old):]
    if after != expected:
        raise Rejected("additional retained commands changed")
    return b"\n\n".join(before), b"\n\n".join(after)


def source_environment(pin, model, record, *, original):
    mode = "original" if original else "mutant"
    raw = analysis_tool(pin, "environment", model, "Model." + model.stem, mode)
    record.write_text(raw, encoding="utf-8")
    return record


def require_compiled_environment(project, model, expected):
    library = project / ".lake/build/lib/lean"
    raw = analysis_tool(lean.pin(project), "compiled-environment", "Model." + model.stem, expected, library=library)
    before = json.loads(expected.read_bytes(), object_pairs_hook=unique_object)
    after = json.loads(raw, object_pairs_hook=unique_object)

    def canonical(record):
        return (sorted(record["roots"]), sorted(record["declarations"], key=lambda entry: entry["name"]))

    if canonical(before) != canonical(after):
        raise Rejected("retained elaborated declarations differ from the full model environment")


def certificate_source(source, proposition, tactic="decide"):
    theorem = f"\n\ntheorem feasibility_certificate : {proposition} := by {tactic}\n"
    return source + theorem.encode("utf-8")


def certificate(template, project, file, source, proposition, *, environment, expected_key, tactic="decide"):
    model = copy_project(template, project, file, certificate_source(source, proposition, tactic))
    checked(project, model)
    require_compiled_environment(project, model, environment)
    observed = analysis_tool(lean.pin(project), "type", "Model." + model.stem, "feasibility_certificate",
                            library=project / ".lake/build/lib/lean")
    actual_key = analysis_tool(lean.pin(project), "key", "Model." + model.stem, "feasibility_certificate",
                               library=project / ".lake/build/lib/lean")
    if actual_key != expected_key:
        raise Rejected("certificate elaborated expression differs from the selected candidate proposition")
    if observed != proposition:
        raise Rejected("the replayed certificate has a different proposition")
    return {"proposition": proposition, "audit": "pass", "kernel_replay": "pass",
            "source_sha256": digest(model.read_bytes())}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BadInput(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def load_candidate(raw):
    """Only data, never Lean terms, reaches the declaration-derived encoder."""
    try:
        candidate = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise BadInput(f"invalid candidate JSON: {error}") from error
    if not isinstance(candidate, dict) or set(candidate) != {"version", "mutation", "theorem", "inputs"}:
        raise BadInput("candidate requires exactly version, mutation, theorem and inputs")
    if type(candidate["version"]) is not int or candidate["version"] != 1:
        raise BadInput("candidate version must be 1")
    if not isinstance(candidate["mutation"], str) or not candidate["mutation"].strip():
        raise BadInput("mutation must be a nonempty label")
    if not isinstance(candidate["theorem"], str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z_0-9']*(?:\.[A-Za-z_][A-Za-z_0-9']*)*", candidate["theorem"]):
        raise BadInput("theorem must be a fully qualified public identifier")
    if not isinstance(candidate["inputs"], list):
        raise BadInput("inputs must be an array in theorem binder order")
    for value in candidate["inputs"]:
        fields = value if isinstance(value, list) else [value]
        if any(type(field) is not int or field < 0 for field in fields):
            raise BadInput("inputs support only natural numbers and flat arrays of natural record fields")
    return candidate


def snapshot(project, model, mutation_path, candidate_path):
    paths = {model, model.with_suffix(".statements"), mutation_path, candidate_path,
             *(project / name for name in PROJECT_FILES), project / "lakefile.lean"}
    # Source helpers and all project configuration are part of the checked claim.
    paths.update(HERE.glob("*.py"))
    paths.update(HERE.glob("*.lean"))
    return {str(path): digest(path.read_bytes()) if path.is_file() else None for path in sorted(paths)}


def compiled_files(library):
    return {path: digest(path.read_bytes()) for path in sorted(library.rglob("*")) if path.is_file()}


@dataclass(frozen=True)
class Prepared:
    project: Path
    model: Path
    mutation_path: Path
    request_path: Path
    before: dict
    baseline: Path
    original: Path
    mutant: Path
    edit: mutate.Mutation
    statement: str
    original_source: bytes
    mutant_source: bytes
    original_env: Path
    mutant_env: Path
    pin: str
    prefix: Path
    tool_inputs: dict
    version: str
    staged_evidence: dict

    @property
    def module(self):
        return "Model." + self.model.stem

    @property
    def library(self):
        return self.baseline / ".lake/build/lib/lean"

    def verify_unchanged(self):
        if snapshot(self.project, self.model, self.mutation_path, self.request_path) != self.before:
            raise Rejected("inputs changed during checking")
        if (self.original.read_bytes() != self.model.read_bytes() or self.mutant.read_text(encoding="utf-8") != self.edit.apply() or
                any((self.baseline / name).read_bytes() != (self.project / name).read_bytes() for name in PROJECT_FILES)):
            raise Rejected("staged inputs changed during checking")
        if (digest(self.original.with_suffix(".statements").read_bytes()) != self.before[str(self.model.with_suffix(".statements"))]
                or digest((self.baseline.parent / "selected.mutations").read_bytes()) != self.before[str(self.mutation_path)]):
            raise Rejected("staged mutation or frozen statements changed during checking")
        if self.evidence_snapshot() != self.staged_evidence:
            raise Rejected("staged declarations or compiled model changed during checking")
        if any(digest((self.prefix / "bin" / name).read_bytes()) != value for name, value in self.tool_inputs.items()):
            raise Rejected("toolchain changed during checking")

    def evidence_snapshot(self):
        return {**compiled_files(self.library),
                self.original_env: digest(self.original_env.read_bytes()),
                self.mutant_env: digest(self.mutant_env.read_bytes())}


def prepare(mutation_path, request_path, request, raw_request, work):
    if mutation_path.suffix != ".mutations" or not mutation_path.is_file():
        raise BadInput("expected an existing .mutations file")
    model = mutation_path.with_suffix(".lean")
    if not model.is_file():
        raise BadInput("the mutation file has no adjacent Lean model")
    project = mutate.project_root(model, "lean-toolchain")
    if project is None:
        raise BadInput("the model has no pinned Lake project")
    if model.parent != project / "Model" or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", model.stem):
        raise Rejected("supported model layout is Model/<identifier>.lean")
    if (project / "lakefile.lean").exists():
        raise Rejected("executable Lake configuration is outside the supported fragment")
    raw_mutations = mutation_path.read_bytes()
    try:
        raw_mutations.decode("utf-8")
    except UnicodeError as error:
        raise BadInput("mutation file must be UTF-8") from error
    before = snapshot(project, model, mutation_path, request_path)
    if before[str(request_path)] != digest(raw_request):
        raise Rejected("candidate changed while it was being read")
    if before[str(model.with_suffix(".statements"))] is None:
        raise BadInput("the model needs a frozen .statements record")
    if before[str(mutation_path)] != digest(raw_mutations):
        raise Rejected("mutation file changed while it was being read")
    staged_mutations = work / "selected.mutations"
    staged_mutations.write_bytes(raw_mutations)
    baseline = work / "original"
    original = copy_project(project, baseline, model.name, model.read_bytes())
    shutil.copyfile(model.with_suffix(".statements"), original.with_suffix(".statements"))
    copies = [(original, model), (original.with_suffix(".statements"), model.with_suffix(".statements")),
              *((baseline / name, project / name) for name in PROJECT_FILES)]
    if any(digest(copy.read_bytes()) != before[str(source)] for copy, source in copies):
        raise Rejected("model inputs changed while they were being copied")
    statements = original.with_suffix(".statements")
    try:
        frozen = json.loads(statements.read_bytes(), object_pairs_hook=unique_object)
    except BadInput:
        raise
    except (ValueError, UnicodeError, RecursionError) as error:
        raise BadInput("cannot read frozen statements as JSON") from error
    if (not isinstance(frozen, dict) or type(frozen.get("format")) is not int
            or frozen["format"] not in (LEGACY_FORMAT, FORMAT)):
        raise BadInput("unsupported frozen statements format")
    try:
        validate_record(frozen, statements)
    except (ValueError, TypeError) as error:
        raise BadInput(str(error)) from error
    template = HERE.parent / "examples/lean-template"
    for name in ("lakefile.toml", "lake-manifest.json"):
        if (baseline / name).read_bytes() != (template / name).read_bytes():
            raise Rejected("the standalone Lean template's Lake configuration is required; custom build inputs are unsupported")
    # Only the selected source is copied, with no artifact or undeclared local import.
    # A package dependency would require a separate, transitive input contract.
    manifest = json.loads((baseline / "lake-manifest.json").read_bytes(), object_pairs_hook=unique_object)
    if not isinstance(manifest, dict) or manifest.get("packages") != []:
        raise Rejected("package imports are outside the supported fragment")
    pin = lean.ready_pin(baseline)
    status, prefix, errors = lean.toolchain_prefix(pin)
    if status:
        raise runner.Unavailable(f"UNAVAILABLE {pin}: lean --print-prefix exited {status}\n{errors}{prefix}".rstrip())
    prefix = Path(prefix.strip())
    if not (prefix / "bin/leanchecker").is_file():
        raise runner.Unavailable(f"UNAVAILABLE kernel replay: {pin} ships no leanchecker")
    tool_inputs = {name: digest((prefix / "bin" / name).read_bytes()) for name in ("lean", "lake", "leanchecker")}
    version = processes.run_captured(["elan", "run", pin, "lean", "--version"], timeout=15)
    if version.returncode:
        raise runner.Unavailable("the pinned Lean compiler cannot report its version: "
                                 f"lean --version exited {version.returncode}\n{version.stdout}{version.stderr}".rstrip())

    # Parse before building: no imports or executable commands can affect selection.
    projection(pin, original)
    checked(baseline, original)
    library = baseline / ".lake/build/lib/lean"
    compilation = compiled_files(library)
    edit = select_edit(original, staged_mutations, request["mutation"])
    mutant = work / model.name
    mutant.write_text(edit.apply(), encoding="utf-8")
    statement = require_attribution(original, mutant, edit, request["theorem"], baseline, pin)
    original_source, mutant_source = check_projection(pin, original, mutant, edit)
    original_env = source_environment(pin, original, work / "original-environment.json", original=True)
    mutant_env = source_environment(pin, mutant, work / "mutant-environment.json", original=False)
    require_compiled_environment(baseline, original, original_env)
    if compiled_files(library) != compilation:
        raise Rejected("staged compiled original changed during attribution")
    staged_evidence = {**compilation,
                       original_env: digest(original_env.read_bytes()),
                       mutant_env: digest(mutant_env.read_bytes())}
    return Prepared(project, model, mutation_path, request_path, before, baseline, original, mutant,
                    edit, statement, original_source, mutant_source, original_env, mutant_env,
                    pin, prefix, tool_inputs, version.stdout.strip(), staged_evidence)


def check_candidate(mutation_path, candidate_path, work):
    try:
        raw_candidate = candidate_path.read_bytes()
    except OSError as error:
        raise BadInput(f"cannot read candidate: {error}") from error
    candidate = load_candidate(raw_candidate)
    prepared = prepare(mutation_path, candidate_path, candidate, raw_candidate, work)
    model, baseline, pin = prepared.model, prepared.baseline, prepared.pin
    arguments = ("Model." + model.stem, candidate["theorem"], json.dumps(candidate["inputs"]))
    library = baseline / ".lake/build/lib/lean"
    opposite, proposed = json.loads(analysis_tool(pin, "derive", *arguments, library=library))
    parts = json.loads(analysis_tool(pin, "parts", *arguments, library=library))
    if (not isinstance(opposite, str) or not isinstance(proposed, str) or
            not isinstance(parts, list) or not parts or not all(isinstance(part, list) and len(part) == 2
                and all(isinstance(term, str) and term for term in part) for part in parts)):
        raise Rejected("invalid derived proposition record")
    keys = json.loads(analysis_tool(pin, "keys", *arguments, library=library))
    if not isinstance(keys, list) or len(keys) != 2 + len(parts) or not all(isinstance(key, str) for key in keys):
        raise Rejected("invalid candidate expression identities")
    control = certificate(baseline, work / "control", model.name, prepared.original_source, opposite,
                          environment=prepared.original_env, expected_key=keys[0])
    try:
        mutant_certificate = certificate(baseline, work / "positive", model.name, prepared.mutant_source, proposed,
                                          environment=prepared.mutant_env, expected_key=keys[1])
        status, code, unsatisfied = "counterexample_checked", 0, None
    except CertificateFailure:
        # Failure supplies no evidence. A separate proof must establish the opposite.
        mutant_certificate = certificate(baseline, work / "negative", model.name, prepared.mutant_source, opposite,
                                          environment=prepared.mutant_env, expected_key=keys[0])
        status, code, unsatisfied = "candidate_rejected", 1, None
        for index, (part, negated) in enumerate(parts):
            try:
                explanation = certificate(baseline, work / f"part-{index}", model.name, prepared.mutant_source, negated,
                                          environment=prepared.mutant_env, expected_key=keys[2 + index])
            except CertificateFailure:
                continue
            unsatisfied = {"kind": "hypothesis" if index < len(parts) - 1 else "negated_conclusion",
                           "index": index, "proposition": part, "certificate": explanation}
            break
        if unsatisfied is None:
            raise Rejected("the rejected candidate has no checked unsatisfied component")
    prepared.verify_unchanged()
    return code, {"kind": "lean_refutation", "version": 1, "status": status,
                  "target": str(model), "mutation_file": str(mutation_path), "candidate": str(candidate_path),
                  "mutation": candidate["mutation"], "theorem": candidate["theorem"], "inputs": candidate["inputs"],
                  "digests": prepared.before, "statement_sha256": digest(prepared.statement.encode()),
                  "edit": {"byte_offset": len(prepared.edit.original[:prepared.edit.start].encode()),
                           "old_sha256": digest(prepared.edit.old.encode()), "new_sha256": digest(prepared.edit.new.encode())},
                  "toolchain": {"pin": pin, "version": prepared.version, "executables": prepared.tool_inputs},
                  "scope": "one tuple in the original and exactly selected mutated Lean model; no production claim",
                  "evidence": {"original_opposite": control, "mutant": mutant_certificate,
                               "unsatisfied": unsatisfied}}


def name_sources(text, mutation_path, work):
    """Name the user's files in text in place of their copies in work, which is deleted after the check.

    A path in the copy's build folder stays, since the check writes nothing to the user's own.
    """
    # On macOS a message can name work through /var or through /private/var.
    folder = rf"(?:{re.escape(str(work))}|{re.escape(str(work.resolve()))})"
    text = re.sub(rf"{folder}/selected\.mutations(?![\w.-])", lambda _: str(mutation_path), text)
    return re.sub(rf"{folder}/original(?![\w.-]|/\.lake\b)", lambda _: str(mutation_path.parent.parent), text)


def outcome(mutation_path, candidate_path, work):
    try:
        return check_candidate(mutation_path, candidate_path, work)
    except BadInput as error:
        code, status = 2, "invalid_input"
        reason = str(error)
    except mutate.Stopped as error:
        code, status = 2, "invalid_input"
        reason = error.reason
    except runner.Unavailable as error:
        code, status = 3, "unavailable"
        reason = str(error)
    except (Rejected, lean.CheckError, lean_mutations.AnalysisError, lean_mutations.AnalysisTimeout,
            subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError) as error:
        code, status = 4, "inconclusive"
        reason = str(error)
    return code, {"kind": "lean_refutation", "version": 1, "status": status,
                  "target": str(mutation_path.with_suffix(".lean")), "mutation_file": str(mutation_path),
                  "candidate": str(candidate_path), "reason": name_sources(reason, mutation_path, work)}


def emit(report, structured):
    if structured:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        print(f"{report['status'].upper()} {report['target']}")
        if "evidence" in report:
            print(f"THEOREM {report['theorem']}\nMUTATION {report['mutation']}")
            print("INPUTS " + json.dumps(report["inputs"]))
            print("REPLAY original opposite=pass; mutant=pass")
            if report["evidence"]["unsatisfied"] is not None:
                print("UNSATISFIED " + json.dumps(report["evidence"]["unsatisfied"], ensure_ascii=False))
            print("SCOPE " + report["scope"])
        if "reason" in report:
            print(report["reason"], file=sys.stderr)


def main():
    # search-lean.py reads both streams as UTF-8. backslashreplace writes a lone surrogate, which JSON can name, as its escape.
    processes.write_utf8(sys.stdout, sys.stderr, errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mutations", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--timeout", type=float, default=180, help="total deadline in seconds (default: 180)")
    parser.add_argument("--shared-checker-group", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    group = args.shared_checker_group
    with processes.keep_checker_group(group) if group is not None else nullcontext():
        return run_candidate(args)


def run_candidate(args):
    launch = [path if path.is_absolute() else Path.cwd() / path for path in (args.mutations, args.candidate)]
    # Before Python 3.13, Path.resolve raises a RuntimeError for a link that leads back to itself. realpath never does.
    mutation_path, candidate_path = (Path(os.path.realpath(path)) for path in launch)
    lexical = [*launch, mutation_path, candidate_path]
    for selected in (launch[0], mutation_path):
        lexical.extend((selected.with_suffix(".lean"), selected.with_suffix(".statements")))
        project = mutate.project_root(selected, "lean-toolchain")
        if project is not None:
            lexical.extend(project / name for name in (*PROJECT_FILES, "lakefile.lean"))
    resolved = {str(path): os.path.realpath(path) for path in lexical}
    problem = runner.misleading_link(launch[0], mutation_path, lambda path: [path.with_suffix(".lean")])
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        problem = "--timeout must be a finite positive number"
    if problem:
        emit({"kind": "lean_refutation", "version": 1, "status": "invalid_input",
              "target": str(mutation_path.with_suffix(".lean")), "candidate": str(candidate_path),
              "reason": problem}, args.json)
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix="afv-refute-", dir=storage.ensure_temp_root()) as temporary:
            # Bound the entire worker, including tool discovery, Lake, audit and kernel replay.
            # The owning process removes every fresh build directory even after a timeout.
            env = {key: value for key, value in os.environ.items() if not key.startswith(("LEAN_", "LAKE_"))}
            env["TMPDIR"] = temporary
            env["LEAN_ANALYSIS_CACHE"] = str(Path(temporary) / "analysis")
            command = [sys.executable, "-E", "-S", "-B", str(Path(__file__).resolve()),
                       "--worker", str(mutation_path), str(candidate_path), temporary]
            if (group := processes.checker_group()) is not None:
                command.append(str(group))
            done = processes.run_captured(command, timeout=args.timeout, env=env)
            if done.stderr:
                print(name_sources(done.stderr, mutation_path, Path(temporary)), end="", file=sys.stderr)
            try:
                report = json.loads(done.stdout, object_pairs_hook=unique_object)
            except ValueError as error:
                raise Rejected(f"the refutation worker exited {done.returncode} without a readable report") from error
            code = done.returncode
            statuses = {"counterexample_checked": 0, "candidate_rejected": 1, "invalid_input": 2,
                        "unavailable": 3, "inconclusive": 4}
            if (not isinstance(report, dict) or report.get("kind") != "lean_refutation" or
                    type(report.get("version")) is not int or report["version"] != 1 or
                    statuses.get(report.get("status")) != code):
                raise Rejected(f"the refutation worker exited {code} with a report that does not match")
    except (storage.TempDirError, subprocess.TimeoutExpired, ValueError, OSError) as error:
        code = 4
        reason = str(error)
        if isinstance(error, subprocess.TimeoutExpired):
            reason = f"check did not complete within {args.timeout:g}s: {reason}"
        report = {"kind": "lean_refutation", "version": 1, "status": "inconclusive",
                  "target": str(mutation_path.with_suffix(".lean")), "candidate": str(candidate_path),
                  "reason": reason}
    if (resolved[str(launch[0])] != str(mutation_path) or resolved[str(launch[1])] != str(candidate_path) or
            {str(path): os.path.realpath(path) for path in lexical} != resolved):
        code = 4
        report = {"kind": "lean_refutation", "version": 1, "status": "inconclusive",
                  "target": str(mutation_path.with_suffix(".lean")), "candidate": str(candidate_path),
                  "reason": "lexical launch paths changed their resolved targets during checking"}
    elif "evidence" in report:
        report["paths"] = resolved
    emit(report, args.json)
    return code


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        processes.write_utf8(sys.stdout, sys.stderr, errors="backslashreplace")
        group = int(sys.argv[5]) if len(sys.argv) == 6 else None
        with processes.signal_cleanup(), (processes.keep_checker_group(group) if group is not None else nullcontext()):
            with redirect_stdout(sys.stderr):
                exit_code, result = outcome(*(Path(arg) for arg in sys.argv[2:5]))
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            sys.exit(exit_code)
    runner.run(main)
