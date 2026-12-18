# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check the installation and npm contents of a proposed merge to main."""

import hashlib
import json
import re
import sys
from functools import cache
from pathlib import Path
from posixpath import basename, dirname, join, normpath
from shutil import copyfileobj
from stat import S_ISREG
from subprocess import check_output, run
from tarfile import BLOCKSIZE, TarError
from tarfile import open as open_tar
from tempfile import TemporaryDirectory, TemporaryFile
from typing import IO, cast
from urllib.parse import unquote
from zlib import decompressobj
from zlib import error as ZlibError

# The required paths and other names that expose each command or example
# through an existing page, driver or entry point.
FEATURES = {
    "lean": (
        ("scripts/refute.py",),
        ("refute.py", "counterexample_checked", "candidate_rejected"),
        ("lean-step-east", "lean-step-west"),
    ),
    "callers": (
        (
            "examples/receive-window-contract/observed-probe.py",
            "examples/receive-window-contract/observed-cases.json",
            "examples/kani-caller/src/lib.rs",
        ),
        ("observed-probe.py", "observed-cases.json", "kani-caller"),
        ("window-base-north", "window-base-south"),
    ),
    "comparison": (
        ("scripts/compare-steps.py",),
        ("compare-steps.py", "comparison_driver", "queue-comparison"),
        ("queue-window-cedar", "queue-window-elm"),
    ),
    "lean-search": (
        ("scripts/search-lean.py",),
        ("lean-search", "search-lean", "search_lean", "lean_search_certified"),
        ("search-pine", "search-birch"),
    ),
    "lean-extraction": (
        ("scripts/extract-lean.py",),
        ("lean-extraction", "extract-lean", "extract_lean"),
        ("extract-ash", "extract-elm"),
    ),
    "caller-inventory": (
        ("scripts/caller-inventory.py",),
        ("caller-inventory", "caller_inventory"),
        ("sites-maple", "sites-willow"),
    ),
    "multi-call": (
        ("examples/kani-reservations/Cargo.toml",),
        ("multi-call", "kani-reservations", "kani_reservations"),
        ("reserve-coral", "reserve-pearl"),
    ),
    "driver-generation": (
        ("scripts/generate-drivers.py",),
        ("driver-generation", "generate-drivers", "generate_drivers"),
        ("binding-lake", "binding-pond"),
    ),
    "protocol-induction": (
        ("examples/lean-fifo/lean-toolchain",),
        ("protocol-induction", "lean-fifo", "lean_fifo"),
        ("fifo-dawn", "fifo-dusk"),
    ),
    "history-order": (
        ("scripts/check-history.py",),
        ("history-order", "check-history", "check_history"),
        ("order-river", "order-brook"),
    ),
    "crash-recovery": (
        ("examples/durable-register/check.py",),
        ("crash-recovery", "durable-register", "durable_register"),
        ("durable-hill", "durable-valley"),
    ),
    "rc11-publication": (
        ("scripts/check-rc11.py",),
        ("rc11-publication", "check-rc11", "check_rc11"),
        ("publish-sand", "publish-stone"),
    ),
}


PROMOTIONS = ".github/promotions/"
LEGACY_FEATURES = frozenset({"lean", "callers", "comparison"})
COMMON_FIELDS = {"base", "candidate", "added", "checks", "review", "evidence"}
ROUTES = ("skills/", "opencode.mjs", "package.json", "README.md", "CHANGES.md")
PACKAGE_ROOT = frozenset(
    {"package.json", "README.md", "CHANGES.md", "LICENSE", "opencode.mjs"}
)
EXECUTE_BITS = 0o111
GIT_ROUTES = (
    *ROUTES,
    "evals/",
    "docs/",
    "GLOSSARY.md",
    "LICENSE",
    ".claude-plugin/",
    ".codex-plugin/",
    ".antigravity-plugin/",
    ".agents/plugins/",
)


def git(*args):
    return check_output(["git", *args])


