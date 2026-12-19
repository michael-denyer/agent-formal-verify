#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
# Test-only feasibility check for checked counterexamples to a frozen Lean theorem.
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
pin=$(cat "$template/lean-toolchain")
python3 -B "$ROOT/tests/fixtures/lean-refutation/check-search-oracle.py" "$template" "$work"

status=0
python3 -B "$ROOT/tests/fixtures/lean-refutation/check-refutation.py" "$template" "$work" \
  > "$work/result" 2>&1 || status=$?
cat "$work/result"
if [ "$pin" = 'leanprover/lean4:v4.20.0' ]; then
  [ "$status" -eq 3 ]
  grep -Fxq "UNAVAILABLE kernel replay: $pin ships no leanchecker" "$work/result"
else
  [ "$status" -eq 0 ]
fi
python3 -B "$ROOT/tests/fixtures/lean-refutation/public.py" "$template" "$work"
if [ "$pin" != 'leanprover/lean4:v4.20.0' ]; then
  python3 -B "$ROOT/tests/fixtures/lean-refutation/review-controls.py"
  python3 -B "$ROOT/tests/fixtures/lean-refutation/transient.py" "$ROOT/skills/formal-verify"
  python3 -B "$ROOT/tests/installed-completion.py" refute
fi
