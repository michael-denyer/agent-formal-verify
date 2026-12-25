# Completion check

Run `python3 <skill-dir>/scripts/complete.py` from the target repository. It runs
the current checker and mutations for one target and prints their evidence.
Use it for the final rerun once the files are stable. Reuse the same engine,
toolchain and temporary directory settings as setup. A run can take as long
as separate checker and mutation runs and can replace those final commands
for the target. Keep the whole-project Lean and whole-crate Kani checks in
step 3, and run any individual helper commands the user requests. Rerun the
completion check after a change to its files, settings or requirements.

Keep the initial baseline digests and fix list in the target inventory. For
TLA+, also record the boundary states that require checks and their matching
reach operators. Use those requirements when invoking the helper.

For a new TLA+ model with two required boundary states and no fix commits:

```sh
python3 <skill-dir>/scripts/complete.py tla/Queue.tla --new --no-fixes \
  --reach Full --reach Closed --no-contract "$no_contract_reason"
```

Name each required reach operator. Each must have a run in the target spec's
section of its adjacent matrix. The helper runs the entire matrix with all
reach checks. A matrix symlink must resolve within the model's directory.
The mutation checks use that same matrix, even if the mutation file is a
symlink. When the target has no applicable reach requirement, give the reason
from its target row with `--no-reach 'reason'`.

If the model is a symlink, the helper checks the file that it leads to. The
check fails when a TLA+ symlink has a different version of an imported module
beside it, or when a Lean symlink leads to another Lake project. Two kinds of
symlink are checked in their own folder instead, with the mutations beside them:
a TLA+ symlink with its own matrix, and a symlink that takes a Rust file, or the
folder around it, out of its crate.

For an existing Lean model that must replay a fix, use its statements digest
from the target row and the fix's short or full Git hash:

```sh
python3 <skill-dir>/scripts/complete.py lean/Model/Window.lean \
  --baseline "$record_file" "$window_digest" --fix "$fix_commit" \
  --no-contract "$no_contract_reason"
```

The same command works for an existing Kani target. Pass the Rust file holding
the harnesses, such as `src/lib.rs`. The Kani check requires passing harnesses
with satisfied covers from that file. The Lean check requires each public
theorem the audit identifies to have a checked witness or a
`WITNESS no-hypotheses` verdict. Freeze every public property so the mutation
runner can require coverage for it. The no-hypotheses verdict covers a theorem with no explicit
proposition binders. Read the theorem's types and definitions for implicit
preconditions. Lean completion also requires an Approximations section in the
model's header, which the Lean checker reads and fails when it is malformed;
`LEDGER absent` leaves the target incomplete, also for a model from an earlier run. It also requires kernel replay
with a pin that ships `leanchecker`. Lean 4.20.0, the oldest pin the standalone checker
supports, ships no `leanchecker` and leaves completion unavailable.

For any existing target, use the digest from the pre-edit baseline. If a
specification correction or move was accepted under the skill's baseline
procedure, use the new digest recorded for that decision. The helper compares
the exact target entry in the record. A missing entry, digest mismatch, changed
surface or `NOT CHECKED` comparison leaves the target incomplete. See the
[baseline helper reference](helpers.md) for updating a pre-format-5 record.

Pass `--fix` once per fix in the target row, or `--no-fixes` if the row lists
none. Each fix must resolve in the target repository's history and have a
detected mutation with its short or full hash as a separate word in the label.
Use one mutation per required fix.
Check that the edit actually restores the old behavior. Detection means the
same thing as in the standalone mutation helper, including its distinction
between a Lean proof that breaks and a counterexample to the theorem.

When the target has a [recorded caller contract](caller-contracts.md), rerun it
with its reviewed probe and pre-edit digest, or the digest of an accepted
contract change. For example, add the recorded contract to a new TLA+ target:

```sh
probe_cache=$(mktemp -d)
python3 <skill-dir>/scripts/complete.py tla/Queue.tla --new --no-fixes \
  --reach Full --contract "$cases_file" "$contract_digest" \
  -- python3 -B -X "pycache_prefix=$probe_cache" probe.py
```

Put every `complete.py` option, including `--json`, before `--`. Put the probe
command and its arguments after `--`. The helper passes them as separate
arguments and prints the caller checker's verdict. A contradiction,
invalid input, missing evidence or inconclusive probe leaves the target
incomplete. Use `--no-contract 'reason'` when no caller contract applies, and
report an evidence gap when one applies but could not be recorded or rerun.
Each completion command requires one of these options.

