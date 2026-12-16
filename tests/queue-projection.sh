#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
# Compare the queue operations. The Lean project passed in is already built.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
fixture=$ROOT/tests/fixtures/queue-projection
examples=$ROOT/skills/formal-verify/examples
scripts=$ROOT/skills/formal-verify/scripts
lean=$1
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# shellcheck source=tests/lib.sh
source "$ROOT/tests/lib.sh"

rustc --edition=2021 --crate-type=lib --crate-name bounded_queue --out-dir "$work" "$examples/kani-template/src/lib.rs"
rustc --edition=2021 --extern "bounded_queue=$work/libbounded_queue.rlib" "$fixture/check-queue.rs" -o "$work/queue"
"$work/queue" > "$work/rust.out"
elan run "$(cat "$lean/lean-toolchain")" lake --dir "$lean" env lean --run "$fixture/PrintQueue.lean" > "$work/lean.out"
diff -u "$work/lean.out" "$work/rust.out"

cp "$fixture/QueueProjection.tla" "$examples/tla-template/BoundedQueue.tla" "$work/"
python3 - "$work/rust.out" > "$work/QueueVectors.tla" <<'PY'
import re
import sys
from pathlib import Path


def projection(result, current):
    if result == "none":
        return current
    next_, consumed = re.fullmatch(r"some\(([0-9]+),([0-9]+)\)", result).groups()
    return f"<<{next_}, {consumed}>>"


vectors = Path(sys.argv[1]).read_text().splitlines()
assert len(vectors) == 31
rows = []
for vector in vectors:
    window, next_, consumed, claim, consume = re.fullmatch(
        r"VECTOR w=([0-9]+) input=([0-9]+),([0-9]+) claim=(\S+) consume=(\S+)", vector
    ).groups()
    current = f"<<{next_}, {consumed}>>"
    rows.append(f"  <<{window}, {current}, {projection(claim, current)}, {projection(consume, current)}>>")
print("---- MODULE QueueVectors ----\nVectors == {")
print(",\n".join(rows))
print("}\n====")
PY

cat > "$work/QueueProjection.matrix" <<'EOF'
spec QueueProjection.tla
check INVARIANT ProjectionOK
run window=1 | Window=1
run window=2 | Window=2
EOF
bash "$scripts/tlc-matrix.sh" "$work/QueueProjection.matrix" | tee "$work/tla.out"
grep -q '^PASS QueueProjection window=1 13 distinct states found' "$work/tla.out"
grep -q '^PASS QueueProjection window=2 18 distinct states found' "$work/tla.out"
echo 'AGREE 31 of 31 queue vectors across Lean, Rust and the TLA+ counter projection'

# Change the imported action and require the projection itself to detect the change.
check_mutant() {
  sed "$1" "$examples/tla-template/BoundedQueue.tla" > "$work/BoundedQueue.tla"
  rejected bash "$scripts/tlc-matrix.sh" "$work/QueueProjection.matrix" window=1 | tee "$work/tla-mutant.out"
  grep -Eq '^FAIL QueueProjection window=1 .*: Invariant ProjectionOK is violated' "$work/tla-mutant.out"
}
check_mutant 's/next + 1/next/'
check_mutant 's/ELSE IF slot\[consumed\] = "ready"/ELSE IF slot[consumed] = "ready" \/\\ consumed + 1 < next/'

# Exercise the installed two-way transport independently of the state projection.
python3 -B "$ROOT/tests/queue-comparison.py"
