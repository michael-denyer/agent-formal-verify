#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Stage TLC and its Java lookup for an eval home, or prepare a suite with the pinned jar."""

import hashlib
import importlib
import json
import os
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True
# Two revisions can share evals/ through a link, so follow a link to the script but not one to a folder above it.
script = Path(os.path.abspath(__file__))
suite = (script.resolve() if script.is_symlink() else script).parents[1]
root = suite.parent
sys.path.insert(0, str(root / "skills/formal-verify/scripts"))
Tlc = importlib.import_module("tlc_engines").Tlc
filename = f"tla2tools-{Tlc.version}.jar"


def source_jar(home):
    supplied = os.environ.get("TLC_JAR")
    cache = os.environ.get("TLC_CACHE")
    if supplied:
        return Path(supplied)
    if cache:
        return Path(cache) / filename
    staged = suite / ".tools/tla" / filename
    return staged if staged.parent.exists() else home / ".cache/tla" / filename


def copy_jar(source, destination):
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != Tlc.sha256:
        raise ValueError(
            f"eval fixtures require the pinned TLC {Tlc.version}; {source} does not match its SHA256"
        )
    destination.mkdir(parents=True, exist_ok=True)
    (destination / filename).write_bytes(data)


def preserve_java(home):
    # On macOS, /etc/zprofile runs path_helper, which puts /usr/bin/java ahead of an inherited JDK on PATH.
    if sys.platform != "darwin" or not (java := shutil.which("java")):
        return
    java_bin = Path(java).absolute().parent
    if java_bin == Path("/usr/bin"):
        return
    profile = home / ".zprofile"
    line = f'export PATH="$HOME/.local/bin":{shlex.quote(str(java_bin))}:"$PATH"\n'
    try:
        with profile.open("x", encoding="utf8") as handle:
            handle.write(line)
    except FileExistsError:
        if (
            profile.is_symlink()
            or not profile.is_file()
            or profile.read_text(encoding="utf8") != line
        ):
            raise ValueError(f"refusing to replace {profile}") from None


def prepare():
    source = source_jar(Path.home()).resolve()
    stage = Path(tempfile.mkdtemp(prefix="evals-tlc.", dir=root))
    try:
        tools = stage / ".tools/tla"
        copy_jar(source, tools)
        for directory in suite.iterdir():
            if directory.name == "lib" or (directory / "case.yaml").is_file():
                shutil.copytree(directory, stage / directory.name)
        (tools / "provenance.json").write_text(
            json.dumps(
                {
                    "source": str(source),
                    "version": Tlc.version,
                    "sha256": Tlc.sha256,
                    "prepared_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                indent=2,
            )
            + "\n"
        )
    except Exception:
        shutil.rmtree(stage)
        raise
    print(stage.name)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["prepare"]:
            prepare()
        elif len(sys.argv) == 4 and sys.argv[1] == "provide":
            home = Path(sys.argv[3])
            copy_jar(source_jar(Path(sys.argv[2])), home / ".cache/tla")
            preserve_java(home)
        else:
            raise ValueError(
                "usage: tlc-fixture.py prepare | provide <operator-home> <run-home>"
            )
    except (OSError, ValueError) as error:
        print(f"TLC fixture: {error}", file=sys.stderr)
        sys.exit(1)
