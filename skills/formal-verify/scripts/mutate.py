#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check that a model's properties detect the bugs in its mutations file.

Takes <Name>.mutations, which sits beside <Name>.tla and <Name>.matrix or
beside <Name>.lean in a Lake project or <Name>.rs in a Rust crate. Applies each mutation to a temporary
copy, so the model in the repository is never changed, and prints one line
per mutation:

  DETECTED <label>: <what failed>   the mutated model fails as it should
  MISSED <label>                    the mutated model still passes
  UNCOVERED <Property>              a TLA+ property or Rust harness no mutation
                                    targets, or a Lean proof no mutation breaks

A TLA+ mutation is checked against the property or reach operator it names,
using the matrix runs. A run under a symmetry line adds "under symmetry
<Operator>" after the run's name in a DETECTED line, and a MISSED line names
each such run that passes, as "MISSED <label>: run '<run>' passes under symmetry
<Operator>". A Lean mutation is elaborated in the project, the mutated
module alone, and reported with the theorems, lemmas, examples and #guard
lines that fail. Every public theorem recorded in the model's .statements file
must have its proof fail on some mutation; a failing #guard does not cover it.
An error counts only for an original theorem, example or #guard with the same
elaborated statement. A new example cannot count by repeating an existing one's
statement. A changed statement gives the mutation no verdict.
Lean reports fully qualified theorem names from elaborated declarations.
This measures proof sensitivity, not whether a mutated statement is false or
its hypotheses can hold. Private theorems are proof helpers and need no mutation. Exits 1 on a MISSED or
UNCOVERED line, when a Lean model has no .statements file, or when a mutated
model fails for another reason, such as a syntax error, a definition that
no longer compiles or a Lean theorem, example or #guard whose statement the
mutation changes.

