-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
/-!
This model checks the counters of a bounded queue with ordered output.
`next` counts claimed items, `consumed` counts consumed items, and at most
`w` items may be in flight. To adapt it:

1. Replace this description with the source files and line ranges the model
   follows, the functions it covers, the commit they were read at as
   `Source read at <commit>`, and each assumption it makes.
2. Transcribe the state and steps from the code with the same arithmetic.
3. Replace the Approximations section's note and entries with an entry for
   each construct you transcribe: how closely it follows the code, and the
   source line.
4. State the invariant as a `Prop` with a `Decidable` instance.
5. Run `#eval badPairs` to find states where a step violates the invariant
   within the chosen bound, and keep the `#guard` that fails the build on one.
6. Prove when each step succeeds, what it returns, and that it preserves the
   invariant for every size.
7. For each theorem with hypotheses, prove `<theorem>.witness` on concrete
   values that satisfy all of them at once. `lean-check.sh` prints the
   statement it expects and checks the one it finds.

Name any unfinished proof that uses `sorry`. `lean-check.sh` fails on it, on
any declaration that rests on a declared axiom, and on a `.lean` file that no
library in the lakefile owns.

Each model is one file under `Model/` in a namespace named after it, so the
models of a repository share one Lake project and their names do not clash.
`BoundedQueue.mutations` lists the bugs this model must detect.

## Approximations

These entries describe a hypothetical `queue.c` with 16-bit unsigned
counters. `lean-check.sh` checks their form and that each names a
declaration of this model.

- over `State` queue.c:4-7: the two counters of `struct queue` as `Nat`,
  which also holds values above 65535 that the code's counters cannot.
- exact `init` queue.c:10-13: both counters start at zero.
- divergent `claim` queue.c:16-21: the guard and the increment follow the
  code while `next` is below 65535. There the code's increment wraps to 0
  and the model's goes on to 65536, so no proof or counter-example covers
  a trace through a claim at 65535, and the invariant theorems say nothing
  about the code after one. Counters of the code's width, `UInt16`, would
  show the wrap instead.
- exact `consume` queue.c:24-29: the guard keeps `consumed` below `next`,
  so on every state the code's counters can hold the increment stays below
  65536 and nothing wraps.
-/

namespace BoundedQueue

structure State where
  next : Nat
  consumed : Nat
deriving Repr, DecidableEq

def Invariant (w : Nat) (s : State) : Prop := s.consumed ≤ s.next ∧ s.next ≤ s.consumed + w

instance (w : Nat) (s : State) : Decidable (Invariant w s) := by unfold Invariant; infer_instance

/-- The state before any item is claimed. -/
def init : State := ⟨0, 0⟩

/-- Return the next state, or `none` when the guard fails. -/
def claim (w : Nat) (s : State) : Option State :=
  if s.next < s.consumed + w then some { s with next := s.next + 1 } else none

def consume (s : State) : Option State :=
  if s.consumed < s.next then some { s with consumed := s.consumed + 1 } else none

