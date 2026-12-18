-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only

namespace Gauge

structure State where
  next : Nat
  consumed : Nat
deriving DecidableEq

def within (limit : Nat) (state : State) : Prop :=
  state.consumed ≤ state.next ∧ state.next ≤ state.consumed + limit

instance (limit : Nat) (state : State) : Decidable (within limit state) := by
  unfold within
  infer_instance

def advance (limit : Nat) (state : State) : Option State :=
  if state.next < state.consumed + limit then
    some { state with next := state.next + 1 }
  else none

theorem advance_keeps_limit (limit : Nat) (before after : State)
    (inside : within limit before) (advances : advance limit before = some after) :
    within limit after := by
  unfold advance at advances
  split at advances
  · cases advances
    simp only [within] at *
    omega
  · cases advances

private theorem advance_keeps_limit.witness :
    ∃ limit before after, within limit before ∧ advance limit before = some after :=
  ⟨2, ⟨0, 0⟩, ⟨1, 0⟩, by decide, by decide⟩

end Gauge
