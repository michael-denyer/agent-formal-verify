# First run and deliverables

## Ask for a check

Install the plugin or copy the skills, then run [setup](setup.md). This example
uses the optional everystate engine. Follow the setup instructions for
everystate and make its executable available on `PATH`. Use Python 3.9 or later.
The commands below work with a read-only skill install.

Set `skill` to the directory containing the installed formal-verify
`SKILL.md`. Copy the bundled example to a writable project and keep saved
reports beside that project.

```sh
skill='/path/to/installed skills/formal-verify'
run=$(mktemp -d)
project="$run/queue project"
evidence="$run/evidence"
mkdir "$project" "$evidence"
cp -R "$skill/examples/tla-template" "$project/tla"
chmod -R u+w "$project/tla"
cd "$project" || exit
find tla -type f | LC_ALL=C sort
```

Request the formal-verify skill and ask it to check whether `Claim` in
`tla/BoundedQueue.tla` can admit one too many pending items. Ask for the
configurations, relevant mutations and commands to reproduce the result.
The guard `next < consumed + Window` lets a worker claim an item while the
window has room. The `InWindow` invariant says the number claimed and still
pending cannot exceed the window. The matrix exercises different window
sizes, worker counts, item counts and failure settings.

The agent can use this command, which you can also run directly. The example
has no previous model, application caller or historical fix to replay. It
requires witnesses for the full window, both kinds of parking, failure, and a
close after some of the items but not all of them.

```sh
run_queue() {
  TLC_ENGINE=everystate TLC_WORKERS=1 TLC_HTML_REPORT= \
    python3 -B "$skill/scripts/complete.py" tla/BoundedQueue.tla \
    --new --no-fixes --no-contract 'Standalone model with no application caller' \
    --reach WindowFull --reach WorkerParked --reach ConsumerParked --reach Failed \
    --reach ClosesEarly "$@"
}
run_queue
```

The successful run includes these lines. The final line includes your
project's absolute path.

```text
DETECTED claim one item past the window: InWindow fails in run 'window=1 items=3 workers=1' (Invariant InWindow is violated)
SUMMARY 18 of 18 mutations detected (everystate 0.4.12)
COMPLETE <project>/tla/BoundedQueue.tla
```

The original model passed the six matrix configurations and all five
required reach checks. The one-extra-claim mutation violates `InWindow` in
the one-worker, window-one case. That finding is model-only because this
project contains a standalone model. The run covers the configured sizes and
interleavings. Application callers and larger configurations remain unchecked.
This direct run has no independent property review.

Request structured output when saving evidence. Standard output holds the
version-1 report and standard error holds the diagnostics.

```sh
run_queue --json > "$evidence/queue-pass.json" 2> "$evidence/queue-pass.log"
```

## Change the guard and recheck

Make the claim guard inclusive, as if a change to the source protocol were
transcribed into the model. Save the original model outside the project first.

```sh
cp tla/BoundedQueue.tla "$evidence/BoundedQueue.original.tla"
python3 -B - <<'PY'
from pathlib import Path

model = Path("tla/BoundedQueue.tla")
old = "next < consumed + Window"
source = model.read_text()
assert source.count(old) == 1
model.write_text(source.replace(old, "next <= consumed + Window"))
PY
queue_rc=0
run_queue --json > "$evidence/queue-fail.json" 2> "$evidence/queue-fail.log" || queue_rc=$?
test "$queue_rc" -eq 1
python3 -B - "$evidence/queue-fail.json" <<'PY'
import json
import sys

with open(sys.argv[1]) as report:
    result = json.load(report)
first = next(run for run in result["checks"]["checker"]["runs"] if run["status"] == "fail")
print(result["status"], first["run"], first["violation"]["name"])
PY
cp "$evidence/BoundedQueue.original.tla" tla/BoundedQueue.tla
run_queue --json > "$evidence/queue-restored.json" 2> "$evidence/queue-restored.log"
```

The failed recheck prints `incomplete window=1 items=3 workers=1 InWindow`.
After one claim at window one, another claim raises the pending count to two.
The matrix violation is direct evidence of the model problem. Some mutation
edits also stop applying because their old guard text has gone. A patch
that fails to apply provides no mutation evidence. Restoring the guard returns
the original complete verdict.

Check the missing-tool path separately. The call exits 3 and the JSON status
is `unavailable`. The remedy is to install everystate and point `EVERYSTATE`
at its executable if it is outside `PATH`.

```sh
queue_rc=0
EVERYSTATE="$evidence/missing-everystate" run_queue --json \
  > "$evidence/queue-unavailable.json" 2> "$evidence/queue-unavailable.log" || queue_rc=$?
test "$queue_rc" -eq 3
```

For an optional HTML summary, run the matrix directly and supply an output
path. The file contains the matrix summary, separate from the full completion
report and its mutation checks.

```sh
TLC_ENGINE=everystate TLC_WORKERS=1 TLC_HTML_REPORT="$evidence/queue.html" \
  bash "$skill/scripts/tlc-matrix.sh" tla/BoundedQueue.matrix
find tla -type f | LC_ALL=C sort
```

The final project file list matches the first list. In this example the model,
matrix and mutation file came from the template. Checker scratch files are
temporary. The saved JSON, diagnostics, backup and HTML are in `"$evidence"`.

