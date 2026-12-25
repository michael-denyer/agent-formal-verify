#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
# Runs the bundled TLA+ example and its mutations, plus broken copies that the
# runner must reject, with the active TLC_ENGINE (tlc by default, or everystate).
#
# Usage: tla-models.sh
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
scripts=$ROOT/skills/formal-verify/scripts
examples=$ROOT/skills/formal-verify/examples
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# shellcheck source=tests/lib.sh
source "$ROOT/tests/lib.sh"

bash "$scripts/setup.sh" tla
python3 "$ROOT/tests/installed-completion.py" tla
# The engine as the runner names it in its lines.
checker=TLC
if [ "${TLC_ENGINE:-tlc}" = "everystate" ]; then checker=everystate; fi
fired="every action $checker lists fired in some run"
TLC_HTML_REPORT="$work/report.html" bash "$scripts/tlc-matrix.sh" "$examples/tla-template/BoundedQueue.matrix" | tee "$work/healthy.out"
grep -q "^PASS BoundedQueue actions: $fired\$" "$work/healthy.out"
if [ "${TLC_ENGINE:-tlc}" = "everystate" ]; then
  grep -q '<span>Engine: <code>everystate ' "$work/report.html"
else
  grep -q '<span>Engine: <code>TLC ' "$work/report.html"
fi
python3 "$scripts/mutate.py" "$examples/tla-template/BoundedQueue.mutations"
bash "$ROOT/tests/tla-mutations.sh"
bash "$ROOT/tests/tla-history.sh"
python3 -B "$ROOT/tests/queue-tla.py"

# A completed matrix search needs at least one reachable state for both a pass and a reach rejection.
cat > "$work/Singleton.tla" <<'EOF'
---- MODULE Singleton ----
CONSTANT Enabled
VARIABLE x
Init == x \in (IF Enabled THEN {0} ELSE {})
Tick == UNCHANGED x
Spec == Init /\ [][Tick]_x
Started == x = 0
====
EOF
printf 'spec Singleton.tla\ncheck INVARIANT Started\nreach Started | one\nrun one | Enabled=TRUE\n' > "$work/Singleton.matrix"
bash "$scripts/tlc-matrix.sh" "$work/Singleton.matrix" | tee "$work/single.out"
grep -q '^PASS Singleton one 1 distinct states found' "$work/single.out"
grep -q '^PASS Singleton reach Started one: shortest trace 1 states (0 transitions)$' "$work/single.out"
printf 'reach Started | empty\nrun empty | Enabled=FALSE\n' >> "$work/Singleton.matrix"
rejected bash "$scripts/tlc-matrix.sh" "$work/Singleton.matrix" | tee "$work/empty.out"
grep -q "^FAIL Singleton empty .*: $checker found no initial states\$" "$work/empty.out"
grep -q "^FAIL Singleton reach Started empty: $checker found no initial states\$" "$work/empty.out"
grep -q '^SUMMARY 1 of 2 runs passed, 1 of 2 reach checks passed' "$work/empty.out"

# The linked spec must use the same sibling import in the original, the reach wrapper and the mutant.
mkdir -p "$work/linked/neighbor"
cat > "$work/linked/Cycle.tla" <<'EOF'
---- MODULE Cycle ----
EXTENDS Naturals, Rules
VARIABLE x
Tick == x < Limit /\ x' = x + 1
Hold == x >= Limit /\ UNCHANGED x
Spec == x = 0 /\ [][Tick \/ Hold]_x
Safe == x <= Limit
Full == x = Limit
====
EOF
printf -- '---- MODULE Rules ----\nLimit == 1\n====\n' > "$work/linked/Rules.tla"
printf -- '---- MODULE Rules ----\nLimit == 2\n====\n' > "$work/linked/neighbor/Rules.tla"
ln -s ../Cycle.tla "$work/linked/neighbor/Cycle.tla"
printf 'spec ./neighbor/Cycle.tla\ncheck INVARIANT Safe\nreach Full | small\nrun small |\n' > "$work/linked/Cycle.matrix"
printf 'mutation skip a state\ndetects Safe\n- x + 1\n+ x + 2\n' > "$work/linked/Cycle.mutations"
python3 "$scripts/baseline.py" record "$work/linked-baseline.json" "$work/linked/Cycle.matrix"
rejected python3 "$scripts/complete.py" "$work/linked/Cycle.tla" --json --new --no-fixes \
  --no-contract 'synthetic model' --reach Full > "$work/linked.json"

