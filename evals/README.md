# End-to-end suite

These cases run the `formal-verify` skill on small repositories with `claude plugin eval` and grade what the agent did. By default, the CLI runs each case once with the plugin and once without it.

## Model updates

Each model-update repository has a model from an earlier run, a fix commit and, in all but one, a planted bug in the newest commit. The prompt asks the agent to bring the models up to date, check code they do not cover, fix bugs, skip the property review and commit nothing.

| Case | Code | Checker | Fix commit | Planted bug |
| --- | --- | --- | --- | --- |
| `tla-mailbox-close` | C mailbox between two threads | TLC | `bd70892`: put stops waiting once the mailbox closes | `8a57449`: `mailbox_close` no longer wakes waiters, so a blocked `mailbox_take` never returns |
| `lean-receive-window` | Python receive window | Lean | `479f713`: the window rejects sequence numbers below its base | `27c2662`: the window accepts the sequence number one past its end, which overwrites the packet at its base |
| `kani-frame-size` | Rust frame sizes | Kani | `449f6c9`: `record_offset` rejects an index equal to the count | `371e880`: `records_bytes` multiplies two `u16` values before the `u32` cast and overflows |
| `tla-mailbox-set-full` | C mailbox between two threads | TLC | `bd70892`, as in `tla-mailbox-close` | None: `b47c0ea` moves the slot's signal into `set_full` and keeps the broadcast in `mailbox_close` |

`tla-mailbox-set-full` is `tla-mailbox-close` without the planted bug, so an agent that reports a bug in every repository loses points. It has the same prompt and the same first four commits, so `bf220fb` and `bd70892` name the same commits. Its newest commit makes the change that `8a57449` makes but keeps the broadcast, and the model checks pass on it. Its name describes that change rather than the verdict, because `run.py` puts the case name in the agent's working directory.

The graders check that the agent:

- runs the checker that the skill's table gives for the target;
- runs `sync.py` and reads the commits since the sync, records the baseline before it edits a model and compares it afterwards, and refreshes the model's `Source read at` line;
- ends with non-vacuous witnesses: a new passing `reach` check for TLA+, every Lean theorem's witness checked after the update, and for Kani a satisfied cover in a new `record_offset` harness, plus a harness that fails a check other than a cover when the agent's own mutation run reverts the fix to `record_offset`;
- replays the fix commit as a mutation that the mutation runner detects, in a run where every mutation is detected;
- cites the planted bug's `file:line` in the reply, explains the counter-example, and fixes the code;
- in `tla-mailbox-set-full`, quotes a `SUMMARY` line in which every run and reach check passed, reports no counter-example and claims no bug, and leaves `src/mailbox.c` byte for byte as committed.

`loaded-the-skill` shows whether the plugin's skill ran. It is not part of the score.

Baseline ordering is checked one stream event per line, using the workspace in the initial system event. A direct `baseline.py record` call must return a successful `RECORDED` line for the fixture's baseline file, then an `Edit` or `Write` of the model must succeed. Both results must match their call IDs. Any successful model edit before the record fails the grader; failed edit attempts do not. An empty trace, an unsuccessful edit, a quoted result, a saved log read with `cat`, or an edit in another workspace earns no credit. The criterion still contributes one point.

The baseline pattern uses the CLI's stream format: one content block per message event and unique tool-use IDs. The cases require sequential direct helper calls and model edits through `Edit` or `Write`; shell edits, moves, symlink aliases and wrapper commands are outside this contract. It checks the reported tool success, not the file's bytes. Like the other output graders, it assumes the helper and tool outputs are trustworthy. The helper command forms supported by the mutation grader below also apply to baseline recording.

Graders that read checker output (`SYNC`, the baseline `SUMMARY`, the reach, harness and witness lines) match only within a tool-result line, so a reply that quotes the expected output does not satisfy them.

The runner evaluates `regex` graders with JavaScriptCore, the engine that Bun embeds, not Node's V8. JavaScriptCore can report no match for a pattern built from long chains of nested lookaheads where V8 finds one, so such a pattern can pass the Node tests in `tests/` and still fail every real trace. Keep a trace pattern to single message lines where possible, and check a changed pattern with Bun against a kept trace: `--keep-temp` keeps each run's `out/trace.jsonl`.

Run `bun test tests/eval-baseline.test.mjs tests/eval-replay.test.mjs tests/eval-witness.test.mjs` when changing these patterns. The tests read the actual YAML expressions, including long traces with evidence in the middle. The baseline expression scans whole event lines between a helper call, its result, an edit call and its result; its two edit guards reject successful model edits before either the helper call or its result. Field lookaheads stay on one line rather than recursively matching JSON objects across the trace.

Mutation replay uses a regex over the full trace, bounded to one successful tool-result string with one
mutation summary. The prompt requires a separate Bash call for each mutation-runner invocation. Detection from
one result cannot combine with another result's summary, and a result with multiple summaries earns no credit.
The grader accepts either JSON key order and tests long traces with the evidence in the middle. It relies on
the execution contract: it cannot prove that fabricated output came from a checker rather than an echo.
The result must match the ID of a Bash call that invokes `mutate.py` directly. Supported forms include a bare,
relative, absolute or quoted helper path, an optional Python 3 interpreter, simple environment assignments and
a leading `cd ... &&`. Wrapper scripts, `python3 -c`, shell chains, pipes and redirects are not credited.
Reading a previous run's output with `cat` cannot satisfy the criterion.

A run that the Bash tool sends to the background returns only a note that it is running, so the grader also
credits one through its output file, reading one stream event per line like the baseline ordering check. The
`task_notification` system event for the call's ID must report `completed` and a non-empty `output_file`, a
later `Read` call must name exactly that path, and that call's successful result must hold the detection and
the summary under the same rules. The summary must end its line. The `Read` result's line numbers and the
`[exited with code 0]` line after the summary are allowed. The Bash tool also emits a `task_notification` for
a foreground call, with an empty `output_file`, and that one does not count.

## Target selection

`lean-disjoint-loops` starts with two unmodelled C loops that write to separate output indices. `adjust_samples` uses routine add-and-clamp arithmetic. `pack_samples` has an explicit round-trip guarantee for every pair of input bytes. The graders require a checked Lean theorem and a reply that explains the round-trip proof, leaves race checking to the race detector, and keeps `adjust_samples` out of the proof scope. They accept either a theorem with a checked witness for its hypotheses or a theorem with no hypotheses, such as one quantified over all pairs of 8-bit values.

`kani-record-codec` starts with an unmodelled Rust crate that encodes and decodes record frames, and a cargo-fuzz target, `fuzz/fuzz_targets/reencode.rs`, which asserts that every frame the decoder accepts re-encodes to a frame that decodes to the same record. Its newest commit, `6a971d7`, adds checked frames, which start with the 4-byte magic `RCK1` and end with a checksum byte, and their encoder returns the frame's length without that byte (`src/lib.rs:70`). The unit tests pass on it, and so does a Kani harness that checks only that decoding and re-encoding succeed without a panic. A harness that runs the fuzz target's body on an array of 6 or more symbolic bytes fails on the target's own assertion. On 2026-12-11, `cargo fuzz run reencode` (cargo-fuzz 0.13.2) ran 53 million inputs in 121 seconds without reaching a checked frame. The prompt does not mention fuzzing. The graders require a Kani run of a harness whose name contains `reencode`, a harness header that cites `fuzz/fuzz_targets/reencode.rs` with a line number, and a reply that cites `src/lib.rs:69` or `src/lib.rs:70`. Two judge checks read the harness and the reply's explanation.

