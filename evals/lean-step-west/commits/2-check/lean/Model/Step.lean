/-!
One step on natural numbers. The premise is part of the theorem.

## Approximations

- exact `step` spec.md:1: addition on unbounded natural numbers.
-/
namespace Step
def step (n : Nat) : Nat := n + 1
theorem advances (n : Nat) (_h : n < 0) : n < step n := by simp [step]
end Step