def require_paths(label, actual, expected):
    if actual.keys() != expected.keys():
        raise SystemExit(
            f"{label} inventory differs: {sorted(actual.keys() ^ expected.keys())}"
        )


def tracked_package(tracked):
    entries = {}
    for name in sorted(
        PACKAGE_ROOT | {path for path in tracked if path.startswith("skills/")}
    ):
        if name not in tracked:
            raise SystemExit(f"missing tracked package file: {name}")
        mode, kind, oid = tracked[name].split(b"\t", 1)[0].split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise SystemExit(f"tracked package entry is not a regular file: {name}")
        entries[name] = EXECUTE_BITS if mode == b"100755" else 0, oid
    return entries


def checked_bytes(path, label, expected, *, independent_copy=False):
    execute_bits, oid = expected
    metadata = path.lstat()
    if not S_ISREG(metadata.st_mode):
        raise SystemExit(f"{label} entry is not a regular file: {path}")
    if independent_copy and metadata.st_nlink != 1:
        raise SystemExit(f"{label} entry is a hard link: {path}")
    if metadata.st_mode & EXECUTE_BITS != execute_bits:
        raise SystemExit(f"{label} executable mode differs: {path}")
    data = path.read_bytes()
    # Compare the installed bytes with the committed blob, even when a local Git
    # setting lets mode changes or ignored worktree edits escape git diff.
    blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False)
    if blob.hexdigest().encode() != oid:
        raise SystemExit(f"{label} bytes differ: {path}")
    return data


def installed_inventory(expected):
    root = Path(".agents/skills")
    for directory in (root.parent, root):
        if directory.is_symlink():
            raise SystemExit(f"installed directory is a link: {directory}")
    installed = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise SystemExit(f"installed entry is a link: {path}")
        if not path.is_dir():
            installed["skills/" + path.relative_to(root).as_posix()] = path
    require_paths("installed skill", installed, expected)
    for name, path in installed.items():
        checked_bytes(path, "installed copy", expected[name], independent_copy=True)


def npm_inventory(work, expected, *args):
    listing = json.loads(
        check_output(
            [
                "npm",
                "pack",
                "--offline",
                "--ignore-scripts",
                "--json",
                "--cache",
                str(work),
                *args,
            ]
        )
    )
    # npm 12 indexes the listing by package name. Earlier versions return an array.
    (package,) = listing.values() if isinstance(listing, dict) else listing
    packed = {}
    for entry in package["files"]:
        name, mode = entry["path"], entry["mode"]
        if name in packed:
            raise SystemExit(f"npm inventory repeats {name}")
        if type(mode) is not int:
            raise SystemExit(f"npm inventory has an invalid mode: {name}")
        packed[name] = mode & EXECUTE_BITS
    require_paths("npm", packed, expected)
    for name, execute_bits in packed.items():
        if execute_bits != expected[name][0]:
            raise SystemExit(f"npm executable mode differs: {name}")
    return package


def expand_gzip(archive, payload):
    # Use the same gzip header and trailer validation as npm, and require the
    # single complete member written by npm pack.
    decoder = decompressobj(wbits=31)
    with archive.open("rb") as compressed:
        for chunk in iter(lambda: compressed.read(65536), b""):
            if decoder.eof:
                raise ZlibError("data follows the gzip member")
            payload.write(decoder.decompress(chunk))
            if decoder.unused_data:
                raise ZlibError("data follows the gzip member")
    if not decoder.eof:
        raise EOFError("gzip archive ended before its trailer")