The final line is `COMPLETE <target>` on success (exit 0) and
`INCOMPLETE <target>` on a failed or unavailable check. A failure gives exit 1.
If a required tool is unavailable and no check failed, the exit is 3.
An unexpected error that stops the helper exits 4 without a final line or JSON
object, and its traceback and an `INCONCLUSIVE` line go to stderr. Some errors,
such as a file that cannot be read, end only one check. That check then counts
as failed, with the error text in its `FAIL` line.
An invalid invocation exits 2. Report the individual failure or
unavailability lines alongside the evidence that was obtained. Keep using the
standalone helpers for initial checks, targeted diagnosis and CI.

## JSON results

Use `--json` to capture a concise result for a script or a review with limited
context. The helper writes one JSON object to stdout and sends the normal
diagnostics to stderr. The exit codes are the same as in text mode.

```sh
python3 <skill-dir>/scripts/complete.py tla/Queue.tla --json --new --no-fixes \
  --reach Full --no-contract "$no_contract_reason" > verification.json
```

The object has `schema_version: 1`, the absolute `target`, its `language`
(`tla`, `lean` or `kani`), a top-level `status` (`complete`, `incomplete`
or `unavailable`), and `checks`. Start with the status and any failing or
unavailable check, then use its reason and individual results to report the
evidence obtained. Invalid command syntax exits 2 before producing a report.

Each check has a `status` of `pass`, `fail`, `unavailable`, `not_required`
or `not_checked`. Fields for work the checker did not reach are omitted.

- `checker` identifies the engine when it starts. For TLA+ it lists ordinary
  `runs`, `reaches` and `actions` with their actual outcomes and spec paths.
  The `spec` field identifies the resolved source file, and `module_path`
  identifies the entry module beside the imports that the checker used.
  A matrix task reports `run` and `constants` even when the label or bindings
  are empty.
  `search_finished` records whether the engine confirmed an exhaustive search.
  A finished search can report zero `states` and still leave the check incomplete.
  Each reach witness includes a numeric `transitions` count, which is zero
  for a witness in an initial state. An action verdict with status `note` gives
  the engine's reason for leaving action coverage undecided.
  For Lean, `proof` covers the build and declaration audit, `statements`
  records the frozen comparison, and `witnesses` lists theorem verdicts.
  `kernel_replay` reports replay separately: `pass`, `fail` when `leanchecker`
  found a problem in a module, `not_checked` when the replay did not finish,
  which also fails the check, or `unavailable`.
  `ledgers` lists the target's Approximations section with its `source` and
  `status` (`recorded`, `absent` or `invalid`). A `recorded` section adds its
  `entries`, each with `class`, the fully qualified `declaration`, `location`
  and `reason`, and an `invalid` one its `problems`, each with `line` and
  `problem`; an `absent` one has neither.
  For Kani, `harnesses` gives each harness verdict, unwind bound and any cover
  verdicts returned by Kani. When Kani compiles other code than the crate ships,
  `differs_under_kani` gives the `file`, `line` and `code` of each place.
- `reach` gives the requested TLA+ operators and whether the target spec
  witnessed each one. The requirement also depends on the matrix check
  passing, even when an individual reach was witnessed.
- `mutations.results` lists observed `detected`, `missed` or `error`
  outcomes. A detection includes a `causes` array with the `kind` and identifying
  `check` of each result that counted. TLA+ records a `property_counterexample`
  with the reported violation, or `reach_lost` with the exhausted run's state
  count. Both TLA+ causes give the same `spec`, `module_path`, `run` and
  `constants` fields as the checker's matrix tasks.
  Kani records `assertion_refuted`, `property_refuted` or `cover_lost`
  with the check's category, status and description. Lean records
  `proof_sensitivity`, `guard_failed` or `example_failed`. The Lean proof
  result means an existing proof breaks. Several causes can count for one
  mutation. Rejected or inconclusive mutations do not record any causes.
  `mutations.uncovered` appears once coverage is checked.
  `replay.fixes` gives the outcome for each required fix commit and lists
  its detecting mutations when found.
- `baseline` and `contract` give the comparison outcomes, absolute record paths
  and digests when requested. A baseline `error` means the comparison could
  not finish.
  A caller probe that could not start reports `status: unavailable` and
  `completion_status: fail`, which leaves completion incomplete.