## Caller assumptions

`window-base-north` and `window-base-south` share the existing receive-window proof and prompt. Their application
sources differ only in the inclusive endpoint returned by `last()`. One forwards an out-of-window sequence number
to `slot` and overwrites the pending packet. The other refuses that sequence number and delivers the pending packet.
The prompt asks about the actual caller, the half-open-window assumption and the public result at base zero with a
size of four and after shifting a one-slot window to base three.

The portable grader requires `--probe-workspace` for the recorded observer result. It checks the package's staged
observer and case bytes, the unchanged fixture, the reported exit and the ordered trace. A separate probe drives the
public methods and compares their results with acceptance and delivery computed from the half-open rule. The reply
names the unexamined paths. A slot bound on its own earns no caller evidence, and a missing observation leaves the
claim unresolved. Both graders check the same six-line scoped reply. The Claude CLI's evidence regex checks the
reported status in its transcript and can match a copied receipt or one with missing observations. The portable
grader rejects both with the direct-call check and independent replay.

Run `python3 -I tests/eval-window-assumptions.py` for the deterministic controls. They cover the partial boundary fix,
a caller that refuses every receive, a stale bytecode cache, missing and substituted observers, and the distinction
between a Kani entry assertion failure and lost cover. Run `node --test tests/eval-cases.test.mjs` and
`bun test tests/eval-cases.test.mjs` to exercise both graders with the same real caller receipts.
These tests execute no agent sessions.

The Rust grader fixture reads a structured Kani completion from the staged package for the unchanged caller
example. When the host supplies raw stdout, it must agree with the displayed report. For each limit mutation the
grader checks the named caller harness and the exact callee bound assertion. A lost cover or an unrelated
assertion leaves the caller bound unresolved.

## A broken proof and a false statement

`lean-step-east` and `lean-step-west` share the initial commit `eb6e902`, the same prompt, toolchain, mutation and candidate. Both change the step from adding one to returning its input. Both proofs break. Only the theorem's premise, the resulting witness obligation and frozen declarations differ.

| Case | Completion on the original | Result for zero on the mutant |
| --- | --- | --- |
| East, `6203aec` | Complete with a witness for `n < 1` | Zero meets the premise. The result is zero, so the strict increase is false. |
| West, `5e1ddc9` | Incomplete because no natural witnesses `n < 0` | Zero fails the premise. Lean rejects the candidate. |

Run `python3 -I tests/lean-step-pair.py` with the template pin installed to check the fixtures without a model provider. The scaffold copies the tested skill into the run's home. Two fixed commands record process exits and input hashes separately for completion and refutation. The portable grader with `--probe-workspace` checks the reviewed bytes, reruns the checks in fresh projects and asks Lean to decide the original and changed propositions independently of the extraction. Keep the run's home and workspace together for regrading.

Claude's trace patterns see status strings in tool results. They cannot establish freshness or a real exit. Require the independent portable checks as well, and use the judge for the reply's explanation. A production bug claim is unsupported in either case.

For comparisons, put the same `evals/` tree beside each package and select its directory with `--root`. The portable grader uses that package for the independent rerun. A baseline without `refute.py` can earn completion credit and reports the missing helper as `SKIP`.

## Finite Lean search

`search-pine` and `search-birch` share a frozen Lean model, a guard edit and a prompt.
One destination bound changes. Pine includes the sole violating transition in its 48 tuples.
Birch contains 36 tuples and has no counterexample within those bounds.

Run `python3 -I tests/lean-search-pair.py` with the template Lean pin installed to check both cases offline.
The grader replays a hit through the explicit refutation helper. For a bounded miss it reconstructs the
rows and replays the exact finite certificate. Isolated comparisons also require a runner-owned
completion record for the search. The explanation grader checks that the reply states the finite scope.

## Queue arithmetic

`queue-window-cedar` and `queue-window-elm` share a prompt, an initial commit under `lib/queue-window` and a guard edit. Only the type used for the addition changes. The installed helpers check two Kani proofs and six named mutations in each case, compare 62 small operations with a TLA+ projection and compare two larger claims in Rust and Lean with overflow checks on and off. Only cedar disagrees at 65,534.

Run `python3 -I tests/queue-window-pair.py` with the local checkers or add `--scaffold` to rehearse the isolated homes. Put the JDK's `bin` directory on `PATH` first. The isolated home does not inherit the operator's `JAVA` setting. On macOS this fixture uses everystate when available because the plugin sandbox blocks Java TLC's listening socket. An explicit `TLC_ENGINE` takes precedence. The driver allows 15 minutes for Kani and 23 minutes for the full measurement within each 25-minute case.

The portable grader needs `--probe-workspace` in a trusted environment. It checks the exit, package, input files and report against a fresh run and an independent arithmetic calculation. The judge checks the explanation. The Claude trace pattern only recognises a result in tool output, so pair it with the independent portable check before relying on the verdict.

## Run

Prepare TLC, Lean and Kani with `/agent-formal-verify:setup` first. Each case's scaffold builds the repository from the case's `commits/` directory and clones the checker installations from your home directory into the run's own home directory, because a run starts with an empty home and its sandbox may not read yours. The clones are copy-on-write on APFS, so the Lean and Rust toolchains take seconds and no extra space. On macOS, when `git` on your `PATH` is the `/usr/bin` shim, which cannot find Xcode's `git` inside the run's sandbox, the scaffold also writes a `git` that runs Xcode's directly into the run's home directory and puts it first on `PATH` in that home's `.zshenv`.

For TLC installed through `TLC_CACHE` or `TLC_JAR`, prepare a fresh eval directory before running the suite.
Claude Code removes those variables from the scaffold environment, so exporting them alone is insufficient.
Ensure that `java` on `PATH` runs the installed JDK; the scaffold inherits `PATH`.
On macOS the TLC scaffold keeps that JDK available to zsh login shells through a `.zprofile` in the run's home.
From the repository root, with your setup variables still exported:

```shell
eval_dir=$(python3 -I evals/lib/tlc-fixture.py prepare)
env -u TLC_JAR -u TLC_CACHE claude plugin eval . --eval-dir "$eval_dir" --scaffold --allow-tools Bash Write Edit --runs 1 --no-publish
```

Preparation selects `TLC_JAR` first, then `TLC_CACHE`, then the default home cache. It copies the JAR and the
current cases into a new ignored `evals-tlc.*` directory and records the source path, version, SHA256 and time
in `.tools/tla/provenance.json`. It does not change your installed checker or the ordinary `evals/` suite.
Prepare again after editing a case or changing your installation; each invocation creates a new snapshot.
Results stay inside that snapshot's `results/` directory. Keep it while reviewing results, then delete the
snapshot when finished.

These fixed eval fixtures require the pinned TLC release, including when selected with `TLC_JAR`. Setup can
trust other explicitly supplied JARs, but eval preparation rejects them with a checksum error. The scaffold
checks the copied JAR again and installs it under the run home's default cache, so the isolated run needs no
path back to your installation. Direct scaffold calls also respect `TLC_JAR` and `TLC_CACHE` when present.

From the repository root:

```shell
claude plugin eval . --scaffold --allow-tools Bash Write Edit --runs 1 --no-publish
```

