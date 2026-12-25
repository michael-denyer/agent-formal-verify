// A debug assertion that can return from the function, as in `object` 0.40.0. A release build goes on instead. The
// harness passes, and the test shows what a release build does.

pub fn decoded(length: u32, header: Option<u32>) -> Option<u32> {
    debug_assert_eq!(length, header?);
    Some(length)
}

#[cfg(kani)]
mod proofs {
    #[kani::proof] #[kani::unwind(1)]
    fn a_missing_header_is_refused() {
        let length = kani::any();
        kani::cover!(length == u32::MAX);
        assert!(super::decoded(length, None).is_none());
    }
}

#[cfg(test)]
#[test]
fn shipped() { assert_eq!(decoded(1, None), Some(1)); }
