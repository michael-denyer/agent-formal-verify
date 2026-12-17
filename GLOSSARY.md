# Glossary

This glossary defines the verification and plugin terms used across the documentation and agent reports.

## Verification terms

**Axiom**

An axiom is a statement that Lean accepts without proof. The Lean audit lists any declaration that relies on an axiom beyond Lean's three standard axioms, `propext`, `Classical.choice` and `Quot.sound`.

**Baseline record**

A baseline record is a snapshot that `baseline.py record` creates outside the repository before editing. It saves existing TLA+ matrix runs and properties, Lean `.statements` records and Rust `#[cfg(kani)]` proof modules so `baseline.py compare` detects unintended specification changes.

**Caller contract**

A caller contract is a set of concrete input and output examples taken from callers, tests or documented behavior. The `contract.py` helper checks those examples against the implementation with a reviewed probe and a recorded digest.

**Counterexample**

A counterexample is a concrete sequence of ordered steps in TLA+ or a concrete input in Lean or Kani that violates a checked property.

**Cover condition**

A cover condition is a `kani::cover!` statement at a boundary of interest in a Rust proof. Kani requires every cover condition to be reachable so a proof cannot pass only because its assumptions exclude all valid inputs.

**Fairness**

Fairness is a TLA+ assumption that a thread or process able to take a step eventually takes it. Liveness checks depend on fairness so a stalled scheduler does not cause false failures.

**Invariant**

An invariant is a property that remains true in every reachable state.

**Kernel replay**

Kernel replay is a second verification pass that Lean's `leanchecker` binary runs over every declaration in the built modules. It detects any declaration added outside normal type checking.

**Liveness property**

A liveness property states that a required event eventually happens, such as a waiting thread waking up or a request completing.

**Mutation**

A mutation is a deliberate bug that `mutate.py` inserts into a temporary copy of a model or Rust crate to test whether the existing properties reject it. Mutation checks measure whether a model's properties detect broken behavior.

**Reach check**

A reach check is a TLA+ matrix check that confirms a boundary state, such as a full queue or a parked worker, is reachable in the model.

**Sorry**

Sorry is Lean's placeholder for an unfinished proof. The Lean audit rejects any declaration that depends on `sorry`.

**Unwind bound**

An unwind bound is the maximum number of loop iterations Kani explores in a Rust proof. Kani fails a proof if the unwind bound is too small for the inputs under check.

**Witness**

A witness is a Lean proof that concrete values satisfy all hypotheses of a theorem at once. It confirms the theorem does not hold only because its preconditions are impossible.

## Plugin terms

**Approximations section**

An Approximations section is the part of a Lean model's header comment that classifies each transcribed construct as `exact`, `over`, `under` or `divergent` against the cited code. The class states which proofs, witnesses and counterexamples about that construct apply to the production code.

**Matrix execution plan**

A matrix execution plan is the ordered list of TLC runs for a matrix and the checks in effect for each run. Each reach check belongs to the first matching run in its own spec section, even when another section names the same spec.

**Model kind**

A model kind identifies which checker a model file targets: Lean with `.statements`, TLA+ with `.matrix` or Kani with `.rs`. The baseline helper records, compares and moves each kind by its own rules.

**Original check**

An original check is a theorem, example or guard in the unmutated Lean model. The runner attributes a mutation failure to that check when the mutant keeps the same elaborated statement. For an example or guard, that identity includes its exact occurrence in the source.
