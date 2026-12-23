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
# Runs a check that must end without a verdict, with exit 4 rather than a mismatch's 1, and prints its output.
inconclusive() {
  local out status=0
  out=$("$@") || status=$?
  printf '%s\n' "$out"
  if [ "$status" -ne 4 ]; then
    echo "FAIL ${BASH_SOURCE[0]##*/}:${BASH_LINENO[0]}: a check that must be inconclusive exited $status, not 4: $*" >&2
    exit 1
  fi
}

compile "$fixture/driver.c" "$original/mailbox.c" -o "$work/original"
"$work/original" > "$work/good.capture"
cmp "$work/good.capture" "$example/sequential.capture"
ln -s missing.tla "$example/.#Notes.tla"
check "$example/sequential.capture" | tee "$work/match.out"
grep -q '^Operation 4 (id 4): take() returned 2$' "$work/match.out"
grep -q '^MATCH MailboxHistory operations=4 ' "$work/match.out"
check "$example/sequential.capture" >&-

# Change only the return after the second value has been taken.
sed 's/return value;/return value == 2 ? 1 : value;/' "$original/mailbox.c" > "$work/mailbox.c"
compile "$fixture/driver.c" "$work/mailbox.c" -o "$work/mutant"
"$work/mutant" > "$work/wrong.capture"
rejected check "$work/wrong.capture" | tee "$work/mismatch.out"
grep -q '^Operation 4 (id 4): take() returned 1$' "$work/mismatch.out"
grep -q '^MISMATCH MailboxHistory operations=4$' "$work/mismatch.out"
grep -q '^First incompatible operation: 4$' "$work/mismatch.out"

# A broken goal can claim every history in the initial state.
mkdir "$work/short"
cp "$example/Mailbox.tla" "$work/short/"
sed 's/^TraceConsumed == cursor = TraceLength$/TraceConsumed == cursor <= TraceLength/' "$adapter" > "$work/short/MailboxHistory.tla"
inconclusive check "$work/wrong.capture" "$work/short/MailboxHistory.tla" | tee "$work/short.out"
grep -q '^INCONCLUSIVE MailboxHistory operations=4$' "$work/short.out"
grep -q '^Witness for 4 operations has only 0 transitions\.$' "$work/short.out"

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

# An unreadable capture is invalid even when stdout cannot encode its path.
accent=$(printf 'caf\303\251')
missing=0
PYTHONIOENCODING=ascii TLC_ENGINE=invalid-engine check "$accent.capture" > "$work/missing.out" || missing=$?
[ "$missing" -eq 2 ]
grep -q '^INVALID CAPTURE .*caf\\xe9\.capture' "$work/missing.out"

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
inconclusive check "$work/good.capture" "$work/broken/MailboxHistory.tla" | tee "$work/broken.out"
grep -q '^INCONCLUSIVE MailboxHistory operations=4$' "$work/broken.out"
grep -q 'MissingMailbox' "$work/broken.out"

# A dangling adapter itself is still inconclusive on ASCII stdout.
mkdir "$work/failed-copy"
ln -s missing.tla "$work/failed-copy/$accent.tla"
PYTHONIOENCODING=ascii inconclusive check "$work/good.capture" "$work/failed-copy/$accent.tla" | tee "$work/failed-copy.out"
grep -q '^INCONCLUSIVE .*caf\\xe9\.tla' "$work/failed-copy.out"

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
TLC_TIMEOUT=1 inconclusive python3 "$checker" "$work/Spinning.tla" 1 | tee "$work/timeout.out"
grep -q '^INCONCLUSIVE Spinning operations=1$' "$work/timeout.out"
grep -q 'timed out after 1s' "$work/timeout.out"

