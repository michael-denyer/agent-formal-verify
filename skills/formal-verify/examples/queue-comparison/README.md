# Compare queue operations

Generate cases with `examples/queue-comparison/cases.py`, then pass the JSON file
to `scripts/compare-steps.py` with `--code examples/queue-comparison/rust_driver.py`,
`--model examples/queue-comparison/lean_driver.py` and `--json`. Resolve these paths
against the installed skill. Rust and the pinned Lean toolchain must already be
installed. Each driver builds from declared sources in a separate temporary directory.

The 31 legal states comprise 13 for window 1 and 18 for window 2, with next at
most 6. Each supplies a claim and consume: 62 operations, not histories. The
original repository test comparing 31 states remains independent. This command
alone does not establish TLA+ agreement, concurrency correctness or all-width equivalence.

The version-1 case object requires `widths` (`input` and `output`, unsigned bits),
`constants` (integers or integer arrays), `sources`, `settings`, and nonempty
`cases`. Each case has a unique `id`, `operation`, `pre`, and `arguments`.
Both sides receive the same input, never the other side's output. The `code` and
`model` inventories each name one `root` and explicit relative `files`, including
their driver. Relative roots resolve against the case file. Symlinks, caches and
Python binary modules are unsupported. Drivers export `run(data, side)` and
return `settings`, `tools` (version strings), and ordered `results`. Each result
echoes the exact case as `input`, with `outcome`, `value` (integer, integer array
or null) and `post` (integer or integer array). Output width may exceed input
width to preserve mathematical model results. An accepted unchanged state
differs from refusal.

The report has `kind: step-comparison` and `version: 1`. Exit 0 means complete
agreement; exit 1 means a complete comparison differs, with the first differing
ID and total count. Exit 2 means invalid input, 3 missing prerequisites, and 4
unsupported or incomplete evidence. Malformed output, crashes, changed settings,
source drift and missing cases never establish a mismatch. `--timeout` bounds
each subprocess tree (30 seconds by default, at most 3600). Ordinary completion
reports and their stages are unchanged.

Python runs with interpreter isolation, no site hooks and no ambient import
roots. Only declared source files are copied; no bytecode is copied or written,
including for indirect imports. A fresh interpreter bytecode prefix also
prevents file loaders from reading caches outside the staged sources. Imported source names are recorded and bound
through the report's original resolved paths and SHA-256 digests. Both original
and staged bytes must remain unchanged. Case, driver and source-root aliases must
continue resolving to their original locations. Explicit Python file loaders
are also checked against the declared staging inventory, including relative
filenames. Subprocesses that supply a custom environment or working directory
are unsupported, so executable classification and execution share one context. The standard library, drivers and native
tools remain trusted. Drivers must declare all source and build inputs and
faithfully report settings, versions and observations. They are adapters, not
hostile programs in a sandbox. Custom loaders and native wrappers must not hide
dependencies. Python children, executable scripts and shell wrappers are rejected; drivers
requiring them need a provenance-aware adapter. Any other interpreter counts as a
native tool. A native tool's own dependencies, the files that it reads
and system libraries remain outside the source digest. Neither side of a
discrepancy is automatically correct.

A driver completion record is accepted only after its process session has been
stopped and checked for remaining live processes. This includes successful and
failed drivers with background children whose output streams were redirected.
Unavailable process inspection leaves the comparison inconclusive. Drivers and
native tools must not deliberately detach work to evade their process session.

An abruptly exited or signalled driver may take the configured timeout to
report inconclusive evidence. Its session leader remains unreaped until
cleanup, preserving the identity used to terminate surviving children.

## Boundary settings and target-owned drivers

The Rust driver accepts `settings.code.overflow_checks` as either `true` or
`false` and passes that setting explicitly to both compilations. It catches a
Rust unwind at the individual operation and records `panic` with the original
state. This observation is different from a driver crash, which leaves the
comparison inconclusive. The adapter assumes an unwinding panic runtime; it
cannot observe the state of an aborted process.

For window 2, the guard cases use sums of 65,534, 65,535 and 65,536. A claim
from `(65534,65534)` panics with overflow checks enabled
and refuses with checks disabled, while Lean accepts `(65535,65534)`. This state
is reachable after 65,534 claim/consume pairs from zero. Widening only the Rust
guard operands to `u32` makes this case agree in both profiles. At `(65535,65535)`
that widened control exposes increment overflow: Rust panics or wraps to
`(0,65535)`, while Lean reaches `(65536,65535)`. Keep output width at least 17
bits. Truncating the Lean result would hide the discrepancy. These two-way
observations cover inputs outside the small harness bounds. The template's
hypothetical C implementation describes a separate mapping.

Other targets supply their own Python adapters implementing `run(data, side)`.
Declare the adapter, every intermediate Python import, production source, model
source and toolchain configuration in the corresponding inventory. Translate
only inputs and observations in the adapter; invoke the actual target function
and model. For counters modelled by natural numbers, document wrapping or other
width approximations explicitly. Keep a corrected observation model separate
from the original proof model, because changing the arithmetic may invalidate
its theorems. A disagreement does not establish which side is wrong.

