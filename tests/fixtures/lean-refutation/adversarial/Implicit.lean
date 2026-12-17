-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
namespace Diff
class Config where
  delta : Nat
instance : Config := ⟨0⟩
def step [cfg : Config] (n : Nat) : Nat := n + 1 + cfg.delta * n
theorem property (n : Nat) : n < @step ⟨1⟩ n := by
  simp [step]

end Diff
