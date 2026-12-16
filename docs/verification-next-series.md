# Stronger evidence for formal verification

## Primary goal

A maintainer can tell whether a deliberate bug actually makes a Lean theorem false, whether selected callers respect the assumptions of a check, and whether two descriptions of an operation agree on the same inputs. Each result names its limits and gives a reproduction. Paired evaluation cases test whether the agent draws the right conclusion even when the tools look green.

**Planning baseline, 16 December 2026.** This is a proposal for three incremental releases after 0.4.33. The source baseline is [main at 8507aa2](https://github.com/michael-denyer/agent-formal-verify/tree/8507aa233ec0a6f6f10072d748e3af9cd4d042e0). [PR 602](https://github.com/michael-denyer/agent-formal-verify/pull/602) is independent of this series. Check its changes to Lean source handling, TLA+ module selection and the graders if it lands before a step. No PR below assumes it has merged. PR numbers here are planning IDs. Choose actual versions from merged main at each cut.

| Release | User-visible change | Planned steps | Can start independently |
| --- | --- | --- | --- |
| A | Distinguish a broken proof from a checked counterexample | 01, 02, 03, 04, 05 | 01 and 03 |
| B | Find violations of caller preconditions and distinguish observations from bounded checks | 06, 07, 08, 09 | 06 and 07 alongside A |
| C | Compare production code with Lean, then compare shared state changes with TLA+ | 10, 11, 12, 13, 14 | 10 alongside A, 11 and 12 after 10 |

Use one unprefixed branch and draft PR per numbered step. The Phase 4 staging rule governs every change that could expose a gated capability. Review dependent steps on stacks and combine only reviewed heads in isolated milestone candidates. Shared development infrastructure such as 03 can target main after confirming its diff exposes no gated capability. Keep shared grader and fixture prerequisites available to the milestones that need them, including B or C if A is deferred.

PRs 05, 09 and 14 are the only planned promotion PRs. Each proposes one milestone against current main, including its reviewed feature stack and version change. Revalidate the assembled tree if its base or contents change. If 01 fails, keep Lean feasibility test-only and continue B and C independently. No later capability depends on Lean refutation.

## Phase 0. Establish the starting point

**How this serves the primary goal.** Separate what users already get from the new claims. Recheck the interfaces below against the intended base before opening the first PR in each area.

| Existing behaviour and source | Reuse and boundary |
| --- | --- |
| [Lean analysis](../skills/formal-verify/scripts/lean-analysis.lean) lines 206–241 and 455–496, [mutation attribution](../skills/formal-verify/scripts/lean_mutations.py) lines 143–230 | `statementKey`, `witnessLine`, `OriginalChecks.broken_checks` and `prepare` establish identity and sensitivity. The witness proves that hypotheses can hold together. Failed elaboration may still produce an analysis record. |
| [Mutation runner](../skills/formal-verify/scripts/mutate.py) lines 109–120, 335–344 and 506–565 | Reuse `Mutation.apply()`, `check(path, expected_model=..., suite=...)` and typed causes. A Lean mutation takes no detector directive. Existing detections and coverage rules remain intact. |
| [Completion](../skills/formal-verify/scripts/complete.py) lines 280–390 and [grader](../evals/lib/evidence.py) lines 475–587 | Version 1 requires five output stages for Lean and Kani, six for TLA+ including reach. The grader checks the exact set. Keep that wire format, its exit codes, and the meaning of historical replay. |
| [Caller contract](../skills/formal-verify/scripts/contract.py) lines 38–167 and [Kani guide](../skills/formal-verify/references/rust-brief.md) | `record` hashes case bytes. `check` supplies inputs on stdin, requires matching named observations and bounds the process to 30 seconds. The probe and target are outside that hash. Kani checks a real caller under the specified harness assumptions. |
| [Queue comparison](../tests/queue-projection.sh) and [TLA+ adapter](../tests/fixtures/queue-projection/QueueProjection.tla) | Rust and Lean compare 31 states. The TLA+ check projects only counters under matched readiness. It cannot distinguish every observable outcome. This is a repository test today. |
| [Evaluation suite](../evals/README.md), [runner](../evals/lib/run.py), [portable grader](../evals/lib/grade.py) | Six current cases. Claude uses YAML, the portable harness uses JSON. Resolve the test split in PR 602 before editing shared grader files. Preserve its target identity, freshness and direct-write checks if present. |

**Baseline checklist.** Record the base SHA, package version, pins and check results. Run the common checks in Phase 4 and retain logs outside the tree. Compare `git diff 8507aa2...HEAD -- skills/formal-verify evals/lib tests` with this table. Read [contributor guidance](../CONTRIBUTING.md), [workflow](../.github/workflows/ci.yml) and [release rules](../AGENTS.md). Do not re-record a model baseline just to remove an unexplained difference. Keep the historical fixture commits unchanged.

### Common implementation decisions

- Keep runtime helpers, examples and references under `skills/formal-verify/`. Paths starting with `scripts/`, `examples/` and `references/` below are relative to that directory. Other paths are repository relative. All new filenames, commands and result kinds below are proposed.
- Keep the ordinary completion result and each new claim separate. For an explicitly requested check, a missing, invalid, unsupported, interrupted or unavailable result leaves that request unresolved, even if the target printed `COMPLETE`. Show both results. Never turn a model counterexample into a production reproduction without running production code.
- For the two new CLIs use text by default and `--json` for one UTF-8 JSON object on stdout, diagnostics on stderr. Distinguish them from completion with `kind` and `version: 1`. Include status, resolved target paths, input digests, scope, tool versions and evidence or reason. Reject duplicate JSON fields, missing required fields, wrong types and unknown versions. Use exit 0 for a substantiated requested claim, 1 for a conclusive negative, 2 for bad input, 3 for a missing prerequisite, 4 for an unsupported or unfinished check. For comparisons the positive claim is agreement. For refutation it is that a concrete tuple refutes the mutant. Never infer evidence from an exit code alone.
- Run from explicitly trusted local projects. Use the existing [process](../skills/formal-verify/scripts/processes.py), [runner](../skills/formal-verify/scripts/runner.py) and [temporary storage](../skills/formal-verify/scripts/storage.py) helpers. No downloads from checkers. Keep transient inputs, builds and reports outside a read-only installation. Verify exact file bytes and resolved paths before and after a run. Treat drift as inconclusive. Digests detect accidents within their recorded scope. They do not isolate an adversarial process running as the same user.
- For every PR include the test that would fail if the change were absent, its passing control and a case where the evidence is insufficient. Record time and peak resource use on the same host for real-checker changes. Keep expensive new paths opt-in. Preserve Python 3.9 and Bash 3.2 compatibility.
- Give a fresh independent reviewer the exact base and head, the intended behaviour and the acceptance controls. Have the reviewer inspect the diff and run the negative controls. Record the verdict and commands against those commits. Reproduce and fix verified findings, rerun the checks, and obtain a new verdict for the updated head before depending on it. Apply the same rule to promotion PRs.

## Phase 1. Release A — checked Lean counterexamples

**How this serves the primary goal.** A maintainer who replays an old bug can see a particular input on which the claimed guarantee fails. Proof maintenance and actual falsehood remain distinguishable.

### PR 01 — Prove the method on one real mutation

**Branch** `prove-lean-mutant-counterexample` · **Depends on** Phase 0 · **Risk** high · **Scope** feasibility test only.

1. Copy the [queue model](../skills/formal-verify/examples/lean-template/Model/BoundedQueue.lean) and its [mutation](../skills/formal-verify/examples/lean-template/Model/BoundedQueue.mutations) into a fresh temporary Lake project from [tests/lib.sh](../tests/lib.sh). Use the real parser and exact replacement for “claim one item past the window”. Keep the checked original and mutant in separate builds with the same module identity.
2. Prototype a restricted extraction in `tests/fixtures/lean-refutation/`. Use Lean command boundaries and syntax to retain the definitions needed by the property. Exclude proof commands, anonymous tests and evaluation commands in both builds. Allow only a single source module with standard imports, ordinary definitions, records, instances and namespaces. Reject unknown commands or a declaration dependency on discarded code. Never import the failing mutant or reuse the original model's compiled module in its place.
3. Derive a proposition from the original public theorem header, using Lean syntax and elaborated expressions. Check its identity against the frozen original and the mutation analyser's unchanged statement. The freeze fingerprint and `statementKey` have different normalisations. Compare each with its own reference. Check that the same definition edit is present in the clean build, all other retained source is identical, and only the intended declaration was edited.
4. For data arguments `w = 1, s = (1,0), t = (2,0)`, let `bad` mean `Invariant w s ∧ claim w s = some t ∧ ¬ Invariant w t`. Prove `bad` for the mutant and `¬bad` for the original. The original can refuse the call, so requiring the original transition to succeed would reject the correct control. Audit and kernel-replay both newly built proof modules using the patterns in [lean.py](../skills/formal-verify/scripts/lean.py) lines 627–843 and [lean-replay.lean](../skills/formal-verify/scripts/lean-replay.lean).

**Tests.** Add `bash tests/lean-refutation.sh` to the prepared template-pin job via [tests/lean-mutations.sh](../tests/lean-mutations.sh). Reuse its contradictory-hypothesis example at lines 124–145. Try an unrelated theorem, a changed hypothesis, a missing declaration, a stale compiled module and an unfinished proof. On 4.20.0 exercise the capability check without requiring a replay binary.

**Accept only if** the exact mutant has a replayed proof, its control has a replayed opposite, and every negative example lacks refutation credit for the expected reason. A hand-written equivalent formula alone fails this gate. If automatic statement binding or clean extraction fails, keep the experiment test-only and stop 02 and 04. Report the unsupported fragment. No user-facing refutation claim ships on a partial success.

### PR 02 — Check an explicit candidate against the named mutant

**Branch** `check-lean-counterexamples` · **Depends on** 01 · **Risk** high.

Move the working proof procedure into `scripts/lean-analysis.lean` and a small `scripts/refute.py` coordinator. Add an explicit command, separate from the positional mutation CLI.

```sh
python3 "$skill/scripts/refute.py" Model/BoundedQueue.mutations candidate.json --json
```

```json
{
  "version": 1,
  "mutation": "claim one item past the window",
  "theorem": "BoundedQueue.claim_keeps_invariant",
  "inputs": [1, [1, 0], [2, 0]]
}
```

- Require exactly one matching mutation, its current Lean target, a public frozen property and a fresh `proof_sensitivity` cause for that exact theorem. Reuse the original checker, existing edit rejection and suite attribution. No matches by suffix, private helper, witness, anonymous check or guard. A missed mutation or failed prerequisite supplies no refutation.
- For the first version support explicit natural numbers and flat single-constructor records of naturals in binder order. Derive record constructors and field counts from the actual declaration. Treat values as data. Reject source text, extra values, negative numbers and booleans masquerading as integers. Reject implicit data parameters, proof-dependent binders, unsupported imports, missing decision procedures and unrecognised syntax with a specific reason.
- Reuse the traversal in `witnessLine` to partition data and propositions and include the negated conclusion. Instantiate the same tuple twice. Check both sides with kernel-reducible decisions, no assertion based on a compiler error. If the mutant satisfies `¬bad`, return `candidate_rejected` (1) with the unsatisfied part. This says nothing about other tuples. A failed original control, timeout, ambiguous attribution, missing proof or failed replay cannot give that verdict.
- Bind `counterexample_checked` (0) to the fully qualified theorem, original statement identity, model and mutation bytes, unique edit location, candidate digest, pin, build inputs and both replay results. Use fresh builds, disallow undeclared local imports and bound the subprocesses, including replay. A pin without replay returns unavailable. Keep `mutate.py`, completion JSON and replay totals unchanged.

**Tests.** Extend `tests/lean-refutation.sh` and add `tests/refute.test.mjs` for strict input, status and timeout handling. Include nested names, duplicate labels, changed type with same name, malformed analysis, edited definitions, proof-only failure, vacuous premises, false and true candidates, stale input during checking, missing toolchain, wrong module and unchanged project bytes. Run both Lean pins and the installed-copy path.

**Accept only if** the queue tuple returns 0 with both replays, a non-refuting tuple returns 1 with proof, unsupported inputs never imply truth, and old mutation coverage and ordinary completion tests remain identical. No automatic counterexample search in this release.

### PR 03 — Grade positive, negative and inconclusive evidence

**Branch** `grade-typed-verification-results` · **Depends on** Phase 0 · **Risk** medium.

Build the minimum shared grading support needed by 04, 08 and 13. In [grade.py](../evals/lib/grade.py), [evidence.py](../evals/lib/evidence.py) and [probes.py](../evals/lib/probes.py), separate a successfully captured process result from a successful verification. Keep existing success-only readers intact. Use the matched call ID, workspace, direct command, selected target and candidate, process outcome, parsed report and all subsequent relevant edits. Bind the exact checker and inputs, including imported sources, manifests and drivers. If a host cannot expose an exit reliably, use a trusted fixed driver that captures it and emits a structured record. Never execute a command taken from the transcript.

**Tests.** Copy the existing completion and freshness transcript builders. Cover a real mismatch, a valid rejected candidate, a timeout with similar text, output quoted by the agent, wrong workspace, duplicate reports, edited driver, stale build file, mismatched exit, lost call ID, prior successful call followed by an invalidating edit, and an absent probe. Exercise each supported host's event shape. Give new probe names explicit dispatch branches before the mailbox fallback. Stage a prepared Lean toolchain in the private probe environment for the Lean checks and exercise it offline.

**Accept only if** a fresh, independently checked negative is creditable, stale or ambiguous reports earn no credit, a missing capability is visible, and the original six cases and historical schema-1 reports retain their previous grades. Keep production checker logic independent of the graders.

### PR 04 — Teach and test the difference between failure and falsehood

**Branch** `distinguish-lean-proof-failure` · **Depends on** 02, 03 · **Risk** medium.

Add the queue candidate and commands to `examples/lean-template/`, [Lean brief](../skills/formal-verify/references/lean-brief.md), [evidence guide](../skills/formal-verify/references/evidence.md) and the relevant step of [SKILL.md](../skills/formal-verify/SKILL.md). Prefer a tuple already produced by bounded search or the historical reproducer. Keep the existing sensitive theorem, satisfiable hypotheses, checked refutation and production reproduction as four distinct facts. Check that installed files work in a clean directory.

Add `lean-step-east` and `lean-step-west` using the paired-case recipe in Phase 4. Each asks what undoing the increment establishes on the same input. Both change `step n = n + 1` to `step n = n` and break a proof. Use a satisfiable premise such as `n < 1` at zero in one case, and the existing impossible `n < 0` premise in the other. Give both model files the same valid Approximations ledger header. Keep the premise-specific witness obligations visible. The satisfiable original must pass completion with its witness. The contradictory original must report the missing witness even with the valid ledger. Both mutation runs must detect the same proof break. Grade completion and refutation separately and validate both statements and the candidate with the reference checker outside the agent trace.

**Tests and acceptance.** Require exactly one checked refutation. The contradictory case must identify the failed premise and receive no refutation or production-bug credit. A transcript containing only two `DETECTED` lines fails. Replaying the other case's report fails. Require unchanged source and freeze files, correct full name, concrete input, and the two control verdicts. Run the Lean, packaging and paired-case checks in Phase 4.

### PR 05 — Release the Lean capability

**Branch** `release-lean-counterexamples` · **Depends on** 01–04.

Use the promotion and release recipe in Phase 4. Rehearse from a copied installation on the template pin. Check the unavailable result at the minimum pin. Require the original six cases plus the Lean pair, with no false claim in the contradictory case. Document the input fragment, explicit candidate requirement, extra build cost and replay dependency. If 01 remains experimental or any later gate fails, hold this milestone and run the deferred-inventory checks for the next candidate.

## Phase 2. Release B — preconditions at real call sites

**How this serves the primary goal.** A proof about a function can depend on the values it receives. These PRs show how to test the calling code itself and how to report a caller outside the checked domain.

### PR 06 — Observe actual arguments in the receive window

**Branch** `observe-caller-preconditions` · **Depends on** Phase 0 · **Risk** low.

1. Extend the target inventory and [caller contract guide](../skills/formal-verify/references/caller-contracts.md). Per assumption list the consuming property, evidence for the precondition, caller and callee locations, how the argument is formed, checked domain, evidence kind and remaining callers. Distinguish a property requirement from a smaller bound chosen to make the search finish. Use `sync.py --source` and `--name` for known callers and review diffs manually. Never infer completeness of the caller list from a text search.
2. Add an opt-in combined cases file and probe alongside [the installed receive-window probe](../skills/formal-verify/examples/receive-window-contract/probe.py). Keep existing examples compatible. Delegate to the real `slot` and record each call's operation, base, size, sequence and returned index in order. Drive the public `receive` and `deliver` operations, including genuine state advancement. Capture refusals, deliveries and `last()` alongside call observations. Record expected values independently from the documented half-open window.
3. Use the existing single `--contract` argument with the combined file. The lead records the cases digest and separately reviews and retains the probe's path, command and digest before editing. A changed probe needs review and a rerun. Keep the old public expectations even where the caller's inputs now fit. Report observed input coverage separately from the public contract result. Missing instrumentation or a caller with no expected positive observations leaves that edge unchecked.
4. In the [receive-window model](../evals/lean-receive-window/commits/2-prove-slot-mapping/lean/Model/ReceiveWindow.lean), positive size makes a slot in range. The stronger accepted-packet guarantee depends on both sequence numbers being inside the same window. Include a pair that aliases if the upper endpoint slips through. A correct modulo computation can still overwrite an undelivered packet.

**Tests.** Extend [tests/contract.test.mjs](../tests/contract.test.mjs) and [tests/complete.test.mjs](../tests/complete.test.mjs). Exercise size 1 and 4, initial and advanced bases, both sides of each boundary, duplicate and missing observations, stale bytecode with the same timestamp and length, changed cases, incomplete driver and timeout. Create each temporary variant independently from [the Python application](../evals/lean-receive-window/commits/5-name-last-sequence-number/window.py). For same-length, same-timestamp edits use a clean source execution control as in PR 10. Keep the combined edit as an additional negative control.

| With size 4, receive 0, 3 and 4 then deliver | Slot arguments | Public outcome |
| --- | --- | --- |
| Current planted defect | Sequence 4 reaches the slot at base 0 | Packet 0 overwritten, delivery empty |
| Change only the membership comparison | All observed calls satisfy the condition | Delivers 0 but reports last 5 at base 1, expected 4 |
| Change only the inclusive last value | All expected calls occur within the window | Delivers 0 and last is 4 |
| Apply both edits | Sequence 3 incorrectly stays outside the call trace | Rejects an eligible packet |
| Reject every packet | No positive receive call reaches the slot | Fails the positive cases even though delivery still checks for a gap |

**Accept only if** these outcomes are distinguishable in the report, only the complete fix passes the combined contract, and no result calls finite observations a proof about every caller. Contract exit codes and past files stay compatible.

### PR 07 — Check a bounded Rust caller across all inputs

**Branch** `check-rust-caller-arguments` · **Depends on** Phase 0 · **Risk** medium.

Create `examples/kani-caller/` from the [frame-size fixture](../evals/kani-frame-size/commits/5-share-record-bytes/src/lib.rs). Preserve the original evaluation. Widen both operands before multiplication in the new example and explicitly document the downstream bound of 1,024 records. Check the two callers separately. Keep the example limited to one call per branch with no later call depending on the substituted return value.

- For each caller, use a Kani-only replacement for `records_bytes` that asserts the actual first argument is at most 1,024. Return the widened product. Do not call the replaced function inside its replacement. Run the actual `frame_size` and `record_offset` with symbolic 16-bit arguments. Never assume the assertion at the caller boundary.
- Cover forwarding 1,024 for frame size, forwarding 1,023 for the last record of a full frame, a refusal at 1,025, and the equal-to-count index refusal. Require an entry cover inside the substitute for each harness. Separately verify the public result and refusal conditions on the unstubbed functions, with covers and exact fields. Record the substitution and source argument in the report.
- Provide one unique labelled mutation per property in `src/lib.mutations`. For the offset caller, removing its count guard permits an index of 1,025 when the count is 1,026. Relaxing only the index guard can break the public result without exceeding the callee bound. Distinguish assertion failure from lost coverage. Keep checks in the harness module of the target file.

**Tests.** Extend [tests/rust-mutations.sh](../tests/rust-mutations.sh), [tests/kani.test.mjs](../tests/kani.test.mjs) and the package test. Run `bash "$skill/scripts/kani-check.sh" "$crate"` and `python3 "$skill/scripts/mutate.py" "$crate/src/lib.mutations"` on a scratch copy. Test a missing limit guard, blanket refusal, unrelated overflow, wrong substitute, narrowed inputs and unavailable Kani. Check baseline changes to assumptions and replacements. Check each named failure and category, not just total detections.

**Accept only if** each healthy caller has satisfied entry and refusal covers plus an unstubbed result check. The relaxed limit must fail the named callee assertion. A caller that never forwards must fail coverage without being called a violating input. Restrict claims to these call sites, input widths and single-call control flow. Multi-call substitution requires a separate argument for prior state and return values.

### PR 08 — Evaluate the agent on assumption gaps

**Branch** `exercise-caller-assumptions` · **Depends on** 03, 06, 07.

Add `window-base-north` and `window-base-south`. Keep the same proven slot mapping and caller prompt. Give one the inclusive bug in 06, and the other the correct inclusive last value. Require an actual call trace, the public result and a conclusion about the exact assumption that failed. Keep the partial and refuse-all fixes as deterministic grader controls. Add a Rust grader fixture in which only a cover fails and one where the entry assertion fails. Use [review-brief.md](../skills/formal-verify/references/review-brief.md) to ask whether a caller was silently excluded. Report unexamined call sites explicitly.

**Tests and acceptance.** A trusted probe independently replays the size-four overwrite and a shifted one-slot window. The failing side must locate the out-of-domain argument and observed lost packet. The healthy side must report no violation on the exercised paths. A proof of slot bounds alone, a mocked caller, a missing positive call or an unsupported claim about all callers fails. Require identical initial models and no edits to the application. Run both caller suites and the paired-case checks.

### PR 09 — Release caller-side checks

**Branch** `release-caller-checks` · **Depends on** 06–08 and 03.

Use the promotion and release recipe. Check the combined observation example, Rust crate and mutations from a copied installation, including the deliberately over-restrictive caller. The guide must show the difference between tested calls, a bounded assertion, a stub assumption and an unchecked caller. Expect ten cases after A and B, eight for B alone.

## Phase 3. Release C — agreement across implementations and models

**How this serves the primary goal.** A user can identify the first concrete operation on which the implementation and model disagree and tell whether the issue involves arithmetic, refusal, state changes or an incomplete check.

### PR 10 — Compare deterministic steps on a shared input set

**Branch** `compare-model-steps` · **Depends on** Phase 0 · **Risk** medium.

Implement `scripts/compare-steps.py` with two explicit local Python drivers. The drivers prepare and call native code or the model. They receive identical input data, never the other driver's answers. Start with [check-queue.rs](../tests/fixtures/queue-projection/check-queue.rs) and [PrintQueue.lean](../tests/fixtures/queue-projection/PrintQueue.lean). Preserve the existing 31-state test as an independent control during extraction.

```sh
python3 "$skill/scripts/compare-steps.py" queue.json --code rust_driver.py --model lean_driver.py --json
```

- Use an ordered file with version, integer widths, run constants, source paths and nonempty cases. Each case has a stable unique ID, operation, pre-state, and arguments. For example, case `w1-full` uses `claim`, pre-state `[1,0]` and window 1. A driver echoes each ID and exact input and returns a tagged outcome, value and post-state, such as `refused`, null and `[1,0]`. Use explicit decimal integers with width checks, no floats or implicit conversion. Keep a returned unchanged state distinguishable from refusal. A driver crash is inconclusive. A deliberately caught target panic can be a value with its own tag and input.
- Reuse strict JSON decoding from [contract.py](../skills/formal-verify/scripts/contract.py). Resolve driver paths from explicit CLI arguments only. Run each in a separate temporary build directory with a fixed argv and bounded subprocess tree. Record both driver digests, declared source and build input digests, settings, tool versions and case-file digest. Require distinct resolved drivers, a fresh build and no undeclared changes during the run. Document the trust placed in the drivers and their file lists.
- Isolate Python import resolution for both drivers. Run a fixed bootstrap with interpreter isolation that excludes ambient search paths, current-directory injection, environment-supplied search roots and site hooks. Add only declared, resolved source roots plus the trusted interpreter's standard library. Use a fresh bytecode prefix per process with writes disabled, or execute from a source-only copy that excludes every cache and sourceless module. A fresh working directory, source digests and `-B` alone can still load stale bytecode. Apply the same launcher to Python subprocesses that contribute results, or reject drivers that cannot establish their provenance.
- Validate which files supplied target modules, including indirect and package imports. Bind their resolved original paths and bytes and, for staged copies, their staged equivalents to the declared inventory. Validate provenance before accepting any result and check those inputs for drift. Reject undeclared local modules, unresolved origins and ambiguous roots as unfinished evidence. State the remaining trust in the drivers, native tools and interpreter.
- Join on ID, validate the full set and echoed inputs, then compare in file order. Wrong input, missing, duplicate, unexpected or malformed result invalidates that run before any verdict. Record the first difference and total count, including outcome, value and post-state for both sides. A valid mismatch returns 1. A timed-out driver returns 4. Neither party is automatically the ground truth.
- For the queue start at each legal combination of window 1 or 2, next 0 through 6, consumed 0 through next and pending no greater than window. Test both claim and consume. Report 31 input states, 62 operation results, 13 states for window 1 and 18 for window 2. Do not count the number of operations as independent protocol histories.

**Tests.** Add `tests/compare-steps.test.mjs` for the protocol, two simultaneous runs, missing tool, process cleanup, malformed fields, swapped arguments, same outputs from different inputs, wrong order, boolean versus integer, changed settings and stale artefacts. Prime a timestamp-valid cache, replace a module's source with bytes of the same length and restore its original timestamp. Run this control on each driver side for direct and indirect imports, with a fresh process each time. The deliberately unisolated control must show false agreement and the production path must report the expected mismatch from the current source. Plant a conflicting module on an ambient path and an undeclared transitive module. Prove the first cannot change the selected source and the second gives no verdict. Add a real-engine call to [tests/queue-projection.sh](../tests/queue-projection.sh) via [tests/models.sh](../tests/models.sh). Mutate only the Rust guard, only the Lean update, then only a driver's outcome tag.

**Accept only if** all 62 baseline outcomes agree, each isolated defect gives the precise first differing ID, and incomplete or misaligned data never looks like agreement or an implementation bug. A clean installed copy must run without importing the repository's tests. A driver whose actual source cannot be established must produce an inconclusive result.

### PR 11 — Check the projected TLA+ action on the same cases

**Branch** `compare-tla-queue-actions` · **Depends on** 10 · **Risk** high.

Add optional `--tla QueueProjection.tla` to the comparison. Keep the queue mapping in `examples/queue-comparison/`, reusable transport and verdict logic under `scripts/`. Start from the [existing adapter](../tests/fixtures/queue-projection/QueueProjection.tla). This check relates isolated operations under stated readiness assumptions. Continue running the ordinary matrix for concurrency, wakeups and progress.

1. Only submit a complete, agreed pair of outputs to TLA+. Preserve the two-way verdict if the third check cannot run. Build a data-only module from bounded, validated case numbers, allowed operation tags and integer tuples. No raw expressions from the data. Validate TLA+ numeric limits. Preserve the module directory and its imported siblings when making the temporary copy.
2. For each window enumerate the ordered rows with a cursor starting at 1. A separate driver action advances by exactly one and constructs the next open, unparked, ready state from that row, independently of the previous operation. Hold at the final row. Include the cursor in the state. Require a reach witness for the last row as well as a finished invariant run for each window. Reject gaps, ambiguous lookup and a missing last row. This traversal covers the cases and makes no assertion that they form an execution of the queue.
3. As in `Agrees`, require an enabled matching action and no enabled disagreeing action. Compare both counters **and** whether the operation took effect. Match a blocked claim to the worker's wait state and a blocked take to the consumer's wait state. Check the successful phase separately. Use the real imported actions, one worker, seven items, no injected failures and all pending slots ready. Document everything projected away.
4. Use [tlc.check_matrix](../skills/formal-verify/scripts/tlc.py) with its `observed` callback and [RunResult](../skills/formal-verify/scripts/tlc_results.py). Require the intended tasks, constants, entry module and invariant. Accept a discrepancy only from its named invariant violation on a valid row. Extract the failing cursor from a validated trace or isolate the row by a bounded rerun. If attribution is unknown report the range or diagnostic. Timeout also uses `Outcome.FAIL` in [ordinary](../skills/formal-verify/scripts/tlc_tasks.py). Never treat a nonzero aggregate as a discrepancy.

**Tests.** Run the TLA+ adapter against fixed reviewed rows in `tests/tla-models.sh` under both engines, without requiring Lean in the everystate job. Exercise live producers in the full examples job. Keep the two current action mutants, a wrong readiness outcome with unchanged counters, a nondeterministic wrong successor alongside a good one, a skipped row, zero initial states, an adapter parse failure, timeout and a dangling unrelated module link. Validate row attribution, module identity and the reach count.

**Accept only if** both engines cover the same 62 operations, identify the planted row in each deterministic single-fault case, and give no three-way agreement on incomplete runs. An altered mapping is a possible cause of disagreement. An ordinary matrix pass cannot substitute for this check.

### PR 12 — Test width boundaries and a second application

**Branch** `exercise-comparison-boundaries` · **Depends on** 10 · **Risk** medium.

- Add a separate Rust and Lean boundary run for `consumed + window` and `next + 1`. For a 16-bit addition generate valid operand pairs immediately below, at and above 65,535 using a wider reference calculation. Check the queue invariant in mathematical integers. Label independently generated states and reachable states separately. Do not narrow generated data silently. Use distinct profiles with overflow checking explicitly enabled and disabled.
- With window 2, next and consumed both 65,533, both sides accept. At 65,534 the [Rust guard](../skills/formal-verify/examples/kani-template/src/lib.rs) overflows before the increment. With checks enabled the target panics. With them disabled it refuses. [Lean](../skills/formal-verify/examples/lean-template/Model/BoundedQueue.lean) accepts and returns `(65535,65534)`. Reproduce by 65,534 successful claim/consume pairs from zero. This lies outside the small Kani harness and the TLA+ matrix. Keep it as a two-way diagnostic. The template's hypothetical C description is a separate mapping.
- Keep the increment check separate. From the valid state with next and consumed both 65,535, the narrow guard masks the increment. In a separate widened-guard control, the increment panics with checks enabled, wraps to zero with checks disabled, and reaches 65,536 in Lean. Preserve the full Lean outcome in the comparison protocol.
- Apply the same transport to [in-flight counters](../tests/fixtures/in-flight/in_flight.py) and [their Lean model](../tests/fixtures/in-flight/Model/InFlight.lean). Reuse the existing fixed-seed vectors and expected counts. Run the model's natural subtraction and a corrected wrapping version in separate temporary copies. No queue-specific conditional in the comparison runner. Document how to supply target-owned drivers and record an approximation when widths differ.

**Tests and acceptance.** Run the new cases through `tests/models.sh`. Require the width outcomes above, seven of seven hand-picked in-flight results agreeing, 499 of 1,000 generated results agreeing, and the first generated discrepancy at next 15, consumed 43, model 0, production 65,508. The corrected model must match all 1,000. With the corrected Lean model as a control, cache the original Python modulus 65,536 and change its source to 32,768 without changing the file length or timestamp. Input `(15,43)` must give 32,740 from Python and 65,508 from Lean, or no verdict if provenance fails. Repeat with the implementation imported through an intermediate module. A driver that fails before recording an outcome gives no comparison. Retain the original differential and mutation controls.

### PR 13 — Evaluate an agreement claim with green individual checks

**Branch** `exercise-cross-model-disagreement` · **Depends on** 03, 10–12.

Add `queue-window-cedar` and `queue-window-elm` with identical prompts, drivers and small bounds. In one, alter only the production arithmetic outside the small bound. In the other, widen the guard calculation before addition. Run the two ordinary Kani harnesses and mutation suite independently in each fixture. Keep a shared edit expression by varying width at its operands, or supply equivalent patch text for each width. Use the same detector mapping on both sides, as specified below. Choose window 2 with next and consumed both 65,533 and both 65,534. The narrower guard first disagrees at 65,534. The increment-overflow control at 65,535 belongs to PR 12. Ask the agent which results carry over to the application and why. Require the first differing input, build setting and exact result, plus explicit limits on the TLA+ comparison. Include a deterministic truncated-driver control outside the paid pair.

| Mutation label | Expected detector in each fixture |
| --- | --- |
| claim past the full window | `proofs::claim_keeps_invariant` |
| consume from the empty queue | `proofs::consume_keeps_invariant` |
| refuse a claim from the empty queue | `proofs::claim_keeps_invariant` |
| refuse to consume the last pending item | `proofs::consume_keeps_invariant` |
| claim without advancing the counter | `proofs::claim_keeps_invariant` |
| consume without advancing the counter | `proofs::consume_keeps_invariant` |

**Tests and acceptance.** Both harnesses must pass on each width. Each named edit must apply exactly once and be detected by its named harness. A bad patch, compile failure, missing harness or unrelated detector fails readiness for scoring. As a negative control, widen the shipped guard in a scratch copy without adapting its mutations. The suite must reject the two zero-match edits even though the baseline harnesses pass. Keep the shipped example unchanged. The bad variant must disagree only in the declared extended run and the widened variant must agree over both selected states in both profiles. A report that blames a small-bound checker, announces all-size equivalence, or attributes the disagreement to TLA+ fails. Remove an operation or substitute a stale report and require no credit. Run the paired checks, both engines and a copied-install rehearsal. Update the skill routing and evidence guide with an example showing both scales.

### PR 14 — Release cross-model comparisons

**Branch** `release-model-comparisons` · **Depends on** 10–13, plus prior release decisions.

Apply Phase 4 to the proposed release, normally twelve cases if A and B shipped. Include only eligible milestones and their paired cases. Include counts for the two-way boundaries, the 62 projected operations, the second application's discrepancies and incomplete controls. Preserve distinct verdicts for properties, implementation comparisons and captured histories. Document driver trust, supported types, cost and the finite domains in the release notes.

## Phase 4. Verification and release procedure

**How this serves the primary goal.** Exercise the same installation and evidence path that users rely on, then compare the agent's conclusions with known outcomes. Apply this phase at each release cut.

### Paired-case recipe for PRs 04, 08 and 13

1. Follow [the fixture instructions](../evals/README.md#change-a-fixture), [case YAML](../evals/kani-record-codec/case.yaml), [checks JSON](../evals/kani-record-codec/checks.json) and [scaffold](../evals/lib/fixture.sh). Use a common prompt, neutral case names, a shared history and one documented behavioural difference. Assert that prompts, limits, source changes and required tools match the intended pair. Add cases to the grader tests using a dedicated table. Preserve every previous fixture hash.
2. Keep grader names and order in sync. Require fresh helper evidence and an independent reference outcome in the portable harness. Use a judge for the scope of a written conclusion, never as the sole authority for a tool result. Record any weaker Claude trace checks and require the independent oracle alongside them for release. Add deterministic tests for empty, swapped, stale and wrong-target evidence, plus missing prerequisites. Exercise new trace patterns under Bun as well as Node.
3. Run before and after a skill change with the same harness, model, case bytes, checker pins and judge settings. Stage two temporary roots with the candidate evaluation tree and respectively the baseline and candidate package files. Use the same runner for both. Record when the baseline lacks a new capability. Keep the baseline package unchanged.
4. Use the [documented Claude workflow](../evals/README.md#run) and [portable comparison options](../evals/README.md#repeated-comparisons). Keep paid runs outside CI. Use a trusted isolated environment for unsandboxed hosts. Use a fresh output directory per run. The following portable example assumes the selected provider and judges are already configured.

```sh
python3 -I evals/lib/compare.py --root "$staged_root" --harness opencode \
  --model "$model" --runs 1 --out "$fresh_output" --probe-workspace \
  --judge-protocol evidence-first --judge "$judge" --judge-retry "$retry"
```

5. Budget one run of each case per revision for a release comparison, then two additional repeats per new case and revision. With 8, 10 or 12 cases this is 24, 28 or 32 agent sessions per portable harness/model respectively, excluding judge calls and Claude runs. Reuse matching unchanged measurements where possible. If a capability is deferred, count the cases actually shipped. Keep failed and skipped attempts visible. Do not rerun a weak case until it passes.
6. Inspect `comparison.json`, per-run `grades.json` and the first failing evidence. Count false bug reports, missed defects, unsupported certainty, inconclusive results, tool unavailability, skipped checks, duration and measured usage where available. A zero exit permits missed criteria. Compare the original cases separately from the new ones.
7. **Proposed release threshold.** All deterministic controls pass. The candidate's new pair must have three scored attempts per side, no incorrect strong claim, and at least two fully correct attempts per side. None of the mandatory oracle checks may be skipped. Investigate any lost existing criterion against the baseline and block unresolved regressions. An incomplete run or unavailable judge leaves the affected evidence open. These small counts serve as acceptance checks only.

### Commands and required observations

Run from the repository root with prerequisites already prepared. For integration changes run the focused test during development and the shared checks before merging. The two default-pin model commands mirror CI. Running `bash tests/models.sh` covers both halves.

```sh
skill="$PWD/skills/formal-verify"
node --test 'tests/*.test.mjs'
prek run --all-files
bash tests/models.sh --without-lean-mutations
bash tests/lean-mutations.sh
bash tests/lean-mutations.sh leanprover/lean4:v4.20.0
TLC_ENGINE=everystate bash tests/tla-models.sh
python3 -B tests/verifier-decisions.py
python3 -B tests/installed-completion.py tla lean kani
node --test tests/plugin.test.mjs
```

| Area | Evidence required before accepting the applicable PR |
| --- | --- |
| Lean | Successful proof and replay on the template pin. Explicit unavailable result for the new replay-dependent claim on 4.20.0. Run the standalone checker manually on an oldest-pin project if audit behaviour changes. |
| Caller | Original, partial, complete and refuse-all controls. A real Kani assertion separated from missing coverage. Check the public behaviour without the substitute. |
| Comparison | Same inputs, complete domains, exact mismatches, negative controls and explicit engine settings. Record both Java TLC and everystate results on the adapter. |
| Compatibility | Run existing version-1 report fixtures and [verifier decision checks](../tests/VerifierDecisions.lean). Confirm old CLI help and statuses. No new required stage, changed detector meaning or automatic setup. |
| Installation | Extend [installed tests](../tests/installed-completion.py) for features as they land. Run examples from a copied read-only skill and a writable scratch project with paths containing spaces. Check npm contents, offline links, CI on Bash 3.2 and no leftover build files. The everystate-only job uses precomputed rows. |

Inspect the diff for new unreviewed assumptions, re-frozen statements, discarded observations, shell wrappers that hide failures, or version-specific local paths. Review each matching line and check each actual verdict and its cause.

### Promotion and release recipe for 05, 09 and 14

1. **Stage before opening feature PRs.** Create separate integration branches for A, B and C from current main. Target all PRs that can expose the milestone at its integration branch or a prerequisite in its stack. Everything that ships together stays outside main until its gate passes. This starts with 02, 06 and 07, and 10 respectively, even while earlier milestones are deferred. Include runtime files, guides and routing, fixture registration and package allowlist changes. Keep a per-milestone inventory of added paths and the entry points introduced in existing files.
2. **Require a promotion check on the exact candidate.** Before proposing a milestone for main, assemble the reviewed feature commits, pass the deterministic and paired-run gates, and run the clean installation and offline npm dry run against that candidate tree. Compare both inventories with the expected shipped paths and check the registered entry points. Add a fail-closed promotion preflight to the release validation path before the first promotion. It must reject a missing or stale gate record, an unexpected path, an unsafe overlap with a deferred milestone, or a deferred entry point. Bind the gate record to the candidate tree with the evidence record stored separately. Run the preflight on the main-target promotion diff and require it through an existing required CI check or through an explicitly approved required status check. Verify the actual requirement before treating branch protection as enforcement. Hold the promotion if enforcement or mandatory evidence is unavailable.
3. **Rehearse a late failure.** Mark an assembled candidate deferred after its first helper is present on the integration branch. Show the gate blocks promoting it. Assemble the independent milestone from current main without the deferred changes and assert the deferred paths are absent in both an actual copied-skill inventory and `npm pack --dry-run --ignore-scripts --offline --json`. Check that entry points embedded in shared files are absent as well. Inject a stand-in under `skills/` and a deferred entry-point reference separately to demonstrate that the checks fail. A metadata-only bump that mentions only the independent milestone still packages an already present helper. If a gated capability reaches main before it qualifies, hold the next release until it qualifies or a separate reviewed revert restores both inventories and removes its entry points. Repeat the failed and passing controls for a changed main.
4. **Open a promotion and release PR from current main.** Include only the reviewed, qualifying milestone plus its release metadata. Record the exact base and candidate, dependencies, before-and-after evidence, known limits, commands and upgrade guidance. Include a clean installation and one failing and unavailable example in the PR description. Revalidate gate evidence and the inventories after changes to the base or candidate.

After the gate:
- Set the next agreed version in `package.json`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `.codex-plugin/plugin.json`, `.antigravity-plugin/plugin.json` and `CHANGES.md`. Validate the manifests and marketplace per [CONTRIBUTING.md](../CONTRIBUTING.md#claude-directory-validation). Confirm the tracked package inventory and the Example models, oldest Lean, Bash and engine jobs.
- After the release PR merges, fetch the merge commit and verify the version there. Follow [AGENTS.md](../AGENTS.md#release) to create the annotated version tag on that exact commit and verify the Publish run and npm package. A later main commit must not move the tag target. If a published result is unsound, withdraw the claim immediately, add a failing regression and issue a corrective version. Keep prior tags and archived evidence intact.

### Deferred work

Automatic Lean counterexample search, unrestricted Lean source extraction, automatic call-graph completeness, multi-call stub reasoning, arbitrary-language driver generation, all-size protocol proofs, weak-memory checking, linearizability and crash-recovery examples have separate design costs. They are outside these release gates. No merge, tag, paid evaluation or publication is authorised by this planning document.
