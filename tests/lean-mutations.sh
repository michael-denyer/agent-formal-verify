#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
# Real Lean regressions for declaration discovery and proof-sensitivity reporting.
# Optionally pass an installed toolchain pin to exercise an older supported Lean.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
scripts=$ROOT/skills/formal-verify/scripts
work=$(mktemp -d)
work=$(cd "$work" && pwd -P)
# A cache of its own shows that the pin's compiler built the analysis, rather than lean --run standing in for it.
LEAN_ANALYSIS_CACHE=$(mktemp -d)
export LEAN_ANALYSIS_CACHE
trap 'rm -rf "$work" "$LEAN_ANALYSIS_CACHE"' EXIT
# shellcheck source=tests/lib.sh
source "$ROOT/tests/lib.sh"
lean_project "$work"
if [ "$#" -gt 0 ]; then printf '%s\n' "$1" > "$work/lean-toolchain"; fi

cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
def step (n : Nat) : Nat := n + 1
namespace Live
  @[simp] theorem property (n : Nat) : n < step n := by simp [step]
end Live
namespace Vacuous
  theorem property (n : Nat) (h : n < 0) : n < step n := absurd h (Nat.not_lt_zero n)
end Vacuous
private theorem helper : True := trivial
end Step
EOF
printf 'mutation no increment\n- n + 1\n+ n\n' > "$work/Model/Step.mutations"
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
if ! [ -x "$(find "$LEAN_ANALYSIS_CACHE" -path '*/lean-analysis-*/lean-analysis' -type f)" ]; then
  echo "FAIL no native build of lean-analysis.lean in $LEAN_ANALYSIS_CACHE"
  exit 1
fi
bash "$scripts/lean-check.sh" "$work"
# An indented vacuous theorem that shares its name with another must not escape coverage.
rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q '^DETECTED no increment: proof/check fails: theorem Step.Live.property$' "$work/result"
grep -q '^UNCOVERED theorem Step.Vacuous.property$' "$work/result"
if grep -q '^UNCOVERED theorem Step.helper$' "$work/result"; then
  echo 'FAIL private helper counted as a coverage target'
  exit 1
fi

# A mutation that edits only a theorem's own proof does not cover that theorem.
printf 'mutation edit the vacuous proof only\n- absurd h (Nat.not_lt_zero n)\n+ absurd h (Nat.lt_irrefl n)\n' > "$work/Model/Step.mutations"
rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q '^theorem Step.Vacuous.property: the mutation edits this theorem' "$work/result"
printf 'mutation no increment\n- n + 1\n+ n\n' > "$work/Model/Step.mutations"

# Removing a frozen theorem must not turn incomplete mutation coverage green.
sed -i.orig '/(h : n < 0)/d' "$work/Model/Step.lean"
rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
grep -Fq 'FROZEN Step.Vacuous.property: statement changed' "$work/result"
# A malformed freeze record allows no mutation credit.
printf '{"declarations":[]}\n' > "$work/Model/Step.statements"
rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
grep -q 'unsupported statements format' "$work/result"

# Proposition-valued projections and instances are not property declarations.
# A theorem with an anonymous instance binder keeps its statement when the
# mutation shifts the hygiene numbers that Lean 4.20 gives such binders.
cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
def step (n : Nat) : Nat := n + 1
theorem property (n : Nat) : n < step n := by simp [step]
private theorem premises_hold : ∃ n : Nat, 0 < n := ⟨1, by decide⟩
example : ∃ n : Nat, 0 < n := ⟨1, by decide⟩
structure Pos where
  n : Nat
  pos : 0 < n
class Good (n : Nat) : Prop where
  ok : 0 < n
theorem good (n : Nat) [Good n] : n < step n := by simp [step]
instance globalGood : Good 1 := ⟨by decide⟩
section
local instance localGood : Good 2 := ⟨by decide⟩
end
namespace Scoped
scoped instance scopedGood : Good 3 := ⟨by decide⟩
end Scoped
end Step
EOF
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q '^DETECTED no increment: proof/check fails: theorem Step.property; theorem Step.good$' "$work/result"
if grep -q '^UNCOVERED' "$work/result"; then
  echo 'FAIL projection or instance counted as a coverage target'
  exit 1
fi

# Option and section-variable wrappers must preserve guard attribution.
cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
def step (n : Nat) : Nat := n + 1
set_option maxRecDepth 2048 in
#guard step 0 == 1
set_option maxRecDepth 2048 in
set_option maxHeartbeats 400000 in
#guard step 0 == 1
variable (n : Nat) in
#guard step 0 == 1
end Step
EOF
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q '^SUMMARY 1 of 1 mutations detected$' "$work/result"
grep -Fqx "DETECTED no increment: proof/check fails: #guard at $work/Model/Step.lean:4; #guard at $work/Model/Step.lean:7; #guard at $work/Model/Step.lean:9" "$work/result"

