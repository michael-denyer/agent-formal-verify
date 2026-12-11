-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
/-!
A transcription of `in_flight` in `tests/fixtures/in-flight/in_flight.py` that reads its `u16` counters as
`Nat`. `next - consumed` then stops at 0 where the code wraps, so the two differ on every input with
`consumed > next`, and `inFlight_le` holds for the model but not for the code. The hand-picked vectors assume
`consumed ≤ next`, as the transcription does, and all agree. The generated ones are drawn as the Lean template
draws them and find the mismatch. `tests/models.sh` checks both.
-/

namespace InFlight

/-- `in_flight.py:6`, with the counters as `Nat`. -/
def inFlight (next consumed : Nat) : Nat := next - consumed

theorem inFlight_le (next consumed : Nat) : inFlight next consumed ≤ next := Nat.sub_le next consumed

def vectors : List (Nat × Nat) :=
  [(0, 0), (1, 0), (1, 1), (65535, 0), (65535, 65534), (65535, 65535), (40000, 39990)]

/-- Return output `i` of SplitMix64 from seed 0, so every build draws the same inputs. -/
def splitMix (i : Nat) : UInt64 :=
  let z := (i.toUInt64 + 1) * 0x9E3779B97F4A7C15
  let z := (z ^^^ (z >>> 30)) * 0xBF58476D1CE4E5B9
  let z := (z ^^^ (z >>> 27)) * 0x94D049BB133111EB
  z ^^^ (z >>> 31)

/-- Return a number below `2 ^ bits` from outputs `i` and `i + 1`: a bit length from 0 to `bits`, then a value
of that length, or in one draw of eight the largest value of that length. -/
def draw (bits i : Nat) : Nat :=
  let a := (splitMix i).toNat
  let length := a % (bits + 1)
  if a / (bits + 1) % 8 = 0 then 2 ^ length - 1 else (splitMix (i + 1)).toNat % 2 ^ length

/-- Both counters drawn over the full width of `u16`. -/
def generated : List (Nat × Nat) :=
  (List.range 1000).map fun k => (draw 16 (4 * k), draw 16 (4 * k + 2))

def printVectors (inputs : List (Nat × Nat)) : IO Unit := do
  for (next, consumed) in inputs do
    IO.println s!"VECTOR next={next} consumed={consumed} inFlight={inFlight next consumed}"

#eval do
  IO.println s!"VECTORS {vectors.length} hand-picked, {generated.length} generated"
  printVectors vectors

end InFlight
