# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the search protocol against frozen data and the real pinned Lean."""

import io
import json
import os
import runpy
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout, suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "skills/formal-verify/scripts"
sys.path.insert(0, str(SCRIPTS))
import refute

CLI = SCRIPTS / "search-lean.py"
API = runpy.run_path(str(CLI))
ORACLE = json.loads(
    Path(__file__).with_name("search-oracles.json").read_text(encoding="utf-8")
)
BASE = {key: ORACLE[key] for key in ("version", "mutation", "theorem")}


def rejected(error_type, action, expected):
    try:
        action()
    except error_type as error:
        assert expected in str(error), error
    else:
        raise AssertionError(f"unexpectedly accepted {expected}")


def write_request(path, document):
    path.write_bytes(API["json_bytes"](document))
    return path


def portable():
    parse = API["parse_domain"]
    canonical_rows = API["canonical_rows"]
    check_screen = API["check_screen"]
    inputs = ORACLE["cases"]["one-past-window"]["inputs"]
    rows = list(canonical_rows(parse({**BASE, "inputs": inputs}), 256))
    assert len(rows) == len({json.dumps(row) for row in rows}) == 36
    assert rows[0] == [1, [0, 0], [0, 0]] and rows[-1] == [1, [1, 1], [2, 2]]
    rejected(
        refute.Rejected,
        lambda: list(canonical_rows(parse({**BASE, "inputs": inputs}), 35)),
        "35 tuples",
    )
    enormous = parse({**BASE, "inputs": [[0, 10**80], [0, 10**80]]})
    rejected(
        refute.Rejected, lambda: list(canonical_rows(enormous, 4096)), "4096 tuples"
    )
    for invalid in (
        [[1, 0]],
        [[0, True]],
        [[-1, 0]],
        ["by decide"],
        [[[0, 0], [[0, 1]]]],
        [None],
    ):
        rejected(
            refute.BadInput,
            lambda invalid=invalid: parse({**BASE, "inputs": invalid}),
            "range",
        )
    rejected(
        refute.BadInput,
        lambda: API["read_document"]('{"version":1,"version":1}'),
        "duplicate JSON",
    )

    for index in (0, len(rows) - 1):
        flags = [[row, i == index] for i, row in enumerate(rows)]
        assert check_screen(flags, rows) == rows[index]
    negative = [[row, False] for row in rows]
    assert check_screen(negative, rows) is None
    for changed in (
        negative[:-1],
        negative[:1] + negative[:-1],
        negative[::-1],
        [[[True, [0, 0], [0, 0]], False], *negative[1:]],
    ):
        rejected(
            refute.Rejected,
            lambda changed=changed: check_screen(changed, rows),
            "exact domain",
        )
    for status, code in (("counterexample_checked", 0), ("finite_domain_checked", 1)):
        partial = {"kind": "lean_search", "version": 1, "status": status}
        rejected(
            refute.Rejected,
            lambda partial=partial, code=code: API["validate_worker_report"](
                partial, code
            ),
            "without complete checked evidence",
        )

    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        proof = work / "finite-certificate.lean"
        reviewed = refute.digest(b"original certificate bytes")
        proof.write_bytes(b"changed certificate bytes")
        report = {"evidence": [proof.name], "evidence_sha256": {proof.name: reviewed}}
        rejected(
            refute.Rejected,
            lambda: API["evidence_files"](work, report),
            "staged evidence changed",
        )
        mutations = work / "Model.mutations"
        mutations.touch()
        cycle = work / "cycle.json"
        cycle.symlink_to(cycle.name)
        invalid = run_cli(mutations, cycle, work / "cyclic-result", 2, "invalid_input")
        assert "cannot resolve search inputs" in invalid["reason"], invalid
        deep = work / "deep.json"
        deep.write_text(
            '{"version":1,"mutation":"edit","theorem":"Model.property","inputs":'
            + "[" * 1500
            + "0"
            + "]" * 1500
            + "}",
            encoding="utf-8",
        )
        run_cli(mutations, deep, work / "deep-result", 2, "invalid_input")
        unusable = write_request(work / "unusable.json", {**BASE, "inputs": [["x"]]})
        for limit, reason in (
            ("600", "natural numbers"),
            ("601", "a timeout up to 600s"),
        ):
            invalid = run_cli(
                mutations,
                unusable,
                work / "limit-result",
                2,
                "invalid_input",
                "--timeout",
                limit,
            )
            assert reason in invalid["reason"], invalid
        deep.write_text(
            '{"version":1,"theorem":"Model.property","inputs":[],"mutation":'
            + "[" * 991
            + "0"
            + "]" * 991
            + "}",
            encoding="utf-8",
        )
        run_cli(mutations, deep, work / "deep-metadata-result", 2, "invalid_input")
        deep.write_bytes(b'{"\\ud800":0,"\\ud800":1}')
        run_cli(mutations, deep, work / "invalid-key-result", 2, "invalid_input")
        valid = write_request(work / "valid-domain.json", {**BASE, "inputs": inputs})
        test_stopped_worker(mutations, valid, work / "stopped-worker-result")
        test_killed_steps(work)
        for output in (work / ("a" * 400), work / "missing-directory" / "result"):
            invalid = run_cli(mutations, valid, output, 2, "invalid_input")
            assert "evidence output" in invalid["reason"], invalid

        source = ROOT / "skills/formal-verify/examples/lean-template"
        model = refute.copy_project(source, work / "frozen-bad", "Model.lean", b"")
        model.with_suffix(".mutations").touch()
        model.with_suffix(".statements").write_text(
            "[" * 5000 + "0" + "]" * 5000, encoding="utf-8"
        )
        run_cli(
            model.with_suffix(".mutations"),
            valid,
            work / "bad-frozen-result",
            2,
            "invalid_input",
        )
    test_group_cleanup()