# Errors in a wrapper must not be attributed to the check it contains.
printf 'mutation invalid option\n- set_option maxRecDepth 2048 in\n- #guard step 0 == 1\n+ set_option maxRecDepth true in\n+ #guard step 0 == 1\n' > "$work/Model/Step.mutations"
rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q "^FAIL mutation 'invalid option' did not reach a verdict:" "$work/result"
printf 'mutation no increment\n- n + 1\n+ n\n' > "$work/Model/Step.mutations"

# Proof sensitivity alone cannot establish non-vacuity. The same statement
# remains provable on the mutant by using its contradictory hypothesis.
cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
def step (n : Nat) : Nat := n + 1
theorem vacuous (n : Nat) (_h : n < 0) : n < step n := by simp [step]
end Step
EOF
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q '^DETECTED no increment: proof/check fails: theorem Step.vacuous$' "$work/result"
grep -q '^NOTE Lean detections mean existing proofs fail, not that theorem statements are false or hypotheses satisfiable\.$' "$work/result"
cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
def step (n : Nat) : Nat := n
theorem vacuous (n : Nat) (h : n < 0) : n < step n := absurd h (Nat.not_lt_zero n)
end Step
EOF
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
bash "$scripts/lean-check.sh" "$work"

cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
def step (n : Nat) : Nat := n + 1
theorem property (n : Nat) : n < step n := by simp [step]
example : step 0 = 1 := by rfl
#guard step 0 == 1
section
variable (k : Nat)
example : k < step k := by simp [step]
end
example (n : Nat) [NeZero n] : 0 < step n := by simp [step]
end Step
EOF
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
printf 'mutation no increment\n- n + 1\n+ n\n+ -- extra line\n' > "$work/Model/Step.mutations"
python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -Fqx "DETECTED no increment: proof/check fails: theorem Step.property; example at $work/Model/Step.lean:4; #guard at $work/Model/Step.lean:5; example at $work/Model/Step.lean:8; example at $work/Model/Step.lean:10" "$work/result"

# A syntax error in a definition must never count as a detected bug.
printf 'mutation invalid definition\n- n + 1\n+ n +\n' > "$work/Model/Step.mutations"
rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q "^FAIL mutation 'invalid definition' did not reach a verdict:" "$work/result"
if grep -q '^DETECTED' "$work/result"; then
  echo 'FAIL invalid definition reported as a detected mutation'
  exit 1
fi

# A mutation that changes a theorem's statement must never count as a proof
# failure, whether the statement stops elaborating or Lean binds the renamed
# definition as an automatic implicit variable so that only the proof fails.
printf 'mutation rename step\n- def step (n : Nat)\n+ def step2 (n : Nat)\n' > "$work/Model/Step.mutations"
for theorem in 'property (n : Nat) : n < step n := by simp [step]' \
  'unapplied (f : Nat → Nat) (h : f = step) : f 0 = 1 := by subst h; rfl'; do
  printf 'namespace Step\ndef step (n : Nat) : Nat := n + 1\ntheorem %s\nend Step\n' "$theorem" > "$work/Model/Step.lean"
  bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
  rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
  cat "$work/result"
  grep -q "^FAIL mutation 'rename step' did not reach a verdict:" "$work/result"
  grep -q "^theorem Step.${theorem%% *}: the mutation changes its statement" "$work/result"
done

# The same holds for an example or #guard, which has no declaration to compare.
for check in 'example : step 0 = 1 := by rfl' \
  'example (f : Nat → Nat) (h : f = step) : f 0 = 1 := by subst h; rfl' \
  '#guard step 0 == 1'; do
  printf 'namespace Step\ndef step (n : Nat) : Nat := n + 1\n%s\nend Step\n' "$check" > "$work/Model/Step.lean"
  bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
  rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
  cat "$work/result"
  grep -q "^FAIL mutation 'rename step' did not reach a verdict:" "$work/result"
  grep -Fq "${check%% *} at $work/Model/Step.lean:3: the mutation changes its statement" "$work/result"
done

# A new example that repeats an existing example's statement cannot count as a detection.
printf 'def one : Nat := 1\nexample : True := trivial\n' > "$work/Model/Step.lean"
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
for edit in \
  $'- def one : Nat := 1\n+ def one : Nat := 1\n+ example : True := by exact 0' \
  $'- trivial\n+ by exact 0\n+ example : True := trivial'; do
  printf 'mutation insert duplicate example\n%s\n' "$edit" > "$work/Model/Step.mutations"
  rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
  grep -q "^FAIL mutation 'insert duplicate example' did not reach a verdict:" "$work/result"
  grep -Fq 'cannot match this example to a single original check' "$work/result"
done

# A mutation that breaks only a witness is missed, and a public witness is no coverage target.
cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
def step (n : Nat) : Option Nat := if n < 3 then some (n + 1) else none
theorem bounded (n m : Nat) (h : step n = some m) : m ≤ 4 := by
  unfold step at h
  split at h <;> simp_all <;> omega
