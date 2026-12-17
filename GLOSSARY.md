# Glossary

This glossary defines the verification and plugin terms used across the documentation and agent reports.

## Verification terms

**Axiom**

A statement accepted without proof. The Lean audit lists any declaration that relies on an axiom beyond Lean's three standard axioms, `propext`, `Classical.choice` and `Quot.sound`.

**Baseline record**

A pre-edit snapshot created by `baseline.py record` outside the repository. It freezes existing TLA+ matrix runs and properties, Lean `.statements` records and Rust `#[cfg(kani)]` proof modules so `baseline.py compare` detects unintended specification changes.

**Caller contract**

Concrete input-output examples grounded in real callers, tests or documented behavior. The `contract.py` helper checks them against the implementation using a reviewed probe and recorded digest.

**Counter-example**

A concrete step-by-step schedule in TLA+ or a concrete input in Lean or Kani that breaks a checked property.

**Cover condition**

A `kani::cover!` statement placed at a boundary of interest in a Rust proof. Kani requires every cover condition to be reachable so a proof cannot pass vacuously.

**Fairness**

A TLA+ assumption stating that a thread or process that stays able to take a step eventually takes it. Liveness checks depend on fairness so a stalled scheduler does not trigger false failures.

**Invariant**

A property that must remain true in every reachable state.

**Kernel replay**

A second verification pass run by Lean's `leanchecker` binary over every declaration in the built modules. It catches any declaration added without passing through normal type checking.

**Liveness property**

A property stating that something desirable eventually happens, such as a waiting thread waking up or a request completing.

**Mutation**

A deliberate bug planted in a temporary copy of a model or Rust crate to test whether the existing properties catch it. Mutation checks measure whether a model's properties reject broken behavior.

**Reach check**

A TLA+ matrix check confirming that a boundary state, such as a full queue or a parked worker, is reachable in the model.

**Sorry**

Lean's placeholder for an unfinished proof. The Lean audit rejects any declaration that depends on `sorry`.

**Unwind bound**

The maximum number of loop iterations Kani explores in a Rust proof. Kani fails a proof if the unwind bound is too small for the inputs under check.

**Witness**

A Lean proof showing that concrete values satisfy all hypotheses of a theorem at once. It confirms the theorem is not true only because its preconditions are impossible.

## Plugin-specific terms

**Approximations section**

The section of a Lean model's header comment that classifies each construct the model transcribes as `exact`, `over`, `under` or `divergent` against the code it cites. The class states which proofs, witnesses and counter-examples about that construct carry over to the production code.

**Matrix execution plan**

The ordered TLC runs for a matrix, with the checks in effect at each run. Each reach check belongs to the first matching run in its own spec section, even when another section names the same spec.

**Model kind**

Which checker a model file targets, either Lean with `.statements`, TLA+ with `.matrix` or Kani with `.rs`. The baseline helper records, compares and moves each kind by its own rules.

**Original check**

A theorem, example or guard in the unmutated Lean model. A mutation failure can be attributed to it when the same check has the same elaborated statement in the mutant. For an example or guard, that identity includes the particular occurrence in the source.
