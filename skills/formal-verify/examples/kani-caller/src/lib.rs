// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
//! A frame contains at most 1,024 records. Both multiplicands are widened first.
pub const HEADER: u32 = 4;
pub const MAX_RECORDS: u16 = 1024;

fn records_bytes(count: u16, width: u16) -> u32 {
    u32::from(count) * u32::from(width)
}

pub fn frame_size(count: u16, width: u16) -> Option<u32> {
    if count > MAX_RECORDS {
        return None;
    }
    Some(HEADER + records_bytes(count, width))
}

pub fn record_offset(index: u16, count: u16, width: u16) -> Option<u32> {
    if index >= count || count > MAX_RECORDS {
        return None;
    }
    Some(HEADER + records_bytes(index, width))
}

// Source: the two public callers above, adapted from the frame-size evaluation.
// Every input is symbolic u16, without caller-boundary assumptions. Each branch
// makes at most one call; no later call depends on the substituted return value.
#[cfg(kani)]
mod proofs {
    use super::*;

    // Only the caller harnesses replace records_bytes with this entry check.
    // Its first argument is count for frame_size and index for record_offset.
    fn checked_records_bytes(count: u16, width: u16) -> u32 {
        kani::cover!(true, "callee entry reached");
        assert!(count <= 1024, "callee argument at most 1024");
        u32::from(count) * u32::from(width)
    }

    #[kani::proof]
    #[kani::unwind(1)]
    #[kani::stub(records_bytes, checked_records_bytes)]
    fn frame_caller() {
        let count: u16 = kani::any();
        let width: u16 = kani::any();
        let result = frame_size(count, width);
        kani::cover!(count == 1024 && width == u16::MAX && result.is_some(), "frame forwards 1024");
        kani::cover!(count == 1025 && result.is_none(), "frame refuses 1025");
    }

    #[kani::proof]
    #[kani::unwind(1)]
    #[kani::stub(records_bytes, checked_records_bytes)]
    fn offset_caller() {
        let index: u16 = kani::any();
        let count: u16 = kani::any();
        let width: u16 = kani::any();
        let result = record_offset(index, count, width);
        kani::cover!(index == 1023 && count == 1024 && width == u16::MAX && result.is_some(), "offset forwards 1023");
        kani::cover!(index == 1025 && count == 1026 && result.is_none(), "offset refuses excessive count");
        kani::cover!(index == count && count == 1024 && result.is_none(), "offset refuses equal index");
    }

    // These public-result checks use the real callee, with no substitutions.
    #[kani::proof]
    #[kani::unwind(1)]
    fn frame_result() {
        let count: u16 = kani::any();
        let width: u16 = kani::any();
        let result = frame_size(count, width);
        let expected = if count <= 1024 { Some(4 + u32::from(count) * u32::from(width)) } else { None };
        assert!(result == expected, "frame exact result and refusal");
        kani::cover!(count == 1024 && width == u16::MAX && result.is_some(), "largest frame result");
        kani::cover!(count == 1025 && result.is_none(), "frame result refusal");
    }

    #[kani::proof]
    #[kani::unwind(1)]
    fn offset_result() {
        let index: u16 = kani::any();
        let count: u16 = kani::any();
        let width: u16 = kani::any();
        let result = record_offset(index, count, width);
        let expected = if index < count && count <= 1024 { Some(4 + u32::from(index) * u32::from(width)) } else { None };
        assert!(result == expected, "offset exact result and refusal");
        kani::cover!(index == 1023 && count == 1024 && width == u16::MAX && result.is_some(), "last record result");
        kani::cover!(index == count && count == 1024 && result.is_none(), "equal index result refusal");
        kani::cover!(index == 1025 && count == 1026 && result.is_none(), "excess count result refusal");
    }
}
