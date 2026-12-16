# Rust caller arguments

Run `bash ../../scripts/kani-check.sh .` and
`python3 ../../scripts/mutate.py src/lib.mutations` from this directory.

The two caller harnesses run the actual public functions with unrestricted
symbolic 16-bit inputs. Both substitutes assert that the actual first argument
is at most 1,024 and return the widened product. `frame_size` forwards `count`
and `record_offset` forwards `index`. Each substitute checks that its chosen
boundary argument arrives, and the callers separately cover refusing invalid
inputs. Only the named `callee argument at most 1024` assertion demonstrates a
violating argument. A lost cover shows a missing witness.

The two separate result harnesses use the real callee and check exact optional
results, including refusal and maximum-width boundary covers. Relaxing the
index guard alone violates the public result without exceeding the callee bound.
A count of 1,026 and index of 1,025 expose the missing offset count guard.

These checks cover only these two call sites, u16 inputs and their single-call
branches. A substitution for multiple calls needs a separate argument about
prior state and returned values. No completion schema or evaluation is changed.
