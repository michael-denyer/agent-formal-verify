#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
# Use the active TLA+ engine to check one history captured from the C mailbox.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
scripts=$ROOT/skills/formal-verify/scripts
fixture=$ROOT/tests/fixtures/mailbox-history
mailbox=$ROOT/evals/tla-mailbox-close/commits
original=$mailbox/1-add-mailbox/src
model=$mailbox/2-model-mailbox/tla
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# shellcheck source=tests/lib.sh
source "$ROOT/tests/lib.sh"

# The ordinary matrix still explores its own actions, parking and liveness.
bash "$scripts/tlc-matrix.sh" "$model/Mailbox.matrix" | tee "$work/mailbox.out"
grep -q '^PASS Mailbox actions: every action .* lists fired in some run' "$work/mailbox.out"
grep -q '^SUMMARY 3 of 3 runs passed, 3 of 3 reach checks passed' "$work/mailbox.out"

cp "$model/Mailbox.tla" "$fixture/MailboxHistory.tla" "$work/"
adapter=$work/MailboxHistory.tla
checker=$scripts/trace-check.py
compile() {
  "${CC:-cc}" -std=c11 -Wall -Wextra -Werror -pthread -I"$original" "$fixture/driver.c" "$1" -o "$2"
}
check() {
  python3 "$fixture/check.py" "$1" "${2:-$adapter}" "$checker" "${3:-2}"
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

compile "$original/mailbox.c" "$work/original"
"$work/original" > "$work/good.capture"
check "$work/good.capture" | tee "$work/match.out"
grep -q '^Operation 4 (id 4): take() returned 2$' "$work/match.out"
grep -q '^MATCH MailboxHistory operations=4 ' "$work/match.out"

# Change only the return after the second value has been taken.
sed 's/return value;/return value == 2 ? 1 : value;/' "$original/mailbox.c" > "$work/mailbox.c"
compile "$work/mailbox.c" "$work/mutant"
"$work/mutant" > "$work/wrong.capture"
rejected check "$work/wrong.capture" | tee "$work/mismatch.out"
grep -q '^Operation 4 (id 4): take() returned 1$' "$work/mismatch.out"
grep -q '^MISMATCH MailboxHistory operations=4$' "$work/mismatch.out"
grep -q '^First incompatible operation: 4$' "$work/mismatch.out"

# An incomplete capture fails before any engine starts.
invalid() {
  local expected=$1 status=0
  shift
  check "$@" > "$work/invalid.out" || status=$?
  cat "$work/invalid.out"
  [ "$status" -eq 2 ]
  [ "$(cat "$work/invalid.out")" = "INVALID CAPTURE $expected" ]
}
sed '/^observed 4 /d' "$work/good.capture" > "$work/drop.capture"
invalid 'missing observation for issued operation 4' "$work/drop.capture"
sed 's/^observed 4 /observed 2 /' "$work/good.capture" > "$work/duplicate.capture"
invalid 'duplicate observed identifier 2' "$work/duplicate.capture"
sed '$d' "$work/good.capture" > "$work/truncated.capture"
invalid 'capture has no matching completion record' "$work/truncated.capture"
invalid 'recorded Items does not match run Items=3' "$work/good.capture" "$adapter" 3

mkdir "$work/broken"
sed 's/INSTANCE Mailbox/INSTANCE MissingMailbox/' "$adapter" > "$work/broken/MailboxHistory.tla"
inconclusive check "$work/good.capture" "$work/broken/MailboxHistory.tla" | tee "$work/broken.out"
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
TLC_TIMEOUT=1 inconclusive python3 "$checker" "$work/Spinning.tla" 1 | tee "$work/timeout.out"
grep -q '^INCONCLUSIVE Spinning operations=1$' "$work/timeout.out"
grep -q 'timed out after 1s' "$work/timeout.out"

# An engine log that stdout cannot encode still ends inconclusive, not with exit 1.
accent=$(printf 'caf\303\251')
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
grep -qF 'caf\xe9' "$work/accented.out"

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
Init == cursor \in (IF InitEnabled THEN {0} ELSE {})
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

rejected python3 "$checker" "$work/InitialState.tla" 1 InitEnabled=TRUE Observed=2 | tee "$work/first-event.out"
grep -q '^MISMATCH InitialState operations=1$' "$work/first-event.out"
grep -q '^First incompatible operation: 1$' "$work/first-event.out"