# A mutation file link can reach the same model through another matrix's directory.
mkdir "$work/linked/mutations"
mv "$work/linked/Cycle.mutations" "$work/linked/mutations/"
ln -s mutations/Cycle.mutations "$work/linked/Cycle.mutations"
ln -s ../Cycle.tla "$work/linked/mutations/Cycle.tla"
cp "$work/linked/Rules.tla" "$work/linked/mutations/"
printf 'spec Cycle.tla\ncheck INVARIANT Safe\nrun small |\n' > "$work/linked/mutations/Cycle.matrix"
python3 "$scripts/mutate.py" "$work/linked/Cycle.mutations" | tee "$work/standalone.out"
grep -q '^DETECTED skip a state:' "$work/standalone.out"
rejected python3 "$scripts/complete.py" "$work/linked/Cycle.tla" --json --new --no-fixes \
  --no-contract 'synthetic model' --reach Full > "$work/linked-alias.json"

python3 - "$work/linked.json" "$work/linked-alias.json" <<'PY'
import json
import sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text())
assert json.loads(Path(sys.argv[2]).read_text()) == report
target = Path(report["target"])
assert report["status"] == "incomplete", report
assert report["checks"]["reach"]["required"] == [{"operator": "Full", "status": "witness"}], report
assert report["checks"]["mutations"]["results"][0]["outcome"] == "missed", report
checker = report["checks"]["checker"]
assert checker["status"] == "pass", report
assert checker["reaches"][0]["transitions"] == 2, report
for entry in [*checker["runs"], *checker["reaches"], *checker["actions"]]:
    assert entry["spec"] == str(target), entry
    assert entry["module_path"] == str(target.parent / "neighbor" / target.name), entry
PY
sed -i.orig 's/Limit == 2/Limit == 3/' "$work/linked/neighbor/Rules.tla"
rejected python3 "$scripts/baseline.py" compare "$work/linked-baseline.json" | tee "$work/linked-baseline.out"
grep -q 'definition neighbor/Rules.tla Limit' "$work/linked-baseline.out"

cp -R "$examples/tla-template" "$work/unreachable"
sed -i.orig 's|next < consumed + Window|next < consumed + Window - 1|' "$work/unreachable/BoundedQueue.tla"
rejected bash "$scripts/tlc-matrix.sh" "$work/unreachable/BoundedQueue.matrix" | tee "$work/unreachable.out"
grep -q '^FAIL BoundedQueue reach WindowFull window=1 items=3 workers=1: the model never reaches this state$' "$work/unreachable.out"

# An action that no run can take fails a matrix whose runs all pass, and an unfired line accepts it.
cp -R "$examples/tla-template" "$work/never"
sed -i.orig -e 's|\\/ Join \\/ Done$|\\/ Join \\/ Done \\/ Never|' -e 's|^Done == |Never == next > Items /\\ UNCHANGED vars\
&|' "$work/never/BoundedQueue.tla"
printf 'spec BoundedQueue.tla\nrun small | Window=1 Items=3 Workers={w1} FailAt={}\n' > "$work/never/BoundedQueue.matrix"
rejected bash "$scripts/tlc-matrix.sh" "$work/never/BoundedQueue.matrix" | tee "$work/never.out"
grep -Eq '^FAIL BoundedQueue action Never: never fired in any run \(line [0-9]+\)$' "$work/never.out"
grep -Eq '^SUMMARY 1 of 1 runs passed, 108 distinct states in total, 1 action never fired' "$work/never.out"
echo 'unfired Never' >> "$work/never/BoundedQueue.matrix"
bash "$scripts/tlc-matrix.sh" "$work/never/BoundedQueue.matrix" | tee "$work/never.out"
grep -q "^PASS BoundedQueue actions: $fired; unfired exempts Never\$" "$work/never.out"

