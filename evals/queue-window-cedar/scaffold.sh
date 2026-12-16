#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail
case_dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=evals/lib/fixture.sh
source "$case_dir/../lib/fixture.sh"
commits=$(mktemp -d)
trap 'rm -rf "$commits"' EXIT
cp -R "$case_dir/../lib/queue-window/." "$commits/"
cp -R "$case_dir/commits/." "$commits/"
build_repository "$commits"
cp "$case_dir/../lib/queue_window.py" check-queue.py
python3 -I "$case_dir/../lib/eval_package.py" "$case_dir"
mkdir lean
cp lean-template/lean-toolchain lean/
provide_tools lean rust tla
