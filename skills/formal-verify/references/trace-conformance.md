# Trace conformance

Use a captured history to check whether one execution of a TLA+ model admits the operations observed in a real run. Run the ordinary model matrix to check properties across model executions, including eventual progress. Run the model's mutation suite separately to check that its properties detect the listed faults. The [installed mailbox example](../examples/mailbox-history/README.md) exercises both agreement and disagreement with a fixed model.

## Capture the operations

1. Select caller-visible operations that the model can distinguish. For each kind, record the source location where the shared update takes effect, the corresponding model action, and which arguments and results the action must match. Keep the instrumentation and these mappings with the target.
2. Give each invocation an ID. Capture its actual arguments and return, including outcomes such as errors when they are in scope. Record the issued operations independently of the observation buffer, and record successful scenario completion after collecting the results. Record the implementation and model revisions and the run constants, such as queue capacity and number of threads or items.
3. Use invocation order for non-overlapping calls. For overlapping operations with a known commit point, assign a sequence number at the shared update under the same lock that protects it. Join the commit record to the actual call arguments and return by ID, and order the history by commit sequence. Treat overlaps with only timestamps or return order as inconclusive.
4. Validate the capture before invoking the checker. Confirm the expected invocations and completion, one required record of each kind per ID, matching operation kinds and arguments, a complete order, and agreement between the recorded and model run constants. Check that the recorded overlap is possible for the caller threads. If records are missing, duplicated or inconsistent, give the capture diagnostic and stop.

## Adapt the model

Keep the adapter and its imported `.tla` modules in one directory. Generate observations from the validated capture with a target-owned converter that checks their types before writing TLA+ expressions.

Start at the reference model's initial state with an added cursor set to zero. For each visible action, match the next event against the action's inputs and outputs, and advance the cursor. Bind an observed argument at the step that accepts it. Keep legitimately unobserved choices open. Explicitly map internal steps, such as waiting or waking, with the cursor unchanged. The search must consume the observations along a single execution.

Export `Spec` for these transitions and `TraceConsumed` for the goal `cursor = TraceLength`. Declare the constant `TraceLength`. The checker binds it to the validated operation count and may reduce it to diagnose a mismatch. Each cutoff keeps the same observations, run constants and transitions up to that cutoff. At zero the same initial state satisfies the goal before consuming an event.

The checker requires at least one transition per observed operation in every witness for the full history or a prefix. Extra transitions are allowed for internal steps. If the checker probes the empty prefix, its witness must start in a state that already satisfies the goal. A witness that violates either condition makes the history inconclusive.

After [preparing the selected engine](setup.md), invoke the helper with the adapter path, validated operation count and model bindings. In the mailbox example, `Items=2` gives two puts and two takes, so the operation count is four.

```shell
python3 <skill-dir>/scripts/trace-check.py /path/to/History.tla 4 Items=2
```

## Report the result

- `MATCH` gives a witness that consumes the whole history under the mapping and bounds. It covers those recorded observations.
- `MISMATCH` means the search exhausted the reachable states of the adapter for a valid history with no witness. If the checker locates a first incompatible operation, map its position back to the invocation ID and the source event. If a prefix check was inconclusive, give the reported range. Inspect capture integrity, the mapping and the model before attributing a defect to the code.
- `INCONCLUSIVE` means the checker could not establish conformance. Include its diagnostic, for example a timeout, states left on the final queue, unavailable engine, adapter error, or a failure to reach an initial state. Invalid capture or ambiguous ordering likewise gives no conformance verdict.

The helper exits 0 on `MATCH`, 1 on `MISMATCH` and 2 on a usage error. An `INCONCLUSIVE` result exits 3, with an `UNAVAILABLE` line, when the engine cannot run, and 4 for any other reason.

Report the verdict, operation count, engine and version, implementation and model revisions, run bounds and mapping. Include the ordinary model-check result as its own entry using the [evidence meanings](evidence.md).
