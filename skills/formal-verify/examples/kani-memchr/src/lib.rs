// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only

// A plain byte loop with memchr's contract.
#[cfg(kani)]
fn memchr_stub(x: u8, text: &[u8]) -> Option<usize> {
    let mut i = 0;
    while i < text.len() {
        if text[i] == x {
            return Some(i);
        }
        i += 1;
    }
    None
}

#[cfg(kani)]
mod proofs {
    use super::memchr_stub;

    // Check all u8 needles and byte slices of length 0 through 3 at unwind 6.
    // The real slice::contains supplies the membership result.
    #[kani::proof]
    #[kani::unwind(6)]
    fn memchr_first_match() {
        let needle: u8 = kani::any();
        let bytes: [u8; 3] = kani::any();
        let len: usize = kani::any();
        kani::assume(len <= bytes.len());
        let data = &bytes[..len];

        kani::cover!(
            len > 0 && data[len - 1] == needle && !data[..len - 1].contains(&needle),
            "only the final byte matches"
        );
        kani::cover!(
            len >= 2 && data[0] == needle && data[1] == needle,
            "two bytes match"
        );

        let result = memchr_stub(needle, data);
        assert!(
            result.is_some() == data.contains(&needle),
            "stub agrees with slice membership"
        );
        if let Some(i) = result {
            assert!(i < data.len(), "returned index is in bounds");
            assert!(data[i] == needle, "returned byte equals the needle");
            assert!(!data[..i].contains(&needle), "no earlier byte matches");
        }
    }
}