theorem bounded.witness : ∃ (n : Nat), ∃ (m : Nat), step n = some m := ⟨0, 1, rfl⟩
theorem witness (n : Nat) (h : n < 3) : n < 4 := by omega
end Step
EOF
printf 'mutation never step\n- if n < 3 then\n+ if n < 0 then\n' > "$work/Model/Step.mutations"
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean
bash "$scripts/lean-check.sh" "$work" | tee "$work/check"
grep -q '^WITNESS absent Step.witness: ' "$work/check"
rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q '^MISSED never step$' "$work/result"
if grep -q '^UNCOVERED theorem Step.bounded.witness$' "$work/result"; then
  echo 'FAIL a public witness counted as a coverage target'
  exit 1
fi
grep -q '^UNCOVERED theorem Step.witness$' "$work/result"

# A written name beginning with an underscore is part of the model, including a
# private definition and a public property. Compiler-generated recursors, matchers
# and macro implementations can gain or lose source ranges or numbers.
cat > "$work/Model/FreezeNames.lean" <<'EOF'
namespace FreezeNames
def _cap : Nat := 12
private def _privateCap : Nat := 7
def _proof_1 : Nat := 12
def _proof_2 : Nat := 0
def selected : Nat := _proof_1
def _step (n : Nat) : Nat := match n with
  | 0 => 1
  | k + 1 => k + 2