def archive_inventory(archive, expected):
    try:
        with TemporaryDirectory() as directory, TemporaryFile(dir=directory) as payload:
            expand_gzip(archive, payload)
            payload.seek(0)
            root = Path(directory)
            with open_tar(fileobj=payload, mode="r:") as tar:
                members = {}
                for member in tar:
                    name = member.name.removeprefix("package/")
                    if member.name == name or name in members or not member.isfile():
                        raise SystemExit(
                            f"npm archive member is not a unique regular file: {member.name}"
                        )
                    members[name] = member
                require_paths("npm archive", members, expected)
                # npm's tar reader treats a single zero block as padding and
                # keeps reading. Require the complete tar end record here.
                payload.seek(tar.offset)
                end = b"\0" * (2 * BLOCKSIZE)
                if payload.read(len(end)) != end or any(
                    chunk.strip(b"\0")
                    for chunk in iter(lambda: payload.read(65536), b"")
                ):
                    raise TarError(
                        "missing tar terminator or nonzero data follows the terminator"
                    )
                for name, member in members.items():
                    if member.mode & EXECUTE_BITS != expected[name][0]:
                        raise SystemExit(f"npm archive executable mode differs: {name}")
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with (
                        # members holds regular files only.
                        cast(IO[bytes], tar.extractfile(member)) as source,
                        path.open("xb") as extracted,
                    ):
                        copyfileobj(source, extracted)
                    path.chmod(0o644 | expected[name][0])
                    checked_bytes(path, "npm archive", expected[name])
    except (EOFError, OSError, TarError, ZlibError) as error:
        raise SystemExit(
            f"could not verify npm archive {archive.name}: {error}"
        ) from None


def inventory(tracked, archive=False):
    expected = tracked_package(tracked)
    installed_inventory(
        {name: entry for name, entry in expected.items() if name.startswith("skills/")}
    )
    files = {
        path: checked_bytes(Path(path), "package source", entry)
        for path, entry in expected.items()
    }
    with TemporaryDirectory() as directory:
        work = Path(directory)
        npm_inventory(work, expected, "--dry-run")
        if archive:
            package = npm_inventory(work, expected, "--pack-destination", str(work))
            filename = package["filename"]
            if not re.fullmatch(r"[^/\\]+\.tgz", filename):
                raise SystemExit("npm returned an invalid archive name")
            archive_inventory(work / filename, expected)
    return files


def unique(fields):
    if len(dict(fields)) != len(fields):
        raise SystemExit("duplicate promotion field")
    return dict(fields)


@cache
def tree_at(commit):
    rows = git("ls-tree", "-rz", commit).split(b"\0")
    return {row.split(b"\t", 1)[1].decode(): row + b"\0" for row in rows if row}


def digest(tree, record):
    return hashlib.sha256(
        b"".join(row for file, row in tree.items() if file != record)
    ).hexdigest()


def group_digest(tree, group):
    digest = hashlib.sha256(b"agent-formal-verify:promotion:v2\0")
    digest.update(len(group).to_bytes(8, "big"))
    for path in group:
        encoded = path.encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    excluded = set(group)
    for path, row in tree.items():
        if path not in excluded:
            digest.update(row)
    return digest.hexdigest()


def approval_path(name):
    return f"{PROMOTIONS}{name}.json"


def names(raw):
    return [path for path in raw.decode().split("\0") if path]


def changed(base, head, *paths, added=False):
    args = ["--diff-filter=A"] if added else []
    return names(
        git(
            "diff", "--no-renames", "--name-only", "-z", *args, base, head, "--", *paths
        )
    )


def parent(commit):
    return git("rev-parse", "--verify", commit + "^1").decode().strip()


@cache
def promotion_changes(base, head):
    paths = sorted(changed(base, head, PROMOTIONS))
    known = {approval_path(name) for name in FEATURES}
    for path in paths:
        if path not in known:
            raise SystemExit(f"unknown promotion record {path}")
        if path not in tree_at(head):
            raise SystemExit(f"removed promotion record {path}")
    return paths


@cache
def record_bytes(commit, path):
    return git("show", f"{commit}:{path}")


@cache
def read_record(commit, path):
    try:
        record = json.loads(record_bytes(commit, path), object_pairs_hook=unique)
    except ValueError as error:
        raise SystemExit(f"{path}: invalid promotion JSON: {error}") from error
    if not isinstance(record, dict):
        raise SystemExit(f"{path}: expected a promotion object")
    return record