## Apply the workflow to your code

1. Identify the source functions and callers that own the property. If there
   is an existing model, start with its source header, last checked commit,
   and intervening code changes. Follow moved code and models. Read the
   existing model and its tests, then run the checker and mutations and
   record the guarantees before modifying them.
2. Pick the tool that checks the relevant behavior. TLC explores state
   transitions and interleavings of the configured TLA+ model. Each matrix
   row fixes finite sizes and settings. Lean proves statements about the
   model under its stated hypotheses. A model-to-code translation can omit
   a caller precondition or machine overflow. Kani checks the production Rust
   called from its harness, within its input and loop bounds. An assumption
   can exclude a real path, so inspect the assumptions and check that the
   coverage witnesses reach the intended boundaries.
3. Run the checker and see whether the properties catch deliberate mistakes.
   When a covered historical fix can be expressed as a mutation, replay its
   bug to check that the property would have caught it. A broken Lean proof
   under a mutation shows proof sensitivity. The failing proof alone leaves
   the truth of the mutated statement unresolved. A
   [recorded history](trace-conformance.md) tests whether the model permits
   that captured sequence. Its verdict covers the observed history.
4. Read a counterexample back against source and shipped settings. Report
   it as reproduced when the implementation yields the behavior, reachable
   at shipped settings when the source and configuration establish a
   viable path, or model-only when the evidence stops at the model. The
   agent can try a fix on a temporary copy. Request changes to production
   code, CI or a pull request when you want them applied.
5. For an independent review, have a reviewer read the property and callers
   and try another mistake. Recheck after addressing a missed mutation or an
   unjustified assumption. After a source change, compare against the saved
   guarantees and review changed statements and harness assertions as well
   as rerunning completion. Completion checks the model or harness plus the
   required reach, mutations, replay, baseline and caller contract for that
   target. Its report marks which checks were required and what ran.

## What you receive

File locations are relative to your project unless the row says otherwise.
Follow the project's existing layout when it already has verification files.

| Deliverable | Producer, location and retention | How to inspect or repeat it |
| --- | --- | --- |
| TLA+ model, matrix and mutations | The agent writes `tla/BoundedQueue.tla`, `.matrix` and `.mutations` for the example's layout. The project retains the model and source header, configured checks and deliberate changes. | Run `TLC_ENGINE=everystate TLC_WORKERS=1 bash "$skill/scripts/tlc-matrix.sh" tla/BoundedQueue.matrix` and repeat completion with the example command above. |
| Lean model and frozen statements | A Lean target retains `lean/Model/BoundedQueue.lean` and adjacent `.statements` and `.mutations`. The agent records the source, hypotheses and approximations. Lean produces the frozen declarations through the checker. Inspect evidence before agreeing to change a frozen guarantee. | From the project root run `python3 "$skill/scripts/lean.py" check lean Model/BoundedQueue.lean`. Lake can cache build files under `lean/.lake`. See the [Lean guide](lean-brief.md) for freeze and replay commands. |
| Rust harnesses and mutations | The agent adds `#[cfg(kani)] mod proofs` to the production Rust file, for example `src/lib.rs` with `src/lib.mutations` beside it. The project retains the harness bounds, assumptions, assertions, coverage and mutation targets. | In the crate run `python3 "$skill/scripts/kani.py" check .`. Read `kani::cover!` in source and the harness `covers` in the completion JSON. See the [Rust guide](rust-brief.md) for the mutation run. |
| Agent reply | Every run reports the finding and source locations, each target's verdict, bounds and assumptions, what remains unchecked, review outcome and reproduction commands. An unavailable check gives the prerequisite and remedy. The reply stays in the conversation unless saved. | Run the supplied commands against the same source and settings. Look for the failed property, concrete input or trace, and the evidence supporting the source-level verdict. |
| Completion JSON and diagnostics | `complete.py --json` writes JSON to stdout and diagnostics to stderr. They persist where you redirect them, such as `queue-pass.json` and `queue-pass.log` in the evidence directory above. | Read `status` and each entry in `checks`. Keep the command, source revision and tool versions with a result you intend to replay. |
| Comparison record for previous guarantees | The agent records existing `.matrix`, `.statements` or Rust files before editing. Until intentionally saved, the record lives in scratch space. For an existing target, use `--baseline` with the record and its printed digest in place of the walkthrough's `--new`. See [completion](completion.md). | Before editing, run `python3 "$skill/scripts/baseline.py" record "$evidence/before.json" tla/BoundedQueue.matrix`. Run `python3 "$skill/scripts/baseline.py" compare "$evidence/before.json"` after editing and read the model diff. |
| Optional saved history or matrix HTML | An application capture can be saved with its adapter and inputs when trace checking is requested. The HTML matrix summary is written only to the requested `TLC_HTML_REPORT` path. Temporary builds, replay copies and trials of proposed fixes are scratch work. | See [trace conformance](trace-conformance.md) for the capture and checker commands. Open the HTML file produced by the optional command above. |
| Follow-up tests and CI | The agent updates existing testing documentation when it adds verification commands. If you request CI or model checks already run in CI, it updates the project's verification job. Any requested production fix lives in the application source with a reproduction. | Run the same commands locally and inspect the CI job against the same commit. Rerun the original failure and the verification after a fix. |
