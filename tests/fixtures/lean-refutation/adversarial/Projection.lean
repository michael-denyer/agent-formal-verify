-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
namespace Diff

theorem enabled : True := trivial

def delta : Nat := by
  first
  | guard_expr enabled = True.intro
    exact 1
  | exact 0

def step (n : Nat) : Nat := n + 1 + delta * n

theorem property (n : Nat) : n < step n := by
  exact Nat.lt_of_lt_of_le (Nat.lt_succ_self n) (Nat.le_add_right n.succ _)

end Diff
