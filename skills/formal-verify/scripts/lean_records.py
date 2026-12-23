# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read frozen Lean statements and publish a batch of records together."""

import fcntl
import json
import os
import shutil
from contextlib import ExitStack

import runner

LEGACY_FORMAT = 1
FORMAT = 2


def read_json(path):
    """Return the JSON value in the file at path, or raise an error that names the file."""

    def unique_fields(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(f"duplicate field {key}")
            fields[key] = value
        return fields

    try:
        text = path.read_text(encoding="utf-8")
        return json.loads(text, object_pairs_hook=unique_fields)
    except OSError as error:
        # An error from reading an open file does not name it.
        error.filename = error.filename or str(path)
        raise
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error
    except RecursionError as error:
        raise ValueError(f"{path}: JSON is nested too deeply") from error


def read_record(path):
    return validate_record(read_json(path), path)


def validate_record(record, path):
    # JSON true and 1.0 compare equal to 1 in Python.
    if (
        not isinstance(record, dict)
        or type(record.get("format")) is not int
        or record["format"] not in (LEGACY_FORMAT, FORMAT)
    ):
        raise ValueError(f"{path}: unsupported statements format")
    if not isinstance(record.get("toolchain"), str) or not isinstance(
        record.get("module"), str
    ):
        raise TypeError(f"{path}: missing toolchain or module")
    entries = record.get("declarations")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{path}: missing declarations")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(key), str)
            for key in ("name", "kind", "type", "typeHash")
        ):
            raise ValueError(f"{path}: malformed declaration")
        if (
            "valueHash" not in entry
            or entry["valueHash"] is not None
            and not isinstance(entry["valueHash"], str)
        ):
            raise ValueError(f"{path}: malformed value hash")
        if entry["name"] in seen:
            raise ValueError(f"{path}: duplicate declaration {entry['name']}")
        seen.add(entry["name"])
    return record


def publish(pending):
    """Stage a complete freeze and undo replacements on a recoverable failure.

    A directory lock serializes cooperating freezes. Keep a hard link to each
    old inode, or a copy where links are unsupported, until all replacements
    succeed. Crash recovery requires a separate journal.
    """
    staged, backups = {}, {}

    def discard_backups():
        for backup in backups.values():
            backup.unlink(missing_ok=True)

    with ExitStack() as stack:
        parents = {path.parent.resolve() for path, _ in pending}
        for directory in sorted(parents):
            fd = os.open(directory, os.O_RDONLY)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
        stack.callback(discard_backups)
        for path, text in pending:
            path = path.parent.resolve() / path.name
            if (
                path in staged
                or path.is_symlink()
                or (path.exists() and not path.is_file())
            ):
                raise ValueError(f"invalid or repeated statements destination: {path}")
            temporary = stack.enter_context(runner.staged_text(path, text))
            staged[path] = temporary
            if path.exists():
                backup = temporary.with_name(temporary.name + ".old")
                # Registered first, so a copy that fails partway is discarded with the rest.
                backups[path] = backup
                try:
                    os.link(path, backup)
                except OSError:
                    # FAT, exFAT and some network shares have no hard links.
                    shutil.copy2(path, backup)
        replaced = []
        try:
            for path, temporary in staged.items():
                replaced.append(path)
                os.replace(temporary, path)
        except BaseException as failure:
            errors = []
            for path in reversed(replaced):
                if staged[path].exists():
                    continue
                backup = backups.pop(path, None)
                try:
                    if backup is None:
                        path.unlink(missing_ok=True)
                    else:
                        os.replace(backup, path)
                except OSError as error:
                    errors.append(f"{path} (previous record at {backup}): {error}")
            if errors:
                raise OSError(
                    f"{failure}. Could not restore " + ", ".join(errors)
                ) from failure
            raise