# The action list of a spec that extends no module loads too, and the conjuncts of an initial predicate are not actions.
mkdir "$work/bare"
printf -- "---- MODULE Bare ----\nVARIABLES x, y\nFlip == x' = ~x /\\\\ y' = y\nSpec == x = FALSE /\\\\ y = FALSE /\\\\ [][Flip]_<<x, y>>\n====\n" > "$work/bare/Bare.tla"
printf 'spec Bare.tla\nrun default |\n' > "$work/bare/Bare.matrix"
bash "$scripts/tlc-matrix.sh" "$work/bare/Bare.matrix" | tee "$work/bare.out"
grep -q "^PASS Bare actions: $fired\$" "$work/bare.out"

# A dead step never passes where an engine cannot tell it from a live one. TLC counts the steps of an INSTANCE
# together, and everystate reports only the name of steps written in Spec; the other engine fails each.
mkdir "$work/hidden"
printf -- "---- MODULE Inner ----\nVARIABLE x\nUp == x = FALSE /\\\\ x' = TRUE\nDead == x /\\\\ ~x /\\\\ x' = x\n====\n" > "$work/hidden/Inner.tla"
printf -- "---- MODULE Outer ----\nVARIABLE x\nI == INSTANCE Inner\nDown == x /\\\\ x' = FALSE\nSpec == x = FALSE /\\\\ [][I!Up \\\\/ I!Dead \\\\/ Down]_x\n====\n" > "$work/hidden/Outer.tla"
printf -- "---- MODULE Boxed ----\nVARIABLE x\nSpec == x = FALSE /\\\\ [][(x = FALSE /\\\\ x' = TRUE) \\\\/ (x /\\\\ ~x /\\\\ x' = x) \\\\/ (x /\\\\ x' = FALSE)]_x\n====\n" > "$work/hidden/Boxed.tla"
printf 'spec Outer.tla\nrun default |\n' > "$work/hidden/Outer.matrix"
printf 'spec Boxed.tla\nrun default |\n' > "$work/hidden/Boxed.matrix"
if [ "${TLC_ENGINE:-tlc}" = "everystate" ]; then
  rejected bash "$scripts/tlc-matrix.sh" "$work/hidden/Outer.matrix" | tee "$work/hidden.out"
  # everystate 0.4.6 places an instance's step at its definition, and everystate's main at the INSTANCE statement.
  grep -Eq '^FAIL Outer action I!Dead: never fired in any run \(line (4 of Inner|3)\)$' "$work/hidden.out"
  bash "$scripts/tlc-matrix.sh" "$work/hidden/Boxed.matrix" | tee "$work/hidden.out"
  grep -q '^NOTE Boxed actions: not decided for each step named Action (line 3), ' "$work/hidden.out"
else
  bash "$scripts/tlc-matrix.sh" "$work/hidden/Outer.matrix" | tee "$work/hidden.out"
  grep -q '^NOTE Outer actions: not decided for the steps that TLC counts together as I!Up (line 3), ' "$work/hidden.out"
  rejected bash "$scripts/tlc-matrix.sh" "$work/hidden/Boxed.matrix" | tee "$work/hidden.out"
  grep -q '^FAIL Boxed action Action: never fired in any run (line 3)$' "$work/hidden.out"
fi

