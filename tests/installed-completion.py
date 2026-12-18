# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the copied skill's public completion command with real checkers."""

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(skill, project, script, *arguments, code=0):
    # Ignore Python environment overrides and installed site packages. The copied scripts
    # are on the import path and the cwd is a separate project.
    command = [sys.executable, "-E", "-S", "-B", skill / "scripts" / script, *arguments]
    done = subprocess.run(
        command, cwd=project, capture_output=True, encoding="utf-8", check=False
    )
    assert done.returncode == code, (
        command,
        done.returncode,
        code,
        done.stdout,
        done.stderr,
    )
    return done


def check_grader(skill, project, args, text, structured):
    """Feed real copied-installation output to the same call reader used for recorded transcripts."""
    sys.path.insert(0, str(ROOT / "evals/lib"))
    import evidence
    import grade
    import transcript

    def accepted(output, *, as_json=True):
        command = shlex.join(
            [
                "python3",
                str(skill / "scripts/complete.py"),
                *args,
                *(["--json"] if as_json else []),
            ]
        )
        call = transcript.Call(
            "shell", "bash", command, "", "", output, True, 1, 2, str(project)
        )
        run = transcript.Run(
            str(project), (str(project),), (call,), "", "", transcript.Usage(0, 0, 0)
        )
        return (
            grade.completed_call(
                run, call, args[0], evidence.COMPLETION_LANGUAGE[Path(args[0]).suffix]
            )
            is not None
        )

    assert accepted(text.stdout, as_json=False), text.stdout
    for output in (
        structured.stdout,
        structured.stdout + structured.stderr,
        structured.stderr + structured.stdout,
    ):
        assert accepted(output), output
    assert not accepted(
        structured.stderr.replace("CHECKER PASS", "CHECKER INCOMPLETE")
        + structured.stdout
    )
    if args[0].endswith(".tla"):
        mismatch = structured.stderr.replace("reach Full one", "reach Other one")
        assert not accepted(mismatch + structured.stdout)
        doc = json.loads(structured.stdout)
        doc["checks"]["mutations"]["results"][0]["causes"][0]["check"] = "Other"
        assert not accepted(json.dumps(doc))


def complete(skill, project, target, language, code, markers, *arguments):
    args = [
        target,
        "--no-fixes",
        "--no-contract",
        "the synthetic fixture has no caller",
        *arguments,
    ]
    text = run(skill, project, "complete.py", *args, code=code)
    structured = run(skill, project, "complete.py", *args, "--json", code=code)
    status, verdict = (
        ("complete", "COMPLETE") if code == 0 else ("incomplete", "INCOMPLETE")
    )
    absolute_target = str(project / target)
    for diagnostics in (text.stdout, structured.stderr):
        lines = diagnostics.splitlines()
        assert lines[-1:] == [f"{verdict} {absolute_target}"], diagnostics
        assert ("CHECKER PASS" if code == 0 else "CHECKER INCOMPLETE") in lines, (
            diagnostics
        )
        for marker in markers:
            assert marker in diagnostics, (marker, diagnostics)
    report = json.loads(structured.stdout)
    assert (
        report["schema_version"],
        report["target"],
        report["language"],
        report["status"],
    ) == (1, absolute_target, language, status), report
    checks = report["checks"]
    assert checks["checker"]["status"] == ("pass" if code == 0 else "fail"), report
    if code == 0:
        check_grader(skill, project, args, text, structured)
    print(f"installed {language} {status}: text and JSON both exit {code}", flush=True)
    return checks


def assert_detection(checks, label, cause_kind, detector):
    mutations = checks["mutations"]
    assert mutations["status"] == "pass" and mutations["uncovered"] == [], mutations
    (result,) = mutations["results"]
    assert (result["label"], result["outcome"]) == (label, "detected"), result
    assert any(
        (cause["kind"], cause["check"]) == (cause_kind, detector)
        for cause in result["causes"]
    ), result