/-- Find counter-examples where one step breaks the invariant. Both counters
in the initial state are at most `n`; results contain `(before, after)` pairs. -/
def badPairs (w n : Nat) : List (State × State) :=
  (List.range (n + 1)).flatMap fun a =>
    (List.range (n + 1)).flatMap fun b =>
      let s : State := ⟨a, b⟩
      if Invariant w s then
        [claim w s, consume s].filterMap fun t =>
          match t with
          | some t' => if Invariant w t' then none else some (s, t')
          | none => none
      else []

-- `#eval badPairs 2 6` prints the counter-examples; `#guard` fails the build while any exist.
#eval badPairs 2 6   -- []
#guard (badPairs 2 6).isEmpty

def reachable (w : Nat) : Nat → List State
  | 0 => [init]
  | steps + 1 =>
    let states := reachable w steps
    states ++ states.flatMap fun s => [claim w s, consume s].filterMap id

#guard (reachable 2 6).any fun s => s.next == s.consumed + 2

theorem invariant_init (w : Nat) : Invariant w init := by
  simp [Invariant, init]

theorem claim_returns_some_iff (w : Nat) (s t : State) :
    claim w s = some t ↔ s.next < s.consumed + w ∧ t = ⟨s.next + 1, s.consumed⟩ := by
  by_cases enabled : s.next < s.consumed + w <;> simp [claim, enabled, eq_comm]

theorem consume_returns_some_iff (s t : State) :
    consume s = some t ↔ s.consumed < s.next ∧ t = ⟨s.next, s.consumed + 1⟩ := by
  by_cases enabled : s.consumed < s.next <;> simp [consume, enabled, eq_comm]

theorem claim_keeps_invariant (w : Nat) (s t : State) (hs : Invariant w s) (h : claim w s = some t) :
    Invariant w t := by
  unfold claim at h
  split at h
  · cases h
    simp only [Invariant] at *
    omega
  · cases h

private theorem claim_keeps_invariant.witness : ∃ w s t, Invariant w s ∧ claim w s = some t :=
  ⟨1, ⟨0, 0⟩, ⟨1, 0⟩, by decide, by decide⟩

theorem consume_keeps_invariant (w : Nat) (s t : State) (hs : Invariant w s) (h : consume s = some t) :
    Invariant w t := by
  unfold consume at h
  split at h
  · cases h
    simp only [Invariant] at *
    omega
  · cases h

private theorem consume_keeps_invariant.witness : ∃ w s t, Invariant w s ∧ consume s = some t :=
  ⟨1, ⟨1, 0⟩, ⟨1, 1⟩, by decide, by decide⟩

def vectors : List (Nat × State) :=
  [(0, ⟨0, 0⟩), (1, ⟨0, 0⟩), (1, ⟨1, 0⟩), (1, ⟨1, 1⟩),
   (4, ⟨0, 0⟩), (4, ⟨3, 0⟩), (4, ⟨4, 0⟩), (4, ⟨5, 1⟩), (4, ⟨5, 5⟩)]

/-- Return output `i` of SplitMix64 from seed 0, so every build draws the same inputs. -/
def splitMix (i : Nat) : UInt64 :=
  let z := (i.toUInt64 + 1) * 0x9E3779B97F4A7C15
  let z := (z ^^^ (z >>> 30)) * 0xBF58476D1CE4E5B9
  let z := (z ^^^ (z >>> 27)) * 0x94D049BB133111EB
  z ^^^ (z >>> 31)

/-- Return a number below `2 ^ bits` from outputs `i` and `i + 1`: a bit length from 0 to `bits`, then a value
of that length, so that small, middle and full-width values all occur. One draw in eight takes the largest value
of its length, so each width's top value, such as 65535 for `u16`, occurs too. -/
def draw (bits i : Nat) : Nat :=
  let a := (splitMix i).toNat
  let length := a % (bits + 1)
  if a / (bits + 1) % 8 = 0 then 2 ^ length - 1 else (splitMix (i + 1)).toNat % 2 ^ length

/-- Inputs drawn over the full width of the code's types, assumed `u16` here. Restrict a draw only by a
precondition the code itself checks, not by the model's invariant, which the comparison tests. -/
def generated : List (Nat × State) :=
  (List.range 1000).map fun k => (draw 16 (6 * k), ⟨draw 16 (6 * k + 2), draw 16 (6 * k + 4)⟩)

/-- Print each input and the model's output of each step on one line. -/
def printVectors (inputs : List (Nat × State)) : IO Unit := do
  for (w, s) in inputs do
    let output := fun (t : Option State) => match t with
      | none => "none"
      | some t => s!"some({t.next},{t.consumed})"
    IO.println s!"VECTOR w={w} input={s.next},{s.consumed} claim={output (claim w s)} consume={output (consume s)}"

-- The generated vectors are only counted here; the Lean brief prints them to a file.
#eval do
  IO.println s!"VECTORS {vectors.length} hand-picked, {generated.length} generated"
  printVectors vectors

end BoundedQueue