def test_group_cleanup():
    with tempfile.TemporaryDirectory() as temporary:
        marker = Path(temporary) / "pid"
        child = "import os, sys, time; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
        worker = """
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import processes
with processes.keep_checker_group(), patch.object(processes, "_listing", return_value=None):
    processes.run_captured([sys.executable, "-c", sys.argv[2], sys.argv[3]], timeout=1.5)
"""
        done = API["processes"].run_captured(
            [sys.executable, "-B", "-c", worker, str(SCRIPTS), child, str(marker)],
            timeout=10,
            encoding="utf-8",
        )
        assert done.returncode == -signal.SIGKILL, (
            done.returncode,
            done.stdout,
            done.stderr,
        )
        pid = int(marker.read_text())
        for _ in range(20):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            status = Path(f"/proc/{pid}/stat")
            with suppress(FileNotFoundError):
                if status.read_text().split(") ", 1)[-1].startswith("Z "):
                    return
            time.sleep(0.05)
        raise AssertionError("nested timed checker was still running")


def run_cli(mutations, request, output, code, status, *args):
    child = subprocess.run(
        [sys.executable, "-B", CLI, mutations, request, "--out", output, *args],
        capture_output=True,
        text=True,
        timeout=135,
        check=False,
    )
    assert child.returncode == code, (child.returncode, child.stdout, child.stderr)
    assert "Traceback (most recent call last)" not in child.stderr, child.stderr
    result = json.loads(child.stdout)
    assert result["status"] == status, result
    if code in (0, 1):
        assert json.loads((output / "result.json").read_text()) == result
        assert (output / "domain.json").read_bytes() == request.read_bytes()
    else:
        try:
            output.lstat()
        except OSError:
            pass
        else:
            raise AssertionError(f"an incomplete search created {output}")
    return result


