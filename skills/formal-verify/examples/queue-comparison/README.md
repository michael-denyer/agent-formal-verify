# Compare queue operations

Generate cases with `examples/queue-comparison/cases.py`, then pass the JSON file
to `scripts/compare-steps.py` with `--code examples/queue-comparison/rust_driver.py`,
`--model examples/queue-comparison/lean_driver.py` and `--json`. Resolve these paths
against the installed skill. Rust and the pinned Lean toolchain must already be
installed. Each driver builds from declared sources in a separate temporary directory.

The 31 legal states comprise 13 for window 1 and 18 for window 2, with next at
most 6. Each supplies a claim and consume: 62 operations, not histories. The
original repository test comparing 31 states remains independent. This command
does not establish TLA+ agreement, concurrency correctness or all-width equivalence.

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
dependencies. Interpreter children, executable scripts and shell wrappers are rejected; drivers
requiring them need a provenance-aware adapter. A native tool's own dependencies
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
