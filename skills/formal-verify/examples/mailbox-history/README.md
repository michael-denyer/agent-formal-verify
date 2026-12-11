# Check a mailbox history

This example uses a one-slot C mailbox with one producer, one consumer and `Items=2`. The implementation is the pre-close revision `bf220fb`, with `mailbox_put` in `src/mailbox.c:17–26` and `mailbox_take` in `src/mailbox.c:28–38`. The bundled [model snapshot](Mailbox.tla) has Git blob `071ffb04cfd6a5f8ebdfd0682f22b822b7537d21`.

The [adapter](MailboxHistory.tla) consumes a `put` when the slot fills, using the argument and the new slot value. It consumes a `take` when the slot empties, comparing the actual caller return with the value appended to the model's delivery sequence. Waiting and spurious wakeups leave the cursor unchanged. The [capture reader](check.py) checks IDs, the issued calls, the completion marker and `Items` before writing the observations.

Set `skill_dir` to the installed `formal-verify` directory. The commands work from any directory with Python 3 and Java TLC. For everystate, export `TLC_ENGINE=everystate` and set `EVERYSTATE` to the binary path when it is outside `PATH`.

```shell
skill_dir='<skill-dir>'
bash "$skill_dir/scripts/setup.sh" tla
example="$skill_dir/examples/mailbox-history"
replay() {
  python3 "$example/check.py" "$1" "$example/MailboxHistory.tla" \
    "$skill_dir/scripts/trace-check.py" 2
}

replay "$example/sequential.capture"
```

The capture records `put(1), take(), put(2), take()` with returns `1` and `2`. Both engines report `MATCH MailboxHistory operations=4` for this bounded history.

Change the second return to `1` to replay the faulty observation. The checker reports `MISMATCH` with `First incompatible operation: 4`.

```shell
work=$(mktemp -d)
sed 's/^observed 4 take 2$/observed 4 take 1/' "$example/sequential.capture" > "$work/wrong.capture"
replay "$work/wrong.capture"
```

Drop that observation entirely to test capture validation. The reader reports `INVALID CAPTURE missing observation for issued operation 4`. Conformance is inconclusive.

```shell
sed '/^observed 4 /d' "$example/sequential.capture" > "$work/incomplete.capture"
replay "$work/incomplete.capture"
```

For overlapping calls, the example reader's `--concurrent` mode requires a `committed <sequence> <id>` record for each operation. The concurrent driver issues each take before its matching put, and the take returns first. The model receives the put before the take because that is the order of the slot updates under the mutex. See [trace conformance](../../references/trace-conformance.md) for the checks and evidence to apply to your target.
