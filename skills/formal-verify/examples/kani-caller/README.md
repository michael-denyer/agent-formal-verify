# Rust caller arguments

Run `bash ../../scripts/kani-check.sh .` and
`python3 ../../scripts/mutate.py src/lib.mutations` from this directory.

The two caller harnesses run the actual public functions with unrestricted
symbolic 16-bit inputs. They substitute `records_bytes` with
`proofs::checked_records_bytes`, which asserts that its actual first argument
is at most 1,024 and returns the widened product. `frame_size` forwards `count`;
`record_offset` forwards `index`. Each harness must reach the substitute and
its boundary and refusal covers. A failed assertion provides a violating
argument; a lost cover only shows missing reachability.

The two separate result harnesses use the real callee and check exact optional
results, including refusal and maximum-width boundary covers. Relaxing the
index guard alone violates the public result without exceeding the callee bound.
A count of 1,026 and index of 1,025 expose the missing offset count guard.

These checks cover only these two call sites, u16 inputs and their single-call
branches. A substitution for multiple calls needs a separate argument about
prior state and returned values. No completion schema or evaluation is changed.