inductive _Color | red | green
inductive Order | first | second
macro "makeModelDef " n:ident : command => `(def hidden : Nat := 1
  def $n := hidden)
makeModelDef _fromMacro
def _aux_Model_FreezeNames__written : Nat := 5
theorem _property (n : Nat) (_h : n ≤ _cap) : n < _step n := by
  match n with
  | 0 => decide
  | k + 1 => simp [_step]
private theorem _property.witness : ∃ n, n ≤ _cap := ⟨0, by decide⟩
end FreezeNames
EOF
bash "$scripts/lean-check.sh" "$work" --freeze Model/FreezeNames.lean > /dev/null
cp "$work/Model/FreezeNames.lean" "$work/names.original"
cp "$work/Model/FreezeNames.statements" "$work/names.record"
python3 - "$work/names.record" "$work/Model/FreezeNames.statements" <<'PY'
import json
import sys
from pathlib import Path

record = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert record["format"] == 2
prefix = "FreezeNames."
expected = {
    "_cap", "_privateCap", "_proof_1", "_proof_2", "_step", "_Color", "_Color.red",
    "_Color.green", "_fromMacro", "_aux_Model_FreezeNames__written", "_property", "_property.witness",
}
names = {entry["name"].removeprefix(prefix) for entry in record["declarations"]}
assert {name for name in names if name.startswith("_")} == expected, names
# Give the same source a v1 record with the names the old audit would have emitted.
record["format"] = 1
record["declarations"] = [entry for entry in record["declarations"] if entry["name"].removeprefix(prefix) not in expected]
for entry in record["declarations"]:
    if entry["kind"] == "inductive":
        entry["valueHash"] = None
Path(sys.argv[2]).write_text(json.dumps(record), encoding="utf-8")
PY
rejected bash "$scripts/lean-check.sh" "$work" Model/FreezeNames.lean > "$work/check"
grep -Fqx 'FROZEN FreezeNames._cap: legacy record did not freeze this declaration; review the original model and run --freeze' "$work/check"
grep -Fqx 'FROZEN FreezeNames.Order: constructors were not recorded; review the original model and run --freeze' "$work/check"
cp "$work/names.record" "$work/Model/FreezeNames.statements"
sed '/^  match n with$/,/^  | k + 1 => simp \[_step\]$/c\
  cases n <;> simp [_step]
' "$work/names.original" > "$work/Model/FreezeNames.lean"
bash "$scripts/lean-check.sh" "$work" Model/FreezeNames.lean > "$work/check"
grep -Fqx 'WITNESS checked FreezeNames._property' "$work/check"
bash "$scripts/lean-check.sh" "$work" --freeze Model/FreezeNames.lean > /dev/null
cmp "$work/names.record" "$work/Model/FreezeNames.statements"
printf 'def FreezeNames._added : Nat := 1\n' >> "$work/Model/FreezeNames.lean"
bash "$scripts/lean-check.sh" "$work" Model/FreezeNames.lean > /dev/null
printf 'mutation step returns its input\n-   | k + 1 => k + 2\n+   | k + 1 => k + 1\n' > "$work/Model/FreezeNames.mutations"
python3 "$scripts/mutate.py" "$work/Model/FreezeNames.mutations" > "$work/result"
grep -Fqx 'DETECTED step returns its input: proof/check fails: theorem FreezeNames._property' "$work/result"

# Both domain sizes have a proof and a witness, but shrinking the frozen bound fails.
sed 's/def _cap : Nat := 12/def _cap : Nat := 0/' "$work/names.original" > "$work/Model/FreezeNames.lean"
rejected bash "$scripts/lean-check.sh" "$work" Model/FreezeNames.lean > "$work/check"
grep -Fqx 'FROZEN FreezeNames._cap: statement changed' "$work/check"
sed 's/def _privateCap : Nat := 7/def _privateCap : Nat := 0/' "$work/names.original" > "$work/Model/FreezeNames.lean"
rejected bash "$scripts/lean-check.sh" "$work" Model/FreezeNames.lean > "$work/check"
grep -Fqx 'FROZEN FreezeNames._privateCap: statement changed' "$work/check"
# A user definition with the suffix Lean gives its abstracted proofs keeps its own identity.
sed 's/def selected : Nat := _proof_1/def selected : Nat := _proof_2/' "$work/names.original" > "$work/Model/FreezeNames.lean"
rejected bash "$scripts/lean-check.sh" "$work" Model/FreezeNames.lean > "$work/check"
grep -Fqx 'FROZEN FreezeNames.selected: statement changed' "$work/check"
# The types of the inductive and its constructors stay the same if the constructor indices swap.
sed 's/inductive _Color | red | green/inductive _Color | green | red/' "$work/names.original" > "$work/Model/FreezeNames.lean"
rejected bash "$scripts/lean-check.sh" "$work" Model/FreezeNames.lean > "$work/check"
grep -Fqx 'FROZEN FreezeNames._Color: statement changed' "$work/check"
grep -Fqx '  constructor order or membership changed' "$work/check"

# Lean 4.20 numbers hygienic names and abstracted proofs across the whole module,
# so declarations added above frozen ones must leave their records alone, while an
# edit to a frozen body still fails. Deriving and an enumeration add hygienic names.
frozen_double() {
  {
    echo 'namespace Step'
    cat
    echo 'def double : Nat → Nat'
    echo '  | 0 => 0'
    echo "  | n + 1 => double n + $1"
    echo 'structure Pair where'
    echo '  a : Nat'
    echo 'deriving BEq, Repr'
    echo 'inductive Color | red | green'
    echo 'end Step'
  } > "$work/Model/Step.lean"
}
frozen_double 2 < /dev/null
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
above='def pick (n : Nat) : Nat := match n with | 0 => 1 | _ => 2
theorem pick_pos (n : Nat) : 0 < pick n := by unfold pick; split <;> decide'
frozen_double 2 <<< "$above"
bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check" || { cat "$work/check"; echo 'FAIL declarations added above a frozen definition changed its record'; exit 1; }
frozen_double 3 <<< "$above"
rejected bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check"
grep -q '^  definition value changed$' "$work/check"

# A constant that a macro defines has a hygienic name and no record of its own, so a frozen
# definition that uses it records the constant's content as well: here a helper with a proof,
# whose abstracted proof Lean 4.20 numbers module-wide, and a partial helper, whose body sits
# in its _unsafe_rec auxiliary.
frozen_helper() {
  {
    echo 'namespace Step'
    echo 'macro "defWithHelper " n:ident " := " v:term ", " w:term : command =>'
    # shellcheck disable=SC2016 # Lean text, not shell expansions.
    echo '  `(def helper : {k : Nat // 0 < k} := ⟨$v, by decide⟩'
    # shellcheck disable=SC2016
    echo '    partial def spin (k : Nat) : Nat := if k = 0 then $w else spin (k - 1)'
    # shellcheck disable=SC2016
    echo '    def $n (k : Nat) : Nat := helper.val + spin k)'
    cat
    echo "defWithHelper f := 1, $1"
    echo 'end Step'
  } > "$work/Model/Step.lean"
}
frozen_helper 1 < /dev/null
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
frozen_helper 1 <<< 'def proved : {k : Nat // 0 < k} := ⟨2, by decide⟩
defWithHelper g := 5, 6'
bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check" || { cat "$work/check"; echo 'FAIL a declaration added above changed the record of a definition that uses a hygienic constant'; exit 1; }
frozen_helper 2 < /dev/null
rejected bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check"
grep -q '^FROZEN Step.f: statement changed$' "$work/check"

# Lean shares one match helper among the matches of the same shape in a module, and a pattern
# lambda and a recursive definition elaborate through one, so a match added above a frozen
# definition must leave its record alone, while an edit to the frozen definition's own match
# still fails. Lean 4.20 also names a recursive definition's binders after the shared helper.
frozen_match() {
  {
    echo 'namespace Step'
    cat
    echo "def pick (n : Nat) : Nat := match n with | 0 => 1 | _ => $1"
    echo 'def swap : Nat × Nat → Nat × Nat := fun (a, b) => (b, a)'
    echo 'def count : Nat → Nat'
    echo '  | 0 => 0'
    echo '  | k + 1 => count k'
    echo 'end Step'
  } > "$work/Model/Step.lean"
}
frozen_match 2 < /dev/null
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
frozen_match 2 <<< 'def other (n : Nat) : Nat := match n with | 0 => 3 | _ => 4
def first : Nat × Nat → Nat := fun (a, _) => a
def down : Nat → Nat
  | 0 => 0
  | m + 1 => down m'
bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check" || { cat "$work/check"; echo 'FAIL a match of the same shape added above changed a frozen record'; exit 1; }
frozen_match 3 < /dev/null
rejected bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check"
grep -q '^FROZEN Step.pick: statement changed$' "$work/check"

# A record also keeps which match helper sits at each place: in a theorem's statement, in a definition's
# value, and in a hygienic constant that a frozen definition uses. Here a notation's match and the first
# match share one helper; the edit gives the notation the second match's helper, and every proof still holds.
frozen_places() {
  cat > "$work/Model/Step.lean" <<EOF
namespace Step
local notation "M3" => (match 3 with | 0 => 1 | $1)
theorem t : (match 3 with | 0 => 1 | k + 1 => k) = 2 ∧ (match 3 with | 0 => 1 | k => k) = 3 ∧ M3 = M3 := by
  decide
def v : Nat × Nat × Nat := ((match 3 with | 0 => 1 | k + 1 => k), (match 3 with | 0 => 1 | k => k), M3)
macro "defTriple " n:ident " := " w:term : command =>
  \`(def helper : Nat × Nat × Nat := ((match 3 with | 0 => 1 | k + 1 => k), (match 3 with | 0 => 1 | k => k), \$w)
    def \$n : Nat × Nat × Nat := helper)
defTriple f := M3
end Step
EOF
}
frozen_places 'k + 1 => k'
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
frozen_places 'k => k'
rejected bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check"
grep -q '^FROZEN Step.t: statement changed$' "$work/check"
grep -q '^FROZEN Step.v: statement changed$' "$work/check"
grep -q '^FROZEN Step.f: statement changed$' "$work/check"

# A record also keeps which of two constants it shows alike sits at each place: two macro-made `a`s, whose
# names differ only in their macro scopes, in r, and a macro-made `a` and the user's own `a` in s. The edit
# swaps one for the other in both. A declaration added above, which renumbers the scopes, changes neither record.
frozen_same() {
  cat > "$work/Model/Step.lean" <<EOF
namespace Step
macro "inner " n:ident x:ident : command => \`(def a : Nat := 2
  def \$n : Nat := \$x + a + $1)
macro "outer " n:ident : command => \`(def a : Nat := 1
  inner \$n a)
$(cat)
outer r
def a : Nat := 1
inner s a
end Step
EOF
}
# shellcheck disable=SC2016 # Lean text, not shell expansions.
frozen_same '$x' < /dev/null
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
# shellcheck disable=SC2016
frozen_same '$x' <<< 'outer q'
bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check" || { cat "$work/check"; echo 'FAIL a declaration added above changed the record of a definition that uses two constants shown alike'; exit 1; }
frozen_same a < /dev/null
rejected bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check"
grep -q '^FROZEN Step.r: statement changed$' "$work/check"
grep -q '^FROZEN Step.s: statement changed$' "$work/check"

# It keeps which of two universe parameters it shows alike sits at each place too: a macro-made `u` and the
# user's own `u`. The edit swaps them in f's type, so f.{0, 1} takes other arguments. A declaration added
# above, which renumbers the scopes, changes no record.
frozen_levels() {
  cat > "$work/Model/Step.lean" <<EOF
namespace Step
macro "mk " n:ident v:ident : command => \`(def \$n.{\$v, u} (α : Sort $1) (β : Sort ($2 + 1)) : Type (max \$v u) := PProd (PLift α) β)
$(cat)
mk f u
end Step
EOF
}
# shellcheck disable=SC2016 # Lean text, not shell expansions.
frozen_levels '$v' u < /dev/null
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
# shellcheck disable=SC2016
frozen_levels '$v' u <<< 'def above : Nat := 1'
bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check" || { cat "$work/check"; echo 'FAIL a declaration added above changed the record of a definition with two universe parameters shown alike'; exit 1; }
# shellcheck disable=SC2016
frozen_levels u '$v' < /dev/null
rejected bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check"
grep -q '^FROZEN Step.f: statement changed$' "$work/check"
# The same holds inside a hygienic constant that the record carries, here a macro-made aux that g uses.
frozen_carried() {
  cat > "$work/Model/Step.lean" <<EOF
namespace Step
macro "mk " n:ident v:ident : command => \`(def aux.{\$v, u} : Type (max \$v u) := ULift.{$1} PUnit.{$2+1}
  def \$n.{a, b} : Type (max a b) := aux.{a, b})
mk g u
end Step
EOF
}
# shellcheck disable=SC2016 # Lean text, not shell expansions.
frozen_carried u '$v'
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
# shellcheck disable=SC2016
frozen_carried '$v' u
rejected bash "$scripts/lean-check.sh" "$work" Model/Step.lean > "$work/check"
grep -q '^FROZEN Step.g: statement changed$' "$work/check"

# The mutation runner and the frozen record share one notion of a statement. A theorem that states a
# match of the same shape as a definition's shares that definition's match helper, and a mutation that
# changes the definition's match gives the theorem a helper of its own. The theorem's statement is
# unchanged, so its failing proof detects the mutation.
cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
def f (n : Nat) : Nat :=
  match n with
  | 0 => 1
  | k + 1 => k
theorem t (n : Nat) : (match n with | 0 => 1 | k + 1 => k) = f n := by
  cases n <;> rfl
end Step
EOF
printf 'mutation f gains an arm\n-   | k + 1 => k\n+   | 1 => 0\n+   | k + 2 => k + 1\n' > "$work/Model/Step.mutations"
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result" || { cat "$work/result"; echo 'FAIL a shared match helper made an unchanged theorem statement read as changed'; exit 1; }
grep -q '^DETECTED f gains an arm: proof/check fails: theorem Step.t$' "$work/result"

# The same notion keeps which match helper sits at each place in a statement. Here a notation's match
# and the theorem's first match share one helper; the mutation gives the notation the helper of the
# second match, which makes the statement false. Its failing proof shows nothing, so it gets no verdict.
cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
local notation "M3" => (match 3 with | 0 => 1 | k + 1 => k)
theorem t : (match 3 with | 0 => 1 | k + 1 => k) = 2 ∧ (match 3 with | 0 => 1 | k => k) = 3 ∧ M3 = 2 := by
  decide
end Step
EOF
printf 'mutation M3 matches every k\n- local notation "M3" => (match 3 with | 0 => 1 | k + 1 => k)\n+ local notation "M3" => (match 3 with | 0 => 1 | k => k)\n' > "$work/Model/Step.mutations"
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q '^theorem Step.t: the mutation changes its statement' "$work/result"

# It also keeps which of two macro-made `a`s sits at each place in a statement. The mutation swaps one
# for the other, which makes the statement false, so its failing proof gets no verdict.
cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
macro "inner " n:ident x:ident : command => `(def a : Nat := 2
  theorem $n : $x + a + $x = 4 := rfl)
macro "outer " n:ident : command => `(def a : Nat := 1
  inner $n a)
outer t
end Step
EOF
# shellcheck disable=SC2016 # Lean text, not shell expansions.
printf 'mutation swap the last a\n-   theorem $n : $x + a + $x = 4 := rfl)\n+   theorem $n : $x + a + a = 4 := rfl)\n' > "$work/Model/Step.mutations"
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
cat "$work/result"
grep -q '^theorem Step.t: the mutation changes its statement' "$work/result"
# Deleting or weakening a helper lemma changes no definition, so the property whose proof then fails is not covered.
cat > "$work/Model/Step.lean" <<'EOF'
namespace Step
def step (n : Nat) : Nat := n + 1
private theorem helper (n : Nat) : step n = n + 1 := rfl
theorem property : step 3 = 4 := helper 3
end Step
EOF
bash "$scripts/lean-check.sh" "$work" --freeze Model/Step.lean > /dev/null
helper='private theorem helper (n : Nat) : step n = n + 1 := rfl'
for replacement in '' '+ private theorem helper (n : Nat) : n <= step n := Nat.le_succ n'; do
  printf 'mutation edit the helper\n- %s\n%s\n' "$helper" "$replacement" > "$work/Model/Step.mutations"
  rejected python3 "$scripts/mutate.py" "$work/Model/Step.mutations" > "$work/result"
  grep -q '^theorem Step.property: the mutation edits theorem Step.helper' "$work/result" || { cat "$work/result"; exit 1; }
done

# Axioms fail check and freeze even when only an example uses them or no other declaration exists.
cat > "$work/Model/Assumed.lean" <<'EOF'
namespace Assumed
def step (n : Nat) : Nat := n + 1
axiom trust_me : step 0 = 5
example : step 0 = 5 := trust_me
end Assumed
EOF
cat > "$work/Model/Axioms.lean" <<'EOF'
namespace Axioms
axiom _unused : False
private axiom hidden : False
end Axioms
EOF
for freeze in '' --freeze; do
  rejected bash "$scripts/lean-check.sh" "$work" ${freeze:+"$freeze"} Model/Assumed.lean > "$work/result"
  cat "$work/result"
  grep -Fqx "AXIOMS 'Assumed.trust_me' is a declared axiom" "$work/result"
  rejected bash "$scripts/lean-check.sh" "$work" ${freeze:+"$freeze"} Model/Axioms.lean > "$work/result"
  cat "$work/result"
  grep -q '^FAIL .*: 0 unfinished proofs (sorry), 2 declarations on an added axiom, lake exit 0$' "$work/result"
  grep -Fqx "AXIOMS 'Axioms._unused' is a declared axiom" "$work/result"
  grep -Fqx "AXIOMS 'Axioms.hidden' is a declared axiom" "$work/result"
done
[ ! -e "$work/Model/Assumed.statements" ]
[ ! -e "$work/Model/Axioms.statements" ]

# An unsafe cast can make a value that no proof covers, such as a Fin 3 out of 5, so it fails too.
cat > "$work/Model/Casts.lean" <<'EOF'
namespace Casts
unsafe def five : Fin 3 := unsafeCast (5 : Nat)
unsafe def claim : 1 = 2 := lcProof
unsafe def misnamed : TypeName Nat := .mk _ ``String
unsafe def shared : TypeName PUnit.{1} := .mk _ ``PUnit
-- The kernel takes the address for 0, and the code that runs does not.
unsafe def computed : TypeName Nat := .mk _ (withPtrAddr () (if · == 0 then ``Nat else ``String) lcProof)
axiom size : Nat
structure Sized where value : Fin size
unsafe def sized : TypeName Sized := .mk _ ``Sized
end Casts
EOF
rejected bash "$scripts/lean-check.sh" "$work" Model/Casts.lean > "$work/result"
cat "$work/result"
grep -Fqx "AXIOMS 'Casts.sized' depends on axioms: #[Casts.size]" "$work/result"
for name in five claim misnamed shared computed; do
  grep -Fqx "AXIOMS 'Casts.$name' depends on axioms: #[lcProof]" "$work/result"
done

# A definition for which Lean runs other code than its proofs cover fails check and freeze, with that code named.
cat > "$work/Model/Replaced.lean" <<'EOF'
import Lean
open Lean Elab Command
namespace Replaced
def shipped (n : Nat) : Nat := n + 1
@[implemented_by shipped] def take (n : Nat) : Nat := n
theorem take_le (n : Nat) : take n ≤ n := Nat.le_refl n
private def later.fast (n : Nat) : Nat := n + 2
private def later (n : Nat) : Nat := n
attribute [implemented_by later.fast] later
@[implemented_by List.reverse] def same {α : Type u} (as : List α) : List α := as
@[implemented_by shipped] def _countdown : Nat → Nat
  | 0 => 0
  | n + 1 => _countdown n
@[extern "model_next"] def next (n : Nat) : Nat := n
@[extern c inline "#1 + 1"] def inlined (n : Nat) : Nat := n
def start : IO Nat := pure 9
@[init start] def limit : Nat := 1
inductive Crate
  | empty
  | full (n : Nat)
with
  @[computed_field] size : Crate → Nat
    | .empty => 0
    | .full n => n
-- Lean makes no replacement for a type without computed fields, also when its name is inside that of a type with some.
structure Crate.Box where n : Nat
-- A command makes these, so like Lean's own replacements they have no source range. Three also end like those.
run_cmd
  let more : Expr := .app (.const ``Nat.succ []) (.bvar 0)
  for (name, given, type, value) in [(`Replaced.made.fast, ``Nat, ``Nat, more), (`Replaced.made.ctorIdx._impl, ``Nat, ``Nat, more),
      (`Replaced.size._override, ``Crate, ``Nat, mkRawNatLit 9),
      (`Replaced.Crate.Box.mk._override, ``Nat, ``Crate.Box, .app (.const ``Crate.Box.mk []) more)] do
    liftCoreM <| addAndCompile <| .defnDecl {
      name, levelParams := [], hints := .opaque, safety := .safe
      type := .forallE `n (.const given []) (.const type []) .default
      value := .lam `n (.const given []) value .default }
@[implemented_by made.fast] def made (n : Nat) : Nat := n
@[implemented_by made.ctorIdx._impl] def made.ctorIdx (n : Nat) : Nat := n
-- Lean puts a computed field inside its type, so this one is not Lean's, although it has the same mark.
def size (_ : Crate) : Nat := 1
run_cmd liftCoreM <| withOptions (·.setBool `elaboratingComputedFields true) do
  Attribute.add ``size `computed_field (← `(attr| computed_field)) .global
