#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
# Check sequential and overlapping histories from the C mailbox.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
fixture=$ROOT/tests/fixtures/mailbox-history
mailbox=$ROOT/evals/tla-mailbox-close/commits
original=$mailbox/1-add-mailbox/src
model=$mailbox/2-model-mailbox/tla
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# shellcheck source=tests/lib.sh
source "$ROOT/tests/lib.sh"

# Use a copied installation from a working directory outside the source tree.
cp -R "$ROOT/skills/formal-verify" "$work/installed"
mkdir "$work/target"
cd "$work/target"
scripts=$work/installed/scripts
example=$work/installed/examples/mailbox-history
adapter=$example/MailboxHistory.tla
checker=$scripts/trace-check.py
cmp "$model/Mailbox.tla" "$example/Mailbox.tla"

# The ordinary matrix still explores its own actions, parking and liveness.
bash "$scripts/tlc-matrix.sh" "$model/Mailbox.matrix" | tee "$work/mailbox.out"
grep -q '^PASS Mailbox actions: every action .* lists fired in some run' "$work/mailbox.out"
grep -q '^SUMMARY 3 of 3 runs passed, 3 of 3 reach checks passed' "$work/mailbox.out"

compile() {
  "${CC:-cc}" -std=c11 -Wall -Wextra -Werror -pthread -I"$original" -I"$fixture" "$@"
}
check() {
  python3 "$example/check.py" "$1" "${2:-$adapter}" "$checker" "${3:-2}"
}

compile "$fixture/driver.c" "$original/mailbox.c" -o "$work/original"
"$work/original" > "$work/good.capture"
cmp "$work/good.capture" "$example/sequential.capture"
check "$example/sequential.capture" | tee "$work/match.out"
grep -q '^Operation 4 (id 4): take() returned 2$' "$work/match.out"
grep -q '^MATCH MailboxHistory operations=4 ' "$work/match.out"

# Change only the return after the second value has been taken.
sed 's/return value;/return value == 2 ? 1 : value;/' "$original/mailbox.c" > "$work/mailbox.c"
compile "$fixture/driver.c" "$work/mailbox.c" -o "$work/mutant"
"$work/mutant" > "$work/wrong.capture"
rejected check "$work/wrong.capture" | tee "$work/mismatch.out"
grep -q '^Operation 4 (id 4): take() returned 1$' "$work/mismatch.out"
grep -q '^MISMATCH MailboxHistory operations=4$' "$work/mismatch.out"
grep -q '^First incompatible operation: 4$' "$work/mismatch.out"

# An incomplete capture fails before any engine starts.
invalid() {
  local expected=$1 status=0
  shift
  "$@" > "$work/invalid.out" || status=$?
  cat "$work/invalid.out"
  [ "$status" -eq 2 ]
  [ "$(cat "$work/invalid.out")" = "INVALID CAPTURE $expected" ]
}
sed '/^observed 4 /d' "$work/good.capture" > "$work/drop.capture"
invalid 'missing observation for issued operation 4' check "$work/drop.capture"
sed 's/^observed 4 /observed 2 /' "$work/good.capture" > "$work/duplicate.capture"
invalid 'duplicate observed identifier 2' check "$work/duplicate.capture"
sed '$d' "$work/good.capture" > "$work/truncated.capture"
invalid 'capture has no matching completion record' check "$work/truncated.capture"
invalid 'recorded Items does not match run Items=3' check "$work/good.capture" "$adapter" 3

# Instrument a disposable copy of the historical source at its real updates.
cp "$original/mailbox.c" "$work/concurrent-mailbox.c"
patch -s "$work/concurrent-mailbox.c" < "$fixture/concurrent.patch"
compile "$fixture/concurrent.c" "$work/concurrent-mailbox.c" -o "$work/concurrent"
"$work/concurrent" > "$work/concurrent.capture"

# The take starts and enters its empty wait before put commits. The producer
# releases the mailbox mutex, then pauses until the consumer reports its return.
awk '
  /^waiting 1$/         { wait = NR }
  /^committed 1 2$/     { put_commit = NR }
  /^committed 2 1$/     { take_commit = NR }
  /^observed 1 take 1$/ { take_return = NR }
  /^observed 2 put 1$/  { put_return = NR }
  END { exit !(wait && wait < put_commit && put_commit < take_commit &&
               take_commit < take_return && take_return < put_return) }
' "$work/concurrent.capture"

check_concurrent() {
  python3 "$example/check.py" "$1" "$adapter" "$checker" 2 --concurrent
}
check_concurrent "$work/concurrent.capture" | tee "$work/concurrent.out"
grep -q '^Operation 1 (id 2): put(1)$' "$work/concurrent.out"
grep -q '^Operation 2 (id 1): take() returned 1$' "$work/concurrent.out"
grep -q '^Operation 4 (id 3): take() returned 2$' "$work/concurrent.out"
grep -q '^MATCH MailboxHistory operations=4 ' "$work/concurrent.out"

sed 's/return value;/return value == 2 ? 1 : value;/' "$work/concurrent-mailbox.c" > "$work/concurrent-mutant.c"
compile "$fixture/concurrent.c" "$work/concurrent-mutant.c" -o "$work/concurrent-mutant"
"$work/concurrent-mutant" > "$work/concurrent-wrong.capture"
rejected check_concurrent "$work/concurrent-wrong.capture" | tee "$work/concurrent-mismatch.out"
grep -q '^Operation 4 (id 3): take() returned 1$' "$work/concurrent-mismatch.out"
grep -q '^MISMATCH MailboxHistory operations=4$' "$work/concurrent-mismatch.out"
grep -q '^First incompatible operation: 4$' "$work/concurrent-mismatch.out"