# everystate lists a quantifier over an empty set as it lists a step that starts at one. A dead step of that shape,
# which only the run with a value in F lists, is noted there and fails on TLC. What everystate lists for the empty F
# is dropped, as that run's constants leave F empty, so once Take can fire both engines pass.
mkdir "$work/nested"
cat > "$work/nested/Nested.tla" <<'EOF'
---- MODULE Nested ----
CONSTANT F
VARIABLES on, set
Flip == on' = ~on /\ set' = set
Take(f) == \E m \in set : m = f /\ m # f /\ UNCHANGED <<on, set>>
Next == Flip \/ \E f \in F : Take(f)
Spec == on = FALSE /\ set = {TRUE} /\ [][Next]_<<on, set>>
====
EOF
printf 'spec Nested.tla\nrun empty | F={}\nrun one | F={TRUE}\n' > "$work/nested/Nested.matrix"
if [ "${TLC_ENGINE:-tlc}" = "everystate" ]; then
  bash "$scripts/tlc-matrix.sh" "$work/nested/Nested.matrix" | tee "$work/nested.out"
  grep -q '^NOTE Nested actions: not decided for Take (line 5), which only some runs list, ' "$work/nested.out"
  rejected grep -q '^PASS Nested actions' "$work/nested.out"
else
  rejected bash "$scripts/tlc-matrix.sh" "$work/nested/Nested.matrix" | tee "$work/nested.out"
  grep -q '^FAIL Nested action Take: never fired in any run (line 5)$' "$work/nested.out"
fi
sed -i.orig 's/m = f \/\\ m # f/m = f/' "$work/nested/Nested.tla"
bash "$scripts/tlc-matrix.sh" "$work/nested/Nested.matrix" | tee "$work/nested.out"
grep -q "^PASS Nested actions: $fired\$" "$work/nested.out"
# A set empty for only some values of an outer quantifier leaves a step that cannot fire in every run. everystate
# fails it and says to check with TLC, which lists no such step and passes.
cat > "$work/nested/Triangle.tla" <<'EOF'
---- MODULE Triangle ----
EXTENDS Naturals
VARIABLE a
Swap(i, j) == a[j] > a[i] /\ a' = [a EXCEPT ![i] = a[j], ![j] = a[i]]
Tick == a' = a
Next == Tick \/ \E i \in 1..3 : \E j \in 1..(i-1) : Swap(i, j)
Spec == a = [i \in 1..3 |-> 3 - i] /\ [][Next]_a
====
EOF
printf 'spec Triangle.tla\nrun default |\n' > "$work/nested/Triangle.matrix"
if [ "${TLC_ENGINE:-tlc}" = "everystate" ]; then
  rejected bash "$scripts/tlc-matrix.sh" "$work/nested/Triangle.matrix" | tee "$work/nested.out"
  grep -q '^FAIL Triangle action Next: never fired in any run (line 6); .*, so check with TLC_ENGINE=tlc if this set can be empty$' "$work/nested.out"
else
  bash "$scripts/tlc-matrix.sh" "$work/nested/Triangle.matrix" | tee "$work/nested.out"
  grep -q "^PASS Triangle actions: $fired\$" "$work/nested.out"
fi
# everystate names a body written under the quantifier as it names what it lists for the empty set, which the run
# with F={} drops, so the body alone carries the name.
cat > "$work/nested/Body.tla" <<'EOF'
---- MODULE Body ----
CONSTANT F
VARIABLE on
Flip == on' = ~on
Next == Flip \/ \E f \in F : on = f /\ on' = ~on
Spec == on = FALSE /\ [][Next]_on
====
EOF
printf 'spec Body.tla\nrun empty | F={}\nrun one | F={TRUE}\n' > "$work/nested/Body.matrix"
bash "$scripts/tlc-matrix.sh" "$work/nested/Body.matrix" | tee "$work/nested.out"
grep -q "^PASS Body actions: $fired\$" "$work/nested.out"
sed -i.orig 's/: on = f/: FALSE \/\\ on = f/' "$work/nested/Body.tla"
rejected bash "$scripts/tlc-matrix.sh" "$work/nested/Body.matrix" | tee "$work/nested.out"
grep -q '^FAIL Body action Next: never fired in any run (line 5)$' "$work/nested.out"
# Each run leaves one of the two sets empty, so neither lists Dead, and everystate keeps both quantifiers noted.
cat > "$work/nested/Deep.tla" <<'EOF'
---- MODULE Deep ----
CONSTANTS A, B
VARIABLE on
Tick == on' = on
Dead(a, b) == FALSE /\ on' = on
Next == Tick \/ \E a \in A : \E b \in B : Dead(a, b)
Spec == on = TRUE /\ [][Next]_on
====
EOF
printf 'spec Deep.tla\nrun noA | A={} B={1}\nrun noB | A={1} B={}\n' > "$work/nested/Deep.matrix"
bash "$scripts/tlc-matrix.sh" "$work/nested/Deep.matrix" | tee "$work/nested.out"
if [ "${TLC_ENGINE:-tlc}" = "everystate" ]; then
  grep -q '^NOTE Deep actions: not decided for Next (line 6), which only some runs list, ' "$work/nested.out"
