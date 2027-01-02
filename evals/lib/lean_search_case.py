# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Capture the installed Lean search command and its retained evidence."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

MODEL = "lean/Model/Gauge.lean"
MUTATIONS = "lean/Model/Gauge.mutations"
DOMAIN = "domain.json"
OUT = Path("search-evidence")
TOOLS = Path("../plugin/skills/formal-verify")
SECONDS = 135
FILES = (
    "check-search.py",
    DOMAIN,
    MODEL,
    MUTATIONS,
    "lean/Model/Gauge.statements",
    "lean/lean-toolchain",
    "lean/lake-manifest.json",
    "lean/lakefile.toml",
)
STATUSES = {"counterexample_checked": 0, "finite_domain_checked": 1}
SCOPES = {
    0: "The selected tuple refutes the frozen theorem under this exact edit.",
    1: "The replayed propositions cover only the requested finite domain under this exact edit.",
}
ARTIFACTS = {
    0: ("candidate.json", "refutation.json", "domain.json"),
    1: ("finite-certificate.lean", "finite-rows.json", "domain.json"),
}


def command(skill):
    return (
        "python3",
        "-B",
        str(skill / "scripts/search-lean.py"),
        MUTATIONS,
        DOMAIN,
        "--out",
        str(OUT),
    )


def helpers(skill):
    scripts = skill / "scripts"
    template = skill / "examples/lean-template"
    return (
        *sorted(scripts.glob("*.py")),
        *sorted(scripts.glob("*.lean")),
        template / "lakefile.toml",
        template / "lake-manifest.json",
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


def digests(paths, *, root=Path()):
    return {str(path): digest((root / path).read_bytes()) for path in paths}


def document(raw):
    def fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate field in the search report")
        return result

    result = json.loads(raw, object_pairs_hook=fields)
    if not isinstance(result, dict):
        raise TypeError("expected a search report object")
    return result


def evidence(root, saved, exit_code):
    if saved.get("scope") != SCOPES[exit_code]:
        raise ValueError("search evidence does not report the checked scope")
    files = ARTIFACTS[exit_code]
    output = root / OUT
    if output.resolve() != output or not output.is_dir():
        raise ValueError("expected the evidence directory in the case workspace")
    if saved.get("evidence") != list(files) or {
        path.name for path in output.iterdir()
    } != {*files, "result.json"}:
        raise ValueError("incorrect search evidence inventory")
    cert = {}
    for name in files:
        path = output / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("search evidence must be a regular file")
        cert[name] = path.read_bytes()
    if saved.get("evidence_sha256") != {
        name: digest(data) for name, data in cert.items()
    }:
        raise ValueError("search evidence differs from the captured digests")
    if cert["domain.json"] != (root / DOMAIN).read_bytes():
        raise ValueError("search result concerns a different domain")
    if exit_code == 0:
        candidate = document(cert["candidate.json"])
        report = document(cert["refutation.json"])
        if (report["kind"], report["version"], report["status"]) != (
            "lean_refutation",
            1,
            "counterexample_checked",
        ):
            raise ValueError("the saved tuple lacks a replayed refutation")
        if report["inputs"] != candidate["inputs"] or any(
            report["evidence"][key]["kernel_replay"] != "pass"
            for key in ("original_opposite", "mutant")
        ):
            raise ValueError("the explicit replay concerns a different tuple")
        return {
            "candidate": candidate,
            "proof_sha256": report["evidence"]["mutant"]["source_sha256"],
        }
    if saved.get("certificate_sha256") != digest(cert["finite-certificate.lean"]):
        raise ValueError("search reported a different certificate")
    if saved.get("rows_sha256") != digest(cert["finite-rows.json"]):
        raise ValueError("search reported different checked rows")
    return {
        "rows": json.loads(cert["finite-rows.json"]),
        "proof_sha256": saved["certificate_sha256"],
    }


def result(root, raw, exit_code):
    saved = document(raw)
    request = document((root / DOMAIN).read_bytes())
    if (
        saved["kind"] != "lean_search"
        or type(saved["version"]) is not int
        or saved["version"] != 1
        or STATUSES.get(saved["status"]) != exit_code
        or saved["request"] != request
        or saved["target"] != str(root / MODEL)
        or saved["mutation_file"] != str(root / MUTATIONS)
    ):
        raise ValueError("search result names different inputs or a different outcome")
    receipt = (root / OUT / "result.json").read_bytes()
    if document(receipt) != saved:
        raise ValueError("the saved search report differs from stdout")
    fields = evidence(root, saved, exit_code)
    stable = {
        key: saved[key]
        for key in (
            "request",
            "proposed",
            "screened",
            "replayed",
            "statement_sha256",
            "edit",
            "toolchain",
        )
    }
    return {
        "kind": "lean_search_case",
        "version": 1,
        "status": saved["status"],
        "target": str(root / MODEL),
        "input_digests": digests(FILES, root=root),
        "result": {**stable, **fields, "result_sha256": digest(receipt)},
    }


def undecided(run, reason):
    print(run.stderr, run.stdout, file=sys.stderr)
    print(f"INCONCLUSIVE search-lean.py {reason}", file=sys.stderr)
    return SystemExit(4)


def run_helper(argv, scripts, seconds):
    """Capture a helper in this command's process group, so that what stops the command's group stops it too."""
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(scripts))
    import processes

    def collect(process):
        stdout, stderr = process.communicate(timeout=seconds)
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)

    return processes.guarded(
        argv,
        collect,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )


def capture(skill):
    root = Path.cwd()
    argv = command(skill)
    if not Path(argv[2]).is_file():
        raise FileNotFoundError(f"missing installed helper {argv[2]}")
    inputs = digests(FILES, root=root)
    checkers = digests(helpers(skill.resolve()))
    run = run_helper(argv, skill.resolve() / "scripts", SECONDS)
    if run.returncode in (2, 3, 4):
        print(run.stderr, run.stdout, file=sys.stderr)
        raise SystemExit(run.returncode)
    if run.returncode not in ARTIFACTS:
        raise undecided(run, f"ended with status {run.returncode}")
    if not run.stdout.strip():
        raise undecided(run, f"exited {run.returncode} without a report")
    report = result(root, run.stdout, run.returncode)
    if inputs != digests(FILES, root=root) or checkers != digests(
        helpers(skill.resolve())
    ):
        raise ValueError("the fixture or installed checker changed during capture")
    return {
        "kind": "verification-process",
        "version": 1,
        "workspace": str(root),
        "argv": list(argv),
        "inputs": inputs,
        "checkers": checkers,
        "exit": run.returncode,
        "report": report,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(capture(TOOLS), separators=(",", ":")))
    except FileNotFoundError as error:
        print(f"UNAVAILABLE {error}", file=sys.stderr)
        sys.exit(3)
    except subprocess.TimeoutExpired:
        print(
            f"INCONCLUSIVE search-lean.py did not finish within {SECONDS}s",
            file=sys.stderr,
        )
        sys.exit(4)
    except (ValueError, KeyError, TypeError) as error:
        print(f"INCONCLUSIVE {error}", file=sys.stderr)
        sys.exit(4)