def real(project, work):
    mutations = project / "Model/BoundedQueue.mutations"
    cases = ORACLE["cases"]
    hit = write_request(
        work / "hit-request.json",
        {**BASE, "inputs": cases["one-past-window"]["inputs"]},
    )
    if (project / "lean-toolchain").read_text().strip() == "leanprover/lean4:v4.20.0":
        old = run_cli(mutations, hit, work / "old-result", 3, "unavailable")
        assert "ships no leanchecker" in old["reason"], old
        return

    real_screen = API["screen"]
    observed = []
    with patch.dict(
        API["search"].__globals__,
        {
            "screen": verify_screen(
                real_screen, cases["one-past-window"]["expected"], observed
            ),
        },
    ):
        stage = work / "hit-audit"
        stage.mkdir()
        result = API["worker"](mutations, hit, stage, 256, time.monotonic() + 120)
    assert result["status"] == "counterexample_checked", result
    assert (result["proposed"], result["screened"], result["replayed"]) == (36, 36, 1)
    candidate = json.loads((stage / "candidate.json").read_text())
    assert candidate["inputs"] == cases["one-past-window"]["expected"][0]
    explicit = json.loads((stage / "refutation.json").read_text())
    assert explicit["evidence"]["mutant"]["kernel_replay"] == "pass", explicit
    proof = explicit["evidence"]["mutant"]
    damaged = {
        **explicit,
        "evidence": {
            **explicit["evidence"],
            "mutant": {"kernel_replay": proof["kernel_replay"]},
        },
    }
    rejected(
        refute.Rejected,
        lambda: API["validate_explicit"](
            damaged, (stage / "candidate.json").read_bytes(), result, str(hit)
        ),
        "lacks a complete certificate",
    )
    duplicated = {
        **explicit,
        "evidence": {
            **explicit["evidence"],
            "mutant": explicit["evidence"]["original_opposite"],
        },
    }
    rejected(
        refute.Rejected,
        lambda: API["bind_explicit_proofs"](
            observed[0], duplicated, BASE["theorem"], candidate["inputs"]
        ),
        "differs from its selected proposition",
    )
    test_integrity(observed[0], work)

    miss = write_request(
        work / "miss-request.json",
        {**BASE, "inputs": cases["smaller-destination"]["inputs"]},
    )
    result = run_cli(mutations, miss, work / "miss-result", 1, "finite_domain_checked")
    assert (result["proposed"], result["screened"], result["replayed"]) == (24, 24, 24)
    proof = work / "miss-result/finite-certificate.lean"
    assert refute.digest(proof.read_bytes()) == result["certificate_sha256"]
    assert proof.read_text().count("theorem search_no_refutation_") == 24
    test_completion_report(mutations, miss, work / "miss-result", result)
    test_finite_binding(observed[0], work, cases["smaller-destination"]["inputs"])

    # Even a full, correctly ordered screen is insufficient for a miss.
    for name, selection, error in (
        ("all-negative", None, "decide"),
        ("false-first", 0, "did not independently replay"),
    ):
        stage = work / name
        stage.mkdir()
        with patch.dict(
            API["search"].__globals__,
            {
                "screen": lambda _work, _prepared, _theorem, _plan, rows, selection=selection: [
                    [row, i == selection] for i, row in enumerate(rows)
                ],
            },
        ):
            result = API["worker"](mutations, hit, stage, 256, time.monotonic() + 120)
        assert result["status"] == "inconclusive" and error in result["reason"], result
    test_preflight(work, mutations, hit)
    late = run_cli(
        mutations, hit, work / "late-result", 4, "inconclusive", "--timeout", "3"
    )
    assert late["reason"] == "the search did not finish within 3 seconds", late
    test_screen_warning(work, mutations)
    test_screen_name(work, project)
    print(
        "PASS Lean search checked the whole truth table, replayed a hit and a miss, and rejected both false screens"
    )


def verify_screen(screen, expected, observed):
    def checked(*args):
        values = screen(*args)
        assert [row for row, hit in values if hit] == expected, values
        observed.append(args[1])
        return values

    return checked


def test_integrity(prepared, work):
    source = prepared.model
    original = source.read_bytes()
    try:
        source.write_bytes(original + b"\n")
        rejected(
            refute.Rejected, prepared.verify_unchanged, "inputs changed during checking"
        )
    finally:
        source.write_bytes(original)

    fake_prefix = work / "selected-tool"
    binary = fake_prefix / "bin/lean"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"initial local tool bytes")
    selected = replace(
        prepared,
        prefix=fake_prefix,
        tool_inputs={"lean": refute.digest(binary.read_bytes())},
    )
    selected.verify_unchanged()
    binary.write_bytes(b"changed local tool bytes")
    rejected(refute.Rejected, selected.verify_unchanged, "toolchain changed")

    candidate_dir = work / "interrupted-replay"
    candidate_dir.mkdir()
    deadline = time.monotonic() + 1

    def interrupt(command, *, timeout, **_):
        assert 0 < timeout <= 1
        assert float(command[-1]) == timeout
        raise subprocess.TimeoutExpired(command, timeout)

    with patch.object(API["processes"], "run_captured", side_effect=interrupt):
        rejected(
            subprocess.TimeoutExpired,
            lambda: API["replay_hit"](
                candidate_dir, prepared, BASE, [1, [1, 0], [2, 0]], deadline
            ),
            "timed out",
        )

    killed_dir = work / "killed-replay"
    killed_dir.mkdir()
    killed = subprocess.CompletedProcess([], -signal.SIGKILL, "", "")
    with patch.object(API["processes"], "run_captured", return_value=killed):
        rejected(
            refute.Rejected,
            lambda: API["replay_hit"](
                killed_dir, prepared, BASE, [1, [1, 0], [2, 0]], time.monotonic() + 60
            ),
            f"refute.py exited {-signal.SIGKILL}",
        )