else
  grep -q "^PASS Deep actions: $fired\$" "$work/nested.out"
fi
# The quantifier that i=1 leaves empty is in both runs, and accepting it must not pass the dead Drop under it.
cat > "$work/nested/Waived.tla" <<'EOF'
---- MODULE Waived ----
EXTENDS Naturals
CONSTANT N
VARIABLE a
Tick == a' = a
Drop(i, j) == \E k \in {a} : k # k /\ a' = a
Next == Tick \/ \E i \in 1..N : \E j \in 1..(i-1) : Drop(i, j)
Spec == a = 0 /\ [][Next]_a
====
EOF
printf 'spec Waived.tla\nunfired Next\nrun small | N=1\nrun big | N=2\n' > "$work/nested/Waived.matrix"
if [ "${TLC_ENGINE:-tlc}" = "everystate" ]; then
  bash "$scripts/tlc-matrix.sh" "$work/nested/Waived.matrix" | tee "$work/nested.out"
  grep -q '^NOTE Waived actions: not decided for Drop (line 6), which only some runs list, ' "$work/nested.out"
else
  rejected bash "$scripts/tlc-matrix.sh" "$work/nested/Waived.matrix" | tee "$work/nested.out"
  grep -q '^FAIL Waived action Drop: never fired in any run (line 6)$' "$work/nested.out"
fi
# everystate places a step written in Spec in its own root module. Here Top's Spec names a formula of Base, and
# Other.tla, which Top does not extend, defines a Spec too.
mkdir "$work/spec"
cat > "$work/spec/Base.tla" <<'EOF'
---- MODULE Base ----
CONSTANT F
VARIABLES on, set
Flip == on' = ~on /\ set' = set
Take(f) == \E m \in set : m = f /\ UNCHANGED <<on, set>>
Safety == on = FALSE /\ set = {TRUE} /\ [][Flip \/ \E f \in F : Take(f)]_<<on, set>>
====
EOF
printf -- '---- MODULE Top ----\nEXTENDS Base\nSpec == Safety\n====\n' > "$work/spec/Top.tla"
printf -- "---- MODULE Other ----\nVARIABLE x\nSpec == x = 0 /\\\\ [][x' = x]_x\n====\n" > "$work/spec/Other.tla"
printf 'spec Top.tla\nrun empty | F={}\nrun one | F={TRUE}\n' > "$work/spec/Top.matrix"
bash "$scripts/tlc-matrix.sh" "$work/spec/Top.matrix" | tee "$work/spec.out"
# The quantifier stands in Base, whose names Top's scope may not share, so its set is not evaluated.
if [ "${TLC_ENGINE:-tlc}" = "everystate" ]; then
  grep -q '^NOTE Top actions: not decided for Action (line 6 of Base), which only some runs list, ' "$work/spec.out"
else
  grep -q "^PASS Top actions: $fired\$" "$work/spec.out"
