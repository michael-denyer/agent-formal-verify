# How Agent formal verify works

This document explains the verification engines in the plugin and the integrity checks the agent runs before reporting a pass. It covers how the agent audits Lean proofs and counterexamples, and what passing results establish. For an overview of capabilities and installation, see [README.md](../README.md). For host commands, updates, exit codes and caches, see [Reference](reference.md).

## Verification engines and scope

![Diagram of verification engines and their scope. TLA+ with Java TLC or everystate checks concurrent protocols and recorded trace conformance. Lean 4 proves bounds, arithmetic, encoders and sequential rules with kernel replay. Kani checks bounded production Rust code and copied fuzz assertions.](../assets/formal-verify-engines.png)

The [verification skill](../skills/formal-verify/SKILL.md) matches each target to the tool that fits the failure mode.

### TLA+ with TLC and everystate

TLA+ checks concurrent thread protocols and interprocess protocols in any language. Targets include wakeups, shutdown sequences, resource ownership, bounded queues, retries, leases, deduplication and crash recovery.

Each model has an adjacent `.matrix` file that lists small finite configurations, such as worker counts, window sizes and failure modes. The runner checks every row in that matrix for safety invariants, liveness properties under fairness assumptions, action coverage and required `reach` boundary states.

Java TLC is the reference engine. Select it with `TLC_ENGINE=tlc`. The optional native `everystate` engine runs in memory with no JVM and opens no local listening socket. That lets it run inside strict sandboxes. Select it with `TLC_ENGINE=everystate`. `everystate` skips four SANY semantic checks from TLC's test suite and may produce a different liveness counterexample. Use Java TLC when you need an authoritative SANY check or when a state graph exceeds available RAM. See [tool setup](../skills/formal-verify/references/setup.md#optional-native-engine-everystate).

### Recorded trace conformance

A passing TLA+ model checks only the model's rules. It does not prove that a specific implementation followed the model. The history checker `trace-check.py` runs a fixed TLA+ model through a cursor adapter. It searches for one execution from the initial state that matches a validated sequence of operations recorded from a program run.

Serial calls use invocation order. Overlapping calls require a commit sequence number that the code assigns under the lock that protects the shared update. Each commit record links to its call arguments and return values by invocation ID. The helper reports overlapping traces that contain only timestamps or return order as `INCONCLUSIVE`.

A `MATCH` confirms that one execution of the model admits the recorded history under the stated mapping and bounds. A `MISMATCH` means an exhaustive search found no admitting execution. The helper then tests shorter prefixes to locate the first incompatible operation. See [trace conformance](../skills/formal-verify/references/trace-conformance.md).

### Lean 4

Lean 4 proves sequential properties across all valid inputs that satisfy a theorem's hypotheses. Targets include slot and splice indices, receive window bounds, size calculations repeated in multiple places, encoder round trips and unreachable state claims.

Every Lean model in a repository shares one Lake project that uses Lean 4.20.0 or later. Unlike a finite model check, a completed Lean proof holds for every size and value allowed by its types and hypotheses. A proof applies to production only where the Lean definitions match the code. See [the Lean guide](../skills/formal-verify/references/lean-brief.md).

### Kani for Rust

Kani checks compiled production Rust functions. The agent adds a `#[cfg(kani)] mod proofs` module inside the production source file. Kani then checks every input within the proof's input and loop unwind bounds for arithmetic overflow, invalid slice access, panics, `unsafe` violations and explicit assertions.

Every passing proof requires a reachable `kani::cover!` condition at a boundary of interest. That requirement stops a proof from passing only because its assumptions exclude all valid inputs. The checker also fails a proof about code that never ships: one that reaches a function, method or module which Kani compiles in place of the shipped one. It lists other places where Kani's code differs from what ships, such as a smaller constant. Kani builds with debug assertions on and with `panic = "abort"`, so the list also holds code for release builds and code for `panic = "unwind"`. When a Rust crate has `fuzz_target!`, `proptest!`, `quickcheck` or `bolero::check!` tests, the agent copies their assertions into bounded Kani proofs. Those bounded proofs test branches behind fixed byte headers or checksums that random fuzzing misses. See [the Rust guide](../skills/formal-verify/references/rust-brief.md) and [fuzz and property targets](../skills/formal-verify/references/rust-fuzz.md).

