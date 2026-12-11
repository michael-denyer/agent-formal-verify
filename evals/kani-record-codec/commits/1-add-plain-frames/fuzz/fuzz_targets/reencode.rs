#![no_main]

use libfuzzer_sys::fuzz_target;
use records::{decode, encode, MAX_FRAME};

// A frame the decoder accepts re-encodes to a frame that decodes to the same record.
fuzz_target!(|data: &[u8]| {
    if let Some((record, _)) = decode(data) {
        let mut out = [0u8; MAX_FRAME];
        let written = encode(&record, &mut out).expect("every record fits in MAX_FRAME bytes");
        assert_eq!(decode(&out[..written]), Some((record, written)));
    }
});
