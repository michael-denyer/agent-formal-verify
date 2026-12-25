# Caller contract checks

Use `contract.py` to compare what the implementation returns with independently established caller expectations. Record where each expectation comes from in the target's row. Choose concrete inputs around both sides of a boundary, including the endpoints. For stateful code, include cases that reach the boundary after real API calls. A pass covers the recorded examples. Keep the model, its checks and its mutations for the properties they establish.

## Before editing the target

Write a UTF-8 JSON object keyed by case name, each with an `input` and an `expected` value. Use literal JSON values and unique keys. The helper parses each value and compares its JSON serialization with sorted object keys, so record each value as the probe's serializer writes it: `2` and `2.0` differ, as do `1` and `true`. Python's `json.dumps` writes the float two as `2.0`; `JSON.stringify` and Go's `encoding/json` write `2`. Numbers with fractional or exponent notation are read as binary floats, so use strings to carry exact decimal values when precision matters.

Write a probe in the target repository that calls the implementation through its normal entry points. Use the target's existing test code or runtime where possible. The probe gets one JSON object on stdin with each case name mapped to its `input`. It writes one JSON object to stdout mapping each case name to the observed value. Send diagnostics to stderr. The check shows them when the probe ends. For a documented exception or side effect, observe it and encode it as a JSON value. Use a nonzero exit when the probe cannot finish.

Use an explicit, trusted probe command from the target repository. The helper passes the given argument vector directly to the executable and passes case data only on stdin. Keep the command and the reviewed probe fixed across the edit. If the probe must change to call a moved entry point, check that it still observes the same behavior. Build the current source before probing compiled code. The Python example uses an empty bytecode cache directory and disables cache writes so imports always load the current source.

```sh
python3 "<skill-dir>/scripts/contract.py" record cases.json
probe_cache=$(mktemp -d)
python3 "<skill-dir>/scripts/contract.py" check cases.json "<recorded-digest>" \
  -- python3 -B -X "pycache_prefix=$probe_cache" probe.py
```

Keep the `RECORDED` digest from the first command in the lead's pre-edit record, alongside the evidence and initial verdict. Hold it outside the files given to a modelling agent. An initial contradiction can reproduce a bug when the expected behavior is independently supported. The digest covers the full cases file, including its inputs and expected values. If the target's contract intentionally changes, record the evidence or the user's agreement and retain both digests before accepting the new cases.

## After editing the target

Repeat the check with the pre-edit digest and the same probe as part of the
[completion check](completion.md). For an individual rerun with `contract.py`,
the first word on stdout and exit code give the result.

| Exit | Result | Meaning |
| --- | --- | --- |
| 0 | `PASS` | Every recorded example matched its expected value. |
| 1 | `CONTRADICTION` | At least one valid observation disagreed with its recorded expectation. The output gives the expected and observed values and lists any missing observations. |
| 2 | `INVALID` | The case file, probe output or command usage is malformed, or the recorded case file changed. |
| 3 | `INCONCLUSIVE` | The probe could not start, exited unsuccessfully or reached its 30-second time limit. An unexpected error in the helper prints this result to stderr. |
| 4 | `MISSING` | The case file or one or more observations are missing. |

A contradiction after a fix requires checking both the implementation and probe against the caller evidence. Investigate missing, invalid and inconclusive results before claiming the guarantee on those examples. The digest protects the case file against accidental changes when the same digest is used. Anyone who can replace the digest, probe or helper can change what the run checks.

## Receive window example

The [cases](../examples/receive-window-contract/cases.json) use sizes four and one and advance the base by receiving and delivering packets. For base `b` and size `s`, the window accepts `b <= n < b + s` and `last()` returns `b + s - 1`. The cases check membership and `last()` separately, before and after the base moves. Both an inclusive check that admits an extra slot and an exclusive check with an off-by-one `last()` produce contradictions.

Copy the cases and the [probe](../examples/receive-window-contract/probe.py) beside the target's `window.py`, which exposes `ReceiveWindow(size)` with `receive`, `deliver`, `accepts` and `last`. Run the commands above from that directory. The plugin repository's tests run the probe and cases against the original receive-window bug, the partial fix and the full fix.