### Combined targets and tool overrides

When a protocol depends on complex arithmetic, such as `slot = item mod window`, the agent checks thread interleavings in TLA+ with simplified arithmetic and proves the arithmetic rules in Lean 4.

If you ask for one named tool, the agent runs only that tool and reports which parts of the target remain unchecked.

## Integrity checks and verification stages

![Diagram of the four integrity stages before the agent reports a pass. Stage 1 syncs with Git history and records baselines and caller contracts with sync.py, baseline.py and contract.py. Stage 2 models each target in an isolated agent and reruns every checker from the lead thread. Stage 3 tests the checks with mutate.py, baseline comparison and optional review. Stage 4 runs complete.py and returns exit 0 for COMPLETE, exit 1 for INCOMPLETE or exit 3 for UNAVAILABLE.](../assets/formal-verify-integrity-loop.png)

A passing checker output alone is weak evidence. A model may no longer match edited code, pass because its hypotheses are impossible to satisfy or drop an old guarantee so a new bug passes. The agent runs four integrity checks before reporting `COMPLETE`.

### 1. Sync with Git history and record existing guarantees

When a repository contains models or Rust proofs, the agent checks them before searching for new targets.

- **Source history check.** `sync.py` reads commits since the `Source read at` hash in each model's header. It follows file renames, moves and merge commits relative to their first parent. If that hash is absent or not an ancestor of `HEAD`, `sync.py` uses the last qualifying model commit. When neither commit is available, or the clone is too shallow to show it, `sync.py` instructs the agent to compare the full model with the source. The agent proposes removing a model only after finding the commit that deleted the covered code.
- **Baseline before editing.** Before any agent modifies an existing model, the lead thread runs the current checker and mutations. It then runs `baseline.py record` to write a snapshot outside the repository. That record saves every TLA+ matrix run, reach binding, property, fairness formula and Lean `.statements` entry. For Rust, it saves every `#[cfg(kani)]` module, `cfg` attribute, assumption, cover and stub.
- **Caller contract.** Before editing code or models, the lead thread runs `contract.py record` to save concrete input and output examples taken from callers, tests or documented behavior. It runs those examples through a reviewed probe against the current implementation.

### 2. Model targets in isolation and rerun every checker

The lead thread assigns each target to one modelling agent and runs those agents in parallel when the host supports delegation. Each agent edits only its assigned files: `tla/<Name>.*`, `lean/Model/<Name>.*` or one production Rust file with its adjacent `.mutations` file.

After modelling agents finish, the lead thread reruns every checker and mutation suite. It runs `tlc-matrix.sh` on each matrix, `lean-check.sh` on the whole Lake project, `kani-check.sh` on each crate and `mutate.py` on each mutations file. Final verdicts come from these reruns, never from a modelling agent's summary.

### 3. Test the checks against deliberate mistakes

Each model has an adjacent `.mutations` file that holds deliberate faults.

- **Mutation coverage.** Before reporting a pass, every checked TLA+ property, Kani proof and recorded public Lean theorem must detect at least one relevant mutation. `mutate.py` applies each edit to a temporary copy and reports `DETECTED`, `MISSED` or `UNCOVERED`.
- **Past bug fix replay.** For each target, the agent lists Git commits that fixed bugs in the covered code and replays each expressible fix as a mutation. A passing model must reject the code before the fix.
- **Baseline comparison.** `baseline.py compare` reports any changed property, matrix row, recorded Lean statement or Rust proof module. The lead thread inspects `git diff` for changes outside the baseline record, such as a theorem changed to `private` or a new guard added to a TLA+ action. The lead thread reverts unsupported changes. Updating a specification requires cited evidence from callers, tests, a reviewer finding, a missed mutation or a checked witness. Weakening a guarantee requires evidence of an intentional production contract change or explicit user agreement.
- **Optional independent review.** The skill offers one reviewer agent per verification target. That reviewer runs on a different AI model when the host allows model selection. It reads the code, callers and model files, never sees the modelling agent's report, and proposes new mutations that may still pass. For a TLA+ model it also runs `try-changes.py`, which makes one small change to the model at a time and lists the changes that no check catches. The lead thread sends any missed mutation that changes observable caller behavior to a modelling agent for another pass. When a headless run supplies no review preference, the agent skips review and reports that omission.

