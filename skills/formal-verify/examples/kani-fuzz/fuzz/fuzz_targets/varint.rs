// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
#![no_main]

use kani_fuzz::{decode, encode, MAX_LEN};
use libfuzzer_sys::fuzz_target;

// A value the decoder accepts re-encodes to its shortest form, which decodes to the same value.
fuzz_target!(|data: &[u8]| {
    if let Some((value, used)) = decode(data) {
        let mut out = [0u8; MAX_LEN];
        let written = encode(value, &mut out);
        assert_eq!(decode(&out[..written]), Some((value, written)));
        assert!(written <= used && used <= MAX_LEN);
    }
});
