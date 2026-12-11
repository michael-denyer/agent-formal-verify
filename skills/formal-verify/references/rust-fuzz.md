# Fuzz and property targets

A fuzz or property target is a property its maintainers wrote, so a Kani harness for the code it calls starts from its checks. Step 1 of the skill uses the first section to find these targets. The agent that models a row naming one uses the rest, with the [Rust brief](rust-brief.md).

## Find the targets

In a Rust project, search for `fuzz_target!`, a `fuzz/` crate, `proptest!`, `quickcheck` and `bolero::check!`. In the row of each function a target's body calls, record the target's `file:line`, the checks it makes, and the path `<skill-dir>/references/rust-fuzz.md`, so the row in the agent's brief points it here.

## Build the harness

When your row names a fuzz or property target, copy the target's body into a harness unchanged, its checks included, and give it a prefix of symbolic length of a fixed-size array of `kani::any()` bytes in place of the fuzzer's input, as [the fuzz example](../examples/kani-fuzz/src/lib.rs) does for [its fuzz target](../examples/kani-fuzz/fuzz/fuzz_targets/varint.rs):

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

For a `proptest!`, `quickcheck` or `bolero::check!` target, copy the body the same way, give each generated value `kani::any()`, and turn the strategy's ranges into `kani::assume` calls that the header lists as caller constraints. Such a body can report a failure by returning it instead of panicking, so a copy left unchanged passes vacuously or does not compile. Make each verdict an assertion: assert a returned `bool`, assert that a returned `Result` is `Ok` and a returned `Option` is `Some`, assert that a returned `TestResult` is not a failure, write `prop_assert!` and `prop_assert_eq!` as `assert!` and `assert_eq!`, and write `prop_assume!` as `kani::assume`. Under `quickcheck` 1.1.0 the value inside an `Ok` is a verdict in turn, so assert it the same way. bolero-engine 0.13.6 fails a test only on a returned `false`, `Err` or `None`, and does not check the value inside an `Ok` or `Some`. `TestResult::discard()`, returned alone or inside an `Ok`, is not a failure either: `quickcheck` skips the case. Write the condition that returns it as a `kani::assume` on its negation where the discard was, as for `prop_assume!`, and add a `kani::cover!` that an input gets past it, or the harness checks nothing. A `proptest!` body discards the same way when it, or a helper it calls, returns `Err(TestCaseError::reject(..))`, which `prop_assume!` and `.prop_assume_ok()` produce. proptest 1.12.0 counts a rejection as neither a failure nor a success and draws another case, so write its condition as a `kani::assume` with a `kani::cover!` too. Name each of these edits in the header. A `Vec` or `String` input, or a typed fuzz input built through `Arbitrary`, has no `kani::any()`: build it from a fixed-size array of symbolic length as above, or report the target as not converted, with the reason. Whether those crates' own Kani support runs under Kani 0.68.0 has not been checked.

## What checks the copy

Nothing checks this first copy against the target, so compare the two before you report and name any line that differs. The main thread passes each source file the header names to `sync.py` as a `--source`, so a later change to the target shows as drift. On later runs it records the harness module with `baseline.py` before an agent edits it, so an edit to the copied checks prints `changed module`.