def tla(skill, project):
    model = "Cycle.tla"
    (project / model).write_text(r"""---- MODULE Cycle ----
EXTENDS Naturals
CONSTANT Limit
VARIABLE x
Advance == x < Limit /\ x' = x + 1
Reset == x >= Limit /\ x' = 0
Spec == x = 0 /\ [][Advance \/ Reset]_x
Safe == x <= 1
Full == x = 1
====
""")
    matrix = project / "Cycle.matrix"
    checks = "spec Cycle.tla\ncheck INVARIANT Safe\nreach Full | one\nrun one | Limit="
    matrix.write_text(checks + "1\n")
    (project / "Cycle.mutations").write_text(
        "mutation skip a state\ndetects Safe\n- x + 1\n+ x + 2\n"
    )
    args = ["--new", "--reach", "Full"]
    engine = (
        "everystate"
        if os.environ.get("TLC_ENGINE", "").strip() == "everystate"
        else "TLC"
    )
    healthy = complete(
        skill,
        project,
        model,
        "tla",
        0,
        (
            f"ENGINE {engine} ",
            "PASS Cycle one 2 distinct states",
            "PASS Cycle reach Full one: shortest trace 2 states",
            "DETECTED skip a state",
            "REACH PASS",
        ),
        *args,
    )
    checker = healthy["checker"]
    assert checker["engine"].startswith(engine + " "), checker
    (search,) = checker["runs"]
    assert (search["status"], search["states"], search["search_finished"]) == (
        "pass",
        2,
        True,
    ), search
    (reach,) = checker["reaches"]
    assert (reach["operator"], reach["status"], reach["transitions"]) == (
        "Full",
        "witness",
        1,
    ), reach
    assert healthy["reach"]["required"] == [
        {"operator": "Full", "status": "witness"}
    ], healthy
    assert_detection(healthy, "skip a state", "property_counterexample", "Safe")

    matrix.write_text(checks + "2\n")
    broken = complete(
        skill,
        project,
        model,
        "tla",
        1,
        (
            "FAIL Cycle one ",
            "Error: Invariant Safe is violated",
            "REACH INCOMPLETE",
        ),
        *args,
    )
    (counterexample,) = broken["checker"]["runs"]
    assert counterexample["status"] == "fail", counterexample
    assert counterexample["violation"] == {
        "kind": "Invariant",
        "name": "Safe",
        "initial": False,
    }, counterexample
    assert broken["reach"]["status"] == "fail", broken


def lean(skill, project):
    (project / "Model").mkdir()
    template = skill / "examples" / "lean-template"
    for name in ("lakefile.toml", "lake-manifest.json", "lean-toolchain"):
        shutil.copyfile(template / name, project / name)
    model = "Model/Step.lean"
    original = """/-!
## Approximations

- exact `step` step.c:1-3: the same increment.
-/
namespace Step
def step (n : Nat) : Nat := n + 1
theorem bounded (n : Nat) (h : n < 2) : step n < 3 := by simp [step]; omega
end Step
"""
    witness = (
        "private theorem Step.bounded.witness : ∃ n : Nat, n < 2 := ⟨0, by decide⟩\n"
    )
    (project / model).write_text(original + witness, encoding="utf-8")
    (project / "Model/Step.mutations").write_text(
        "mutation increment by two\n- n + 1\n+ n + 2\n"
    )
    run(skill, project, "lean.py", "check", ".", "--freeze", model)
    recorded = run(
        skill, project, "baseline.py", "record", "before.json", "Model/Step.statements"
    )
    (entry,) = (
        line for line in recorded.stdout.splitlines() if line.startswith("RECORDED ")
    )
    args = ["--baseline", "before.json", entry.split()[-1]]

    healthy = complete(
        skill,
        project,
        model,
        "lean",
        0,
        (
            "WITNESS checked Step.bounded",
            "REPLAYED 1 modules through the Lean kernel",
            "DETECTED increment by two",
            "BASELINE PASS",
        ),
        *args,
    )
    checker = healthy["checker"]
    assert checker["engine"] == "Lean" and checker["proof"]["status"] == "pass", checker
    assert checker["statements"] == checker["kernel_replay"] == "pass", checker
    assert checker["witnesses"] == [{"theorem": "Step.bounded", "status": "checked"}], (
        checker
    )
    (ledger,) = checker["ledgers"]
    assert ledger["status"] == "recorded" and ledger["entries"] == [
        {
            "class": "exact",
            "declaration": "Step.step",
            "location": "step.c:1-3",
            "reason": "the same increment.",
        }
    ], ledger
    assert healthy["baseline"]["outcome"] == "unchanged", healthy
    assert_detection(
        healthy, "increment by two", "proof_sensitivity", "theorem Step.bounded"
    )

    (project / model).write_text(original)
    broken = complete(
        skill,
        project,
        model,
        "lean",
        1,
        (
            "FROZEN Step.bounded.witness: statement changed",
            "MUTATIONS INCOMPLETE",
            "BASELINE PASS",
        ),
        *args,
    )
    checker = broken["checker"]
    assert checker["proof"]["status"] == "pass" and checker["statements"] == "fail", (
        checker
    )
    assert broken["baseline"]["outcome"] == "unchanged", broken
    assert broken["mutations"]["status"] == "fail", broken


