# Helpers

Run the helpers from the target repository with `bash` or `python3`. Set `<skill-dir>` to the installed `formal-verify` directory. Read the matching [TLA+](tla-helpers.md), [Lean](lean-helpers.md) or [Rust](rust-helpers.md) reference alongside this one.

- **[Completion check](../scripts/complete.py)** runs the checker and mutations, checks required reach or witness results and fix replays, compares the baseline for existing targets and reruns the caller contract. See [invocation and verdicts](completion.md).
- **[Setup helper](../scripts/setup.sh)** verifies the pinned TLC JAR (`tla`), or everystate 0.4.6 or later with `TLC_ENGINE=everystate`, and the pinned Kani driver and Rust toolchain (`rust`). Only setup installs a Lean toolchain (`lean`).
- **[Mutation runner](../scripts/mutate.py)** applies each edit in `<Name>.mutations` to a temporary model copy. Rust uses fresh source each time. A Cargo build script in the crate or a local dependency also requires a fresh target directory per mutation. Otherwise the same source and target paths let Cargo cache dependency builds.
  - `DETECTED` or `MISSED` gives each verdict, followed by `SUMMARY`. `UNCOVERED` names untargeted TLA+ properties and Kani harnesses in the adjacent Rust file, and public Lean theorems in `.statements` whose proofs no mutation breaks. Lean names are fully qualified.
  - Keep the named TLA+ detector or Rust proof harness, including its attributes, intact. Edit the implementation it checks. A changed or ambiguous detector blocks detection and historical replay.
  - In Lean, `DETECTED` means the existing proof fails. The statement's truth and whether its hypotheses can hold remain open. There is no verdict if an edit changes a theorem, example or `#guard` statement, including by renaming a referenced definition. There is also no verdict if a mutation edits any theorem, including a helper lemma, and a proof or check fails, or if it adds a failing example or `#guard`. Each failing example or `#guard` needs exactly one original match.
  - A missing verdict stops the run with `FAIL`. This includes reaching `TLC_TIMEOUT` or Kani's harness time limit. TLA+ uses `TLC_ENGINE`, prints `ENGINE` before checking the original, and adds `(everystate <version>)` to `SUMMARY` when using everystate. Lean requires `.statements`. Each template has a mutation file.
- **[Sync helper](../scripts/sync.py)** takes model files, the header's source files as `--source`, and covered functions and shared variables as `--name`. It finds changes since the last sync, including commits on merged branches and each merge commit's changes against its first parent, and needs git 2.31 or later. [Step 1](../SKILL.md#1-pick-the-targets) explains the next steps.
  - `SYNC <commit> <reason>` selects the header's `Source read at` commit when it belongs to `HEAD`'s history, or the last qualifying commit of the model files otherwise. For a model file also passed as `--source`, only commits that change the code of its `#[cfg(kani)]` items alone qualify.
  - `SYNC none: <reason>; compare the model with the code in full` means no commit qualified. The reason reports whether the search hit the last-100-model-commits limit and any rename or merge it could not follow.
  - `PATH <path>` lists source paths across their renames, symlinks on the way, files where `git grep` now finds a covered whole word, and files where a commit added or removed it since the sync. `READ <command>` shows patches on both branches and the merge result relative to its first parent for all listed paths.
  - `MISSING <name>: <commits>` identifies a name absent from the search and the commits that added or removed it, or says `no commit since the sync removed it`. Rust ignores names in comments and strings. Other languages count them.
  - The search excludes model files unless also passed as `--source`. It skips documents such as `.md`, `.txt`, `.tex`, `README` and `CHANGELOG` and Lean and TLA+ files, subject to the source extension. Their skipped edits stay out of `READ`. Data files such as `.json`, `.yml` and `.toml` can appear in `READ`, but mentions there alone can leave a name `MISSING`.
  - `FAIL <reason>` exits 1 outside a Git repository, if any source has no commit, or if `git grep` fails.
- **[Baseline helper](../scripts/baseline.py)** records and compares specifications. [Steps 2](../SKILL.md#2-prepare-the-tools) and [3](../SKILL.md#3-model-one-target-per-agent) cover when to run it and how to act on changes.
  - Format 5 digests bind the kind and all saved comparison inputs, including Kani's compiled copies, module paths and incomplete inventory state. The target path selects the entry.
  - TLA+ layout version 4 tracks adjacent definitions and records symbolic infix definitions and the prefix definition `-.` on their own. A changed or missing layout version requires a fresh baseline from the trusted pre-edit sources.
  - For earlier formats, preserve the old record. Make a new one from trusted pre-edit inputs and save the new digests in the target inventory. Older digests do not establish the Kani inventory.
  - `record <record-file> <model files>` prints `RECORDED <file> <digest>` and, for a changed digest, an indented `previous <digest>`.
  - `compare <record-file>` prints `UNCHANGED`, `CHANGED` or `NOT CHECKED` per file, then `SUMMARY <n> unchanged, <m> changed` with `, <k> not checked` if applicable. It exits 1 for any changed file. Indented change details give removed items, changed items with `old:` and `new:` values, `file is missing`, or `FAIL <reason>`. Kani's unchecked notes alone do not count as changes.
  - An unreadable model, unreadable Kani syntax, or a compiled harness the helper cannot match causes `FAIL baseline: <reason>` on `record` or an indented `FAIL` under `CHANGED` on `compare`. `compare` also fails if it cannot ask Kani about a previously checked file. Record format, shape or digest errors produce `FAIL baseline: <reason>`. A `FAIL baseline` exits 1 and a `usage:` line exits 2.
- **[Caller contract helper](../scripts/contract.py)** checks [caller expectations](caller-contracts.md) against probe results.

## Find process protocols

Run both searches from the repository root. The short terms match identifier components in names such as `acquire_lease`, `AckDelivery` and `CACHE_TTL`. Matching substrings anywhere would also return `release`, `packet` and `stack`.

```sh
rg -n -e '(^|[^[:alnum:]])(ack|lease|ttl)([^[:lower:]]|$)' \
      -e '(Ack|Lease|Ttl)([^[:lower:]]|$)' \
      -e '(^|[^[:upper:]])(ACK|LEASE|TTL)([^[:lower:]]|$)'
rg -ni 'acknowledg|retr(y|ies)|time_?out|idempoten|dedup|fencing|for[[:blank:]]+update|compare_?(and_?)?(swap|set|exchange)|web_?hook|consumer'
```