### 4. Verify completion with `complete.py`

After the final edit, `complete.py` runs the checker, required TLA+ reach checks or Lean witnesses, mutations, historical fix replays, baseline comparison and caller contract check in one run. It prints `COMPLETE` only when every required stage passes. Pass `--json` to write schema version 1 output as saved evidence. See [completion check](../skills/formal-verify/references/completion.md).

## Auditing Lean evidence

Lean proofs cover a handwritten model rather than compiled production code. The Lean checker runs four audits, and strict completion in `complete.py` requires all four to pass. A fifth check compares the Lean model with production code in a separate test run by the project's native test runner.

1. **Unfinished proofs and axioms.** `lean-analysis.lean` audits every declaration in every `.lean` file in the Lake project for `sorry` and for any axiom beyond Lean's three standard axioms, `propext`, `Classical.choice` and `Quot.sound`. It also finds each definition for which `@[implemented_by]`, `@[extern]` or `@[init]` makes Lean run other code than the proofs cover, for example when it prints the vectors.
2. **Hypothesis witnesses.** A `<Property>.witness` theorem proves that concrete values satisfy all of a property's hypotheses at once. Plain `lean-check.sh` reports a missing witness as `WITNESS absent` and rejects a witness whose statement does not match its property. Strict completion in `complete.py` requires every public theorem to have a checked witness or a `WITNESS no-hypotheses` verdict.
3. **Kernel replay.** When the pinned Lean toolchain includes `leanchecker`, `lean-check.sh` replays every built module through the Lean kernel a second time to detect declarations added outside normal type checking. Plain `lean-check.sh` passes and prints `UNAVAILABLE kernel replay` when the pin omits `leanchecker`. Strict completion in `complete.py` requires a pin that includes `leanchecker`.
4. **Approximations section.** Every Lean model header ends with an `Approximations` section that classifies each transcribed construct against the source location it cites. Plain `lean-check.sh` validates every entry, rejects malformed sections or entries that name unknown declarations and reports a missing section as `LEDGER absent`. Strict completion in `complete.py` requires the section and fails when it is absent.
5. **Differential checks.** `complete.py` does not run the production comparison, so a `COMPLETE` verdict does not cover it. After a Lean proof passes, the agent runs a separate test in the project's native test runner that compares manual and generated concrete inputs against the production implementation. The report states the input count, integer widths and any unrun cases.

| Approximations class | Relationship to production code | What applies to production code |
| --- | --- | --- |
| `exact` | The model produces the same result as the code on every input callers pass. | Proofs, witnesses and counterexamples apply to the code. Differential checks test concrete inputs against the implementation. |
| `over` | The model allows every result the code produces, plus additional behaviors. | A universal proof over all allowed model results applies to the code. A witness, example or counterexample may rely on an extra behavior until reproduction confirms it. |
| `under` | The model keeps only a subset of the code's inputs or paths. | A proof covers only that subset. A counterexample on that subset is valid for the code. |
| `divergent` | The model gives a different result from the code on the named inputs. | Proofs, witnesses and counterexamples do not apply on those inputs or on later states reached through them. |

The checker validates the syntax and declaration names of the Approximations section, not whether a human or agent chose the right class. The optional independent reviewer audits the classes against source code. Every report lists every entry whose class is not `exact`.

### Proof sensitivity versus refuted Lean statements