def test_preflight(work, mutations, request):
    wrong_shape = write_request(work / "wrong-shape.json", {**BASE, "inputs": [[1, 1]]})
    result = run_cli(
        mutations, wrong_shape, work / "wrong-shape-result", 2, "invalid_input"
    )
    assert "domain shape" in result["reason"], result

    original = mutations.read_text(encoding="utf-8")
    unchanged = original.replace(
        "+   if s.next ≤ s.consumed + w then", "+   if s.next < s.consumed + w then"
    )
    assert unchanged != original
    stage = work / "no-op"
    stage.mkdir()

    def unexpected_screen(*_):
        raise AssertionError("screened an unchanged guard")

    try:
        mutations.write_text(unchanged, encoding="utf-8")
        with patch.dict(API["search"].__globals__, {"screen": unexpected_screen}):
            result = API["worker"](
                mutations, request, stage, 256, time.monotonic() + 120
            )
            assert (
                result["status"] == "inconclusive"
                and "proof sensitivity" in result["reason"]
            ), result
    finally:
        mutations.write_text(original, encoding="utf-8")

    template = mutations.parents[1]
    unsupported = work / "unsupported-binder"
    model = refute.copy_project(
        template,
        unsupported,
        "Step.lean",
        b"""namespace Step
def step (n : Nat) := n + 1
theorem property (_flag : Bool) (n : Nat) : n < step n := by simp [step]
end Step
""",
    )
    selection = model.with_suffix(".mutations")
    selection.write_text("mutation no increment\n- n + 1\n+ n\n", encoding="utf-8")
    freeze = subprocess.run(
        [
            sys.executable,
            "-B",
            SCRIPTS / "lean.py",
            "check",
            unsupported,
            "--freeze",
            model,
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert freeze.returncode == 0, (freeze.stdout, freeze.stderr)
    domain = write_request(
        work / "unsupported-domain.json",
        {
            "version": 1,
            "mutation": "no increment",
            "theorem": "Step.property",
            "inputs": [[0, 0], [0, 0]],
        },
    )
    result = run_cli(selection, domain, work / "unsupported-result", 4, "inconclusive")
    assert "expected a flat record of naturals" in result["reason"], result
    selection.write_text("broken\n", encoding="utf-8")
    result = run_cli(
        selection, domain, work / "invalid-mutation-result", 2, "invalid_input"
    )
    assert "broken" in result["reason"], result
    selection.write_bytes(bytes([255, 254]))
    result = run_cli(
        selection, domain, work / "invalid-encoding-result", 2, "invalid_input"
    )
    assert "UTF-8" in result["reason"], result


def test_stopped_worker(mutations, request, output):
    """A checker that reaches a time limit kills the worker's group, or the search stops the worker itself."""
    killed = subprocess.CompletedProcess([], -signal.SIGKILL, "", "")
    timed_out = subprocess.TimeoutExpired(["lean"], 90)
    late = "the search did not finish within 1e-06 seconds"
    unexplained = (
        f"the search worker exited {-signal.SIGKILL} without a report before the deadline; "
        "a Lean step may have reached its own time limit"
    )
    for timeout, ending, reason in (
        ("1e-06", killed, late),
        ("1e-06", timed_out, late),
        ("60", killed, unexplained),
        ("60", timed_out, "a Lean step did not finish within its own 90 second limit"),
    ):
        argv = [CLI, mutations, request, "--out", output, "--timeout", timeout]
        with (
            patch.object(API["processes"], "run_captured", side_effect=[ending]),
            patch.object(sys, "argv", list(map(str, argv))),
            redirect_stdout(io.StringIO()) as printed,
        ):
            assert API["main"]() == 4
        report = json.loads(printed.getvalue())
        assert (report["status"], report["reason"]) == ("inconclusive", reason), report
        assert not output.exists(), output


def test_killed_steps(work):
    """A killed step is named with its exit status, not blamed on the screen's output or the toolchain."""
    prepared = SimpleNamespace(
        pin="pin",
        module="Model.Step",
        library=None,
        mutant_source=b"",
        mutation_path="Step.mutations",
    )
    terms = subprocess.CompletedProcess([], 0, '[[[0], "True"]]', "")
    warning = "Screen.lean:1:0: warning: unused variable `w`\n"
    killed = subprocess.CompletedProcess([], -signal.SIGKILL, warning, "")
    with patch.object(API["processes"], "run_captured", side_effect=[terms, killed]):
        rejected(
            refute.Rejected,
            lambda: API["screen"](work, prepared, "Step.property", [[0, 0]], [[0]]),
            f"Lean screening did not complete (exit {-signal.SIGKILL}): {warning}",
        )

    reason = f"Lean analysis refute-retain exited {-signal.SIGKILL}"
    stopped = subprocess.CompletedProcess([], 4, json.dumps({"reason": reason}), "")
    with patch.object(API["processes"], "run_captured", return_value=stopped):
        rejected(
            refute.Rejected,
            lambda: API["replay_hit"](work, prepared, BASE, [0], time.monotonic() + 60),
            f"refute.py exited 4: {reason}",
        )

    checked = {"toolchain": {"pin": "pin", "version": "Lean", "executables": {}}}
    for steps, reason in (
        ([(137, "", ""), (0, "Lean", "")], "lean --print-prefix exited 137"),
        ([(0, str(work), ""), (137, "", "")], "lean --version exited 137"),
        ([(0, str(work), ""), (0, "Lean 5", "")], "toolchain changed"),
    ):
        with (
            patch.object(API["lean"], "installed", return_value=True),
            patch.object(API["lean"], "step", side_effect=steps),
        ):
            rejected(
                refute.Rejected,
                lambda: API["verify_publication_inputs"](
                    checked, None, None, None, None
                ),
                reason,
            )


def test_screen_warning(work, mutations):
    # Dropping the window leaves `w` unused, so Lean prints a linter warning
    # on the screen's stdout ahead of its batches.
    original = mutations.read_text(encoding="utf-8")
    unused = original.replace(
        "+   if s.next ≤ s.consumed + w then", "+   if s.next < s.consumed + 1 then"
    )
    assert unused != original
    request = write_request(
        work / "warning-request.json",
        {**BASE, "inputs": [[0, 1], [[0, 1], [0, 1]], [[0, 2], [0, 2]]]},
    )
    real_run = API["processes"].run_captured
    screens = []

    def recorded(command, **kwargs):
        result = real_run(command, **kwargs)
        if "Screen.lean" in command:
            screens.append(result.stdout)
        return result

    stage = work / "screen-warning"
    stage.mkdir()
    try:
        mutations.write_text(unused, encoding="utf-8")
        with patch.object(API["processes"], "run_captured", recorded):
            result = API["worker"](
                mutations, request, stage, 256, time.monotonic() + 120
            )
    finally:
        mutations.write_text(original, encoding="utf-8")
    assert len(screens) == 1 and "warning:" in screens[0], screens
    assert result["status"] == "counterexample_checked", result
    candidate = json.loads((stage / "candidate.json").read_text())
    assert candidate["inputs"] == [0, [0, 0], [1, 0]], candidate


def test_completion_report(mutations, request, files, result):
    verified = {name: value for name, value in result.items() if name != "paths"}
    API["validate_worker_report"](verified, 1)
    for field in verified:
        partial = {name: value for name, value in verified.items() if name != field}
        rejected(
            refute.Rejected,
            lambda partial=partial: API["validate_worker_report"](partial, 1),
            "complete",
        )

    rows_file = files / "finite-rows.json"
    raw_rows = rows_file.read_bytes()
    rows = json.loads(raw_rows)
    changed = API["json_bytes"]([*rows[:-1], rows[0]])
    altered = {
        **verified,
        "rows_sha256": refute.digest(changed),
        "evidence_sha256": {
            **verified["evidence_sha256"],
            rows_file.name: refute.digest(changed),
        },
    }
    try:
        rows_file.write_bytes(changed)
        rejected(
            refute.Rejected,
            lambda: API["verified_completion"](
                files, altered, 1, mutations, request, 256
            ),
            "did not enumerate the exact domain",
        )
    finally:
        rows_file.write_bytes(raw_rows)

    payload = API["evidence_files"](files, result)
    validated = request.read_bytes()
    output = files.parent / "stale-publication"

    def changed_at_save():
        request.write_bytes(validated + b"\n")
        API["verify_publication_inputs"](
            result, mutations, request, result["paths"], None
        )

    try:
        rejected(
            refute.Rejected,
            lambda: API["publish"](
                output, payload, result, time.monotonic() + 15, changed_at_save
            ),
            "inputs changed before evidence could be saved",
        )
        assert not output.exists()
    finally:
        request.write_bytes(validated)

    def changed_certificate():
        (output / "finite-certificate.lean").write_text(
            "-- changed after the proof check\n", encoding="utf-8"
        )

    rejected(
        refute.Rejected,
        lambda: API["publish"](
            output, payload, result, time.monotonic() + 15, changed_certificate
        ),
        "staged evidence changed",
    )
    assert not output.exists()


def test_finite_binding(prepared, work, inputs):
    rows = list(
        API["canonical_rows"](API["parse_domain"]({**BASE, "inputs": inputs}), 256)
    )
    real_analysis = API["analysis_json"]

    def duplicate_row(prepared, operation, *args, stdin, **kwargs):
        assert operation == "search-negative-terms"
        supplied = json.loads(stdin)
        assert supplied == rows
        supplied[-1] = supplied[0]
        return real_analysis(
            prepared, operation, *args, stdin=API["json_bytes"](supplied), **kwargs
        )

    duplicated = work / "duplicate-proof-row"
    duplicated.mkdir()
    with patch.dict(API["prove_miss"].__globals__, {"analysis_json": duplicate_row}):
        rejected(
            refute.Rejected,
            lambda: API["prove_miss"](duplicated, prepared, BASE["theorem"], rows),
            "negative propositions did not enumerate the exact domain",
        )

    changed = work / "changed-proof"
    changed.mkdir()

    def alter_saved_source(prepared, operation, *args, **kwargs):
        result = real_analysis(prepared, operation, *args, **kwargs)
        if operation == "search-keys":
            source = changed / "finite/Model" / prepared.model.name
            library = changed / "finite/.lake/build/lib/lean"
            alternate = [
                [width, before, [after[0] + 1, after[1]]]
                for width, before, after in rows
            ]
            rejected(
                refute.Rejected,
                lambda: API["verify_saved_miss"](
                    changed / "finite",
                    prepared.model.name,
                    prepared,
                    BASE["theorem"],
                    alternate,
                    source.read_bytes(),
                    API["compilation_digest"](library),
                ),
                "does not bind the exact finite domain",
            )
            with source.open("ab") as stream:
                stream.write(
                    b"\n-- Changed after Lean supplied the checked theorem keys\n"
                )
        return result

    with patch.dict(
        API["prove_miss"].__globals__, {"analysis_json": alter_saved_source}
    ):
        rejected(
            refute.Rejected,
            lambda: API["prove_miss"](changed, prepared, BASE["theorem"], rows),
            "staged finite certificate changed",
        )


def test_screen_name(work, template):
    project = work / "screen-model"
    model = refute.copy_project(
        template,
        project,
        "Screen.lean",
        b"""namespace Screen
def step (n : Nat) := n + 1
theorem property (n : Nat) : n < step n := by simp [step]
end Screen
""",
    )
    mutations = model.with_suffix(".mutations")
    mutations.write_text("mutation no increment\n- n + 1\n+ n\n", encoding="utf-8")
    freeze = subprocess.run(
        [
            sys.executable,
            "-B",
            SCRIPTS / "lean.py",
            "check",
            project,
            "--freeze",
            model,
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert freeze.returncode == 0, (freeze.stdout, freeze.stderr)
    domain = write_request(
        work / "screen-domain.json",
        {
            "version": 1,
            "mutation": "no increment",
            "theorem": "Screen.property",
            "inputs": [[0, 0]],
        },
    )
    result = run_cli(
        mutations, domain, work / "screen-result", 0, "counterexample_checked"
    )
    assert result["replayed"] == 1


if __name__ == "__main__":
    portable()
    if len(sys.argv) == 3:
        real(*map(Path, sys.argv[1:]))