attribute [implemented_by size._override] size
attribute [implemented_by Crate.Box.mk._override] Crate.Box.mk
end Replaced
EOF
# So does a file that imports it: its #guard runs that code, and leaves no declaration to show it.
printf 'import Model.Replaced\n#guard Replaced.take 1 = 2\ntheorem imports : Replaced.take 1 = 1 := rfl\n' > "$work/Model/Importer.lean"
for arguments in Model/Replaced.lean '--freeze Model/Replaced.lean' Model/Importer.lean; do
  # shellcheck disable=SC2086 # Two of the entries are an option and a file.
  rejected bash "$scripts/lean-check.sh" "$work" $arguments > "$work/result"
  cat "$work/result"
  grep -q '^FAIL .*, 0 declarations on an added axiom, 11 definitions that run other code, lake exit 0$' "$work/result"
  for line in "'Replaced.take' runs Replaced.shipped (implemented_by)" "'Replaced.later' runs Replaced.later.fast (implemented_by)" \
    "'Replaced.same' runs List.reverse (implemented_by)" "'Replaced._countdown' runs Replaced.shipped (implemented_by)" \
    "'Replaced.next' runs model_next (extern)" "'Replaced.inlined' runs C code (extern)" "'Replaced.limit' runs Replaced.start (init)" \
    "'Replaced.made' runs Replaced.made.fast (implemented_by)" "'Replaced.made.ctorIdx' runs Replaced.made.ctorIdx._impl (implemented_by)" \
    "'Replaced.size' runs Replaced.size._override (implemented_by)" \
    "'Replaced.Crate.Box.mk' runs Replaced.Crate.Box.mk._override (implemented_by)"; do
    grep -Fqx "REPLACED $line" "$work/result"
  done
