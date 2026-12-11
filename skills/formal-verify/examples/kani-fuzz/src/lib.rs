// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only

//! Unsigned LEB128 encoding of `u16` values: seven bits per byte, low bits first, with the high bit set on every
//! byte but the last.

/// The most bytes an encoded `u16` takes.
pub const MAX_LEN: usize = 3;

/// Decodes a value from the start of `input` and returns it with the number of bytes read. Returns `None` when the
/// input ends before the value's last byte, when the value runs past `MAX_LEN` bytes, or when it exceeds `u16::MAX`.
pub fn decode(input: &[u8]) -> Option<(u16, usize)> {
    let mut value: u32 = 0;
    let mut i = 0;
    while i < MAX_LEN {
        let byte = *input.get(i)?;
        value |= u32::from(byte & 0x7f) << (7 * i);
        i += 1;
        if byte & 0x80 == 0 {
            return u16::try_from(value).ok().map(|value| (value, i));
        }
    }
    None
}

/// Writes the shortest encoding of `value` to the start of `out` and returns its length. `MAX_LEN` bytes always
/// suffice.
pub fn encode(mut value: u16, out: &mut [u8]) -> usize {
    let mut i = 0;
    while value >= 0x80 {
        out[i] = value as u8 | 0x80;
        value >>= 7;
        i += 1;
    }
    out[i] = value as u8;
    i + 1
}

// `proofs::fuzz_varint` runs the body of the fuzz target at fuzz/fuzz_targets/varint.rs:10-15, with its two
// assertions unchanged, on a prefix of symbolic length of a 4-byte array of symbolic bytes. It calls `decode` and
// `encode` above. The fuzz target takes input of any length, so this harness leaves inputs longer than 4 bytes
// unchecked. One byte past `MAX_LEN` is enough to check that decoding stops there. No callee is stubbed.
#[cfg(kani)]
mod proofs {
    use super::*;

    #[kani::proof]
    #[kani::unwind(5)]
    fn fuzz_varint() {
        let bytes: [u8; 4] = kani::any();
        let len: usize = kani::any();
        kani::assume(len <= bytes.len());
        let data = &bytes[..len];
        kani::cover!(decode(data).is_some_and(|(_, used)| used == len), "the value ends at the last input byte");
        kani::cover!(decode(data).is_some_and(|(value, _)| value > 0x3fff), "a three-byte value");
        kani::cover!(decode(data) == Some((0, 2)), "an overlong encoding of zero");

        if let Some((value, used)) = decode(data) {
            let mut out = [0u8; MAX_LEN];
            let written = encode(value, &mut out);
            assert_eq!(decode(&out[..written]), Some((value, written)));
            assert!(written <= used && used <= MAX_LEN);
        }
    }
}