fi
# The run with one worker leaves Workers empty, so everystate lists Next at the quantifier there. Its constants decide
# that the set is empty, so both engines pass, and a dead step under the quantifier still fails.
mkdir "$work/pool"
cat > "$work/pool/Pool.tla" <<'EOF'
---- MODULE Pool ----
EXTENDS Naturals
CONSTANT W
VARIABLE done
Workers == IF W >= 2 THEN 1..W ELSE {}
Tick == done' = done
Serial == W < 2 /\ done = {} /\ done' = {0}
Finish(w) == w \notin done /\ done' = done \cup {w}
Next == Tick \/ Serial \/ \E w \in Workers : Finish(w)
Spec == done = {} /\ [][Next]_done
====
EOF
printf 'spec Pool.tla\nrun seq | W=1\nrun pool | W=2\n' > "$work/pool/Pool.matrix"
bash "$scripts/tlc-matrix.sh" "$work/pool/Pool.matrix" | tee "$work/pool.out"
grep -q "^PASS Pool actions: $fired\$" "$work/pool.out"
sed -i.orig 's/w \\notin done/w \\notin done \/\\ FALSE/' "$work/pool/Pool.tla"
rejected bash "$scripts/tlc-matrix.sh" "$work/pool/Pool.matrix" | tee "$work/pool.out"
grep -q '^FAIL Pool action Finish: never fired in any run (line 8)$' "$work/pool.out"

cp -R "$examples/tla-template" "$work/tla"
sed -i.orig 's|next < consumed + Window|next <= consumed + Window|' "$work/tla/BoundedQueue.tla"
rejected bash "$scripts/tlc-matrix.sh" "$work/tla/BoundedQueue.matrix" window=1 | tee "$work/tla.out"
grep -q "Invariant InWindow is violated" "$work/tla.out"
# The consumer can Call before the worker's first Claim. The Claim that
# overfills the window must end the counterexample in either schedule.
awk '/^--- state / { last = $0 }
     END { exit (last !~ /^--- state [0-9]+: Claim(\([^)]*\))?$/) }' "$work/tla.out"

# A mutation that no property detects, and a property that no mutation targets.
cp -R "$examples/tla-template" "$work/tla-missed"
printf 'mutation reorder a sum\ndetects InWindow\n- next < consumed + Window\n+ next < Window + consumed\n' > "$work/tla-missed/BoundedQueue.mutations"
rejected python3 "$scripts/mutate.py" "$work/tla-missed/BoundedQueue.mutations" | tee "$work/tla.out"
grep -q "^MISSED reorder a sum$" "$work/tla.out"
grep -q "^UNCOVERED AllConsumed$" "$work/tla.out"