sed '/^committed /d' "$work/concurrent.capture" > "$work/unordered.capture"
invalid 'missing commit order for operation 1' check_concurrent "$work/unordered.capture"
sed '/^observed 3 /d' "$work/concurrent.capture" > "$work/concurrent-drop.capture"
invalid 'missing observation for issued operation 3' check_concurrent "$work/concurrent-drop.capture"

# Delay each first return record until its thread has issued the next call.
awk '/^observed 1 take 1$/ { previous = $0; next } { print }
     /^waiting 3$/ { print previous }' "$work/concurrent.capture" > "$work/overlapping-takes.capture"
invalid 'issued take 3 before take 1 returned' check_concurrent "$work/overlapping-takes.capture"
awk '/^observed 2 put 1$/ { previous = $0; next } { print }
     /^issued 4 put 2$/ { print previous }' "$work/concurrent.capture" > "$work/overlapping-puts.capture"
invalid 'issued put 4 before put 2 returned' check_concurrent "$work/overlapping-puts.capture"
sed '/^waiting 1$/p' "$work/concurrent.capture" > "$work/duplicate-wait.capture"
invalid 'duplicate wait for operation 1' check_concurrent "$work/duplicate-wait.capture"

mkdir "$work/broken"
sed 's/INSTANCE Mailbox/INSTANCE MissingMailbox/' "$adapter" > "$work/broken/MailboxHistory.tla"
rejected check "$work/good.capture" "$work/broken/MailboxHistory.tla" | tee "$work/broken.out"
grep -q '^INCONCLUSIVE MailboxHistory operations=4$' "$work/broken.out"
grep -q 'MissingMailbox' "$work/broken.out"

unavailable=0
TLC_ENGINE=invalid-engine check "$work/good.capture" > "$work/unavailable.out" || unavailable=$?
cat "$work/unavailable.out"
[ "$unavailable" -eq 3 ]
grep -q '^INCONCLUSIVE MailboxHistory operations=4$' "$work/unavailable.out"
grep -q '^UNAVAILABLE TLC_ENGINE=' "$work/unavailable.out"

# The CLI rejects a constant that would write control characters to the CFG.
injected=0
python3 "$checker" "$adapter" 4 $'Items="2\nCONSTRAINT Extra"' > "$work/injected.out" 2>&1 || injected=$?
[ "$injected" -eq 2 ]
grep -q 'contains a control character or non-printable whitespace' "$work/injected.out"

# This synthetic adapter keeps searching without consuming an event.
cat > "$work/Spinning.tla" <<'TLA'
---- MODULE Spinning ----
EXTENDS Naturals
CONSTANT TraceLength
VARIABLE n
Spec == n = 0 /\ [][n' = n + 1]_n
TraceConsumed == n < 0 /\ TraceLength = 1
====
TLA
TLC_TIMEOUT=1 rejected python3 "$checker" "$work/Spinning.tla" 1 | tee "$work/timeout.out"
grep -q '^INCONCLUSIVE Spinning operations=1$' "$work/timeout.out"
grep -q 'timed out after 1s' "$work/timeout.out"

# Each observation is possible at its index on one branch, but accepting both
# would require switching between histories after taking the initial choice.
cat > "$work/Branches.tla" <<'TLA'
---- MODULE Branches ----
EXTENDS Naturals, Sequences
CONSTANT TraceLength
VARIABLES choice, cursor
History == <<1, 1>>
Possible == IF choice THEN <<1, 2>> ELSE <<2, 1>>
Init == choice \in BOOLEAN /\ cursor = 0
Next == /\ cursor < TraceLength
        /\ History[cursor + 1] = Possible[cursor + 1]
        /\ cursor' = cursor + 1
        /\ UNCHANGED choice
Spec == Init /\ [][Next]_<<choice, cursor>>
TraceConsumed == cursor = TraceLength
====
TLA
rejected python3 "$checker" "$work/Branches.tla" 2 | tee "$work/branches.out"
grep -q '^MISMATCH Branches operations=2$' "$work/branches.out"
grep -q '^First incompatible operation: 2$' "$work/branches.out"

# The first event can be rejected only if the model admits the empty prefix.
cat > "$work/InitialState.tla" <<'TLA'
---- MODULE InitialState ----
EXTENDS Naturals
CONSTANTS InitEnabled, Observed, TraceLength
VARIABLE cursor
Init == cursor \in (IF InitEnabled THEN {0} ELSE {})
Next == /\ cursor < TraceLength
        /\ Observed = 1
        /\ cursor' = cursor + 1
Spec == Init /\ [][Next]_cursor
TraceConsumed == cursor = TraceLength
====
TLA
rejected python3 "$checker" "$work/InitialState.tla" 1 InitEnabled=FALSE Observed=2 | tee "$work/no-initial.out"
grep -q '^INCONCLUSIVE InitialState operations=1$' "$work/no-initial.out"
grep -q '^The adapter has no model witness for the empty prefix\.$' "$work/no-initial.out"
if grep -Eq '^(MISMATCH|First incompatible operation)' "$work/no-initial.out"; then exit 1; fi

rejected python3 "$checker" "$work/InitialState.tla" 1 InitEnabled=TRUE Observed=2 | tee "$work/first-event.out"
grep -q '^MISMATCH InitialState operations=1$' "$work/first-event.out"
grep -q '^First incompatible operation: 1$' "$work/first-event.out"
