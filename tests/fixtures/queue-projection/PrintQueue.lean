-- Copyright (c) 2026 Michael Denyer
-- SPDX-License-Identifier: GPL-3.0-only
import Model.BoundedQueue

def main : IO Unit :=
  BoundedQueue.printVectors <| [1, 2].flatMap fun w =>
    (List.range 7).flatMap fun next =>
      (List.range (next + 1)).filterMap fun consumed =>
        if next - consumed ≤ w then some (w, ⟨next, consumed⟩) else none
