# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Reject incomplete or substituted evidence for the two Gauge cases."""

import json
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "evals/lib"))
import grade
import lean_search_case as case
import lean_search_reference as reference
import transcript
from eval_package import copy_package
from probes import ResultProbe


def reject(call, reason):
    try:
        call()
    except ValueError as error:
        assert reason in str(error), error
    else:
        raise AssertionError(f"expected rejection for {reason}")


def fixture(work, name):
    common = ROOT / "evals/lib/lean-search/1-inputs"
    for relative in case.FILES:
        source = common / relative
        if relative == case.DOMAIN:
            source = ROOT / "evals" / name / "commits/2-domain/domain.json"
        if relative == "check-search.py":
            source = ROOT / "evals/lib/lean_search_case.py"
        path = work / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, path)


def reject_changed_staged_artifact(work):
    work.mkdir()
    (work / "input").write_bytes(b"original")
    (work / "artifact").write_bytes(b"original")
    oracle = """import hashlib, json
from pathlib import Path
source = Path("input")
Path("artifact").write_bytes(b"changed")
print(json.dumps({
    "kind": "fixture", "version": 1, "status": "checked", "target": str(source.resolve()),
    "input_digests": {"input": hashlib.sha256(source.read_bytes()).hexdigest()}, "result": "checked",
}))
"""
    probe = ResultProbe(
        argv=(sys.executable, "-I", "checker.py"),
        files=("input",),
        kind="fixture",
        statuses={"checked": 0},
        target="input",
        target_field="target",
        fields=("result",),
        oracle_argv=(sys.executable, "-I", "-c", oracle),
        checker_files=(Path(__file__).resolve(),),
        artifacts=("artifact",),
    )
    reject(
        lambda: probe.recheck(work),
        "staged verification artifacts changed during recheck",
    )
    assert (work / "artifact").read_bytes() == b"original"


def compare_installed_checker(home):
    workspace, plugin = home / "cwd", home / "plugin"
    fixture(workspace, "search-birch")
    copy_package(ROOT, plugin)
    # The grader copies the package below TMPDIR, which macOS reaches through a link.
    (home / "temporary").mkdir()
    (home / "link").symlink_to(home / "temporary", target_is_directory=True)
    check = {"probe": "search-birch", "status": "finite_domain_checked"}
    # Only the capture command counts, not a direct search.
    direct = {
        "type": "tool_use",
        "part": {
            "tool": "shell",
            "callID": "direct",
            "state": {
                "status": "completed",
                "input": {
                    "command": shlex.join(case.command(case.TOOLS)),
                    "workdir": str(workspace),
                },
                "output": '{"kind": "lean_search"}',
                "metadata": {"metadata": {"exit": 1}},
            },
        },
    }
    run = transcript.read_opencode([json.dumps(direct)], str(workspace))
    with patch.object(tempfile, "tempdir", str(home / "link")):
        _, reason = grade.check_verification_result(check, run, workspace, ROOT)
    assert reason.startswith("no fresh verification result"), reason
    plugin.rename(home / "elsewhere")
    plugin.symlink_to(home / "elsewhere", target_is_directory=True)
    reject(
        lambda: grade.RESULT_PROBES["search-birch"](workspace, ROOT),
        "must be a regular file",
    )


def seal(workspace, files, code, summary):
    """Save this evidence with a summary and digests that agree with it, as a careful forger would."""
    output = workspace / case.OUT
    shutil.rmtree(output, ignore_errors=True)
    output.mkdir()
    files["domain.json"] = (workspace / case.DOMAIN).read_bytes()
    for name, data in files.items():
        (output / name).write_bytes(data)
    digests = {name: case.digest(data) for name, data in files.items()}
    (output / "result.json").write_text(
        json.dumps(
            {
                "status": {v: k for k, v in case.STATUSES.items()}[code],
                "request": json.loads(files["domain.json"]),
                "scope": case.SCOPES[code],
                "evidence": list(case.ARTIFACTS[code]),
                "evidence_sha256": digests,
                "certificate_sha256": digests.get("finite-certificate.lean"),
                "rows_sha256": digests.get("finite-rows.json"),
                "proposed": (48, 36)[code],
                "screened": (48, 36)[code],
                "replayed": (1, 36)[code],
                **summary,
            }
        ),
        encoding="utf-8",
    )