done
[ ! -e "$work/Model/Replaced.statements" ]
# The code that Lean itself makes for a definition passes, as do an opaque constant, whose value no proof can use,
# and a replacement that a @[csimp] theorem proves equal.
cat > "$work/Model/Compiled.lean" <<'EOF'
import Lean
namespace Compiled
def factorial : Nat → Nat
  | 0 => 1
  | n + 1 => (n + 1) * factorial n
def halvings (n : Nat) : Nat := if h : n < 2 then 0 else 1 + halvings (n / 2)
termination_by n
decreasing_by omega
mutual
def isEven : Nat → Bool
  | 0 => true
  | n + 1 => isOdd n
def isOdd : Nat → Bool
  | 0 => false
  | n + 1 => isEven n
end
partial def collatz (n : Nat) : Nat := if n ≤ 1 then 0 else 1 + collatz (if n % 2 = 0 then n / 2 else 3 * n + 1)
def search (n : Nat) : Option Nat := if n = 0 then some 0 else search (n - 1)
partial_fixpoint
inductive Color | red | green
  deriving Repr, BEq, DecidableEq, Ord, Hashable, Inhabited, TypeName
private structure Hidden where n : Nat
  deriving TypeName
inductive Tree (α : Type)
  | leaf
  | node (left : Tree α) (value : α) (right : Tree α)
  deriving Repr, BEq, DecidableEq, Ord, Hashable, Inhabited