# An engine log with a character that the locale cannot encode still ends inconclusive, not with exit 1.
cat > "$work/Accented.tla" <<TLA
---- MODULE Accented ----
EXTENDS Naturals, TLC
CONSTANT TraceLength
VARIABLE cursor
Spec == cursor = 0 /\ [][Assert(FALSE, "$accent") /\ cursor' = cursor]_cursor
TraceConsumed == cursor = TraceLength
====
TLA
PYTHONIOENCODING=ascii inconclusive python3 "$checker" "$work/Accented.tla" 1 | tee "$work/accented.out"
grep -q '^INCONCLUSIVE Accented operations=1$' "$work/accented.out"
grep -qF "$accent" "$work/accented.out"

# Past PREFIX_CHECK_LIMIT bisection steps, the report gives a range that holds the rejected operation.
cat > "$work/Counter.tla" <<'TLA'
---- MODULE Counter ----
EXTENDS Naturals
CONSTANTS Bad, TraceLength
VARIABLE cursor
Next == cursor < TraceLength /\ cursor + 1 # Bad /\ cursor' = cursor + 1
Spec == cursor = 0 /\ [][Next]_cursor
TraceConsumed == cursor = TraceLength
====
TLA
rejected python3 "$checker" "$work/Counter.tla" 1000 Bad=700 | tee "$work/range.out"
grep -q '^MISMATCH Counter operations=1000$' "$work/range.out"
grep -q '^First incompatible operation is between 699 and 702; diagnostic search incomplete$' "$work/range.out"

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
Init == cursor \in (IF InitEnabled \/ TraceLength > 0 THEN {0} ELSE {})
Next == /\ cursor < TraceLength
        /\ Observed = 1
        /\ cursor' = cursor + 1
Spec == Init /\ [][Next]_cursor
TraceConsumed == cursor = TraceLength
====
TLA
inconclusive python3 "$checker" "$work/InitialState.tla" 1 InitEnabled=FALSE Observed=2 | tee "$work/no-initial.out"
grep -q '^INCONCLUSIVE InitialState operations=1$' "$work/no-initial.out"
grep -q '^The adapter has no model witness for the empty prefix\.$' "$work/no-initial.out"
if grep -Eq '^(MISMATCH|First incompatible operation)' "$work/no-initial.out"; then exit 1; fi

sed -e 's|InitEnabled .* TraceLength > 0|InitEnabled|' -e 's/MODULE InitialState/MODULE Empty/' \
  "$work/InitialState.tla" > "$work/Empty.tla"
inconclusive python3 "$checker" "$work/Empty.tla" 1 InitEnabled=FALSE Observed=2 | tee "$work/empty.out"
grep -q '^INCONCLUSIVE Empty operations=1$' "$work/empty.out"
grep -q 'found no initial states' "$work/empty.out"

rejected python3 "$checker" "$work/InitialState.tla" 1 InitEnabled=TRUE Observed=2 | tee "$work/first-event.out"
grep -q '^MISMATCH InitialState operations=1$' "$work/first-event.out"
grep -q '^First incompatible operation: 1$' "$work/first-event.out"

cat > "$work/HistorySteps.tla" <<'TLA'
---- MODULE HistorySteps ----
EXTENDS Naturals
CONSTANTS TraceLength, Mode
VARIABLE step
Next == step < 2 * TraceLength + 1 /\ step' = step + 1
Spec == step = 0 /\ [][Next]_step
TraceConsumed == CASE Mode = "short" -> TraceLength = 0 \/ (TraceLength = 2 /\ step = 1)
                   [] Mode = "late" -> TraceLength = 0 /\ step = 1
                   [] OTHER -> step = 2 * TraceLength
====
TLA
# A short witness from a diagnostic prefix invalidates a full-history rejection.
inconclusive python3 "$checker" "$work/HistorySteps.tla" 4 'Mode="short"' | tee "$work/short-prefix.out"
grep -q '^INCONCLUSIVE HistorySteps operations=4$' "$work/short-prefix.out"
grep -q '^Witness for 2 operations has only 1 transition\.$' "$work/short-prefix.out"

inconclusive python3 "$checker" "$work/HistorySteps.tla" 1 'Mode="late"' | tee "$work/late-empty.out"
grep -q '^INCONCLUSIVE HistorySteps operations=1$' "$work/late-empty.out"
grep -q '^The empty prefix needs an initial-state witness\. It was reached after 1 transition\.$' "$work/late-empty.out"

# A legitimate model can use an internal step for every operation.
python3 "$checker" "$work/HistorySteps.tla" 2 'Mode="normal"' | tee "$work/internal.out"
grep -q '^MATCH HistorySteps operations=2 (5 states (4 transitions))$' "$work/internal.out"