Mutations file (a line starting with # is a comment):
  mutation <label>          starts a mutation
  detects <Property>        TLA+ property or fully qualified Rust harness that must fail
  detects reach:<Operator>  TLA+ only: the reach check that must fail
  only <label-substring>    TLA+ only, optional: limits the matrix runs
  - <text>                  a line of the model to replace; the text of
                            consecutive lines must occur exactly once, in a
                            Lean model outside comments
  + <text>                  a line of the replacement; none deletes the text

A TLA+ or Rust mutation needs one detects line. It must leave that operator
or harness, including the harness's attributes, intact. A Lean mutation takes
no detects line. The runner reads every mutation and applies it to the model's text
before it runs any tool, so a malformed mutation stops the run first. It
prints a FAIL line for each malformed mutation, and names the lines where
- text that occurs more than once starts. A Lean model's comments, such as the
Approximations section of its header, may quote the text: only matches outside
comments count, and the mutation replaces the one there.

Usage: mutate.py <Name.mutations>
  The environment settings of tlc-matrix.sh apply to TLA+ mutations. A matrix
  line that tlc-matrix.sh rejects with status 2 stops this runner with status 2
  before TLC runs. LEAN_MUTATION_TIMEOUT bounds each Lean mutation analysis,
  including the original, at 3600 seconds by default. A timeout gives no verdict.
"""

import signal

if __name__ == "__main__":
    # Python's SIGINT handler raises KeyboardInterrupt, which prints a traceback when it arrives during the imports.
    # Until runner.run installs its own handlers, the default action ends the process by the signal instead.
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signal.signal(signal.SIGINT, signal.SIG_DFL)

import contextlib
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import Enum
from functools import lru_cache, partial
from os.path import realpath
from pathlib import Path
from typing import NoReturn

# Copied skills can be read-only. Keep imported helpers from writing __pycache__ there.
sys.dont_write_bytecode = True

import runner  # isort: skip -- first, since it stops a Python that cannot load the others
import kani
import lean_mutations
import lean_source
import storage
from baseline import model_path
from kani_reader import function_sources, item_path
from tla_source import detector_sources, imported_detector, reached
from tlc_engines import engine
from tlc_matrix import MatrixError, MatrixPlan
from tlc_results import Outcome
from tlc_tasks import run_task

LEAN_NOTE = "NOTE Lean detections mean existing proofs fail, not that theorem statements are false or hypotheses satisfiable."


DIRECTIVES = ("detects", "only", "-", "+")
SINGLE = ("detects", "only")


@dataclass(frozen=True)
class Language:
    name: str
    needs_detects: bool
    takes_only: bool
    runner: Callable
    # The (start, end, closed) spans of the model's comments, whose text a mutation's - lines may also match.
    comments: Callable = lambda text: ()


@dataclass(frozen=True)
class Mutation:
    label: str
    detects: str
    only: str
    old: str
    new: str
    original: str
    start: int

    def apply(self):
        return "".join(
            (
                self.original[: self.start],
                self.new,
                self.original[self.start + len(self.old) :],
            )
        )


class Verdict(Enum):
    DETECTED = "DETECTED"
    MISSED = "MISSED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class Result:
    verdict: Verdict
    detail: str = ""
    covers: frozenset = frozenset()
    causes: tuple = ()


@dataclass(frozen=True)
class Observation:
    """Keep replay and reporting facts without retaining the mutant source or tool log."""

    label: str
    detector: str
    verdict: Verdict
    detail: str
    covers: frozenset
    causes: tuple

    def report(self):
        record = {"label": self.label, "outcome": self.verdict.value.lower()}
        if self.detector:
            record["detector"] = self.detector
        if self.detail:
            record["detail"] = self.detail
        if self.verdict is Verdict.DETECTED:
            if self.covers:
                record["covers"] = sorted(self.covers)
            record["causes"] = self.causes
        return record


class Suite:
    """One invocation, including partial results when a tool stops early."""

    def __init__(self):
        self.results = []
        self.uncovered = None

    @property
    def finished(self):
        return self.uncovered is not None

    def observe(self, mutation, result):
        self.results.append(
            Observation(
                mutation.label,
                mutation.detects,
                result.verdict,
                result.detail.strip().partition("\n")[0],
                result.covers,
                result.causes,
            )
        )

    def report(self):
        report = {"results": [result.report() for result in self.results]}
        if self.finished:
            report["uncovered"] = self.uncovered
            if self.uncovered or any(
                result.verdict is not Verdict.DETECTED for result in self.results
            ):
                report["reason"] = (
                    "mutation detection or property coverage is incomplete"
                )
        return report


@dataclass(frozen=True)
class Prepared:
    targets: set
    check: Callable
    summary_suffix: str = ""


class Stopped(SystemExit):
    """A mutation suite that stopped before yielding all its verdicts."""

    def __init__(self, message, status):
        super().__init__(status)
        self.reason = message


def stop(message, status=1) -> NoReturn:
    print(f"FAIL {message}")
    raise Stopped(message, status)


def read_utf8(path, errors="strict"):
    """Return the file's text, or stop with a line that names the file when it is not UTF-8."""
    try:
        return path.read_text(encoding="utf-8", errors=errors)
    except UnicodeDecodeError as error:
        stop(f"{path} is not UTF-8: {error}")


def parse(path):
    """Return each mutation's label with its directives as (keyword, rest) pairs, in file order."""
    mutations = []
    for number, line in enumerate(read_utf8(path).splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        keyword, _, rest = line.partition(" ")
        if keyword == "mutation":
            mutations.append((rest.strip(), []))
        elif not mutations:
            stop(f"{path}:{number}: '{line}' before any mutation line")
        elif keyword in DIRECTIVES:
            mutations[-1][1].append((keyword, rest))
        else:
            stop(f"{path}:{number}: unknown directive: {line}")
    if not mutations:
        stop(f"{path} has no mutation")
    return mutations


def occurrences(text, old):
    """Return the start of each occurrence of old in text, including those that overlap another."""
    starts = []
    start = text.find(old) if old else -1
    while start >= 0:
        starts.append(start)
        start = text.find(old, start + 1)
    return starts


def make_mutation(label, directives, model, text, language):
    """Validate one mutation and locate its edit in the original model.

    Raises:
        ValueError: the mutation is malformed, or its - text does not occur exactly once in the model.
    """
    lines = {
        keyword: [rest for word, rest in directives if word == keyword]
        for keyword in DIRECTIVES
    }
    for keyword in SINGLE:
        if len(lines[keyword]) > 1:
            raise ValueError(f"mutation '{label}' has two {keyword} lines")
    if lines["detects"] and not language.needs_detects:
        raise ValueError(
            f"mutation '{label}': {language.name} mutations take no detects line; the runner names the theorems that fail"
        )
    if language.needs_detects and not lines["detects"]:
        raise ValueError(f"mutation '{label}' has no detects line")
    if lines["only"] and not language.takes_only:
        raise ValueError(
            f"mutation '{label}': {language.name} mutations do not support 'only'"
        )
    old = "\n".join(lines["-"])
    spans = language.comments(text)
    commented = [
        start
        for start in occurrences(text, old)
        if any(low <= start < high for low, high, _ in spans)
    ]
    starts = [start for start in occurrences(text, old) if start not in commented]
    if len(starts) != 1:
        where = sorted({text.count("\n", 0, start) + 1 for start in starts})
        at = f" (lines {', '.join(map(str, where))})" if len(starts) > 1 else ""
        besides = (
            f"; {len(commented)} more in comments do not count" if commented else ""
        )
        raise ValueError(
            f"mutation '{label}': its - text occurs {len(starts)} times in {model}, want 1{at}{besides}"
        )
    detects, only = (
        lines[keyword][0].strip() if lines[keyword] else "" for keyword in SINGLE
    )
    new = "\n".join(lines["+"])
    return Mutation(label, detects, only, old, new, text, starts[0])


def check_originals(plan, checker, selections, work):
    """Run every task that the (detector, only) selections name on the unmutated spec, each once.

    Raise ValueError when a task does not pass, and before running any task when a selection has none to run.
    """
    chosen = [
        (detector, task)
        for detector, only in selections
        for task in plan.selected(detector, only)
    ]
    passed = set()
    for detector, task in chosen:
        if task in passed:
            continue
        original = run_task(checker, task, work)
        if not original.outcome.passed:
            raise ValueError(
                f"unmutated model did not pass {detector}: "
                + "\n".join(original.render())
            )
        passed.add(task)


def check_mutation(plan, checker, detector, only, source, work):
    """Return the runs that confirm a detection and the verdict line, or raise on inconclusive evidence.

    A detection names the first run that fails; a miss names each run that passed under symmetry, or nothing.
    The caller has passed the same detector and only to check_originals.
    """
    results = [
        run_task(checker, task, work, source) for task in plan.selected(detector, only)
    ]
    detections, errors = [], []
    for result in results:
        temporal = any(check.kind.startswith("PROPERT") for check in result.task.checks)
        if result.outcome is Outcome.UNREACHED:
            detections.append((result, "the model never reaches this state"))
        elif (
            result.outcome is Outcome.FAIL
            and result.violation
            and shows_detector_failing(result.violation, detector, temporal)
        ):
            detections.append(
                (result, result.detail.removeprefix("Error: ").rstrip("."))
            )
        elif not result.outcome.passed:
            errors.extend(result.render())
    if errors:
        raise ValueError("\n".join(errors))
    if detections:
        result, reason = detections[0]
        detail = f"{detector} fails in run '{result.task.run.label}'{result.task.under_symmetry} ({reason})"
        return tuple(result for result, _ in detections), detail
    return (), "; ".join(
        f"run '{result.task.run.label}' passes{result.task.under_symmetry}"
        for result in results
        if result.task.symmetry
    )


def shows_detector_failing(found, detector, temporal):
    """Return whether TLC's violation shows the detector failing, in the forms TLC reports for each kind."""
    if found.kind == "Temporal":
        return True
    if found.kind == "Invariant":
        # TLC checks a property such as []P as the invariant P and names P. The config holds only the detector.
        return found.name == detector or temporal
    if found.kind == "Property":
        return found.name == detector and found.initial
    return found.name == detector and not found.initial


def check_tla(plan, checker, mutation, work):
    try:
        detections, detail = check_mutation(
            plan, checker, mutation.detects, mutation.only, mutation.apply(), work
        )
    except ValueError as error:
        return Result(Verdict.ERROR, str(error))
    causes = []
    for result in detections:
        kind = (
            "reach_lost"
            if result.outcome is Outcome.UNREACHED
            else "property_counterexample"
        )
        cause = {
            "kind": kind,
            "check": mutation.detects,
            **result.task.identity,
            "search_finished": result.search_finished,
        }
        if result.states is not None:
            cause["states"] = result.states
        if result.violation is not None:
            cause["violation"] = asdict(result.violation)
        causes.append(cause)
    return Result(
        Verdict.DETECTED if causes else Verdict.MISSED,
        detail,
        frozenset({mutation.detects}),
        tuple(causes),
    )


def check_lean(broken_checks, mutation, work):
    try:
        failures = broken_checks(mutation, work)
    except ValueError as error:
        return Result(Verdict.ERROR, str(error))
    if not failures:
        return Result(Verdict.MISSED)
    kinds = {
        "theorem": "proof_sensitivity",
        "#guard": "guard_failed",
        "example": "example_failed",
    }
    causes = tuple(
        {"kind": kinds[kind], "check": label} for label, kind in failures.items()
    )
    return Result(
        Verdict.DETECTED,
        "proof/check fails: " + "; ".join(failures),
        frozenset(failures),
        causes,
    )


def check_rust(model, project, verifier, bounds, sources, kani_work, mutation, work):
    """Run Kani on the named harness in a mutated copy of the crate; the mutation covers that harness.

    A local build script can both save an absolute source path and generate files inside the source tree.
    It must run for each fresh copy. Otherwise preserve the paths of both source and target for Cargo.
    """
    if sources.local_build_script:
        kani_work = work
    else:
        kani.tag_cache(work)
        (kani_work / "source").rename(work / "previous")
    copy = sources.stage(project, kani_work)
    covers = frozenset({mutation.detects})
    (copy / model.relative_to(project)).write_text(mutation.apply(), encoding="utf-8")
    # Cargo resolves configuration from cwd, including paths outside the copied packages.
    outcome = kani.verify(
        copy,
        kani_work,
        verifier,
        mutation.detects,
        bounds[mutation.detects].unwind,
        cwd=project,
    )
    if outcome.verdict is kani.Verdict.PASS:
        return Result(Verdict.MISSED, covers=covers)
    if outcome.verdict is kani.Verdict.REFUTED:
        kinds = {"cover": "cover_lost", "assertion": "assertion_refuted"}
        causes = tuple(
            {
                "kind": kinds.get(check.category, "property_refuted"),
                "check": mutation.detects,
                "category": check.category,
                "status": check.status.lower(),
                "description": check.description,
            }
            for check in outcome.refutations
        )
        return Result(Verdict.DETECTED, "; ".join(outcome.failures), covers, causes)
    return Result(Verdict.ERROR, "\n".join(outcome.failures) + "\n" + outcome.output)


def project_root(model, *markers):
    return next(
        (
            parent
            for parent in model.parents
            if any((parent / marker).is_file() for marker in markers)
        ),
        None,
    )


def lake_project(model):
    return project_root(model, "lakefile.toml", "lakefile.lean")


def tla_runner(spec, mutations, run, *, original=None):
    """Preserve the execution plan of every matching spec section, check TLC once, and pass the unmutated
    spec on every run the mutations select."""
    matrix = original.path if original is not None else spec.with_suffix(".matrix")
    try:
        if original is None:
            if not matrix.is_file():
                stop(f"{matrix} is missing; mutations use its checks and runs")
            original = MatrixPlan(matrix)
        plan = original.mutations_for(spec)
    except MatrixError as error:
        print("\n".join(f"FAIL {problem}" for problem in error.problems))
        raise Stopped(str(error), 2) from None
    except ValueError as error:
        stop(str(error))
    selected = {}
    for mutation in mutations:
        if mutation.detects not in plan.detectors:
            stop(
                f"mutation '{mutation.label}': detects '{mutation.detects}', which {matrix} does not check"
            )
        try:
            selected[mutation.detects, mutation.only] = plan.selected(
                mutation.detects, mutation.only
            )
        except ValueError as error:
            stop(f"mutation '{mutation.label}': {error}")
    try:
        original, imports = detector_sources(
            mutations[0].original, {m.detects.removeprefix("reach:") for m in mutations}
        )
        imported = {}
        for mutation in mutations:
            name = mutation.detects.removeprefix("reach:")
            edited, new_imports = detector_sources(mutation.apply(), {name})
            if (
                edited.get(name) != original.get(name)
                or name not in original
                and imports != new_imports
            ):
                stop(
                    f"mutation '{mutation.label}' changes TLA+ detector '{mutation.detects}'"
                )
            if name not in original:
                modules = {
                    task.module for task in selected[mutation.detects, mutation.only]
                }
                for module in sorted(modules):
                    if not imported_detector(module, name, imports, imported):
                        stop(
                            f"mutation '{mutation.label}': cannot locate TLA+ detector '{mutation.detects}' in {module} or its imports"
                        )
    except ValueError as error:
        stop(str(error))
    checker = engine()
    with tempfile.TemporaryDirectory(
        prefix="formal-tlc-originals-", dir=storage.ensure_temp_root()
    ) as temporary:
        print(f"ENGINE {checker.label}", flush=True)
        try:
            check_originals(
                plan,
                checker,
                [(mutation.detects, mutation.only) for mutation in mutations],
                Path(temporary),
            )
        except ValueError as error:
            stop(str(error))
    return Prepared(
        plan.properties, partial(check_tla, plan, checker), checker.summary_suffix
    )


def lean_runner(
    model, mutations, run, *, require_frozen_properties=False, original=None
):
    """Target the frozen theorems that Lean finds public in the source, including their namespaces."""
    project = lake_project(model)
    if project is None:
        stop(f"{model} is in no Lake project")
    targets, broken_checks = lean_mutations.prepare(
        model,
        project,
        require_frozen_properties=require_frozen_properties,
        original=original,
    )
    return Prepared(targets, partial(check_lean, broken_checks))


def rust_runner(model, mutations, run):
    """Discover the harnesses and check the unmutated crate in a Kani work directory that the mutations reuse."""
    project = project_root(model, "Cargo.toml")
    if project is None:
        stop(f"{model} is in no Rust crate")
    verifier = kani.Kani()
    work = Path(
        run.enter_context(
            tempfile.TemporaryDirectory(
                prefix="formal-kani-", dir=storage.ensure_temp_root()
            )
        )
    )
    try:
        sources = verifier.crate_sources(project)
        copy = sources.stage(project, work)
        bounds = kani.discover(copy, work, verifier, cwd=project)
        for mutation in mutations:
            if mutation.detects not in bounds:
                stop(
                    f"mutation '{mutation.label}': unknown harness '{mutation.detects}'"
                )
        selected = {mutation.detects for mutation in mutations}
        kani.reject_should_panic(bounds, sorted(selected))
        swaps = kani.swapped_code(work)
        kani.reject_swapped_code(swaps, bounds, sorted(selected), verifier)
        staged_model = (copy / model.relative_to(project)).resolve()
        local = {name for name in selected if bounds[name].source == staged_model}
        original = function_sources(mutations[0].original, local) if local else []
        for mutation in mutations:
            name = mutation.detects
            if name not in local:
                continue
            line = bounds[name].line
            qualified = "::" + item_path(name)
            owners = [
                site.owner
                for site in original
                if site.first <= line <= site.last and qualified.endswith(site.owner)
            ]
            if len(owners) != 1:
                stop(
                    f"mutation '{mutation.label}': cannot locate Rust harness '{name}' unambiguously at "
                    f"{model}:{line}; put the harness on its own lines outside macro definitions"
                )
            owner = owners[0]
            edited = function_sources(mutation.apply(), {name})
            if [
                (site.text, site.context) for site in edited if site.owner == owner
            ] != [
                (site.text, site.context) for site in original if site.owner == owner
            ]:
                stop(f"mutation '{mutation.label}' changes Rust harness '{name}'")
        for name in sorted(selected):
            outcome = kani.verify(
                copy,
                work,
                verifier,
                name,
                bounds[name].unwind,
                cwd=project,
                playback=True,
            )
            if outcome.verdict is not kani.Verdict.PASS:
                stop(
                    f"unmutated Rust harness '{name}' did not pass: "
                    + "; ".join(outcome.failures)
                    + "\n"
                    + outcome.output
                )
    except (kani.CheckError, ValueError) as error:
        stop(str(error))
    targets = {
        name for name, harness in bounds.items() if harness.source == staged_model
    } | selected
    return Prepared(
        targets, partial(check_rust, model, project, verifier, bounds, sources, work)
    )


# Each runner checks the names the mutations detect and that the unmutated model passes the checks they select,
# then returns the names they must cover and a check for one mutation.
# A runner can enter a temporary directory into run, an ExitStack that closes after the last mutation.
# A TLA+ or Rust mutation covers the name it detects; a Lean mutation covers the theorems that fail on it.
LANGUAGES = {
    ".tla": Language("TLA+", needs_detects=True, takes_only=True, runner=tla_runner),
    # Every mutation of a model reads the same comments, so they are found once per model text.
    ".lean": Language(
        "Lean",
        needs_detects=False,
        takes_only=False,
        runner=lean_runner,
        comments=lru_cache(maxsize=2)(lean_source.comments),
    ),
    ".rs": Language("Rust", needs_detects=True, takes_only=False, runner=rust_runner),
}


def main():
    if len(sys.argv) != 2:
        stop("usage: mutate.py <Name.mutations>", 2)
    given = Path(sys.argv[1])
    path = Path(realpath(given))
    if path.is_file() and (model := model_beside(path)):
        if problem := misleading_link(given, path, model.suffix):
            stop(problem, 2)
        # Kani compiles a linked file in the crate that holds the link.
        if model.suffix == ".rs" and given.with_suffix(".rs").is_file():
            path = model_path(given)
    return check(path)


def models_beside(path):
    return [path.with_suffix(suffix) for suffix in LANGUAGES]


def model_beside(path):
    return next((model for model in models_beside(path) if model.is_file()), None)


def misleading_link(given, used, suffix):
    """Apply runner.misleading_link to the model with this suffix that goes with each path, and to what it imports."""
    own, read = given.with_suffix(suffix), used.with_suffix(suffix)

    def pairs():
        yield own, read
        if suffix == ".tla":
            for module in reached(read.parent, read.stem)[1:]:
                yield own.with_name(f"{module}.tla"), read.with_name(f"{module}.tla")
        elif suffix == ".lean" and own.is_file():
            # Lean imports from the Lake project around a model, and Lake builds no model that a link takes out of it.
            yield tuple(
                lake_project(path.parent.resolve() / path.name) for path in (own, read)
            )

    return runner.misleading_link(given, used, pairs())


def check(path, *, expected_model=None, suite=None, original=None):
    """Run the mutations, optionally requiring a specific model and reporting individual results.

    original is the unmutated model as a checker already prepared it: the MatrixPlan that TLC ran for a TLA+ spec,
    whose plan the mutations then share, or the lean.Original that Lean verified, so the runner need not check it again.
    """
    if not path.is_file():
        stop(f"{path} does not exist")
    models = models_beside(path)
    model = model_beside(path)
    if model is None:
        stop(
            f"no {', '.join(model.name for model in models[:-1])} or {models[-1].name} beside {path}"
        )
    if expected_model is not None:
        if model.resolve() != expected_model.resolve():
            stop(f"{path} selects {model}, not the requested model {expected_model}")
        model = expected_model
    language = LANGUAGES[model.suffix]
    # TLC reads a module with a byte that is not UTF-8, so the mutated copy has to keep that byte. Lake and rustc refuse it.
    text = read_utf8(model, "surrogateescape" if model.suffix == ".tla" else "strict")
    mutations, errors = [], []
    for label, directives in parse(path):
        try:
            mutations.append(make_mutation(label, directives, model, text, language))
        except ValueError as error:
            errors.append(error)
    for error in errors:
        print(f"FAIL {error}")
    if errors:
        raise Stopped("\n".join(map(str, errors)), 1)
    with contextlib.ExitStack() as run:
        prepare = (
            language.runner
            if original is None
            else partial(language.runner, original=original)
        )
        if expected_model is not None and model.suffix == ".lean":
            prepare = partial(prepare, require_frozen_properties=True)
        prepared = prepare(model, mutations, run)
        if expected_model is not None and not prepared.targets:
            stop(
                f"{expected_model} has no checked property requiring mutation coverage"
            )
        storage.warn_runtime()
        temp_root = storage.ensure_temp_root()

        detected, covered = 0, set()
        for mutation in mutations:
            with tempfile.TemporaryDirectory(dir=temp_root) as work:
                result = prepared.check(mutation, Path(work))
            if suite is not None:
                suite.observe(mutation, result)
            if result.verdict is Verdict.ERROR:
                stop(
                    f"mutation '{mutation.label}' did not reach a verdict:\n{result.detail.strip()}"
                )
            detected += result.verdict is Verdict.DETECTED
            covered |= result.covers
            print(
                f"{result.verdict.value} {mutation.label}"
                + (f": {result.detail}" if result.detail else ""),
                flush=True,
            )
    uncovered = sorted(prepared.targets - covered)
    if suite is not None:
        suite.uncovered = uncovered
    for name in uncovered:
        print(f"UNCOVERED {name}")
    if model.suffix == ".lean":
        print(LEAN_NOTE)
    print(
        f"SUMMARY {detected} of {len(mutations)} mutations detected"
        + (f", {len(uncovered)} properties without a mutation" if uncovered else "")
        + prepared.summary_suffix
    )
    return 0 if detected == len(mutations) and not uncovered else 1


def guarded_main():
    try:
        return main()
    except lean_mutations.AnalysisError as error:
        print(error)
        return error.status


if __name__ == "__main__":
    runner.run(guarded_main)