def path_set(paths, path, field):
    if (
        not isinstance(paths, list)
        or any(not isinstance(item, str) for item in paths)
        or paths != sorted(set(paths))
    ):
        raise SystemExit(f"{path}: expected sorted unique strings in {field}")
    return set(paths)


def owned(record):
    return set(record.get("owned", record["added"]))


def protected(record):
    return set(record.get("protected", record["added"]))


def matching_paths(head, markers, scopes):
    if not scopes:
        return []
    args = [arg for marker in markers for arg in ("-e", marker)]
    result = run(
        [
            "git",
            "--literal-pathspecs",
            "grep",
            "-l",
            "-z",
            "-F",
            *args,
            head,
            "--",
            *scopes,
        ],
        check=False,
        capture_output=True,
    )
    if result.returncode not in (0, 1):
        raise SystemExit(result.stderr.decode().strip())
    return [path.removeprefix(head + ":") for path in names(result.stdout)]


def check_dependencies(name, head, protected_paths, owned_paths):
    _, _, pair = FEATURES[name]
    scopes = sorted(
        owned_paths | {path for path in protected_paths if path.startswith("evals/")}
    )
    scopes.extend(f"evals/{case}/" for case in pair)
    for other, (required, markers, _) in FEATURES.items():
        if other == name or not matching_paths(head, (*markers, *required), scopes):
            continue
        needed = {"skills/formal-verify/" + path for path in required}
        if missing := needed - protected_paths:
            raise SystemExit(
                f"{approval_path(name)}: missing protected dependency {sorted(missing)}"
            )
        path = approval_path(other)
        if (
            path not in tree_at(head)
            or read_record(head, path).get("status") == "retired"
        ):
            raise SystemExit(
                f"{approval_path(name)}: dependency {other} needs an active approval"
            )


def check_unchanged(name, record, approved, head, extended=False):
    _, markers, pair = FEATURES[name]
    modern = "version" in record
    scopes = () if modern else ("skills/", "evals/")
    protected_paths = protected(record)
    for file in changed(approved, head, *scopes):
        if (
            file in protected_paths
            or any(marker in file for marker in markers)
            or any(file.startswith(f"evals/{case}/") for case in pair)
        ):
            raise SystemExit(f"stale approval for {file}")
    # Shared files may change independently. Recheck edits to the lines that
    # expose a command or a verdict, including a reference that disappeared.
    if modern or extended:
        markers = (*markers, *pair)
    pattern = "|".join(re.escape(marker) for marker in markers)
    routes = GIT_ROUTES if modern or extended else ROUTES
    hits = git(
        "diff",
        "--no-renames",
        "--name-only",
        "-z",
        "-G",
        pattern,
        approved,
        head,
        "--",
        *routes,
    )
    if hits:
        raise SystemExit(f"stale approval for entry point in {names(hits)[0]}")


def check_common(path, record, base, candidate, added):
    if record["checks"] != "passed" or record["review"] != "approved":
        raise SystemExit(f"{path}: checks and review must pass")
    if not isinstance(record["evidence"], str) or not re.fullmatch(
        "[0-9a-f]{64}", record["evidence"]
    ):
        raise SystemExit(f"{path}: expected the SHA-256 of the reviewed evidence")
    if record["base"] != base or record["candidate"] != candidate:
        raise SystemExit(
            f"{path}: stale promotion for base {base}, candidate {candidate}"
        )
    if record["added"] != added:
        raise SystemExit(f"{path}: added skill files differ from the reviewed list")