When a Lean mutation causes an existing proof to fail, `mutate.py` reports `DETECTED`. That confirms the old proof depended on the mutated code. It does not prove that the mutated theorem is false. When you need to prove that a mutation falsifies a theorem, `refute.py` checks a concrete input tuple against the original and mutated definitions. It returns `counterexample_checked` or `candidate_rejected`. See [checking a Lean counterexample](../skills/formal-verify/references/evidence.md#check-a-lean-counterexample).

## Counterexamples, fixes and equivalence checks

![Diagram of the fix workflow after a counterexample. The agent maps failing steps to file and line and classifies evidence as reproduced, reachable at shipped settings or "model-only". It tests proposed fixes on a temporary copy with equivalence checks for Kani and Lean, and edits production code only on request.](../assets/formal-verify-counterexample-flow.png)

When any checker reports a violation, the agent follows [the counterexample procedure](../skills/formal-verify/references/counter-examples.md) in order.

### Mapping and evidence classification

The agent maps the failing TLC trace, Lean inputs or Kani concrete playback values to source lines. It inspects shipped constants and callers and tries to reproduce the bug. The agent assigns one of three labels to each counterexample:

| Label | Meaning |
| --- | --- |
| `reproduced` | A deterministic unit test, stress test or race detector run fails on the production code. |
| `reachable at shipped settings` | Shipped constants and callers permit the trace, though no production reproduction has confirmed it yet. |
| `model-only` | Triggering the trace requires settings or callers that shipped code does not use, or relies on a Lean `over` or `divergent` approximation. |

### Checking fixes without breaking valid inputs

Unless you asked for production edits, the agent leaves the repository unchanged. It copies the model or crate to a temporary directory, applies the proposed fix there and reports the verdict on that copy.

A fix that refuses valid inputs may still pass every safety check. To detect that regression in Kani and Lean, the agent writes the narrow input condition that produces the counterexample. It keeps a copy of the original function in the temporary workspace. It then checks that the fixed and original functions return the same output on every input where that condition is false. Kani checks this equivalence within its proof bounds, and Lean proves it with a checked witness. The agent reports this equivalence check as not checked for TLA+ and for fixes that change a function's signature.

When you ask the agent to apply a fix, it updates both production code and the model. It adds a reproducing test where practical and reruns all checkers and mutations. The agent creates commits and pull requests only on request. Each pull request covers one bug and names the failed property and any reproducing test.

## Trust model and limitations

The agent writes every report for a reader who knows the codebase and has never used TLA+, Lean or Kani. Each report uses the definitions in [evidence meanings](../skills/formal-verify/references/evidence.md). Every report has these limits:

- **Scoped guarantees.** Passing models establish only their stated properties under their listed assumptions, input bounds and loop unwind limits. The agent writes TLA+ and Lean models from source code rather than checking compiled binaries. A Kani proof covers only inputs within its stated bounds.
- **Weak memory models.** These checkers do not inspect memory ordering below a mutex. Keep ThreadSanitizer or your language's race detector for parallel loops and atomic code without locks.
- **Floating point math.** The agent models floating point calculations as rounded integers unless rounding is the property under check.
- **Helper integrity scope.** `baseline.py` and `contract.py` detect accidental weakening when a modelling agent follows its brief. They cannot stop a malicious process that runs with full shell permissions as the same user from altering the record files or helper scripts. Reports state this limit whenever they cite an unchanged specification.
- **Missing tools and unexpected errors.** If a tool is missing or blocked, helpers print `UNAVAILABLE` and exit 3. If an unexpected error stops a helper, it prints the traceback and an `INCONCLUSIVE` line and exits 4, or 3 in `contract.py`. The agent reports that target as not checked with the printed remedy or error, never as a pass or model failure, and still reports each check that failed before. [Reference](reference.md#helper-exit-codes) names the helpers that print some errors as `FAIL` instead.

For definitions of verification terms, see [GLOSSARY.md](../GLOSSARY.md). For host configuration, tool pins and exit codes, see [Reference](reference.md).