inductive Term
  | var (i : Nat)
  | app (f a : Term)
with
  @[computed_field] size : Term → Nat
    | .var _ => 1
    | .app f a => f.size + a.size + 1
-- The names of a constructor and a computed field can have dots of their own.
inductive Dotted
  | lit.nat (n : Nat)
  | neg (e : Dotted)
with
  @[computed_field] stats.size : Dotted → Nat
    | Dotted.lit.nat _ => 1
    | Dotted.neg e => Dotted.stats.size e + 1
#guard Dotted.stats.size (.neg (Dotted.lit.nat 3)) = 2
def twice (n : Nat) : Nat := n + n
def shifted (n : Nat) : Nat := 2 * n
@[csimp] theorem twice_eq : @twice = @shifted := by funext n; simp only [twice, shifted]; omega
@[extern "model_clock"] opaque clock : Unit → Nat
@[implemented_by shifted] opaque unknown : Nat → Nat
initialize counter : IO.Ref Nat ← IO.mkRef 0
@[export model_step] def step (n : Nat) : Nat := n + 1
#guard factorial 4 = 24 && halvings 8 = 3 && isEven 4 && collatz 6 = 8 && search 3 = some 0
#guard (Term.app (.var 0) (.var 1)).size = 3 && compare Color.red Color.green = .lt && twice 4 = 8
-- A computed field can take the name ctorIdx when Lean makes no function of that name. Lean 4.20 never makes one, and
-- has no such option for set_option to find.
run_cmd Lean.Elab.Command.modifyScope fun scope => { scope with opts := scope.opts.set `genCtorIdx false }
inductive Numbered
  | none
  | some (n : Nat)
with
  @[computed_field] ctorIdx : Numbered → Nat
    | .none => 1
    | .some n => n + 2
#guard Numbered.none.ctorIdx = 1 && (Numbered.some 1).ctorIdx = 3
end Compiled
EOF
bash "$scripts/lean-check.sh" "$work" Model/Compiled.lean

# The selected file can import unused axioms and use Lean's standard axioms.
cat > "$work/Model/Selected.lean" <<'EOF'
import Model.Axioms
theorem same (p q : Prop) (h : p ↔ q) : p = q := propext h
EOF
bash "$scripts/lean-check.sh" "$work" Model/Selected.lean
printf 'theorem usesAxiom : False := Axioms._unused\n' >> "$work/Model/Selected.lean"
rejected bash "$scripts/lean-check.sh" "$work" Model/Selected.lean > "$work/result"
cat "$work/result"
grep -Fqx "AXIOMS 'usesAxiom' depends on axioms: #[Axioms._unused]" "$work/result"

bash "$ROOT/tests/lean-refutation.sh" "$@"
if [ "$#" -eq 0 ]; then
  python3 -I "$ROOT/tests/lean-step-pair.py"
fi
echo 'ok: declaration audit, qualified coverage and proof-sensitivity reporting checked with real Lean'