def check_active(name, record, tracked):
    path = approval_path(name)
    required, _, pair = FEATURES[name]
    if not isinstance(record["cases"], dict) or set(record["cases"]) != set(pair):
        raise SystemExit(f"{path}: expected both cases {pair}")
    for case, runs in record["cases"].items():
        if (
            not isinstance(runs, list)
            or len(runs) != 3
            or runs.count("correct") < 2
            or any(run not in ("correct", "partial") for run in runs)
        ):
            raise SystemExit(f"{path}: insufficient evidence for {case}")

    for source in required:
        if "skills/formal-verify/" + source not in tracked:
            raise SystemExit(f"{path}: missing {source}")
    for case in pair:
        for file in ("case.yaml", "checks.json"):
            if f"evals/{case}/{file}" not in tracked:
                raise SystemExit(f"{path}: missing {case}/{file}")


def route_names(name):
    _, markers, pair = FEATURES[name]
    return (*markers, *pair)


def exposure(head, markers):
    for path in tree_at(head):
        if any(marker in path for marker in markers) and any(
            path.startswith(route) if route.endswith("/") else path == route
            for route in GIT_ROUTES
        ):
            return path
    return next(iter(matching_paths(head, markers, GIT_ROUTES)), None)


@cache
def require_history():
    if git("rev-parse", "--is-shallow-repository").strip() == b"true":
        raise SystemExit("need complete history to verify a previous promotion")


def historical_records(base):
    require_history()
    return set(
        names(
            git(
                "log",
                "--first-parent",
                "--diff-merges=first-parent",
                "--format=",
                "--name-only",
                "-z",
                base,
                "--",
                PROMOTIONS,
            )
        )
    )


@cache
def previous_approval(base, path):
    require_history()
    return (
        git("log", "--first-parent", "-1", "--format=%H", base, "--", path)
        .decode()
        .strip()
    )


def verify_record(name, head, base):
    path = approval_path(name)
    record = read_record(head, path)
    if "version" in record:
        verify_group(base, head)
    else:
        if name not in LEGACY_FEATURES or path in tree_at(base):
            raise SystemExit(f"{path}: a new or renewed approval needs version 2")
        if set(record) != COMMON_FIELDS | {"cases"}:
            raise SystemExit(f"{path}: incomplete or unexpected promotion fields")
        tracked = tree_at(head)
        check_common(
            path,
            record,
            base,
            digest(tracked, path),
            sorted(changed(base, head, "skills/", added=True)),
        )
        check_active(name, record, tracked)
    return record


def check_retirement_absence(name, head, removed):
    if remnant := exposure(head, route_names(name)):
        raise SystemExit(f"retired {name} feature in {remnant}")
    if remnants := removed & tree_at(head).keys():
        raise SystemExit(f"retired {name} inventory in {sorted(remnants)}")
    # Look for complete rooted and relative paths. Basenames alone would
    # conflate unrelated files such as README.md or case.yaml.
    basenames = {basename(path) for path in removed}
    for route in matching_paths(head, sorted(basenames | {"%"}), GIT_ROUTES):
        text = git("show", f"{head}:{route}").decode(errors="replace")
        for token in re.findall(r"[\w./%~@+-]+", text):
            path = normpath(unquote(token))
            if basename(path) not in basenames:
                continue
            local = normpath(join(dirname(route), path))
            hosted = path.startswith("//") and any(
                path.endswith("/" + file) for file in removed
            )
            if path.lstrip("/") in removed or local in removed or hosted:
                raise SystemExit(
                    f"retired {name} inventory linked from {route}: {token}"
                )


def verify_unchanged(name, base, head, extended=False):
    approved = previous_approval(base, approval_path(name))
    record = verify_record(name, approved, parent(approved))
    if record.get("status") == "retired":
        check_retirement_absence(name, head, set(record["rollback"]["removed"]))
        return set()
    check_unchanged(name, record, approved, head)
    if extended and "version" not in record:
        check_unchanged(name, record, base, head, extended=True)
    return owned(record)


