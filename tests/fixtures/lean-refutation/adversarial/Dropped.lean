-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
namespace Diff
class Enabled : Prop where
  ok : True
@[instance] theorem enabled : Enabled := ⟨True.intro⟩
class Config where
  delta : Nat
instance (priority := low) : Config := ⟨0⟩
instance [Enabled] : Config := ⟨1⟩
def step (n : Nat) : Nat := n + 1 + (inferInstance : Config).delta * n
theorem property (n : Nat) : n < step n := by
  exact Nat.lt_of_lt_of_le (Nat.lt_succ_self n) (Nat.le_add_right n.succ _)
end Diff
