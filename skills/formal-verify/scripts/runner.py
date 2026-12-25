# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""What the checker runners share: the unavailable-tool error, time limits, links, raw reads, atomic writes and the entry
point."""

import filecmp
import os
import re
import sys
import tempfile
import traceback
from contextlib import contextmanager
from pathlib import Path

# Scripts that users run directly import this before any module that an older Python cannot load.
if sys.version_info < (3, 9):  # noqa: UP036 -- ruff assumes the floor this line enforces
    print(
        f"UNAVAILABLE python3 is Python {'.'.join(map(str, sys.version_info[:3]))}; install Python 3.9 or later"
    )
    sys.exit(3)

sys.dont_write_bytecode = True
import processes
import storage

LIMIT = re.compile(r"\+?0*([1-9][0-9]{0,9})([smh]?)")
SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600}


class Unavailable(Exception):
    """A tool the check needs is missing, unusable or unverified. The message is the UNAVAILABLE line to print."""


def parse_limit(setting, raw, kind, default):
    """Return a time limit's label with its unit and its length in seconds, or raise Unavailable naming the setting."""
    limit = LIMIT.fullmatch(raw)
    if not limit or int(limit[1]) >= 2**32:
        raise Unavailable(
            f"UNAVAILABLE {setting}={raw!r} is not a {kind}; set a whole number from 1 to 4294967295 "
            f"with an optional unit s, m or h, such as 90s or 20m, or unset it for {default}"
        )
    return limit[1] + (limit[2] or "s"), int(limit[1]) * SECONDS[limit[2]]


def _alike(own, read):
    """Whether a check reads the same at both paths. A copy of a Lean or Rust file lies in a project that can differ."""
    return own.samefile(read) or (
        own.suffix == ".tla" and filecmp.cmp(own, read, shallow=False)
    )


def misleading_link(given, used, pairs):
    """Return why given may not stand for the model that its caller means, or None.

    used is the path that a command reads for given, which differs when given is a link. Each pair names what the model
    beside the link consists of or depends on, and what the command reads instead. A path can be None or missing. When
    a pair differs, the caller probably means the model beside the link.
    """
    if not os.path.islink(given):
        return None
    for own, read in pairs:
        if own and read and own.exists() and read.exists() and not _alike(own, read):
            return (
                f"{given} is a link to {used}, which goes with {read} and not with {own}; "
                f"name {used} to use the first, or replace the link with a copy to use the second"
            )
    return None


def read_raw(path):
    """Return a file's text as bash reads it: line ends untouched, a byte that is not UTF-8 replaced."""
    with open(path, encoding="utf-8", errors="replace", newline="") as stream:
        return stream.read()


@contextmanager
def staged_text(path, text):
    """Prepare a complete replacement on the destination filesystem."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
        yield Path(temporary)
    finally:
        Path(temporary).unlink(missing_ok=True)


def atomic_write(path, text):
    """Replace a file's content in one step, so a reader never sees it half written."""
    with staged_text(path, text) as temporary:
        os.replace(temporary, path)


def run(main, inconclusive=4):
    """Exit with main's status: 1 when TMPDIR is unusable, 3 when a tool is unavailable, or by a handled signal.

    An error that main does not expect exits with the inconclusive status, because Python's own 1 reads as a failed check.
    """
    processes.replace_output()
    processes.write_utf8(sys.stdout)
    try:
        with processes.signal_cleanup():
            status = main()
    except storage.TempDirError as error:
        print(error)
        status = 1
    except Unavailable as error:
        print(error)
        status = 3
    except processes.SignalTerminated as error:
        error.exit()
    except Exception as error:  # noqa: BLE001 - its traceback is printed
        cause = f"{type(error).__name__}: {error}".splitlines()[0]
        processes.report_progress(
            f"{traceback.format_exc()}INCONCLUSIVE an unexpected error stopped {Path(sys.argv[0]).name}: {cause}"
        )
        status = inconclusive
    sys.exit(status)
