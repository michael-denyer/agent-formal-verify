# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Reject incomplete or substituted evidence for the two Gauge cases."""

import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "evals/lib"))
import lean_search_case as case
import lean_search_reference as reference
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


def main():
    with tempfile.TemporaryDirectory(prefix="search-case-controls-") as temporary:
        work = Path(temporary).resolve()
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
                lambda wrong=wrong: reference.replay_finite(
                    work, work, None, None, rows, {"rows": wrong}
                ),
                "reported finite rows differ",
            )
        reject(
            lambda: reference.replay_hit(
                work,
                work,
                None,
                None,
                wide,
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
