# Kani solver limits

What to change when a Kani harness times out, runs out of memory or ends with only Undetermined checks. The [Rust brief](rust-brief.md) gives the rules around it. The checker's `most unwound:` line ranks functions by how many loop iterations CBMC unrolled. Trace a listed function back to the call that reaches it before choosing what to stub.

## Code that stops the solver

CBMC builds a loop into the formula whenever a branch that depends on a symbolic value can reach it, even when the assumptions rule that branch out. A symbolic length that the assumptions keep past the end of a buffer returns an error before `String::from_utf8` runs, and the UTF-8 loop still grows the formula. With every input concrete, CBMC drops the branch it never takes. In agent runs on two crates, these stopped the solver most often:

- UTF-8 validation in `String::from_utf8` and `str::from_utf8`, which `most unwound:` names as `core::str::validations::run_utf8_validation`.
- `core::slice::memchr`, which `contains` on a byte slice calls.
- `std::fmt::format`, which `format!` calls, as in an error constructor that builds a message.
- `RandomState::new`, which `HashMap::new` calls. Without a stub, Kani cannot model the call that asks the system for random keys, and the harness fails an `unsupported_construct` check on it, on macOS a call to `CCRandomGenerateBytes`, even when the keys are concrete.
- Heap copies of a symbolic length, such as `to_vec`.
- Division of 128-bit values by a symbolic divisor, such as `div_ceil`.

Formatting can show up in `most unwound:` as `memchr_naive` or `do_count_chars`. In MaurUppi's writer harness, stubbing `memchr` still hit the five-minute timeout. Stubbing `std::fmt::format` let the harness pass in 28 seconds. [Downstream Kani results](https://github.com/michael-denyer/agent-formal-verify/pull/452#issuecomment-7471591935)

## Stubs

A stub of a standard-library function is an accepted assumption. Name it in the harness header with the property it leaves to the standard library, for example "assumes `String::from_utf8` accepts these bytes; UTF-8 validation is left to the standard library".

For each stub that avoids a timeout or an unwinding failure, keep a companion harness that calls the real function. Compare against it on symbolic inputs when the solver can finish within useful bounds. For a costly real operation, use a short concrete input. For a branch the stub removes, choose an input that reaches it, add a cover, and assert the outcome. Keep any independently required stub for an unsupported construct, such as `RandomState::new`, and record that assumption in the companion's header.

When a stub's loop shows up under the replaced function's name, the `crate code` label comes from the stub's source path.

A stub never calls the function it replaces. Kani replaces that call too, so the stub calls itself until the unwind bound, the harness fails a `recursion` check, and the other checks end Undetermined. The verdict names the replaced function at the stub's own call, as in `recursion unwinding assertion in <alloc::string::String>::from_utf8 at src/lib.rs:11:13`.

Each of these stubs passed with Kani 0.68.0. `-Z stubbing` is already on in the checker.

```rust
// The harness assumes these bytes are valid UTF-8.
fn from_utf8_stub(bytes: Vec<u8>) -> Result<String, std::string::FromUtf8Error> {
    Ok(unsafe { String::from_utf8_unchecked(bytes) })
}

// The property does not read the message.
fn format_stub(_: std::fmt::Arguments<'_>) -> String {
    String::new()
}

// Fixed keys in place of the random ones the system supplies.
fn random_state_stub() -> std::hash::RandomState {
    unsafe { std::mem::transmute([0u64; 2]) }
}

fn read_name(bytes: Vec<u8>) -> Result<String, String> {
    String::from_utf8(bytes).map_err(|_| format!("bad name"))
}

// The input is one ASCII byte. This proof checks the name length and leaves formatting unchecked.
#[kani::proof]
#[kani::unwind(9)]
#[kani::stub(std::string::String::from_utf8, from_utf8_stub)]
#[kani::stub(std::fmt::format, format_stub)]
fn name_length() {
    let byte: u8 = kani::any();
    kani::assume(byte.is_ascii());
    let result = read_name(vec![byte]);
    kani::cover!(result.is_ok());
    assert!(matches!(result, Ok(name) if name.len() == 1));
}

#[kani::proof]
#[kani::unwind(9)]
fn name_concrete() {
    let result = read_name(vec![0xff]);
    kani::cover!(result.is_err(), "invalid UTF-8 reaches the formatted error");
    assert!(matches!(result, Err(message) if message == "bad name"));
}
```

