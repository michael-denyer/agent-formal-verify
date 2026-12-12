# Helpers

Detailed behaviour of the verification scripts under `scripts/`. Run each helper from the target repository using `bash` or `python3` with `<skill-dir>` resolved to the installed `formal-verify` skill directory.

Each engine has a part of its own: [TLA+](tla-helpers.md), [Lean](lean-helpers.md) and [Rust](rust-helpers.md). Read the part for each target's engine with this file.

- **Completion check ([`scripts/complete.py`](../scripts/complete.py))**: runs the current checker and mutations for a target, enforces the reach or witness requirements, checks the historical fix list, compares the baseline for an existing target and reruns its recorded caller contract. See [completion check](completion.md) for the inputs and verdicts.
- **Setup helper ([`scripts/setup.sh`](../scripts/setup.sh))**: verifies the pinned TLC JAR (`tla`), or `everystate` 0.4.6 or later when `TLC_ENGINE=everystate`, checks the pinned Kani driver and bundled Rust toolchain (`rust`), and is the only helper that installs a Lean toolchain (`lean`).
- **Mutation runner ([`scripts/mutate.py`](../scripts/mutate.py))** applies each bug in `<Name>.mutations` to a temporary model copy. Each Rust mutation gets a fresh source copy. If the crate or a local dependency has a Cargo build script, each copy gets a fresh target directory so the script runs for it. Otherwise mutations reuse the same source and target paths to cache dependency builds. The runner prints `DETECTED` or `MISSED` for each mutation with what failed, followed by a `SUMMARY`. `UNCOVERED` marks untargeted TLA+ properties and Kani harnesses in the adjacent Rust file, and public Lean theorems in `.statements` whose proofs no mutation makes fail. Lean names are fully qualified. In Lean, `DETECTED` means the existing proof fails. The statement's truth and whether its hypotheses can hold remain open. Lean gives no verdict when a mutation changes a theorem, example or `#guard` statement (including by renaming a definition it references), edits the text of any theorem, a helper lemma included, and a proof or check then fails, or adds a failing example or `#guard`. A failing example or `#guard` also needs exactly one match in the original model for a verdict. Reaching `TLC_TIMEOUT` in TLA+ or the Rust checker's time limit in Kani gives no verdict. TLA+ runs inherit `TLC_ENGINE`, print `ENGINE` before checking the original model, and add `(everystate <version>)` to `SUMMARY` when using `everystate`. A mutation with no verdict stops the run with `FAIL`. Lean requires `.statements` before mutations can run. All three templates include a mutations file.
- **Sync helper ([`scripts/sync.py`](../scripts/sync.py))**: takes an existing model's files, the source files its header names as `--source` and the functions and shared variables it covers as `--name`, and lists what changed since the model was last synced. [Step 1 of the skill](../SKILL.md#1-pick-the-targets) says what to do with its `SYNC none`, `READ` and `MISSING` lines.
  - Output:
    - `SYNC <commit> <reason>` gives the sync commit: the header's `Source read at` commit when `HEAD`'s history contains it, and otherwise the last commit of the model files that qualifies, with the reason the header's commit was not used. For a model file that is also given as `--source`, such as a production file with its Kani harness, a commit qualifies only when it changed the code of the file's `#[cfg(kani)]` items and none of its other code.
    - `SYNC none: <reason>; compare the model with the code in full` means that no commit it read qualifies. The reason says whether it stopped at the last 100 commits of the model files, and names each rename and merge that it could not follow.
    - Each `PATH <path>` line is a path the covered code has had since the sync commit: each source file through every rename since then, each file where `git grep` finds a covered name as a whole word now, and each file where a commit since then added or removed a covered name as a whole word.
    - `MISSING <name>: <commits>` names a covered name found in none of the files searched, with the commits since the sync that added or removed it, or `no commit since the sync removed it`. A name that Rust files mention only in comments and strings also gets one. So does a name found only in data files, such as `.json`, `.yml` or `.toml` files, or in other files with no extension, such as a `Makefile`. Those files stay in the `PATH` lines.
    - `READ <command>` is the `git log -p` command over every `PATH`, which includes commits made at an intermediate path and code that moved to another file.
    - `FAIL <reason>` exits 1: outside a git repository, for a `--source` path that no commit has, and when `git grep` fails.
  - Cannot see:
    - Documents, such as `.md`, `.txt` and `.tex` files and `README` or `CHANGELOG` with no extension, TLA+ and Lean model files, and each of the model's files that is not also given as `--source` are not searched, unless a source path has the same extension. They get no `PATH` line, and the `READ` command does not show their changes, such as a changelog entry.
    - In languages other than Rust, such as C, JavaScript or Python, a mention of a covered name in a comment or a string counts as finding it, so the name gets no `MISSING` line even when only a comment still mentions it.
- **Baseline helper ([`scripts/baseline.py`](../scripts/baseline.py))**: records what each model specifies and later names each part that changed. [Steps 2](../SKILL.md#2-prepare-the-tools) and [3](../SKILL.md#3-model-one-target-per-agent) of the skill say when to run `record` and `compare`, list the changes that `compare` reports and say what to do with them.
  - Output of `record <record-file> <model files>`:
    - `RECORDED <file> <digest>` for each file, with an indented `previous <digest>` line under it when the file's entry had another digest.
  - Output of `compare <record-file>`, which exits 1 when a recorded file changed. Each indented line under `CHANGED` counts as a change, except the `not checked against Kani at record, ...` line and the lines under it:
    - `UNCHANGED <file>`, `CHANGED <file>` or `NOT CHECKED <file>` for each recorded file, then `SUMMARY <n> unchanged, <m> changed`, which ends with `, <k> not checked` when a file printed `NOT CHECKED`.
    - An indented `removed <item>`, or `changed <item>` with its `old:` and `new:` values.
    - An indented `file is missing`: the recorded file no longer exists.
    - An indented `FAIL <reason>`: the helper could not read the file or ask Kani, which `compare` needs for a harness file that `record` checked against Kani, or Kani compiles a harness from the file at a line where the record reads no harness of that name. The reason names the problem.
  - `FAIL baseline: <reason>` exits 1, and a `usage:` line exits 2. `record` fails this way for a file it cannot read, such as a Kani form the record cannot read or a harness that Kani compiles where the record reads none, where `compare` prints an indented `FAIL` under `CHANGED`. Both fail this way for an unsupported or malformed record file.
- **[`contract.py`](../scripts/contract.py)** checks [caller expectations](caller-contracts.md) against probe results.

## Find process protocols

Run both searches from the repository root. The short terms match identifier components in names such as `acquire_lease`, `AckDelivery` and `CACHE_TTL`. Matching substrings anywhere would also return `release`, `packet` and `stack`.

```sh
rg -n -e '(^|[^[:alnum:]])(ack|lease|ttl)([^[:lower:]]|$)' \
      -e '(Ack|Lease|Ttl)([^[:lower:]]|$)' \
      -e '(^|[^[:upper:]])(ACK|LEASE|TTL)([^[:lower:]]|$)'
rg -ni 'acknowledg|retr(y|ies)|time_?out|idempoten|dedup|fencing|for[[:blank:]]+update|compare_?(and_?)?(swap|set|exchange)|web_?hook|consumer'
```