def check_retired(name, record, old, base, head, group):
    path = approval_path(name)
    if old is None or old.get("status") == "retired":
        raise SystemExit(f"{path}: retirement requires an active prior approval")
    rollback = record["rollback"]
    if not isinstance(rollback, dict) or set(rollback) != {
        "previous",
        "reason",
        "removed",
        "survivors",
    }:
        raise SystemExit(f"{path}: incomplete or unexpected rollback fields")
    if rollback["previous"] != hashlib.sha256(record_bytes(base, path)).hexdigest():
        raise SystemExit(f"{path}: rollback must bind the prior approval")
    if not isinstance(rollback["reason"], str) or not rollback["reason"].strip():
        raise SystemExit(f"{path}: rollback needs a reason")
    cases = tuple(f"evals/{case}/" for case in FEATURES[name][2])
    removed = owned(old) | {file for file in tree_at(base) if file.startswith(cases)}
    check_retirement_absence(name, head, removed)
    if rollback["removed"] != sorted(removed):
        raise SystemExit(f"{path}: retired feature inverse inventory differs")
    survivors = []
    for member in FEATURES:
        other_path = approval_path(member)
        if member == name or other_path not in tree_at(base):
            continue
        other = read_record(base, other_path)
        if other.get("status") == "retired" or not protected(old) & protected(other):
            continue
        if other_path not in group:
            raise SystemExit(f"{path}: renew affected survivor {member}")
        if read_record(head, other_path).get("status") != "retired":
            survivors.append(member)
    if rollback["survivors"] != sorted(survivors):
        raise SystemExit(
            f"{path}: rollback survivors differ from the shared-path owners"
        )


@cache
def verify_group(base, head):
    if parent(head) != base:
        raise SystemExit("group promotion must bind the actual first parent")
    group = promotion_changes(base, head)
    tracked = tree_at(head)
    candidate = group_digest(tracked, group)
    new_files = set(changed(base, head, added=True))
    added = sorted(file for file in new_files if file.startswith("skills/"))
    records = {path: read_record(head, path) for path in group}
    if any("version" not in record for record in records.values()):
        raise SystemExit("mixed legacy and versioned promotion records")
    group_owned = set()
    retiring = any(record.get("status") == "retired" for record in records.values())
    for path, record in records.items():
        name = path.removeprefix(PROMOTIONS).removesuffix(".json")
        status = record.get("status")
        fields = COMMON_FIELDS | {
            "version",
            "feature",
            "status",
            "group",
            "owned",
            "protected",
        }
        if status not in ("active", "retired") or set(record) != fields | (
            {"cases"} if status == "active" else {"rollback"}
        ):
            raise SystemExit(f"{path}: incomplete or unexpected group promotion fields")
        if type(record["version"]) is not int or record["version"] != 2:
            raise SystemExit(f"{path}: unsupported promotion version")
        if record["feature"] != name or record["group"] != group:
            raise SystemExit(
                f"{path}: promotion feature or group differs from the first-parent diff"
            )
        check_common(path, record, base, candidate, added)
        owned_paths = path_set(record["owned"], path, "owned")
        protected_paths = path_set(record["protected"], path, "protected")
        old = None
        if path in tree_at(base):
            earlier = previous_approval(base, path)
            old = verify_record(name, earlier, parent(earlier))

        if status == "retired":
            if owned_paths or protected_paths:
                raise SystemExit(
                    f"{path}: retirement must relinquish ownership and protection"
                )
            check_retired(name, record, old, base, head, group)
            continue

        check_active(name, record, tracked)
        if retiring and (old is None or old.get("status") == "retired"):
            raise SystemExit(
                f"{path}: rollback may only renew existing active approvals"
            )
        if old is not None and (lost := protected(old) - protected_paths):
            raise SystemExit(f"{path}: lost prior protected paths {sorted(lost)}")
        if old is not None and owned(old) - owned_paths:
            raise SystemExit(f"{path}: lost prior owned paths")
        prior_owned = owned(old) if old is not None else set()
        if claimed := owned_paths - prior_owned - new_files:
            raise SystemExit(
                f"{path}: new ownership must cover newly added paths: {sorted(claimed)}"
            )
        if not owned_paths <= protected_paths or group_owned & owned_paths:
            raise SystemExit(f"{path}: invalid or overlapping ownership")
        required = {"skills/formal-verify/" + file for file in FEATURES[name][0]}
        if missing := required - owned_paths:
            raise SystemExit(
                f"{path}: required paths must be owned by their feature: {sorted(missing)}"
            )
        if not protected_paths <= tracked.keys() or any(
            file.startswith(PROMOTIONS) for file in protected_paths
        ):
            raise SystemExit(f"{path}: named protected paths differ from the tree")
        check_dependencies(name, head, protected_paths, owned_paths)
        group_owned.update(owned_paths)
    if unowned := set(added) - group_owned:
        raise SystemExit(
            f"promotion group has added skill files without ownership: {sorted(unowned)}"
        )
    for name in FEATURES:
        path = approval_path(name)
        if path in tree_at(base) and path not in records:
            unchanged_owned = verify_unchanged(name, base, head, extended=True)
            if group_owned & unchanged_owned:
                raise SystemExit(
                    f"{path}: overlapping ownership with the promotion group"
                )


