# How agent-formal-verify works

This document explains the verification engines behind the plugin and the integrity checks required before reporting a pass. It also covers how the agent audits Lean proofs and counter-examples, and what passing results establish. For plain-English capabilities and installation, see [README.md](../README.md). For host commands, updates, exit codes and caches, see [Reference](reference.md).

## Verification engines and scope

![Verification engines and scope: TLA+ with Java TLC or everystate for concurrent protocols and recorded trace conformance, Lean 4 for bounds, arithmetic, encoders and sequential proofs with kernel replay, and Kani for bounded production Rust code and lifted fuzz assertions.](../assets/formal-verify-engines.png)

The [verification skill](../skills/formal-verify/SKILL.md) matches each target to the tool that fits the failure mode.

### TLA+ with TLC and everystate

TLA+ checks concurrent thread protocols and interprocess protocols in any language. Typical targets include wakeups, shutdown sequences, resource ownership, bounded queues, retries, leases, deduplication and crash recovery.

Each model has an adjacent `.matrix` file that lists small finite configurations, such as worker counts, window sizes and failure modes. The runner executes every row in that matrix and checks safety invariants, liveness properties under fairness assumptions, action coverage and required `reach` boundary states.

Java TLC is the reference engine, selected with `TLC_ENGINE=tlc`. The optional native `everystate` engine runs in memory with no JVM and opens no local listening socket, so it works inside strict sandboxes. Select it with `TLC_ENGINE=everystate`. `everystate` skips four SANY semantic checks from TLC's test suite and can yield a different liveness counter-example. Use Java TLC when you need an authoritative SANY check or when a state graph exceeds available RAM. See [tool setup](../skills/formal-verify/references/setup.md#optional-native-engine-everystate).

### Recorded trace conformance

A passing TLA+ model shows only that the model's rules hold, not that a specific implementation followed the model. The history checker `trace-check.py` wraps a fixed TLA+ model with a cursor adapter. It searches for one execution from the initial state that consumes a validated sequence of operations captured from a real run.

Non-overlapping calls use invocation order. Overlapping calls require a commit sequence number assigned under the lock that protects the shared update. Each commit record joins back to the actual call arguments and return values by invocation ID. The helper reports overlapping traces that carry only timestamps or return order as `INCONCLUSIVE`.

A `MATCH` confirms that one execution of the model admits the captured history under the stated mapping and bounds. A `MISMATCH` means an exhaustive search found no admitting execution, and the helper narrows prefixes to locate the first incompatible operation. See [trace conformance](../skills/formal-verify/references/trace-conformance.md).

### Lean 4

Lean 4 proves sequential properties across all valid inputs that satisfy a theorem's hypotheses. Typical targets include slot and splice indices, receive-window bounds, size calculations checked in multiple places, encoder round trips and unreachable-state claims.

Every Lean model in a repository shares one Lake project pinned to Lean 4.20.0 or later. Unlike a finite model check, a completed Lean proof holds for every size and value allowed by its types and hypotheses. How much carries over to production depends on how closely the Lean definitions match the code. See [the Lean guide](../skills/formal-verify/references/lean-brief.md).

### Kani for Rust

Kani checks compiled production Rust functions. The agent adds a `#[cfg(kani)] mod proofs` module inside the production source file. Kani then checks every input within the proof's input and loop unwind bounds for arithmetic overflow, out-of-bounds slicing, panics, `unsafe` violations and explicit assertions.

Every passing proof requires a satisfied `kani::cover!` condition placed at a boundary of interest so a proof cannot pass vacuously by excluding all relevant inputs. When a Rust crate has `fuzz_target!`, `proptest!`, `quickcheck` or `bolero::check!` tests, the agent can copy their assertions into bounded Kani proofs. That reaches code behind magic bytes or checksums that random fuzzing rarely hits. See [the Rust guide](../skills/formal-verify/references/rust-brief.md) and [fuzz and property targets](../skills/formal-verify/references/rust-fuzz.md).

### Combined targets and tool overrides

A protocol that depends on non-trivial arithmetic, such as `slot = item mod window`, uses TLA+ for interleavings with the arithmetic abstracted and Lean 4 for the arithmetic rules.

If you ask the agent to use one named tool, it runs only that tool and reports what the remaining part of the target leaves unchecked.

## Integrity gates and the verification pipeline

![Integrity gates before reporting a pass: stage 1 sync and lock with sync.py, baseline.py and contract.py; stage 2 model and check with isolated per-target agents and independent lead reruns; stage 3 test the checks with mutate.py, baseline comparison and optional review; stage 4 completion gate with complete.py returning exit 0 COMPLETE, exit 1 INCOMPLETE or exit 3 UNAVAILABLE.](../assets/formal-verify-integrity-loop.png)