These attributes attach [the byte-search stub](../examples/kani-memchr/src/lib.rs) and the fixed-key stub to their harnesses.

```rust
#[kani::proof]
#[kani::unwind(7)]
#[kani::stub(core::slice::memchr::memchr, memchr_stub)]
fn zero_found() {
    // ...
}

#[kani::proof]
#[kani::unwind(20)]
#[kani::stub(std::hash::RandomState::new, random_state_stub)]
fn keys_counted() {
    // ...
}
```

The caller must establish valid UTF-8 before using `from_utf8_stub`. Here `name_length` constrains its input to ASCII and checks the returned name's length. This property ignores the error text, so `format_stub` can return an empty string for this harness. The UTF-8 stub always returns `Ok`, which leaves the error branch unreachable. The concrete companion calls real UTF-8 validation and formatting, covers the error branch, and asserts the resulting message.

The `RandomState` stub fixes one seed, so anything that depends on the seed, such as iteration order, is checked for that seed only; say so in the header. Its `transmute` relies on the private layout of `RandomState`, two `u64` keys, and stops compiling if that changes.

The UTF-8 and `RandomState` stubs use `unsafe`. Safe code cannot build a `RandomState` with fixed keys, and builds a `FromUtf8Error` only by calling the function the stub replaces. In a crate that forbids `unsafe`, forbid it outside Kani only, with `#![cfg_attr(not(kani), forbid(unsafe_code))]`, so the stubs compile in the harness module. The `memchr` stub is a plain loop and needs no `unsafe`.

A stub removes the loops, not the size of what they work on. The `RandomState` stub let a `HashMap` harness with one symbolic key pass, and one with two symbolic keys still did not finish within 180 s. Give the length or the count a concrete value, or a small symbolic range, when a stub is not enough.

## Check the byte-search stub

The [unstubbed companion](../examples/kani-memchr/src/lib.rs) checks every byte needle and slice of length zero through three at unwind six. It compares whether `memchr_stub` returns `Some` with Rust's public `data.contains(&needle)`. That comparison checks membership. On slices this short, `contains` reaches only the byte-by-byte loop in `core::slice::memchr`, which works as the stub does. The word-at-a-time path starts at 16 bytes on 64-bit targets, so the companion checks the stub against the contract of `memchr`, not against that path. Separate assertions check that each returned index is in bounds, contains the needle and follows a prefix with no match. Together these checks establish the first-match result on the bounded inputs. Two covers show that a final-byte-only match and a duplicate match are both reachable.

Run the companion and its [three deliberate defects](../examples/kani-memchr/src/lib.mutations) with the shipped helpers:

```sh
bash <skill-dir>/scripts/kani-check.sh <skill-dir>/examples/kani-memchr proofs::memchr_first_match
python3 <skill-dir>/scripts/mutate.py <skill-dir>/examples/kani-memchr/src/lib.mutations
```

Expect the original to pass and the three defects to fail the membership, byte equality and no-earlier-match assertions, respectively. A timeout, unsupported operation or failed unwinding check leaves the comparison inconclusive.

## Keep the end of the input

When the input decides where each read ends, as in a decoder that reads fields in order, a fixed buffer of full length lets a harness finish, but no read ends exactly at the end of the input, and an off-by-one in the bounds check goes unseen. Take a prefix of symbolic length instead, and cover the read that ends at the boundary.

```rust
pub fn read_u16(buf: &[u8], pos: usize) -> Result<u16, ()> {
    if pos + 2 > buf.len() {
        return Err(());
    }
    Ok(u16::from_le_bytes([buf[pos], buf[pos + 1]]))
}

pub fn decode_pair(buf: &[u8]) -> Result<(u16, u16), ()> {
    Ok((read_u16(buf, 0)?, read_u16(buf, 2)?))
}

const BYTES: [u8; 6] = [1, 2, 3, 4, 5, 6];

#[kani::proof]
#[kani::unwind(2)]
fn pair_stops_at_end() {
    let len: usize = kani::any();
    kani::assume(len <= BYTES.len());
    let result = decode_pair(&BYTES[..len]);
    kani::cover!(len == 4 && result.is_ok());
    assert_eq!(result.is_ok(), len >= 4);
}
```

With Kani 0.68.0 this harness passes, and fails when the check `pos + 2 > buf.len()` becomes `>=`. A harness that calls `decode_pair(&BYTES)` on the whole buffer passes on both.