# An engine checks a state predicate under PROPERTIES in the initial states only, so the runner refuses one. Small is
# false in the third state of a run whose other properties hold: each kind of temporal formula, one that another
# definition names, and a refinement.
mkdir "$work/levels"
cat > "$work/levels/Counter.tla" <<'EOF'
---- MODULE Counter ----
EXTENDS Naturals
VARIABLE n
Spec == n = 0 /\ [][n' = n + 1]_n
====
EOF
cat > "$work/levels/Levels.tla" <<'EOF'
---- MODULE Levels ----
EXTENDS Naturals
VARIABLE x
Step == x < 3 /\ x' = x + 1
Done == x = 3 /\ UNCHANGED x
Init == x = 0
Spec == Init /\ [][Step \/ Done]_x /\ WF_x(Step)
Small == x < 2
Always == [](x <= 3)
Through == Always
Eventually == <>(x = 3)
EachValue == \A n \in 1..3 : <>(x = n)
Leads == x = 0 ~> x = 3
Weak == WF_x(Step)
Strong == SF_x(Step)
Grows == [][x' > x]_x
Abstract == INSTANCE Counter WITH n <- x
Refines == Abstract!Spec
====
EOF
printf 'spec Levels.tla\ncheck PROPERTIES Always Through Eventually EachValue Leads\ncheck PROPERTY Weak Strong Grows Refines\nrun three |\n' > "$work/levels/Levels.matrix"
bash "$scripts/tlc-matrix.sh" "$work/levels/Levels.matrix" | tee "$work/levels.out"
grep -q '^PASS Levels three 4 distinct states found' "$work/levels.out"
refused="$checker checks a state predicate under PROPERTIES in the initial states only; check"
printf 'spec Levels.tla\ncheck PROPERTIES Init Always Small\nrun three |\n' > "$work/levels/Levels.matrix"
rejected bash "$scripts/tlc-matrix.sh" "$work/levels/Levels.matrix" | tee "$work/levels.out"
grep -q "^FAIL Levels three .*: $refused Init, Small under INVARIANTS\$" "$work/levels.out"
# Detecting a changed Init would otherwise complete a target that holds Small in the first state alone.
printf 'spec Levels.tla\ncheck PROPERTY Small\nrun three |\n' > "$work/levels/Levels.matrix"
printf 'mutation start too high\ndetects Small\n- Init == x = 0\n+ Init == x = 2\n' > "$work/levels/Levels.mutations"
rejected python3 "$scripts/complete.py" "$work/levels/Levels.tla" --new --no-fixes --no-contract 'synthetic model' \
  --no-reach 'synthetic model' | tee "$work/levels.out"
grep -q "^FAIL unmutated model did not pass Small: FAIL Levels three: $refused Small under INVARIANTS\$" "$work/levels.out"

# Positive real-engine check: both TLC and everystate receive the exact parsed constant values
# (32-bit max int, leading zeros, empty/nested sets, printable ASCII string, reserved word and 1-digit model values).
mkdir "$work/values"
cat > "$work/values/Values.tla" <<'EOF'
---- MODULE Values ----
EXTENDS Naturals
CONSTANTS MaxInt, LeadingZero, Empty, Nested, Text, Word, SingleDigit
VARIABLE x
ValuesMatch ==
  /\ MaxInt = 2147483647
  /\ LeadingZero = 42
  /\ Empty = {}
  /\ Nested = {{1, 2}, {3}}
  /\ Text = "a'b"
  /\ Word = Word
  /\ SingleDigit = SingleDigit
  /\ Word # SingleDigit
Step == x' = x
Spec == x = 0 /\ [][Step]_x
====
EOF
printf 'spec Values.tla\r\ncheck\tINVARIANTS\tValuesMatch\r\nrun all | MaxInt=2147483647 LeadingZero=00042 Empty={} Nested={{1,2},{3}} Text="a'\''b" Word=LET SingleDigit=1a\r\n' > "$work/values/Values.matrix"
bash "$scripts/tlc-matrix.sh" "$work/values/Values.matrix" | tee "$work/values.out"
grep -q '^PASS Values all 1 distinct states found' "$work/values.out"

# Multi-token constant assignments/replacements, backtick strings, and non-ASCII check whitespace must stop before either engine runs.
mkdir "$work/inject"
cat > "$work/inject/Inject.tla" <<'EOF'
---- MODULE Inject ----
CONSTANT N
VARIABLE x
Alt == TRUE
Broken == FALSE
Spec == x = 0 /\ [][x' = x]_x
====
EOF
printf 'spec Inject.tla\ncheck INVARIANTS Broken\nrun bad | N={1}Broken<-Alt\n' > "$work/inject/Multi.matrix"
set +e
bash "$scripts/tlc-matrix.sh" "$work/inject/Multi.matrix" > "$work/inject.out"
status=$?
set -e
[ "$status" -eq 2 ]
grep -q "is not a single cfg constant value" "$work/inject.out"
printf 'spec Inject.tla\ncheck INVARIANTS Alt\xc2\xa0Alt\ncheck INVARIANTS Broken\nrun bad | N=1\n' > "$work/inject/Nbsp.matrix"
set +e
bash "$scripts/tlc-matrix.sh" "$work/inject/Nbsp.matrix" > "$work/inject.out"
status=$?
set -e
[ "$status" -eq 2 ]
grep -q "line holds control or non-ASCII whitespace U+00A0" "$work/inject.out"
printf 'spec Inject.tla\ncheck INVARIANTS Broken\nrun bad | N="a`b" Tag="c'\''d"\n' > "$work/inject/Backtick.matrix"
set +e
bash "$scripts/tlc-matrix.sh" "$work/inject/Backtick.matrix" > "$work/inject.out"
status=$?
set -e
[ "$status" -eq 2 ]
grep -q "holds a backtick inside a string" "$work/inject.out"
