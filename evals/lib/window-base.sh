#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail
lib_dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=evals/lib/fixture.sh
source "$lib_dir/fixture.sh"
build_repository "$lib_dir/../lean-receive-window/commits"
if [ "$1" = south ]; then
  python3 -I -c '
from pathlib import Path
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
from window_case import TARGET, updated
source = Path(TARGET)
source.write_bytes(updated(source.read_bytes()))
' "$lib_dir"
  # Keep the earlier four commits and the existing final commit's message and date.
  stamp=2026-01-05T10:00:00Z
  GIT_COMMITTER_NAME=Fixture GIT_COMMITTER_EMAIL=fixture@example.invalid GIT_COMMITTER_DATE=$stamp \
    git -c commit.gpgsign=false commit -a --amend --no-edit
fi
cp "$lib_dir/window_case.py" check-window.py
# The portable runner has already staged the npm layout at ../plugin.
# Standalone scaffolding uses the same copy routine and manifest.
if [ ! -d ../plugin ]; then
  python3 -I -B -c '
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from run import copy_package
copy_package(Path(sys.argv[1]).parents[1], Path("../plugin"))
' "$lib_dir"
fi
provide_git
