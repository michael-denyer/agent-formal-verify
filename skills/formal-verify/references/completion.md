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
reach checks. A matrix symlink must resolve within the model's directory so
the checker and mutation runner resolve paths from the same base. When the
target has no applicable reach requirement, give the reason from its target
row with `--no-reach 'reason'`.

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
preconditions. A missing Lean kernel replayer still prints its separate
unavailability message, as it does in the ordinary checker.

For any existing target, use the digest from the pre-edit baseline. If a
specification correction or move was accepted under the skill's baseline
procedure, use the new digest recorded for that decision. The helper compares
the exact target entry in the record. A missing entry, digest mismatch, changed
surface or `NOT CHECKED` comparison leaves the target incomplete.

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

Put the probe command and its arguments after `--`. The helper passes them
as separate arguments and prints the caller checker's verdict. A contradiction,
invalid input, missing evidence or inconclusive probe leaves the target
incomplete. Use `--no-contract 'reason'` when no caller contract applies, and
report an evidence gap when one applies but could not be recorded or rerun.
Each completion command requires one of these options.

The final line is `COMPLETE <target>` on success (exit 0). An incomplete check
exits 1, or 3 if a required tool is unavailable and there was no independent
failure. An invalid invocation exits 2. Report the individual failure or
unavailability lines alongside the evidence that was obtained. Keep using the
standalone helpers for initial checks, targeted diagnosis and CI.
