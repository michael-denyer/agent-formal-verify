-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
import Lean

namespace VerifierDecisions

inductive Stage where
  | pass | fail | unavailable | notRequired | notChecked
  deriving DecidableEq

inductive Completion where
  | complete | incomplete | unavailable
  deriving DecidableEq

def decideCompletion (stages : List Stage) : Completion :=
  if stages = [] ∨ .fail ∈ stages ∨ .notChecked ∈ stages then .incomplete
  else if .unavailable ∈ stages then .unavailable
  else .complete

-- Stages explicitly marked notRequired have no evidence obligation.
theorem complete_has_evidence {stages : List Stage} (complete : decideCompletion stages = .complete)
    {stage : Stage} (present : stage ∈ stages) (required : stage ≠ .notRequired) :
    stage = .pass := by
  unfold decideCompletion at complete
  split at complete
  · contradiction
  · rename_i noBlocker
    split at complete
    · contradiction
    · rename_i available
      cases stage <;> simp_all

-- A missing, failed or unavailable check prevents success wherever it appears.
theorem downgrade_pass_blocks (before after : List Stage) (replacement : Stage)
    (downgrade : replacement ≠ .pass ∧ replacement ≠ .notRequired) :
    decideCompletion (before ++ replacement :: after) ≠ .complete := by
  intro complete
  have present : replacement ∈ before ++ replacement :: after := by simp
  exact downgrade.1 (complete_has_evidence complete present downgrade.2)

def midpoint (possible rejected : Nat) : Nat := (possible + rejected) / 2

def splitBounds (possible rejected : Nat) (witness : Bool) : Nat × Nat :=
  let probe := midpoint possible rejected
  if witness then (probe, rejected) else (possible, probe)

def Brackets (bounds : Nat × Nat) (firstBad : Nat) : Prop :=
  bounds.1 < firstBad ∧ firstBad ≤ bounds.2

theorem initial_bracket {count firstBad : Nat} (positive : 0 < firstBad)
    (rejected : firstBad ≤ count) : Brackets (0, count) firstBad :=
  ⟨positive, rejected⟩

theorem adjacent_bracket_exact {possible firstBad : Nat}
    (brackets : Brackets (possible, possible + 1) firstBad) : firstBad = possible + 1 := by
  simp only [Brackets] at brackets
  omega

theorem split_preserves_bracket {possible rejected firstBad : Nat} (witness : Bool)
    (brackets : Brackets (possible, rejected) firstBad)
    (truthful : witness = true ↔ midpoint possible rejected < firstBad) :
    Brackets (splitBounds possible rejected witness) firstBad := by
  cases witness <;> simp_all [Brackets, splitBounds] <;> omega

theorem split_strictly_shrinks {possible rejected : Nat} (room : possible + 1 < rejected)
    (witness : Bool) :
    let bounds := splitBounds possible rejected witness
    bounds.2 - bounds.1 < rejected - possible := by
  cases witness <;> simp [splitBounds, midpoint] <;> omega

-- Also reject a proof completed by an explicit application of an extra axiom.
open Lean in
run_cmd do
  let standard := [``propext, ``Classical.choice, ``Quot.sound]
  for name in [``complete_has_evidence, ``downgrade_pass_blocks,
      ``initial_bracket, ``adjacent_bracket_exact, ``split_preserves_bracket, ``split_strictly_shrinks] do
    let extra := (← collectAxioms name).filter (!standard.contains ·)
    unless extra.isEmpty do
      throwError "{name} depends on extra axioms: {extra}"

def Stage.label : Stage → String
  | .pass => "pass"
  | .fail => "fail"
  | .unavailable => "unavailable"
  | .notRequired => "not_required"
  | .notChecked => "not_checked"

def Completion.label : Completion → String
  | .complete => "complete"
  | .incomplete => "incomplete"
  | .unavailable => "unavailable"

def stageLists : Nat → List (List Stage)
  | 0 => [[]]
  | n + 1 => [Stage.pass, .fail, .unavailable, .notRequired, .notChecked].flatMap
    fun stage => (stageLists n).map (stage :: ·)

-- Print both possible updates for every interval reachable in the test budget.
def printSplits (possible rejected : Nat) : Nat → IO Unit
  | 0 => pure ()
  | fuel + 1 => do
    if possible + 1 < rejected then
      let probe := midpoint possible rejected
      let (foundLo, foundHi) := splitBounds possible rejected true
      let (missLo, missHi) := splitBounds possible rejected false
      IO.println s!"prefix {possible} {rejected} {probe} {foundLo} {foundHi} {missLo} {missHi}"
      printSplits foundLo foundHi fuel
      printSplits missLo missHi fuel

end VerifierDecisions

open VerifierDecisions in
def main : IO Unit := do
  for size in [0:7] do
    for stages in stageLists size do
      IO.println <| String.intercalate " " <| "completion" ::
        (decideCompletion stages).label :: stages.map Stage.label
  let lengths := (List.range 64).map (· + 1) ++ [255, 256, 257, 1000]
  for length in lengths do
    printSplits 0 length 8