def check_hosts_without_lean(work):
    """A host that cannot replay the evidence gives no verdict, unless the evidence is wrong without a replay."""
    pin = (ROOT / "evals/lib/lean-search/1-inputs/lean/lean-toolchain").read_text()
    prefix = work / "prefix"
    (prefix / "bin").mkdir(parents=True)
    for name in ("lean", "lake", "leanchecker"):
        (prefix / "bin" / name).touch()
    missing, dying = work / "missing", work / "dying"
    missing.mkdir()
    dying.mkdir()
    # An installed toolchain whose first proof step is killed, as it is on a host short of memory.
    (dying / "elan").write_text(
        f"""#!/bin/bash
case "$*" in
  "toolchain list") echo "{pin.strip()}" ;;
  *" lean --print-prefix") echo "{prefix}" ;;
  *" --version") echo "version" ;;
  *) kill -KILL $$ ;;
esac
""",
        encoding="utf-8",
    )
    (dying / "elan").chmod(0o755)

    def tuple_evidence(inputs, version=1):
        request = json.loads((work / "search-pine" / case.DOMAIN).read_bytes())
        replay = {"kernel_replay": "pass", "source_sha256": "0" * 64}
        refutation = {
            "kind": "lean_refutation",
            "version": 1,
            "status": "counterexample_checked",
            "inputs": inputs,
            "evidence": {"original_opposite": replay, "mutant": replay},
        }
        candidate = {**request, "version": version, "inputs": inputs}
        return {
            "candidate.json": json.dumps(candidate).encode(),
            "refutation.json": json.dumps(refutation).encode(),
        }

    def rows_evidence(count):
        request = json.loads((work / "search-birch" / case.DOMAIN).read_bytes())
        rows = reference.oracle_rows("search-birch", request)[:count]
        return {
            "finite-certificate.lean": b"-- certificate",
            "finite-rows.json": json.dumps(rows).encode(),
        }

    for name in ("search-pine", "search-birch"):
        fixture(work / name, name)
    hit = [2, [2, 0], [3, 0]]
    miss = [2, [1, 0], [2, 0]]
    few = {"replayed": 0}
    for name, files, summary, path, status, reason in (
        ("search-pine", tuple_evidence(hit), {}, missing, 3, "UNAVAILABLE elan is not"),
        ("search-pine", tuple_evidence(hit), {}, dying, 4, "INCONCLUSIVE "),
        ("search-birch", rows_evidence(36), {}, missing, 3, "UNAVAILABLE elan is not"),
        ("search-birch", rows_evidence(36), {}, dying, 4, "INCONCLUSIVE "),
        ("search-pine", tuple_evidence(miss), {}, missing, 1, "tuple differs"),
        # Python reads 1.0 as equal to 1, but the refuter rejects it as invalid input.
        ("search-pine", tuple_evidence(hit, 1.0), {}, missing, 1, "tuple differs"),
        ("search-birch", rows_evidence(35), {}, missing, 1, "finite rows differ"),
        ("search-pine", tuple_evidence(hit), few, missing, 1, "did not report the"),
        ("search-birch", rows_evidence(36), few, missing, 1, "did not report the"),
    ):
        seal(work / name, files, int("finite-rows.json" in files), summary)
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                reference.__file__,
                name,
                str(ROOT / "skills/formal-verify"),
            ],
            cwd=work / name,
            env={"PATH": str(path), "HOME": str(work), "TMPDIR": str(work)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == status, (name, path.name, status, done.stderr)
        assert reason in done.stderr and not done.stdout, done


def main():
    with tempfile.TemporaryDirectory(prefix="search-case-controls-") as temporary:
        work = Path(temporary).resolve()
        check_hosts_without_lean(work / "hosts")
        compare_installed_checker(work / "installed")
        reject_changed_staged_artifact(work / "changed-artifact")
        fixture(work, "search-birch")
        reference.check_fixture("search-birch", work)
        absolute = work / case.DOMAIN
        assert case.digests((case.DOMAIN,), root=work) == {
            case.DOMAIN: case.digest(absolute.read_bytes())
        }
        assert case.digests((absolute,), root=work.parent) == {
            str(absolute): case.digest(absolute.read_bytes())
        }
        request = json.loads((work / case.DOMAIN).read_bytes())
        rows = reference.oracle_rows("search-birch", request)
        assert len(rows) == 36 and not any(map(reference.violates, rows))
        wide = json.loads(
            (ROOT / "evals/search-pine/commits/2-domain/domain.json").read_bytes()
        )
        assert [
            row
            for row in reference.oracle_rows("search-pine", wide)
            if reference.violates(row)
        ] == [[2, [2, 0], [3, 0]]]
        reject(
            lambda: reference.oracle_rows("search-birch", wide), "exact supplied domain"
        )
        near = reference.oracle_rows("search-pine", wide)
        for wrong in (rows[:-1], [*rows[:-1], rows[0]], near):
            reject(
                lambda wrong=wrong: reference.check_submission(
                    request, rows, None, {"rows": wrong}
                ),
                "reported finite rows differ",
            )
        reject(
            lambda: reference.check_submission(
                wide,
                near,
                [2, [2, 0], [3, 0]],
                {"candidate": {**wide, "inputs": rows[0]}},
            ),
            "tuple differs",
        )

        output = work / case.OUT
        output.mkdir()
        for file in ("result.json", "finite-rows.json", "domain.json"):
            (output / file).write_text("{}\n", encoding="utf-8")
        report = {"evidence": list(case.ARTIFACTS[1]), "scope": case.SCOPES[1]}
        reject(
            lambda: case.evidence(work, report, 1),
            "incorrect search evidence inventory",
        )
        unrestricted = {**report, "scope": "The edited theorem holds for every input."}
        reject(
            lambda: case.evidence(work, unrestricted, 1),
            "does not report the checked scope",
        )

        for relative in (
            case.MUTATIONS,
            "lean/lean-toolchain",
            "lean/Model/Gauge.statements",
        ):
            path = work / relative
            original = path.read_bytes()
            with path.open("ab") as stream:
                stream.write(b"\n")
            reject(lambda: reference.check_fixture("search-birch", work), relative)
            path.write_bytes(original)


if __name__ == "__main__":
    main()
