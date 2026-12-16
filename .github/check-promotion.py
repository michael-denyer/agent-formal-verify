# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check the installation and npm contents of a proposed merge to main."""

import hashlib
import json
import re
import sys
from pathlib import Path
from subprocess import check_output
from tempfile import TemporaryDirectory

# The required paths and other names that expose each command or example
# through an existing page, driver or entry point.
FEATURES = {
    "lean": (
        ("scripts/refute.py",),
        ("refute.py", "counterexample_checked", "candidate_rejected"),
        ("lean-step-east", "lean-step-west"),
    ),
    "callers": (
        ("examples/receive-window-contract/observed-probe.py",
         "examples/receive-window-contract/observed-cases.json",
         "examples/kani-caller/src/lib.rs"),
        ("observed-probe.py", "observed-cases.json", "kani-caller/"),
        ("window-base-north", "window-base-south"),
    ),
    "comparison": (
        ("scripts/compare-steps.py",),
        ("compare-steps.py", "comparison_driver", "queue-comparison/"),
        ("queue-window-cedar", "queue-window-elm"),
    ),
}


def git(*args):
    return check_output(["git", *args])


def inventory(tracked):
    with TemporaryDirectory() as cache:
        listing = json.loads(check_output([
            "npm", "pack", "--dry-run", "--offline", "--ignore-scripts", "--json", "--cache", cache,
        ]))
    # npm 12 indexes the listing by package name. Earlier versions return an array.
    package, = listing.values() if isinstance(listing, dict) else listing
    packed = {file["path"] for file in package["files"]}
    copy = Path(".agents/skills")
    installed = {"skills/" + path.relative_to(copy).as_posix()
                 for path in copy.rglob("*") if path.is_file()}
    expected = {path for path in tracked if path.startswith("skills/")}
    if installed != expected:
        raise SystemExit(f"installed skill inventory differs: {sorted(installed ^ expected)}")
    for path in installed:
        if (Path(".agents") / path).read_bytes() != Path(path).read_bytes():
            raise SystemExit(f"installed copy differs: {path}")
    expected.update({"package.json", "README.md", "CHANGES.md", "LICENSE", "opencode.mjs"})
    if packed != expected:
        raise SystemExit(f"npm inventory differs: {sorted(packed ^ expected)}")
    return {path: Path(path).read_bytes() for path in packed}


def unique(fields):
    if len(dict(fields)) != len(fields):
        raise SystemExit("duplicate promotion field")
    return dict(fields)


def approve(path, base, candidate, required, pair, files, tracked):
    record = json.loads(Path(path).read_bytes(), object_pairs_hook=unique)
    if set(record) != {"base", "candidate", "added", "checks", "review", "evidence", "cases"}:
        raise SystemExit(f"{path}: incomplete or unexpected promotion fields")
    if record["checks"] != "passed" or record["review"] != "approved":
        raise SystemExit(f"{path}: checks and review must pass")
    if not re.fullmatch("[0-9a-f]{64}", record["evidence"]):
        raise SystemExit(f"{path}: expected the SHA-256 of the reviewed evidence")
    if set(record["cases"]) != set(pair):
        raise SystemExit(f"{path}: expected both cases {pair}")
    for case, runs in record["cases"].items():
        if (not isinstance(runs, list) or len(runs) != 3 or runs.count("correct") < 2
                or any(run not in ("correct", "partial") for run in runs)):
            raise SystemExit(f"{path}: insufficient evidence for {case}")

    # An unchanged record on main is a past promotion. Bind a new decision
    # to the exact proposed merge, excluding only the record itself.
    if not git("diff", "--name-only", base, "HEAD", "--", path):
        return
    if record["base"] != base or record["candidate"] != candidate:
        raise SystemExit(f"{path}: stale promotion for base {base}, candidate {candidate}")
    added = git("diff", "--no-renames", "--name-only", "--diff-filter=A", "-z", base, "HEAD", "--", "skills/")
    if record["added"] != sorted(filter(None, added.decode().split("\0"))):
        raise SystemExit(f"{path}: added skill files differ from the reviewed list")
    for source in required:
        if "skills/formal-verify/" + source not in files:
            raise SystemExit(f"{path}: missing {source}")
    for case in pair:
        for file in ("case.yaml", "checks.json"):
            if f"evals/{case}/{file}" not in tracked:
                raise SystemExit(f"{path}: missing {case}/{file}")


def check(base):
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise SystemExit("provide the full base commit")
    git("merge-base", "--is-ancestor", base, "HEAD")
    git("diff", "--quiet", "HEAD")
    tree = git("ls-tree", "-rz", "HEAD").split(b"\0")
    tracked = {row.split(b"\t", 1)[1].decode(): row + b"\0" for row in tree if row}
    files = inventory(tracked)
    for name, (required, markers, pair) in FEATURES.items():
        path = f".github/promotions/{name}.json"
        candidate = hashlib.sha256(b"".join(row for file, row in tracked.items() if file != path)).hexdigest()
        if path in tracked:
            approve(path, base, candidate, required, pair, files, tracked)
            continue
        for file, data in sorted(files.items()):
            if any(marker in file or marker.encode() in data for marker in markers):
                raise SystemExit(f"held {name} feature in {file} (base {base}, candidate {candidate})")
        for case in pair:
            if any(file.startswith(f"evals/{case}/") for file in tracked):
                raise SystemExit(f"held {name} case {case}")


if __name__ == "__main__":
    check(sys.argv[1])