def kani(skill, project):
    (project / "src").mkdir()
    shutil.copyfile(skill / "examples/kani-template/Cargo.toml", project / "Cargo.toml")
    model = "src/lib.rs"
    original = """const OFFSET: u8 = 0;

pub fn step(n: u8) -> u8 {
    n + 1 + OFFSET
}

#[cfg(kani)]
#[kani::proof]
#[kani::unwind(2)]
fn bounded_step() {
    let n: u8 = kani::any();
    kani::assume(n < 2);
    kani::cover!(n == 1, "upper input");
    assert!(step(n) == n + 1, "step increment");
}
"""
    (project / model).write_text(original)
    (project / "src/lib.mutations").write_text(
        "mutation increment by two\ndetects bounded_step\n- n + 1 + OFFSET\n+ n + 2 + OFFSET\n"
    )
    healthy = complete(
        skill,
        project,
        model,
        "kani",
        0,
        (
            "PASS bounded_step unwind=2 ",
            "DETECTED increment by two: assertion Failure: ",
        ),
        "--new",
    )
    checker = healthy["checker"]
    assert checker["engine"] == "Kani", checker
    (harness,) = checker["harnesses"]
    assert (harness["name"], harness["status"], harness["unwind"]) == (
        "bounded_step",
        "pass",
        2,
    ), harness
    (cover,) = harness["covers"]
    assert cover["status"] == "satisfied" and "upper input" in cover["description"], (
        cover
    )
    assert_detection(healthy, "increment by two", "assertion_refuted", "bounded_step")

    (project / model).write_text(original.replace("OFFSET: u8 = 0", "OFFSET: u8 = 1"))
    broken = complete(
        skill,
        project,
        model,
        "kani",
        1,
        (
            "FAIL bounded_step unwind=2 ",
            "Concrete playback unit test",
        ),
        "--new",
    )
    (harness,) = broken["checker"]["harnesses"]
    assert (harness["name"], harness["status"], harness["unwind"]) == (
        "bounded_step",
        "refuted",
        2,
    ), harness
    assert any("step increment" in reason for reason in harness["reasons"]), harness


def refutation(skill, project):
    """Run the optional helper from a read-only copied skill, with no project writes."""
    template = skill / "examples/lean-template"
    (project / "Model").mkdir()
    for name in ("lakefile.toml", "lake-manifest.json", "lean-toolchain"):
        shutil.copyfile(template / name, project / name)
    for suffix in ("lean", "mutations", "statements"):
        name = "Model/BoundedQueue." + suffix
        shutil.copyfile(template / name, project / name)
    candidate = project / "claim.json"
    shutil.copyfile(template / candidate.name, candidate)
    request = json.loads(candidate.read_bytes())
    assert request["theorem"] == "BoundedQueue.claim_keeps_invariant" and request[
        "inputs"
    ] == [1, [1, 0], [2, 0]]
    modes = {path: path.stat().st_mode for path in (skill, *skill.rglob("*"))}
    try:
        for path, mode in modes.items():
            path.chmod(mode & ~0o222)
        for inputs, code, status in (
            (request["inputs"], 0, "counterexample_checked"),
            ([1, [0, 0], [1, 0]], 1, "candidate_rejected"),
        ):
            if code:
                candidate.write_text(json.dumps({**request, "inputs": inputs}))
            before = {
                str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in project.rglob("*")
                if path.is_file()
            }
            done = run(
                skill,
                project,
                "refute.py",
                "Model/BoundedQueue.mutations",
                candidate.name,
                "--json",
                code=code,
            )
            report = json.loads(done.stdout)
            assert (report["kind"], report["version"], report["status"]) == (
                "lean_refutation",
                1,
                status,
            ), report
            for label in ("original_opposite", "mutant"):
                assert report["evidence"][label]["kernel_replay"] == "pass", report
            if code == 1:
                assert (
                    report["evidence"]["unsatisfied"]["kind"] == "negated_conclusion"
                ), report
            after = {
                str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in project.rglob("*")
                if path.is_file()
            }
            assert before == after, "refutation changed the target project"
            print(
                f"installed refutation {status}: exit {code}, both replays, unchanged project",
                flush=True,
            )
    finally:
        for path, mode in modes.items():
            path.chmod(mode)


def main():
    cases = {"tla": tla, "lean": lean, "kani": kani, "refute": refutation}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("languages", choices=tuple(cases), nargs="+")
    args = parser.parse_args()
    temporary_root = Path(tempfile.gettempdir()).resolve()
    if temporary_root.is_relative_to(ROOT):
        temporary_root = Path("/tmp")
    with tempfile.TemporaryDirectory(
        prefix="formal-installed-", dir=temporary_root
    ) as temporary:
        work = Path(temporary).resolve()
        skill = work / "copied skill with spaces"
        shutil.copytree(
            ROOT / "skills/formal-verify",
            skill,
            ignore=shutil.ignore_patterns(".lake", "target", "__pycache__", "corpus"),
        )
        for language in args.languages:
            project = work / (language + " project with spaces")
            project.mkdir()
            cases[language](skill, project)


if __name__ == "__main__":
    main()