## Observe caller preconditions

For each assumption in a target's inventory row, name the property that consumes it, the evidence for the precondition, caller and callee locations, how the argument is formed, checked domain, evidence kind and callers still unchecked. Separate requirements of the property from smaller bounds chosen to finish a search. Use `sync.py <model-file> --source <caller-file> --name <caller>` for known callers and review the source diff manually. A search result cannot establish a complete caller list.

The opt-in [combined cases](../examples/receive-window-contract/observed-cases.json) and [observing probe](../examples/receive-window-contract/observed-probe.py) preserve every legacy public case unchanged, including interior membership checks, and add actual argument observations. Copy them beside `window.py` as `cases.json` and `probe.py` and use the same record/check commands above, or the completion helper's single `--contract` argument. Keep the original cases and probe when existing callers use them.

Before editing, retain the cases digest and separately review and retain the probe path, exact command and digest. The cases digest does not authenticate the probe. Review any probe change and rerun it. Use a newly created empty bytecode prefix with cache writes disabled on every execution, including indirect imports. Retain the import environment and check that imported modules resolve to the intended source; disabling writes alone does not disable reads of stale bytecode.

The combined cases use sizes one and four, initial bases and bases reached by real receives and deliveries. Inputs straddle both boundaries. Expected values follow the documented half-open window independently of the application: accepted packets are stored by sequence number, and delivery removes contiguous entries from the base. Literal expected call traces additionally record the application's two slot calls per delivered packet and its final gap check. The probe profiles the actual synchronous Python `ReceiveWindow.slot` code object before construction without replacing the function. It records entry before execution and associates returns by frame, so direct calls, aliases, pre-bound methods and keyword dispatch share the same observation. Construction is labelled `constructor`; API operations retain their receive/deliver labels. Calls made by the probe to inspect `last()` are labelled `last` before the getter runs, so a getter that drains deferred work cannot supply receive or deliver coverage. Public result rows retain the API operation name. An exceptional exit or a normal return of `None` has a distinct failed-index marker: profiling cannot distinguish those two cases, and neither supplies the required integer index. A callable prior profiler is chained and restored in a `finally` block. A non-callable prior hook (such as native profiling on some Python versions) is rejected before construction or changing the hook, leaving it installed; the failed probe is inconclusive. Calls on other threads, other functions and activity before the probe starts remain outside this scope. It records operation, base, size, sequence and returned index in order. Delivery lists are deep-copied immediately at return, before getters or later API calls, preserving nested JSON values and scalar types. The legacy delivery accumulator extends from the same kind of snapshot. In this fixture sequence numbers and payloads are integers, receive/accepts results are booleans, and `last()` returns an integer; those scalar observations cannot be overwritten through a shared mutable value. This records values at return, not a guarantee that returned objects stay unchanged later. `public` contains refusals, deliveries and `last()` after each operation; `observed_coverage` reports the observed inputs separately. A missing positive observation has a null domain verdict, not a vacuous pass. Compare the full expected trace: missing or duplicated instrumentation, skipped operations and refusal of eligible packets must fail even when every remaining input fits.

Positive size suffices for a modulo slot to be in range. The stronger guarantee that accepted packets do not overwrite each other needs both sequence numbers in the same half-open window. At base zero and size four, sequences zero and four alias despite both computed indices being in range. After receiving zero, three and four, the original defect loses packet zero. Changing only membership admits the right inputs but still reports `last()` as five after delivering zero. Changing only the inclusive last value fixes both guarantees. Applying both edits rejects eligible packet three. Rejecting every packet leaves the receive edge unchecked and contradicts the public positive cases.

A combined pass covers these finite observations and public outcomes only. It does not prove every caller supplies the precondition. Keep original public expectations even after observed arguments fit, and list remaining callers and missing evidence explicitly.

The three legacy entries (`fresh_window`, `slid_window` and `one_slot_slid`) retain their public-only output schema: they check membership, delivery and `last()`, and make no call-coverage claim. Only the four `size_` entries compare slot traces. Extra slot calls reached solely by a legacy input are therefore unchecked by this example.
