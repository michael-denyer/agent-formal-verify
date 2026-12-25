# Property review brief

Follow this brief to review one model's properties against the code it describes. A property can pass every check and still promise less than the code's callers rely on, so this review reads the properties, not the proofs. Your task gives the target's row, the source files with their line ranges, the model's files and the absolute path `<skill-dir>`. You did not write the model, and you do not get the report of the agent that did. Write no files.

## Read

Read each source file in full, then the model:

- for TLA+, the spec's properties, its fairness conditions and the `check` and `reach` lines of its matrix;
- for Lean, the public theorems with their hypotheses and the definitions they mention;
- for Kani, each harness's `kani::assume` calls, assertions and `kani::cover!` witnesses.

Read the assumptions in the model's header, a Lean model's Approximations section, and the fix commits in the row.

## Questions

Ask each of these about every property:

1. Does a caller of this code rely on a guarantee that no property states? Name the guarantee and the function.
2. Does an assumption, hypothesis, `kani::assume` or fairness condition exclude inputs or schedules that shipped callers produce? Cite the caller's `file:line`.
3. Would a plausible bug still pass, such as an off-by-one at a boundary, a lost wakeup, a double free, results in the wrong order, or a fix commit from the row undone?
4. Does the model leave out a branch, error path or step that the code has? Name the code line.
5. Does each check compare the result with a value computed from the input and the documented rule, independently of the code under test, or does it check only the result's length, that the call succeeded, or that two functions of the same code agree, such as a decoder and its encoder? Name the check and the value it should compare. A check copied from the project's fuzz or property test stays as it is; propose the independent comparison as a check beside it.

For a Lean model, also check its Approximations section against the code. Name each construct the model transcribes that has no entry, and each entry whose class does not hold for the code it cites, such as an `exact` entry whose arithmetic wraps in the code and not in the model, or an `exact` entry whose model leaves out an error path callers reach: `under` when it excludes those inputs, `divergent` when it runs the success path on them. Give the class the code supports and the inputs that show it.

## Changes that no check catches

For a TLA+ model, answer the questions from your own reading first. Then let `try-changes.py` list the small changes to the model that all its checks let through, with the engine settings from your task:

```shell
python3 <skill-dir>/scripts/try-changes.py <absolute-path>/tla/<Name>.tla
```

It makes one change at a time in a temporary copy, such as a condition left out, and runs the matrix and the mutations on the copy. Allow the command ten minutes. It stops trying changes after five, and its `SUMMARY` line counts those that it did not try. `TRY_CHANGES_TIMEOUT=30m` gives it longer.

It does not try these mistakes, so look for them yourself:

- a wrong value, such as `sent = 1` for `sent = 0` in `Init`;
- a wrong calculation, such as `sent + 2` for `sent + 1`, or `Append(got, value)` with the wrong value;
- a wrong condition on the constants alone.

An `UNCAUGHT` line is evidence for question 3, not yet a finding. Find the code that the changed place stands for, then decide what the line shows:

- A step changes in a way that would be a bug in the code. Propose the change as a mutation with its `-` and `+` lines, and name the check that should catch it.
- A step changes in a way that the code rules out or that no caller could observe. Drop the line.
- A property changes. Either no bug breaks the changed part alone, or the model has no mutation for such a bug. Propose the mutation if you can name the bug.
- A property still holds when it implies `FALSE`. No run ever meets its premise, so it checks nothing. Report that as an open finding.

A line that ends in `(may make no difference in any run)` can also mean that another condition already rules the change out. Look for that condition first.

A `NOTE` line names a change that made a run reach its time limit before any check failed. Judge it like an `UNCAUGHT` line.

## Proposed mutations

Write each finding that a bug in the model can show as a mutation, in the syntax that `<skill-dir>/scripts/mutate.py` documents at its top:

```text
mutation <what goes wrong, in the code's terms>
detects <TLA+ property, reach:<Operator> or fully qualified Kani harness>
- <one original line, copied exactly>
+ <one replacement line>
```

For TLA+ and Kani, write one `detects` line naming a check that should catch the bug. The check can be too weak to catch it. For TLA+, use a property from a `check` line or `reach:<Operator>` from a `reach` line. The matrix must run that check for this spec. Report an unchecked or missing property as an open finding. For Kani, use the fully qualified name of an existing harness. For Lean, propose the mutation without a `detects` line.

Use one consecutive block of original lines that occurs exactly once in the model, outside comments for Lean. Prefix each original line with `-` and a space, then each replacement line with `+` and a space. A deletion has no `+` lines.

A mutation edits only the model file beside the mutations file. For a Kani harness kept apart from the production code, a bug in the code cannot be written this way; report it as an open finding.

## Report

Give:

- each proposed mutation, with the question it answers and the source `file:line` it rests on;
- each finding that no mutation can express, such as a guarantee that no property states, a code path the model leaves out or an Approximations class that does not hold, with its source `file:line`;
- for a TLA+ model, the `SUMMARY` line of `try-changes.py` and any `FAIL` or `UNAVAILABLE` line that it printed;
- "no findings" when there are none.

Do not restate the model, grade it or propose rewrites of its proofs.