The repository's `tests/comparison-boundaries.py` demonstrates this interface
with independent Python and Lean in-flight counters. Seven hand-picked inputs
agree; 499 of 1,000 fixed-seed inputs agree with natural subtraction. The first
discrepancy is `(15,43)`, Python 65,508 and Lean 0. A separate wrapping Lean variant
agrees on all 1,000. Direct and indirect imports with deliberately stale Python
bytecode must still observe changed source: modulus 32,768 produces 32,740 at
`(15,43)`, differing from the corrected Lean model's 65,508. Missing observations
leave this requested comparison unresolved regardless of other passing checks.

## Optional TLA+ comparison

Add `--tla examples/queue-comparison/QueueProjection.tla` to the same command.
Set `TLC_ENGINE=tlc` or `TLC_ENGINE=everystate` and prepare the selected engine
first. `TLC_TIMEOUT=30s` bounds each TLA+ run; `--timeout` continues to bound
each production or Lean driver. The bundled adapter imports the existing
`examples/tla-template/BoundedQueue.tla`. For a target-owned adapter, copy
`QueueProjection.tla` and `BoundedQueue.tla` together and supply the copied
entry path. Keep the adapter byte-for-byte identical to the installed copy;
edit the sibling queue model. Altered adapters leave the check inconclusive.
Imported sibling modules retain their names and relationships;
the report records their resolved paths and digests. `QueueVectors.tla` is
reserved for the generated observations and must not already exist there,
including under another capitalization. Case-folding module-name collisions
and nonstandard filename suffixes are rejected before staging.

Only complete two-way agreement enters this check. The exact domain remains
13 states for window 1 and 18 for window 2, each with a claim and a consume.
The adapter traverses 26 and 36 **operation rows**, in order, with a cursor.
It constructs each input independently, then holds at the final row. This is
a traversal of test inputs, not an execution history of the queue. Both a
finished invariant search and a witness visiting every row through the last
one are required for agreement. The separate 31-state repository control
continues to run.

Each input has one worker, seven items, an open queue, no parked threads or
injected failures, and all pending slots ready. The actual imported `Claim`
and `TakeNext` actions must enable a successor with the expected counters and
phase, and must enable no disagreeing successor. Accepted claims enter
`publish`; accepted consumes enter `idle`; refusals enter the corresponding
`wait` phase. A matching successor cannot hide an additional wrong successor.
This projection discards other state changes, concurrency, wakeups, progress,
closure, failures and machine-width overflow. Run the ordinary queue matrix
for its separate concurrency and progress checks.

With `--tla`, `two_way` retains the confirmed production/Lean verdict and its
difference summary; `tla` records the third check separately, including window
counts, final input IDs, trace lengths, tool version and an attributed first
difference when available. Top-level `status` and exit code answer the full
requested comparison. The original top-level `differences` and
`first_difference` fields still describe the production/Lean pair. A TLA+
discrepancy names its input under `tla.first_difference` and may originate in
the projection itself. Missing prerequisites return 3; parse failures,
timeouts, incomplete traversal and unsupported domains return 4 with
`status: inconclusive`, while preserving `two_way`. If the pair already
differs, the third check is `not_run` and the pair's exit 1 is preserved.
No projected result changes the ordinary completion schema or substitutes
for the individual models' proof obligations.

The third stage loads the current Python projection source directly, without
reading or writing its bytecode cache, and records its digest. It rechecks the
case file, both drivers, source-root aliases and every declared source after
TLA+ finishes. A changed or missing input invalidates both nested verdicts;
the original digests remain diagnostic evidence only. A missing third-stage
helper leaves the full request inconclusive even when two-way agreement holds.

A reported TLA+ discrepancy requires the engine's invariant-violation exit,
a finished trace, and an independent one-state replay of the attributed row.
A truncated prefix cannot turn its final printed row into a counterexample,
even if it retains the original log footer.

When `--tla` is requested, the entry module, installed projection helper,
adapter, imported module directories and their TLA+ file membership are
captured before either driver starts. The same lexical bindings and bytes
must remain unchanged before the third stage and at the final verdict.
Adding an undeclared TLA+ sibling also invalidates the requested third check.
A change confined to TLA+ preserves a fresh two-way verdict but leaves the
full agreement request inconclusive. Missing TLA+ inputs at the start remain
unavailable even if they appear later; the two drivers may still establish
their separate result. A complete two-way discrepancy skips the third stage
and retains exit 1, including when the requested TLA+ inputs are unavailable.

The installed adapter and its Python projection helper must match their pinned
digests. A changed or incomplete copy cannot supply a new operation mapping or
trace validator.
The comparison CLI uses Python isolation with site initialization disabled and
loads its helpers from this installation. All local Python imports use a fresh
bytecode prefix with bytecode writes disabled. The staged modules, generated vectors and matrix
must retain their expected bytes and directory membership through the engine runs.
The checker also verifies the private modules and configuration consumed by the
invariant, reach and isolated-row replay tasks. Native searches run from their
private task directories with Java launcher and library environment overrides
removed. Install model dependencies beside the entry module to include them in
the inventory. The selected native executable and its standard library remain
trusted.
