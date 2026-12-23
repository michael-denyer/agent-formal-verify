# Evidence meanings

Include the matching meaning from this table where each kind of evidence first appears in a reply, pull request or document:

| Evidence | Meaning to give |
| --- | --- |
| TLC passes | TLC tried every ordering of the modelled steps at the listed small sizes and found none that breaks the property. The SUMMARY line's state total is the size of that search, not a count of real runs. |
| everystate passes | The native `everystate` engine tried every ordering of the modelled steps at the listed small sizes (using `-lncheck final` for liveness) and found none that breaks the property. The runner uses in-memory storage and needs no JVM. Report the engine version. Compare speed only when both engines were timed on the same workload. Use Java TLC for an authoritative TLC/SANY verdict because everystate skips some SANY semantic checks and can produce a different liveness counter-example. |
| History matches | One execution of the model admits the whole recorded history under the stated mapping and bounds. |
| History mismatch | An exhaustive search could find no execution that admits the validated history under the stated mapping and bounds. Check the instrumentation, abstraction and model before attributing the discrepancy to the implementation. |
| History inconclusive | An incomplete capture, ambiguous order or incomplete search leaves conformance undetermined. Give the reason and the checker's diagnostic when available. |
| Kani passes | Kani checked every input within the stated bounds and found no violation. Larger inputs are not covered. |
| Lean passes | Lean proved the property for every input, under the listed assumptions. |
| Kernel replay passed | Lean's kernel checked every declaration of the built modules a second time, including any that a command added without a check. `unavailable` means the pinned Lean has no `leanchecker`, so this second check did not run. `not_checked` means the replay did not finish: the check fails, but the kernel has not rejected anything. |
| Witness checked | A Lean proof shows that some concrete values satisfy all of a property's hypotheses at once, so the property is not true merely because nothing meets its conditions. `absent` and `unavailable` mean this was not checked. Through an `over` or `divergent` Approximations entry, the values may be ones the code never holds. |
| Approximations `exact` | By the modelling agent's reading, the model gives the code's result on every input its callers can pass, so a proof about it carries over to the code. The differential vectors test that reading on their inputs. |
| Approximations `over` | The model allows every result the code gives, and more. A proof that every result the model allows meets the property carries over to the code; one that a step succeeds does not. A witness, an example or a counter-example may use a result the code cannot produce until a reproduction confirms it. |
| Approximations `under` | The model keeps only some of the code's inputs or paths. A proof covers only those; a counter-example on them is one the code can show. |
| Approximations `divergent` | The model's result differs from the code's on the inputs the entry names. Neither a proof, a witness nor a counter-example says anything about the code on those inputs, or on any later state a trace reaches through them. |
| `LEDGER absent` | The model's header does not record how closely it follows the code. |
| A bounded search passes | Every input up to the stated bound was tried. |
| Mutations detected | Deliberate bugs were planted in copies of the model, and the checks caught each one. For Lean, this shows that existing proofs fail, not that the mutated statements are false. |
| `counterexample_checked` | The inputs satisfy the mutated theorem's hypotheses and violate its conclusion. Lean also checked the opposite result for the original model. |
| `candidate_rejected` | Lean ruled out this tuple as a counterexample. Name the failed premise or the conclusion that still held. Other tuples remain open. |
| Past fix detected | The checks fail on the behaviour before a recorded bug fix. For Lean, report proof sensitivity separately from whether a checked counterexample establishes that the property rules out that bug. |
| Specification unchanged | The baseline comparison preserved each recorded run's inputs and checks, reach check's selected inputs, property and fairness definition, action subscript such as `vars`, statement record, qualified Kani harness name with its `should_panic` and `unwind` attributes and the `cfg` attributes in its file that can switch it off, each copy of a harness that Kani compiled with the module path that loads it, and the text of each module that holds a Kani harness, apart from comments and layout. That text includes every helper, `impl kani::Arbitrary`, `use`, `const` and macro call in the module, since each can shadow a function that a glob import brings in, and leaves out only a new harness that no recorded code names. It also preserved each Kani assumption, cover and stub outside those modules. It does not cover other code outside those modules, or a `cfg` outside the harness file that Kani's build still satisfies; `git diff` does. |
| UNAVAILABLE | The tool could not run. This target was not checked; give the printed remedy. |
| reproduced | A deterministic test or race-detector run fails on the production code. |
| reachable at shipped settings | The shipped constants and callers permit the counter-example, but no production reproduction has confirmed it yet. |
| model-only | The counter-example needs a configuration or caller the shipped code does not use. |
| Counter-example | A step-by-step schedule or an input that breaks the property. |