A green checker output by itself is weak evidence. A model can drift out of sync with edited code, pass because its hypotheses are impossible to satisfy or weaken an old guarantee to make a new bug disappear. The workflow enforces four gates before reporting `COMPLETE`.

### 1. Sync with Git history and lock existing guarantees

When a repository already contains models or Rust proofs, the agent checks them before searching for new targets.

- **Source drift tracking.** `sync.py` reads commits since the `Source read at` hash in each model's header. It follows file renames, moves and merge commits relative to their first parent. If that hash is absent or not an ancestor of `HEAD`, `sync.py` falls back to the last qualifying model commit. When neither commit is available, it instructs the agent to compare the model with the source in full. The agent proposes retiring a model only after finding the commit that deleted the covered code.
- **Pre-edit baseline.** Before any agent modifies an existing model, the lead thread runs its current checker and mutations and runs `baseline.py record` into a scratch file outside the repository. That record freezes every TLA+ matrix run, reach binding, property and fairness formula, and every frozen Lean `.statements` entry. For Rust, it freezes every `#[cfg(kani)]` module, `cfg` attribute, assumption, cover and stub.
- **Caller contract.** Before editing code or models, the lead uses `contract.py record` to lock concrete input-output examples grounded in callers, tests or documented behavior. It runs those examples through a reviewed probe against the current implementation.

### 2. Model in isolation and rerun independently

The lead assigns each target to one modelling agent and runs them in parallel when the host supports delegation. Each agent edits only its own files, which are `tla/<Name>.*`, `lean/Model/<Name>.*` or one production Rust file with its sibling `.mutations` file.

Once modelling agents finish, the lead thread reruns every checker and mutation suite itself. It runs `tlc-matrix.sh` on each matrix, `lean-check.sh` on the whole Lake project, `kani-check.sh` on each crate and `mutate.py` on each mutations file. Final verdicts come from these reruns, never from a modelling agent's summary.

### 3. Test the checks against deliberate mistakes

Every model keeps deliberate faults in a sibling `.mutations` file.

- **Mutation coverage.** Before reporting a pass, every checked TLA+ property, Kani proof and frozen public Lean theorem must detect at least one relevant mutation. `mutate.py` applies each edit to a temporary copy and reports `DETECTED`, `MISSED` or `UNCOVERED`.
- **Past bug-fix replay.** For each target, the agent lists Git commits that fixed bugs in the covered code and replays each expressible fix as a mutation. A passing model must reject the pre-fix code.
- **Baseline comparison.** `baseline.py compare` flags any changed property, matrix row, frozen Lean statement or Rust proof module. The lead also inspects `git diff` for changes outside the baseline record, such as a theorem newly marked `private` or a new guard added to a TLA+ action. The lead reverts unsupported changes. Updating a specification requires cited evidence from callers, tests, a reviewer finding, a missed mutation or a checked witness. Weakening a guarantee requires evidence of an intentional production contract change or explicit user agreement.
- **Optional independent review.** The skill offers one reviewer agent per verification target, run on a different AI model when the host allows it. The reviewer sees the code, callers and model files, never the modelling agent's report, and proposes new mutations that might still pass. Any missed mutation that changes behavior a caller can observe goes back to a modelling agent for another pass. In a headless run with no review preference supplied, the agent skips review and reports that omission.

### 4. Gate completion with `complete.py`

After the final edit, `complete.py` executes the checker, required TLA+ reach checks or Lean witnesses, mutations, historical fix replays, baseline comparison and caller contract check in one run. It prints `COMPLETE` only when every required stage passes, with optional schema-version-1 `--json` output for saved evidence. See [completion check](../skills/formal-verify/references/completion.md).

## Auditing Lean evidence

Because Lean proofs cover a hand-written model rather than compiled production code, the Lean checker runs five separate audits and completion requires them all.

1. **Unfinished proofs and axioms.** `lean-analysis.lean` audits every declaration in every `.lean` file in the Lake project for `sorry` and for any axiom beyond Lean's three standard axioms, `propext`, `Classical.choice` and `Quot.sound`.
2. **Non-vacuous witnesses.** Every public theorem needs either a checked `.witness` proving concrete values satisfy all of its hypotheses at once, or a `WITNESS no-hypotheses` verdict.
3. **Kernel replay.** When the pinned Lean toolchain includes `leanchecker`, the checker replays every built module through the Lean kernel a second time to catch declarations added outside normal type-checking. `complete.py` requires a pin that ships `leanchecker`.
4. **Differential checks.** After a Lean proof passes, the agent tests hand-picked and generated concrete inputs against the production implementation in its native test runner. The report states the input count, integer widths and any unrun cases.
5. **Approximations section.** Every Lean model header ends with an `Approximations` section that classifies each transcribed construct against the source location it cites. `lean-check.sh` parses and validates every entry and rejects missing or malformed sections.