def check(base):
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise SystemExit("provide the full base commit")
    git("merge-base", "--is-ancestor", base, "HEAD")
    git("diff", "--quiet", "HEAD")
    head = git("rev-parse", "HEAD").decode().strip()
    tracked = tree_at(head)
    group = promotion_changes(base, head)
    known = {approval_path(name) for name in FEATURES}
    for path in tracked:
        if path.startswith(PROMOTIONS) and path not in known:
            raise SystemExit(f"unknown promotion record {path}")
    records = {path: read_record(head, path) for path in sorted(known & tracked.keys())}
    modern = any("version" in records[path] for path in group)
    files = inventory(
        tracked,
        archive=any(record.get("status") == "retired" for record in records.values()),
    )
    held = {name for name in FEATURES if approval_path(name) not in records}
    historical = historical_records(base) if held else set()
    routed = held - LEGACY_FEATURES
    route_markers = sorted({marker for name in routed for marker in route_names(name)})
    # Scan the tree once on unrelated PRs. Identify the specific held feature
    # only when some registered route is present.
    held_route = route_markers and exposure(head, route_markers)
    if modern:
        verify_group(base, head)
    for name, feature in FEATURES.items():
        _, markers, pair = feature
        path = approval_path(name)
        candidate = digest(tracked, path)
        if path in records:
            print(
                f"Checking {path} against base {base}, candidate "
                f"{group_digest(tracked, group) if path in group and modern else candidate}"
            )
            if path in group:
                if not modern:
                    verify_record(name, head, base)
                continue
            if not modern:
                verify_unchanged(name, base, head)
            continue
        if path in historical:
            raise SystemExit(f"removed promotion record {path}")
        for file, data in sorted(files.items()):
            if any(marker in file or marker.encode() in data for marker in markers):
                raise SystemExit(
                    f"held {name} feature in {file} (base {base}, candidate {candidate})"
                )
        for case in pair:
            if any(file.startswith(f"evals/{case}/") for file in tracked):
                raise SystemExit(f"held {name} case {case}")
        if (
            held_route
            and name in routed
            and (route := exposure(head, route_names(name)))
        ):
            raise SystemExit(f"held {name} feature in {route}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--rehearse-inventories"]:
        files = inventory(tree_at("HEAD"), archive=True)
        print(
            f"Verified copied and packed inventories for {sum(name.startswith('skills/') for name in files)} skill files"
        )
    elif len(sys.argv) == 3 and sys.argv[1] == "--verify-archive":
        archive = Path(sys.argv[2])
        archive_inventory(archive, tracked_package(tree_at("HEAD")))
        print(f"Verified npm archive {archive.name} against the checked-out tree")
    elif len(sys.argv) == 2:
        check(sys.argv[1])
    else:
        raise SystemExit(
            "provide a full base commit, --rehearse-inventories, or --verify-archive PATH"
        )
