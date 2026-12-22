#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Offline npm pack stand-in for the package tests' temporary Git repositories."""

import gzip
import io
import json
import sys
import tarfile
from pathlib import Path

args = sys.argv[1:]
if args[0] != "pack" or not {"--offline", "--json", "--ignore-scripts"} <= set(args):
    raise SystemExit("expected offline npm pack with lifecycle scripts disabled")

fixture = json.loads(Path(".git/pack-fixture.json").read_bytes())
filename = "fixture-release.tgz"
if "--pack-destination" in args:
    destination = Path(args[args.index("--pack-destination") + 1])
    pack_path = destination / filename
    with tarfile.open(pack_path, "w:gz") as archive:
        for item in fixture["archive"]:
            path = item["path"]
            data = (
                item["content"].encode()
                if "content" in item
                else Path(path).read_bytes()
            )
            member = tarfile.TarInfo("package/" + item.get("name", path))
            member.mode = item["mode"]
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    if damage := fixture.get("archive_damage"):
        data = bytearray(pack_path.read_bytes())
        if damage == "truncated trailer":
            del data[-8:]
        elif damage == "invalid CRC":
            data[-8] ^= 1
        elif damage == "truncated stream":
            del data[len(data) // 2 :]
        elif damage == "reserved gzip flag":
            data[3] |= 0x80
        elif damage == "invalid header CRC":
            data = bytearray(gzip.compress(gzip.decompress(data), mtime=0))
            data[3] |= 0x02
            data[10:10] = b"\x00\x00"
        elif damage == "extra gzip member":
            data += gzip.compress(bytes(tarfile.BLOCKSIZE))
        elif damage == "invalid tar terminator":
            payload = bytearray(gzip.decompress(data))
            with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as tar:
                tar.getmembers()
                end = tar.offset
            payload[end + tarfile.BLOCKSIZE] = 1
            data = gzip.compress(payload)
        else:
            raise SystemExit(f"unknown archive damage {damage}")
        pack_path.write_bytes(data)
elif "--dry-run" not in args:
    raise SystemExit("expected a dry run or a private pack destination")

print(json.dumps([{"filename": filename, "files": fixture["files"]}]))
