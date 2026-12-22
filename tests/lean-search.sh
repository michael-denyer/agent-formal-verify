#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
work=$(cd "$work" && pwd -P)
trap 'rm -rf "$work"' EXIT
# shellcheck source=tests/lib.sh
source "$ROOT/tests/lib.sh"

template="$work/template"
lean_project "$template"
cp "$ROOT/skills/formal-verify/examples/lean-template/Model"/BoundedQueue.{lean,mutations,statements} "$template/Model/"
if [ "$#" -gt 0 ]; then printf '%s\n' "$1" > "$template/lean-toolchain"; fi
LEAN_ANALYSIS_CACHE=${LEAN_ANALYSIS_CACHE:-$work/analysis} \
  python3 -B "$ROOT/tests/fixtures/lean-refutation/search-controls.py" "$template" "$work"