## Check a Lean counterexample

Use this optional check when asked whether a specific mutation makes a theorem false. Start with a concrete input from a bounded search or a past failure. The helper checks one tuple. It does no search.

For example, the [queue candidate](../examples/lean-template/claim.json) asks about a window of one with one unconsumed item. The original queue refuses the claim. The mutated guard permits a second item, so the invariant fails. Set `skill` to the absolute path of the installed `formal-verify` directory and run from a new writable directory with the template's Lean toolchain installed.

```sh
cp -R "$skill/examples/lean-template" queue
python3 "$skill/scripts/refute.py" queue/Model/BoundedQueue.mutations queue/claim.json --json
```

Expect `counterexample_checked` for `BoundedQueue.claim_keeps_invariant`. Check the exact mutation label, the fully qualified theorem, the ordered inputs and both kernel replays. Retain the candidate and report if you need to reproduce the result. A production claim still needs a separate run on the code.

For another target, give a version 1 candidate with the same fields. Supply natural numbers and flat records of naturals in theorem argument order. The helper checks a public frozen theorem in a standalone template project, requires a fresh proof failure for that theorem and builds separate proofs for the original and mutated definitions. It checks the conjunction of all premises and the negated conclusion.

A checked refutation exits 0. A rejected tuple exits 1. Invalid input (2), unavailable tools (3) and unsupported or unfinished checks (4) leave the request unresolved. Follow the diagnostic and rerun. A pin without kernel replay cannot certify a tuple. Report the ordinary completion result separately even when it says `COMPLETE`.

## Search a finite Lean input domain

Use the optional search when you have a frozen theorem and a named mutation in a trusted standalone Lean template project. From a fresh writable directory, copy the installed template and run the search with its pinned Lean toolchain installed.

```sh
cp -R "$skill/examples/lean-template" queue-search
python3 "$skill/scripts/search-lean.py" queue-search/Model/BoundedQueue.mutations \
  queue-search/search-domain.json --out queue-search-result
```

The [example request](../examples/lean-template/search-domain.json) uses inclusive natural number ranges in theorem argument order. For each flat record argument, give one range per field in declaration order. The command defaults to 256 tuples and allows up to 4,096. The end-to-end deadline defaults to 120 seconds. Set `--timeout` to change it, up to 600 seconds. The example request can take more than 90 seconds on a busy machine.

Exit 0 retains a checked `candidate.json`, its refutation and a result report. Replay that candidate with `refute.py` in a fresh writable copy using the same mutation file and pin. Check that the theorem, edit and proof identities match. The search report's edit fields `offset`, `before_sha256` and `after_sha256` correspond to `byte_offset`, `old_sha256` and `new_sha256` in the `refute.py` report.

Exit 1 retains the complete tuple inventory and a kernel-replayed certificate under the exact stated inputs and edit. Its claim covers the requested finite domain. An invalid request exits 2, unavailable tools exit 3, and a search that is over the tuple limit, unsupported or past its deadline exits 4. A search stopped by a signal ends with that signal and prints no report; a shell shows status 130 for Ctrl+C and 143 for `SIGTERM`. Report an inconclusive search separately from a certified finite miss.

## Agreement at two scales

The [queue comparison](../examples/queue-comparison/README.md) checks 62 isolated operations with windows 1 and 2 and counters through 6. A successful TLA+ projection covers the selected counters and operation phase with one worker and ready pending slots. Record the final row for each window. Kani separately checks the two bounded Rust harnesses. Six detected mutations show which edits the harnesses catch.

Then compare Rust and Lean alone. With window 2 and both counters at 65,533, both accept a claim. At 65,534 a 16-bit guard sum overflows. Checked Rust panics and wrapping Rust refuses the claim because the sum wraps to zero. Lean accepts and returns `(65535, 65534)`. Widening the sum before addition makes these two cases agree in both profiles. The later increment still uses 16 bits. Keep these results separate from the TLA+ projection and report the first difference with the input, overflow setting and both outcomes.