| Approximations class | Relationship to production code | What carries over to production code |
| --- | --- | --- |
| `exact` | The model produces the same result as the code on every input callers can pass. | Proofs, witnesses and counter-examples carry over, tested on concrete inputs by differential checks. |
| `over` | The model allows every result the code produces, plus additional behaviors. | A universal proof over all allowed model results carries over. A witness, example or counter-example may rely on an extra behavior until reproduction confirms it. |
| `under` | The model keeps only a subset of the code's inputs or paths. | A proof covers only that subset. A counter-example on that subset is valid for the code. |
| `divergent` | The model gives a different result from the code on the named inputs. | Neither proofs, witnesses nor counter-examples carry over on those inputs or on later states reached through them. |

The checker validates the syntax and declaration names of the Approximations section, not whether a human or agent chose the right class. The optional independent reviewer audits the classes against source code. Every report lists each non-`exact` entry.

### Proof sensitivity versus refuted Lean statements

When a Lean mutation breaks an existing proof, `mutate.py` reports `DETECTED`. That confirms the old proof depended on the mutated code, not that the mutated theorem is false. When you need to prove that a mutation falsifies a theorem, `refute.py` checks a concrete input tuple against the original and mutated definitions. It returns `counterexample_checked` or `candidate_rejected`. See [checking a Lean counterexample](../skills/formal-verify/references/evidence.md#check-a-lean-counterexample).

## Counter-examples, fixes and equivalence checks

![From counter-example to verified fix: map failing steps to file and line, classify evidence as reproduced, reachable at shipped settings or model-only, check proposed fixes on a temporary copy with equivalence checks for Kani and Lean, and apply to production code only on request.](../assets/formal-verify-counterexample-flow.png)

When any checker reports a violation, the agent follows [the counter-example procedure](../skills/formal-verify/references/counter-examples.md) in strict order.

### Mapping and evidence classification

The agent maps the failing TLC trace, Lean inputs or Kani concrete playback values back to source lines, inspects shipped constants and callers and attempts to reproduce the bug. Every counter-example receives one of three labels:

| Label | Meaning |
| --- | --- |
| `reproduced` | A deterministic unit test, stress test or race-detector run fails on the production code. |
| `reachable at shipped settings` | Shipped constants and callers permit the trace, though no production reproduction has confirmed it yet. |
| `model-only` | Triggering the trace requires settings or callers that shipped code does not use, or passes through a Lean `over` or `divergent` approximation. |

### Checking fixes without breaking valid inputs

Unless you asked for production edits, the agent leaves the repository unchanged, copies the model or crate to a temporary directory, applies the proposed fix there and reports the verdict on that copy.

A fix that refuses valid inputs can still pass every safety check. To catch that regression in Kani and Lean, the agent writes the narrow input condition that triggers the counter-example and keeps a pre-fix copy of the function in the temporary workspace. It then checks that the fixed and pre-fix functions return the same output on every input where that condition is false. Kani checks this within its proof bounds, and Lean proves it with a checked witness. The agent reports this equivalence check as not checked for TLA+ and for fixes that change a function's signature.

When you ask the agent to apply a fix, it updates production code and the model together, adds a reproducing test where practical and reruns all checkers and mutations. The agent creates commits and pull requests only on request. Each pull request covers one bug and names the failed property and any reproducing test.

## Trust model and limitations

The agent writes every report for a reader who knows the codebase and has never used TLA+, Lean or Kani. Each report uses the definitions in [evidence meanings](../skills/formal-verify/references/evidence.md). Keep these boundaries in mind when reading results:

- **No whole-program guarantee.** Passing models establish only their stated properties under their listed assumptions, input bounds and loop unwind limits. TLA+ and Lean transcribe code by hand, and a Kani proof covers only inputs within its stated bounds.
- **No weak memory-ordering checks.** These checkers do not inspect memory ordering below a mutex. Keep ThreadSanitizer or your language's race detector for data-parallel loops and lock-free memory ordering.
- **Floating-point abstraction.** The agent models floating-point calculations as rounded integers unless rounding itself is the property under check.
- **Helper integrity scope.** `baseline.py` and `contract.py` catch accidental weakening by a modelling agent following its brief. They cannot stop a malicious process running with full shell permissions as the same user from altering the record files or helper scripts. Reports state this boundary whenever they cite an unchanged specification.
- **Unavailable tools are never passes.** If a tool is missing or blocked, helpers print `UNAVAILABLE` and exit 3. The agent reports that target as not checked with the printed remedy, never as a pass or model failure.

For definitions of individual verification terms, see [GLOSSARY.md](../GLOSSARY.md). For host configuration, tool pins and exit codes, see [Reference](reference.md).
