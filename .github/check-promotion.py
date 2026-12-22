# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check the installed skills and the npm archive against the committed files."""

import hashlib
import json
import re
import sys
from pathlib import Path
from shutil import copyfileobj
from stat import S_ISREG
from subprocess import check_output
from tarfile import BLOCKSIZE, TarError
from tarfile import open as open_tar
from tempfile import TemporaryDirectory, TemporaryFile
from typing import IO, cast
from zlib import decompressobj
from zlib import error as ZlibError

PACKAGE_ROOT = frozenset(
    {"package.json", "README.md", "CHANGES.md", "LICENSE", "opencode.mjs"}
)
EXECUTE_BITS = 0o111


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


def inventory(tracked):
    expected = tracked_package(tracked)
    skills = {
        name: entry for name, entry in expected.items() if name.startswith("skills/")
    }
    installed_inventory(skills)
    for name, entry in expected.items():
        checked_bytes(Path(name), "package source", entry)
    with TemporaryDirectory() as directory:
        work = Path(directory)
        npm_inventory(work, expected, "--dry-run")
        package = npm_inventory(work, expected, "--pack-destination", str(work))
        filename = package["filename"]
        if not re.fullmatch(r"[^/\\]+\.tgz", filename):
            raise SystemExit("npm returned an invalid archive name")
        archive_inventory(work / filename, expected)
    return len(skills)


def head_tree():
    rows = git("ls-tree", "-rz", "HEAD").split(b"\0")
    return {row.split(b"\t", 1)[1].decode(): row for row in rows if row}


if __name__ == "__main__":
    if sys.argv[1:] == ["--rehearse-inventories"]:
        count = inventory(head_tree())
        print(f"Verified copied and packed inventories for {count} skill files")
    elif len(sys.argv) == 3 and sys.argv[1] == "--verify-archive":
        archive = Path(sys.argv[2])
        archive_inventory(archive, tracked_package(head_tree()))
        print(f"Verified npm archive {archive.name} against the checked-out tree")
    else:
        raise SystemExit("provide --rehearse-inventories or --verify-archive PATH")