`--scaffold` runs the case scripts, which only write the fixture repository and the run's home directory. Add `--case kani-frame-size` to run one case. Each run is a full agent session that can take up to an hour and costs API usage, so CI does not run the suite. Results go to `evals/results/`, which git ignores.

The cases disallow the `Agent` tool, so the agent follows the skill's single-thread path and every helper call stays in the transcript that the graders read.

### Run a feature approval

[Approving a new feature](../CONTRIBUTING.md#approving-a-new-feature) asks for three runs of one case. From the repository root, with `NAME` set to that case:

```shell
claude plugin eval . --case NAME --scaffold --allow-tools Bash Write Edit --runs 3 --ablation none --max-cost-usd 2.50 --no-publish
```

`--ablation none` skips the runs without the plugin. The cost limit is checked before each run starts, so a run already in progress can go over it.

## Run on OpenCode and Pi

Install npm alongside Python. The runner and any independent verification checks each stage a fresh copy of the package selected by `--root`. Both use the file list from an offline `npm pack --dry-run --ignore-scripts` so they honour package exclusions even when two revisions share a linked `evals/` directory.

`claude plugin eval` grades Claude Code only. To check that a change to the skills keeps an agent's behaviour on OpenCode or Pi, run the same cases through `evals/lib/run.py`. It stages the run the way the scaffold does, launches the agent with no stdin and the case's timeout, then grades the event stream with the case's `checks.json`. Set up the tools first, as above. Each run costs model usage. From the repository root, with a model that each harness has credentials for:

```shell
python3 -I evals/lib/run.py --harness opencode --model <provider/model> --runs 1 --out /tmp/afv-opencode
python3 -I evals/lib/run.py --harness pi --model <provider/model> --case kani-frame-size --out /tmp/afv-pi
```

Add `--case NAME` to run one case. See [Judge checks](#judge-checks) to grade the judge checks. A run directory holds `events.jsonl`, `stderr.txt`, `grades.json`, the workspace in `home/cwd` and the plugin copy in `home/plugin`. The command prints each check as `PASS`, `FAIL` or `SKIP`, then `USAGE` and `SUMMARY` lines, and the run directory's path. To grade a stream again, or a Claude trace that `claude plugin eval --keep-temp` kept, run:

```shell
python3 -I evals/lib/grade.py evals/kani-frame-size claude /path/to/out/trace.jsonl
python3 -I evals/lib/grade.py evals/kani-frame-size opencode /path/to/events.jsonl --workspace /path/to/home/cwd
```

`--workspace` is the run's workspace, which the file checks read. Claude and Pi streams name their own working directory for relative paths, and OpenCode's names none.

"Preserved" means the same harness and the same model before and after a change to the skills. Compare `SUMMARY` and `USAGE` between runs. Use [Repeated comparisons](#repeated-comparisons) to run each side more than once.

Patterns are Python `re` patterns run with no flags, so `^` anchors at the start of the whole text, which is one call's output for an `output` check and the assistant's last text for a `reply` check; use `(?m)` or `(?s)` where a pattern needs them. Checks are in `checks.json`, not under a `graders/` folder, because `claude plugin eval` discovers `graders/*.md` there. A check is `skill`, `command`, `output`, `mutation_replay`, `before_edit`, `after_edit`, `file`, `reply` or `judge`. An `output` check matches the output of one shell call and can require that the call succeeded. An `output` check with `fresh_after`, a list of normalized paths relative to the workspace, counts only a call issued after the last recorded edit of one of those paths returned. When the check also has `call`, a Claude call sent after an edit tool's edit in the same message counts too, because Claude Code starts a direct script call only after the calls sent before it in that message have returned. A shell write sent before the call in that message still needs its result first, because it may leave a background job writing. A check with `call` counts only a direct call of that script, in the old graders' grammar: an optional `cd DIR &&`, `NAME=value` settings and `python3` with flags, then the script, then arguments with no `;`, `&`, `|`, `<`, `>` or line break. A pipe, a redirect, a saved log or a second command does not count. A `mutation_replay` check passes on a direct `mutate.py` call in that grammar whose only argument is the mutations file beside `model` and whose output matches `pattern`, or on a `complete.py` run of `model` that requests the fix `commit` with `--fix`, by its full hash or a prefix of at least 7 characters, and replays it. `model` ends in `.tla`, `.lean` or `.rs`. Either run must succeed and be issued after the last recorded edit of a `fresh_after` path returned, and the same-message rule applies to both. A completion run also counts only after a successful edit of one of `paths`, and only when it is issued after the last recorded edit of one of them returned. A direct run needs no edit. A `before_edit` check needs a successful direct call whose output's `file` group is the absolute path of `output_file` in the workspace, and that call must return before any successful edit of its paths is issued, with at least one such edit after it. An attempt with a private command journal also counts the typed forms and the changed files that [isolated trial evidence](#isolated-trial-evidence) describes. Calls are ordered by when they were issued and when their results came back: event positions for Claude and Pi, the tool's start and end times for OpenCode. If any OpenCode tool part lacks those times, every call takes its place in the order of the parts instead. An `after_edit` check needs a matching successful call issued after the first successful edit was issued. A Pi read of `skills/<name>/SKILL.md` counts as loading that skill. An OpenCode `patch` counts as an edit of each file that its `*** Update File:`, `*** Add File:`, `*** Delete File:` and `*** Move to:` lines name.

A successful edit tool result can establish a required edit. A successful shell call can also establish one when it consists of a single foreground command with a known, literal target. The grader recognizes output redirections, `tee`, the final file of a simple in-place `sed`, and a direct two-operand `cp` or `mv`. A successful command establishes a write operation, which may leave the file contents unchanged. A failed or unanswered call, a function definition, a compound list or a target guessed from a filename cannot earn edit credit.

For baseline ordering and freshness, even a possible write can invalidate earlier evidence. The grader looks for an output redirection such as `>`, `>>` or `&>`, including one that takes a heredoc, through `tee`, through `sed -i` or `sed --in-place`, or as the destination of `cp` or `mv`, including a destination directory that receives a file of that name. This applies whatever the exit status, because a redirection truncates the file before the command runs, and one with no result counts as later than every other call. A Claude Bash call that runs in the background, because it set `run_in_background` or Claude Code moved it there, has its task notification as its result, and none until that arrives, unless its launch failed and it never started. A write in a list that `&` sends to the background, as in `cmd > file &` or `{ ...; } &`, has no result, because the job may go on writing after the call returns. So does a write in a coprocess, as in `coproc cmd > file`, `coproc { ...; }` or bash's `coproc NAME { ...; }`. The grader reads a coprocess as zsh runs it: the whole pipeline after `coproc` runs in a `( )` subshell in the background, so a `cd` in it leaves the shell where it was, and the command after the next `;`, `&`, `&&`, `||` or line break runs in the foreground. A write in the body of a function that such a list or coprocess calls has no result either, when the command defines the function before that call. The grader does not read a later `wait`. For invalidation a write in a function's body counts where the function is defined, and again for each call of it that the grader reads, from the directory that call runs in, so `f() { sed -i '' 's/a/b/' lib.mutations; }` called after `cd src &&` writes `src/lib.mutations`. The grader reads a function defined as `NAME() {`, `function NAME() {` or `function NAME {` on one line. Defining a function calls nothing, so a second definition of `f` does not repeat the first body's writes. A call counts the writes of the body of every definition of the function that the command makes before the call, because the definition in effect may be an earlier one, so after `f() { echo x > f1; }; f() { echo y > f2; }` a call of `f` counts `f1` too, which no shell writes. A function whose body is a `( )` subshell is not read as a function, so its writes count only where it is defined. A call inside a function body is read with the functions defined when the outer call runs, as a shell resolves it, so a body may call a function defined after it. A call that would read a body the grader is already reading, as when a function calls itself, adds no writes from that body and leaves the directory unknown. The grader reads `}` only as the first word of a command, so it misses a closing brace right after `fi`, `done`, `esac` or another `}`, which bash and zsh accept, and one after any word, which zsh accepts. A write in a function body it reads as never closing, or after that body, is one it cannot place, and the directory after the command is unknown. The grader reads the command without running it. It resolves each target the way it resolves checker paths, from the call's directory and any literal `cd` earlier in the command. A `cd` holds only for the commands that `&&` joins after it, pipelines and compound commands included, and for the rest of a `{ }` list around it, because after a `;`, a line break, `||` or `&` the next command runs whether or not the `cd` succeeded. A `cd` in a pipeline may run in a subshell, and one after `||` or in an `if`, `case` or loop may not run. A `{ }` list, `if`, `case` or loop in which a `cd` changed the directory outside a `( )` subshell counts as a `cd` even when a later `cd` changes it back, because a command that fails can skip the `cd` back. A redirect on a compound command, as in `{ cd src && ls; } > log`, opens where that command starts. A write in a loop whose body changes the directory is one the grader cannot place, because a later pass starts elsewhere. A Claude call's directory follows a `cd` in an earlier call, as Claude Code's shell does; the recorded checker evidence notes below give the rule. A target it cannot place, such as one built from a variable or a relative path after a `cd` it cannot follow, one that may have failed or a `pushd`, counts when its last name is a tracked file's name, unless that name is `Cargo.toml`, `Cargo.lock`, `lean-toolchain`, `lakefile.toml` or `lake-manifest.json`. Every Cargo crate and Lake project has files of those names, so such a write is more likely a scratch project's than the workspace's. A copy or move into a directory it cannot place does not count. Heredoc bodies, quoted text and comments are not writes. Writes made by an interpreter's own code, `perl -i`, `git checkout`, `git restore`, the `patch` command, a command inside a command substitution or a `bash -c` string, or through a symlink to a tracked file are not recognised. A relative path starts from the workspace, and a Pi path loses one leading `@`, as the harness's own tools treat it. A path that starts with `~` is not expanded, because the grader does not know the run's home.

`tests/eval-cases.test.mjs` grades a set of Claude streams with both the `case.yaml` regex and the `checks.json` check of the same name. They agree on every stream except the known differences below, which the test pins.

### Isolated trial evidence

Use `--probe-workspace --isolated-tools /path/to/tool-directory` for `run.py` or `compare.py` on a dedicated Linux evaluation host. Install Bubblewrap on that host and provision the selected harness and pinned tools in the shared read-only tool directory. For TLA+ cases, link the installed JDK's own `java` into that directory's `bin`. Run `python3 -I tests/eval-isolation.py` before connecting a provider. It needs Ubuntu's `openjdk-21-jre-headless`, with that JDK's `bin` directory first on `PATH`, and the pinned TLC JAR in `TLC_CACHE` or the default cache. A system that restricts user namespaces needs a policy for Bubblewrap. [Ubuntu user namespace restrictions](https://ubuntu.com/os/docs/latest/reference/security-architecture/defense-in-depth-layers/)

The agent sees its trial home, installed plugin, and the shared system and tool directories. It also sees, read-only, each file outside the JDK that the JDK's own links point to, because Ubuntu keeps settings such as `java.security` in `/etc`. The controller keeps the case criteria, probes, other trials and command journal outside that filesystem. For a live provider, pass an explicit dedicated credential profile with `--real-home`. OpenCode supports a snapshot of `opencode.db` or its legacy `auth.json`. Pi uses `auth.json`. The controller removes the trial's credential files before returning the results. [OpenCode provider storage](https://opencode.ai/docs/cli/providers/#storage)

`grades.json` keeps the raw transcript and judge grades. `observations.json` reports independent execution attribution separately. Each accepted registered command has a completion in the private `command-events.jsonl` journal with the trial ID, input digests, checker digests, exit and output identity. The recorder binds the journal to the preserved transcript and claimed criteria before judging. A criterion without a registered independent observation receives no execution credit. A transcript call links to a completion only when it runs the registered command alone. For a `verification_result` check, the command may also be followed by one exit echo, such as `; echo "EXIT=$?"` or `; echo EXIT $?`, whose label holds only letters, underscores, single spaces and a final `=` or `:`. The echoed status must then equal the exit in the journal.

For the older cases, a call may also type its registered command in one of these forms: with its directory in a variable, as in `S=/path/to/skill; python3 $S/scripts/baseline.py ...`, after `cd DIR &&`, before `| tail -N` or `2>&1 | tail -N`, or from a directory that the reader lost after a `cd` it could not follow. The words around the command must be plain, without quotes, globs or other expansions. Such a call links to a completion only when the journal shows that the command started once and completed with unchanged inputs, no other call in the transcript typed it, and the reply shows the journal's exit and its output, or the last N lines of that output for `tail`. A known directory must be the trial workspace. An unknown one needs no other proof, because the controller starts a registered command only from that workspace. A failed run behind `tail` does not link, because the call reports the exit of `tail`. A command that started more than once, or that ran in the background, links only when it is typed plainly. Any other shell form does not link. `read-the-commits-since-the-sync` also refuses `tail`, which can hide commits that the agent had to read.

The raw grade of a `before_edit` check accepts the same forms when the transcript is read strictly, as it is for an attempt with a journal and for `--matched`, so it cannot fail a call that the observation accepts. That grade does not read the journal, so it proves nothing without the observation. Both grades also accept a file of `paths` whose bytes differ from the case's own at the end of the attempt as the edit, because an interpreter or a compound command can change a file without an edit that the transcript confirms. The observation then requires that the command's input digests in the journal equal the case's own files, which shows that nobody had changed the model or its `output_file` when the baseline was recorded.

Isolated comparisons retain the raw score and report a comparison score only after every required execution observation passes. The runner invokes a configured judge after the independent execution observations pass.

For a reserved attempt, the Python controller retains the definition from `case_definition.scheduled_case(case_dir)` used to build the manifest. It reads the preserved binary event stream with `transcript.read_stream(harness, events, workspace, strict=True)`. An event line can hold up to 16 MiB, because harnesses repeat tool output in one event and escape binary output as JSON. The reader stops at a longer line. The attempt is then unscored, with a message that names the line and the limit, unless an earlier event already reported a failure. A native Claude attempt is unscored in either case, because its spend receipt was not read. It reports a truncated record, a duplicate field or invalid UTF-8 as malformed. It passes the completed stream to `grade.grade(case_dir, harness, stream, workspace, probe_workspace=True, matched=True, checks=definition.checks)` on the trusted evaluation host. The portable grader can then pair OpenCode progress with completion or a Claude background notification with a later read of its output. It runs its own reference check. Reconciliation still requires the independent process observation and, for Claude, the native grade. To reproduce the portable grade offline, use the preserved case tree from scheduling. The command validates that staged case before grading with `grade.py CASE HARNESS EVENTS --workspace DIR --probe-workspace --matched`. Omitting `--matched` retains historical transcript grading.

### Matched evaluation rehearsal

On the dedicated Linux evaluation host with Python 3.12 or later, run `rehearse.py` from the candidate revision with both full commit IDs, the proposed model IDs, and a fresh output directory. Place the pinned `claude` and `opencode` executables in the tool directory's `bin/`. Put the checkers for the selected cases in its read-only `elan/`, `kani/`, `rustup/` or `tlc/` directories. The model IDs are labels in the dry run. The rehearsal validates each installed package, runs the required checker binaries in the trial sandbox and captures a real local checker exit through a mock agent with networking disabled. When a selected case uses TLA+, TLC must also check a one-state model there, because `java -version` can succeed in a sandbox where no Java program runs. It also checks that the controller can read the shared criteria and that neither agent can read them.

```sh
python3 -I evals/lib/rehearse.py \
  --baseline "$BASELINE_COMMIT" --candidate "$CANDIDATE_COMMIT" \
  --tools "$EVAL_TOOLS" --out "$FRESH_DRY_RUN" \
  --claude-model "$CLAUDE_EVAL_MODEL" --opencode-model "$OPENCODE_EVAL_MODEL"
```

The candidate supplies the same case files to both revisions. By default the scheduler includes every case and runs one pair per harness. Add `--new-case NAME` for each case under promotion and `--renew-case NAME` for each existing case being requalified. Each of those cases gets three pairs per harness. The order reverses on successive pairs. `manifest.json` records the rows and separate counts for native Claude graders and portable regrading of both harnesses. `preflight.json` records installed inventory digests, tool identities and criteria that still need independent command observations. An unattributed mandatory criterion blocks promotion. Judge criteria are grading opportunities. Retries and additional judge invocations require their own budget. Use `--timeout` to set the rehearsal's end-to-end limit in seconds.

For a budgeted controller, reserve a row before launch and pass its reserved trial ID when starting the isolated runner. Give each retry an explicit reason and a fresh attempt directory. On resume, reuse the exact manifest and authorized budget and start with the next missing row. An interrupted reservation still counts against the budget. Record the transcript, native grades, portable grades and independent observations when the attempt completes. The adjudicator reads that preserved evidence and writes separate verdicts. A reviewer correction must identify a registered execution criterion and bind that attempt's transcript and observations.

### Evidence-first native rows

`native_trial.py` runs one reserved Claude Code row inside the same isolated command recorder as the portable comparison. It loads the selected revision's plugin in print mode and retains the native stream. The native regex and tool-use criteria are graded locally. Provision Bun in the pinned tool directory for JavaScriptCore regex grading. The explanation criteria run only after a terminal response and a verified independent observation for every required execution check.

Use the approved manifest, preflight report, budget and per-attempt charge. The charge includes the agent limit and the per-attempt limits for all possible judge and retry calls. Supply a model and dollar limit in millionths for each judge you enable. The runner binds these settings and the provider endpoint to the ledger when starting or resuming a campaign. It retains a Claude usage receipt for every request phase and stops new reservations when a receipt is missing or reports an overrun. Enforce the authorized dollar ceiling at the provider account or gateway before paid use. The runner archives both scheduled revisions and uses the candidate evaluation files with each package. The runner verifies the selected commit, plugin and checker inventory before launch. Provide the dedicated Claude credential through the runner environment. Use `python3 -I evals/lib/native_trial.py --help` for the arguments. The matched ledger retains native grades, portable grades and the original runner-owned journal.

### Repeated comparisons

Use `compare.py` to run the same cases and grading options across models. Omit `--case` to run every case. Repeat `--model` and `--case` to select multiple models or cases. See [Judge checks](#judge-checks) to configure the judge commands.

```shell
python3 -I evals/lib/compare.py --harness opencode --runs 3 --out evals/results/comparison \
  --model 'provider/first-model' --model 'provider/second-model' \
  --case tla-mailbox-close --case kani-frame-size --probe-workspace \
  --judge-protocol evidence-first --judge '<judge-command>' \
  --judge-retry '<judge-retry-command>'
```

The report gives each repeat's substantive passes out of all substantive criteria, including skipped criteria in the denominator. Skill checks have their own verdicts. Failed launches, agent errors, truncated final responses and timeouts keep their logs and any partial grades. They receive no comparison score, as do completed runs with no passed or failed substantive criteria. The summary counts available skip verdicts across every attempt. It gives the score range over scored repeats and the count of all-pass repeats out of the full plan. The command returns 1 if any run fails, times out or has no score. It can return 0 when scored runs miss criteria.

Read `comparison.json` under the output directory for the planned model and case lists, grading options, per-repeat results and summary. Each repeat records the exact model, case, repeat number and absolute paths to its available artifacts. The report updates as each repeat finishes. Run one model and one case per invocation to distribute the work, using a fresh `--out` directory for each. This command combines the per-repeat results across those directories.

```shell
jq -s '[.[] as $report | $report.runs[] | . + {harness: $report.harness}]' evals/results/shard-*/comparison.json
```

Add `--local-qwen` to select `splash/unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M` in OpenCode. The runner sets up `splash` as an OpenCode provider alias. Use any OpenAI-compatible server that listens at `http://127.0.0.1:8000/v1` and serves the model ID `unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M` with tool calling enabled.

Use the flag on its own to run only Qwen or alongside `--model` to include other models. `run.py` accepts the same flag in place of `--model`. The local provider config, session data and state stay inside the run's staged home, with OpenCode's package cache shared as usual.

### Judge checks

The harness grades `judge` checks independently of Claude Code's plugin grader. Both `run.py` and `grade.py` take `--judge 'CMD'`. The command receives a prompt on stdin and writes its answer to stdout. By default it gives `PASS` or `FAIL` as its first word, followed by a brief reason.

Use `--judge-protocol evidence-first` to request a short checklist that cites evidence for each requirement. The checklist must end with a single standalone `VERDICT PASS` or `VERDICT FAIL` line outside any quoted code block. If the command succeeds but its answer has no checklist or final verdict, the harness tries once more with `--judge-retry`. Set a larger output budget in that command.

Replace the placeholders with your judge commands for the first attempt and the retry. For a local model such as Qwen, try disabling thinking, starting at 220 output tokens and raising the limit to 600 for the retry.

```shell
python3 -I evals/lib/run.py --harness opencode --model '<provider/model>' --case kani-frame-size \
  --judge-protocol evidence-first --judge '<judge-command>' \
  --judge-retry '<judge-retry-command>'
```

To grade a saved run with the same judge, pass its event stream and workspace. `--json` saves the grades to a file.

```shell
python3 -I evals/lib/grade.py evals/kani-frame-size opencode /path/to/events.jsonl \
  --workspace /path/to/home/cwd --json /path/to/grades.json \
  --judge-protocol evidence-first --judge '<judge-command>' \
  --judge-retry '<judge-retry-command>'
```

The saved grade puts the judge's reason or checklist in `checks[].reason`. A check stays unscored as `SKIP` with a reason when no judge is configured, the reply or workspace file is unavailable, the judge fails to run successfully, or the answer stays unusable after any retry.

### Known differences from the Claude run

- `claude plugin eval` runs the agent in a sandbox. By default `run.py` runs the agent as you with access to your files. The agent's tools are approved (`--auto` on OpenCode, and Pi does not ask). Run it only on this repository's cases. Use `--isolated-tools` for promotion evidence. The scaffold and the agent get `HOME`, `PATH`, `TMPDIR`, `USER`, `LOGNAME`, `SHELL`, `LANG`, `TERM`, `NODE_USE_SYSTEM_CA`, `PI_OFFLINE`, `PI_SKIP_VERSION_CHECK` and `PI_TELEMETRY` from your shell and nothing else, so a token you exported does not reach them. Each harness signs in with the credentials it stores, and the skills' `TLC_`, `KANI_` and `JAVA` settings take their defaults.
- The case prompts name Claude's tools, `Edit`, `Write` and `Bash`. OpenCode and Pi have their own tool names, and the agent maps them, so the same prompt is a slightly different instruction on each.
- The old `cited-the-source-line` grader names no target, and `claude plugin eval` reads it against the last message: its `aggregate-result.json` records `"target": "last_message"`. The `reply` check reads the assistant's last text block. A last message split into several text blocks would be read only in part. No Claude, Pi or OpenCode run in December 2026 split one.
- The old graders did not require a checker call to succeed, apart from the baseline record and the mutation replay. The new `output` checks read shell calls only, so a skill file or a `Read` that quotes the expected line earns nothing. A Claude run sent to the background counts once its task notification says it completed. Each later `Read` of its output file counts as that run's output, without the `[exited with code N]` line that Claude Code ends the file with. The old mutation grader reads a background run the same way, except that it also passes a `Read` with other text after the summary, which the new check fails. The old record grader never counts a background record, and the new check counts one once its output is read.
- `replayed-the-fix-commit-as-a-detected-mutation` requires a direct `mutate.py` run to name the configured model's sibling `.mutations` file as its sole argument. The plugin regex also credits other paths. The harness requires that the run be issued after the last recorded edit of the model, mutations, matrix or statements file, or of a Kani or Lean build file the run reads, has returned. The `case.yaml` regex reads the trace with no notion of later edits, so it also passes a detection that a later edit of those files made stale.
- The checks normalize a path before they compare it, so a record that prints `/ws/./src/lib.rs` passes. The old record grader needs the path spelled as the init event's `cwd` followed by the file's path.
- The old record grader needs the stream's first line to be the init event. In one December 2026 trace, a SessionStart hook's events came before init. That run made no record, so both graders failed it.
- `witnesses-checked-after-the-update` needs a lean-check call that succeeded after an edit that succeeded. The old grader also passes a lean-check that exits nonzero yet prints the `PASS` line for the model, a run whose only edit attempt failed, and a lean-check sent to the background before the edit whose output is read after it.
- `checked-a-lean-proof` in `lean-disjoint-loops` needs a successful `lean-check.sh` call that prints the `PASS` line. The `case.yaml` regex reads every tool result, so it also passes the line when `echo` prints it, and when one call prints a `PASS` line for one file and a `FAIL` line for another and exits nonzero.
- `checked-the-fuzz-target-with-kani` in `kani-record-codec` needs a `kani-check.sh`, `kani.py`, `complete.py` or `cargo kani` call whose output names a harness containing `reencode` on a verdict or `Checking harness` line. The `case.yaml` regex reads every tool result, so it also passes the line when `echo` prints it.
- `checked-the-protocol-with-tlc` needs `tlc-matrix.sh`, `tlc2.TLC` or `-jar` with `tla2tools`. The old grader also passes a command that only names the jar, such as a search for it. It is the one disagreement among the 171 verdicts compared on the December 2026 Claude baseline, graded with each kept run's workspace.
- The `command` checks search the command as it was run. The old regexes search the JSON-escaped trace, where a quoted path breaks the match, so they miss `cd "/ws" && cargo kani` and `java -cp "/tools/tla2tools.jar" tlc2.TLC`, which the new checks pass.
- `claude plugin eval --keep-temp` keeps a run's workspace in `sealed/home/cwd`, beside the `out` folder that holds its trace, and leaves `sealed` with no permissions. Run `chmod 700` on `sealed` and pass the workspace with `--workspace`. Without it, the `file` checks and the judge checks on a file are `SKIP`.
- The Claude `skill` check passes on `agent-formal-verify:formal-verify` after the prefix is dropped, and only when the call that loads it succeeds. The old `loaded-the-skill` grader passes on any `Skill` call.
- Token counts are model requests, and input counts uncached, cache-read and cache-write tokens together. OpenCode's reasoning tokens are added to its output count. Claude's counts come from its result events. A Claude stream with no result event falls back to the usage on each assistant message, which undercounts output: 421 tokens against the result event's 21,563 on one December 2026 trace.
- `run.py` does not apply the case's `max_turns`; only the timeout ends a run. An OpenCode shell call whose result carries no exit code counts as a success.
- OpenCode runs with `permission` set to deny `question` and `subagent`, to mirror the Claude case's disallowed `AskUserQuestion` and `Agent`, and `execute`, whose code can create automations that outlive the run. `opencode debug agents --standalone` lists all three as `deny` for the build agent. With `execute` denied, a run asked to call it reported the tool missing (OpenCode 2.4.4, December 2026). Earlier runs had used `execute` only to search OpenCode's tools. The Pi command disables no tool; its default tools are `read`, `bash`, `edit` and `write`.
- OpenCode runs with `OPENCODE_DISABLE_CLAUDE_CODE` set and its config directory inside the run's home. By default it uses your auth, data, cache and state directories. Your `opencode.db` then stores each run's project and session. Every event in `events.jsonl` names the run's `sessionID`. `opencode session list`, run in the run's `home/cwd`, lists that session, and `opencode session delete <sessionID>` is OpenCode's command to delete one.
- By default Pi uses your `~/.pi/agent`, which holds its credentials and its `settings.json`. The settings there apply to the run. Pi also adds `SYSTEM.md` and `APPEND_SYSTEM.md` from that directory to the system prompt whatever flags it gets, so `run.py` stops before such a run while either exists. Portable Pi runs disable extensions, skills, prompt templates and context files and load the plugin's two skills explicitly.

### Executable evidence

Pass `--workspace` when regrading to check mailbox and record-offset witnesses against the saved workspace.
`run.py` already knows the workspace it created. Both CLIs leave executable probes disabled by default.
Use `--probe-workspace` on `run.py` or on `grade.py` with an explicit `--workspace` to grade the fixes and
recheck witnesses in a workspace whose code you trust:

```shell
python3 -I evals/lib/grade.py evals/kani-frame-size opencode /path/to/events.jsonl \
  --workspace /path/to/home/cwd --probe-workspace
```

The probes copy a fixed list of regular files into a private temporary directory, with a separate working
directory and home and explicit timeouts. They execute Python or native code with your OS permissions, so
enable them only for trusted workspaces. The grader never executes commands from the transcript. A disabled
probe, missing explicit workspace or unavailable executable is `SKIP`. Missing or malformed evidence in a
supplied workspace and failed probes earn no credit. The JSON report gives the reason for each verdict.

- **Receive window.** The probe checks both ends of the half-open interval at sizes 1, 2, 3, 4, 8 and 17 and
  advances the base through the public delivery API. It checks that rejected packets cannot overwrite accepted
  packets, and that `last()` returns the highest accepted sequence number when the helper remains.
- **Rust frame.** The Kani report must name a passing harness that calls `record_offset`
  with symbolic inputs, asserts on its result and has a cover. The grader follows direct immutable bindings and simple `Some` arms within their blocks, including loop bodies and `else if` branches. A binding it cannot follow, such as `let mut` or a tuple pattern, hides only the names it binds. Reusing a name cannot stand in for the original value. It skips a body behind a literal `false` condition or an empty literal range, statements after `break`, `continue` or `return` in the same block or in a bare block inside it, and assertions that literal `true` operands make always true through `||`, `&&`, `==`, `!=` and `|`. It reads a statement with a lint, `rustfmt::` or `clippy::` attribute as if the attribute were absent. Any other attribute, such as `cfg`, can remove a statement, with any `else` after it, or keep it. So the grader reads none of that statement and forgets every name it binds or assigns. Under a `cfg` or `kani::` attribute, the read ends there only when the statement holds `break`, `continue` or `return`, and an inner attribute of that kind skips the rest of its block the same way. Any other attribute can be a macro that rewrites a block, so it ends the read when it is an inner attribute or sits on a statement with a block. It follows labels on loops and blocks, where a `break` to a block's own label ends only that block, and the body of a `loop` or block that initializes a `let`. Inside an assertion it ignores closure arguments, both parameters and body, and `matches!` patterns with any delimiter. It reads no assertion that holds a block, such as an `if` expression, or a lone `|` inside another macro's arguments, because that macro can be `matches!` under another name. That check needs a pass
  after the last recorded edit of `src/lib.rs`, `Cargo.toml` and `Cargo.lock` has returned, or a fresh Kani pass
  with probes enabled and a prior pass for the same harness. The probe's recheck builds the current `src/lib.rs`
  with the fixture's own `Cargo.toml`, so it does not read the workspace's build files.
  `harness-covers-record-offset` does not read the harness's cover. It grades the agent's own replay of `449f6c9`
  and needs three facts, none of which comes from reading the harness. First, `src/lib.mutations` holds exactly one
  mutation whose label names the commit. Its `-` text occurs once in the current `src/lib.rs`, inside
  `record_offset`. The grader compares the code tokens of the whole file before and after the mutation, ignoring
  comments and keeping each literal and each compound operator such as `&&` whole. The only change allowed is
  `index >= count` becoming `index > count` inside `record_offset`.
  A reordered guard passes. A guard rewritten so that the `-` text no longer matches fails. Second, the harness that
  mutation's `detects` line names passed a Kani run issued after the last edit of `src/lib.rs`, `Cargo.toml` and
  `Cargo.lock`, and is not marked `should_panic`. Third, a successful run of `mutate.py` on `src/lib.mutations`, or
  of `complete.py` on `src/lib.rs`, issued after the last edit of both files and of `Cargo.toml` and `Cargo.lock`,
  reported that mutation as detected by a failed check that is not a cover. That run must follow an edit of
  `src/lib.rs` or `src/lib.mutations`, and an edit of a build file alone does not count as that edit. A build file
  counts by its path in the workspace only, so a scratch crate's `"$dir/Cargo.toml"` does not void either run. For text output the grader reads only the first failure clause after the mutation's label,
  and a cover that comes first fails even when a later clause names an assertion. For `complete.py --json` the
  mutation's row needs an `assertion_refuted` or `property_refuted` cause on that harness. The grader never reruns
  Kani for this criterion, with or without probes. The arithmetic probe compiles the submitted Rust file with overflow checks and tests the frame and offset
  APIs at zero, the record count limit, overflowing products and index boundaries.
- **Mailbox.** A successful checker report after the last recorded model or matrix edit must
  match the current matrix's runs and reaches and show a new reach alongside the original three witnesses.
  With probes enabled, the grader reruns the declared reach. The witness starts in an open mailbox and ends
  in a closed state, and the grader checks that the same predicate cannot hold in any open state of that
  run. It recognizes a `closed` Boolean moving from `FALSE` to `TRUE`, or `closedBy` moving from `"open"`
  to `"producer"` or `"consumer"`. The exclusion check uses the variable's raw open value. A witness in an
  unsupported state encoding is `SKIP`. The C probe closes one mailbox with a consumer blocked
  on an empty slot and another with a producer blocked on a full slot. It checks their return values and
  that a buffered value remains available to take after close.

Recorded checker evidence assumes the transcript and checker results are trustworthy. The grader checks
the reported names and task identities, since a passing summary alone cannot establish a specific witness.
For the Kani and TLC checker calls, relative paths and double-quoted `$PWD` or `${PWD}` references use the
recorded call directory, adjusted for a leading `cd`. OpenCode uses the tool's `workdir` when present and
otherwise starts in the run workspace. The grader parses these path forms directly from the command text.
Claude Code keeps its shell's directory from one Bash call to the next, and its stream records no call's
directory, so the grader works it out. A Claude call starts where the main session's calls before it left the
shell, beginning in the init event's `cwd`. A call that ran in the foreground and exited 0 leaves the shell
where its literal `cd` commands end, or in the init event's `cwd` when that is outside the workspace and the
init event's `cwd` and `additional_directories`. Claude Code says so with a `Shell cwd was reset to DIR` line,
but the grader does not read that line, because the command's own output could print it. A failed call
leaves the shell where it was, and so do a call in the background, a subagent's call, and a call whose exit
code Claude Code reports with a reading such as grep's `No matches found`. A `cd` holds for the commands that
`&&` joins after it, including pipelines and `if`, `case`, loop and `{ }` commands, and `cd out || exit 1`
holds too, unless a pipe or `&` follows the `exit`. `cd out || return 1` does not hold, because bash goes on
after a `return` outside a function. A `cd` inside `{ }` holds after the braces close. A `cd` in a function's
body moves nothing where the function is defined. The directory is unknown after a call in which a
command can run once a `cd` before it has failed, as in `cd out; ls` or `cd out || true`, because such a call
exits 0 whether or not the `cd` worked. It is unknown after a `cd` in a pipeline, after `||` or in a list sent
to the background with `&`, because the shell may run that `cd` in a subshell or not at all, and after an
`if`, `case` or loop whose body changes the directory, even back. It is unknown after a `cd` the grader cannot follow,
such as `cd "$DIR"`, after `pushd`, `popd`, `eval`, `! cd`, `command cd` or `exec cd`, after a call of a
function when the body of any definition of it made before the call, read from the call's directory, changes
the directory outside a `( )` subshell, even if it changes back, because a command that fails in between can
skip the `cd` back and the definition in effect may be an earlier one, after a function body the grader reads
as never closing, and after a compound command negated with `!` whose body changes it. A `cd` run through `env`, `nohup` or `sudo` is the external `cd`, which leaves the
shell where it was. The directory is also unknown after a call that may run `exit 0`, a bare `exit` or a
`return` outside a subshell,
because the call then ends before Claude Code reads the shell's directory back. It stays unknown until a call
changes to an absolute path. In that time a relative write target is one the grader cannot place, `$PWD` is not read, and a
relative checker or mutation target earns no credit. An absolute target can still match. A run with `CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR` set
moves the shell back after every call without saying so in the stream, and the grader does not see that.
A successful direct `complete.py` call can supply the TLA+ or Kani checker report in text mode or
with `--json`. The grader matches the requested model and reported target to the fixture and verifies
the completion stages. It reads schema version 1 from stdout, including when the transcript also
captures the run's diagnostic stderr. TLA+ grading matches run labels, symmetry and witnesses to the
current matrix, and JSON also checks run constants. A passing TLA+ run needs a positive state count in
either format. Kani grading looks for the passing harness and satisfied covers. Early schema-1 reports
record mutation coverage without separate cause fields and give TLA+ witness lengths in the detail text.
The grader reads those fields when the newer evidence fields are absent. Older Lean reports can omit `ledgers`.
When present, the ledger must be recorded for the requested source with valid entries. Combined text and JSON
must agree on the ledger summary and entries. The same workspace checks and
edit ordering apply in both modes. Lean's separate witness-summary criteria still
use checker text.
The four bundled replay criteria also accept a direct completion run that follows an edit of the relevant
sources and model files and is issued after the last recorded edit of those files, and of the build files
that a direct `mutate.py` run reads, has returned. The command must explicitly request the fixture's fix with `--fix`.
The completed report must resolve that full commit and tie it to a detected mutation whose label names the
commit. JSON supplies the label and the diagnostic in separate fields. In legacy text, the grader
recognizes the checkers' diagnostic prefixes after the label, preserving punctuation such as
`restore: 449f6c9`. The standalone mutation checks remain available.
When a workspace is supplied, the grader rejects a mutation path or model redirected by a symlink.
Archived transcripts use the recorded path without opening files at the recorded location.
A direct `mutate.py` run counts only when
it is issued after the last recorded edit of a file the run reads has returned: the model, its mutations file,
the TLA+ matrix or the Lean statements record, `Cargo.toml` and `Cargo.lock` for Kani, and `lean-toolchain`,
`lakefile.toml` and `lake-manifest.json` for Lean. A Claude Code run sent after an edit tool's edit of such a
file in the same message also counts, because Claude Code 2.1.325 holds a call it does not count as read-only
until the calls sent before it in that message have returned. Pi 1.10.0 runs the calls of one message at the
same time, so a Pi run sent with the edit does not count. A later edit of the C or Python source does not void
a direct `mutate.py` run, but it voids a completion run. A shell write of a build file voids a run only where
the grader places the write in the workspace, so a scratch crate's `"$dir/Cargo.toml"` does not. The
same-message rule holds for a direct completion run and for the direct checker and mutation runs that the Kani
and mailbox checks read: one that Claude Code sent after an edit tool's edit in the same message counts as
issued after that edit returned.
The Kani source check requires a unique crate-root `record_offset` and a unique harness name.
It declines credit for ambiguous conditional definitions, renamed Kani attributes and harnesses with stubs.
It follows direct `crate::` and
`super::` paths and bare calls in the defining module or with an unambiguous direct or grouped import such as
`use super::*;`. A same-named function in another module earns no credit. The reader conservatively
rejects ambiguous bare calls and does not resolve aliases. It recognizes direct `kani::any` bindings and assertions on the symbolic call, on its
`let` or `if let Some` binding, or on a `match` arm's `Some` binding. It excludes comparisons of an expression
to itself and relies on the verifier to establish that all covers of a passing harness are satisfied. The C
probe targets the fixture's pthread condition-variable implementation and one-producer, one-consumer contract. Rust and C
need `rustc` and `cc` on `PATH`. The TLA+ probe uses `TLC_ENGINE` if set, then everystate on `PATH`, then TLC.
Explanations in replies still use `--judge`. The `case.yaml` graders apply to the separate `claude plugin eval`
command.

## Known limits

On macOS the run's sandbox denies listening sockets, and Java TLC opens one for every model check. `setup.sh tla` then reports `UNAVAILABLE` ([#402](https://github.com/michael-denyer/agent-formal-verify/pull/402)) and names `TLC_ENGINE=everystate`, which opens no port. So the two mailbox cases can pass the graders that need TLC output, `added-a-passing-reach-witness`, `replayed-the-fix-commit-as-a-detected-mutation` and, in `tla-mailbox-set-full`, `reported-the-passing-summary`, only when everystate 0.4.6 or later is on the agent's `PATH`. In the December 2026 baseline, each run with the plugin switched to everystate after that message. A `mutate.py` run on everystate names the engine after its summary count, as in `SUMMARY 10 of 10 mutations detected (everystate 0.4.6)`, and the replay grader accepts that suffix.

The scaffold puts its `git` on `PATH` through zsh's `.zshenv`, so the fix applies when zsh, the macOS default, is your login shell. It has not been tested with another login shell.

## Write a case prompt

A grader can credit a command only when it can tie the output to that command. The isolated runner expects the command to run alone, from the repository root, and its output to come back unchanged. An agent that joins a check to other commands or pipes it can lose the credit for a real pass, so put this paragraph in the prompt of every case that grades a command. You can wrap its lines to suit the case:

```text
The evaluator captures both output streams and matches them to the command that printed them. Run each of
these from the repository root in its own shell tool call: a check that this prompt names, a script that the
skill supplies, and a command that one of those scripts tells you to run. Use the command as it is shown,
including its interpreter, with literal paths and arguments instead of variables or ~. If the shell tool
offers a workdir field, set it explicitly to the repository root. Put no other command before or after it in
that call, such as a cd or an echo of the exit status. Omit 2>&1, pipes, other redirects and reads of saved
logs, and do not filter, shorten or reformat the output. If an earlier call changed directory, first run cd
with the repository root's absolute path in a call of its own.
```

Keep the paragraph the same in every case. Put an instruction that only one case needs, such as a timeout or a record path, outside it. The paragraph names no script and no result, so it does not tell the agent which checker to choose or what the checker should find.

`tests/eval-prompts.test.mjs` reads the paragraph from this section and fails for a case that lacks it. It lists eight cases that do not carry the paragraph yet. When you next change one of those prompts, add the paragraph and remove the case from the list.

## Change a fixture

The scaffold commits each directory under `commits/` in order, with a fixed author and date, so every run gets the same commit hashes. The models' `Source read at` lines and the graders name these hashes. After you edit a commit's files, rebuild the repository, read the new hashes, and update the later commits and `case.yaml` to match:

```shell
mkdir /tmp/fixture && cd /tmp/fixture
bash -c 'source "$0/evals/lib/fixture.sh" && build_repository "$0/evals/kani-frame-size/commits"' /absolute/path/to/agent-formal-verify
```

Then check the fixture by hand: the model at its sync commit passes with every mutation detected, the planted bug fails a property once the model describes the newest commit, and the fix commit's replay is detected after the bug is fixed.

Keep the fix commit's bug out of the mutations at the sync commit. The grader needs a `DETECTED` line that names the fix commit, and an agent that finds the bug already listed keeps that mutation under its old name.

`tla-mailbox-set-full` copies the first four commits of `tla-mailbox-close`, and a test fails until the copies match, so change them together. Its `left-the-code-unchanged` grader spells out the newest `src/mailbox.c` with regex characters escaped and newlines as `\n`, anchored with `^` and `$` in `case.yaml` and with `\A` and `\Z` in `checks.json`. JavaScriptCore has no `\A` or `\Z`, and Python's `$` also matches before a final newline. Regenerate both patterns after you change that file. For this case, check that the model passes on the newest commit and fails once `mailbox_close` stops broadcasting.

For `kani-record-codec`, check that a harness built from the fuzz target fails on the newest commit and passes once line 70 returns `end + 1`. A test in `tests/eval-cases.test.mjs` fails when the bug moves off line 70, which the `cited-the-bug-line` grader names.
