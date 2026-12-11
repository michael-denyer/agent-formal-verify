# Fuzz and property targets

How to build a Kani harness from a fuzz or property target that your row names. The [Rust brief](rust-brief.md) gives the rules around it.

## Build the harness

A fuzz or property target is a property its maintainers wrote. Copy the target's body into a harness unchanged, its checks included, and give it a prefix of symbolic length of a fixed-size array of `kani::any()` bytes in place of the fuzzer's input, as [the fuzz example](../examples/kani-fuzz/src/lib.rs) does for [its fuzz target](../examples/kani-fuzz/fuzz/fuzz_targets/varint.rs):

```rust
#[kani::proof]
#[kani::unwind(5)]
fn fuzz_varint() {
    let bytes: [u8; 4] = kani::any();
    let len: usize = kani::any();
    kani::assume(len <= bytes.len());
    let data = &bytes[..len];
    // Covers, then the target's body with `data` as its input.
}
```

Concrete bytes leave a branch behind a magic value or a checksum unreached. Make the array long enough for the shortest input that reaches each branch of the code under test, and cover those branches. When the harness times out, change its input as the brief's Model section says, not the copied checks. With Kani 0.68.0 the example passes, and a mutation that makes its decoder shift each byte by eight bits fails the copied round-trip assertion.

Name the harness after the target, such as `fuzz_varint` for `fuzz/fuzz_targets/varint.rs`. Cite the target's `file:line` in the header among the source files, with the array's length: the harness checks inputs up to that length only, far shorter than a fuzzer's.

For a `proptest!`, `quickcheck` or `bolero::check!` target, copy the body the same way, give each generated value `kani::any()`, and turn the strategy's ranges into `kani::assume` calls that the header lists as caller constraints. Whether those crates' own Kani support runs under Kani 0.68.0 has not been checked.

## What checks the copy

Nothing checks this first copy against the target, so compare the two before you report and name any line that differs. The main thread passes each source file the header names to `sync.py` as a `--source`, so a later change to the target shows as drift. On later runs it records the harness module with `baseline.py` before an agent edits it, so an edit to the copied checks prints `changed module`.
