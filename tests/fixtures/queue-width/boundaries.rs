// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only

use bounded_queue::{claim, consume, invariant, State};
use std::panic::{catch_unwind, set_hook, take_hook};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering::Relaxed};

static PANIC_LINE: AtomicU32 = AtomicU32::new(0);

#[derive(Debug, PartialEq)]
enum Outcome {
    Accepted(u16, u16),
    Refused,
    Panic(u32),
}

fn observe(state: State) -> Outcome {
    PANIC_LINE.store(0, Relaxed);
    match catch_unwind(|| claim(2, state)) {
        Ok(Some(after)) => Outcome::Accepted(after.next, after.consumed),
        Ok(None) => Outcome::Refused,
        Err(_) => Outcome::Panic(PANIC_LINE.load(Relaxed)),
    }
}

fn reference(state: State) -> (u32, u32) {
    let next = u32::from(state.next);
    let consumed = u32::from(state.consumed);
    assert!(consumed <= next && next < consumed + 2);
    (next + 1, consumed)
}

fn main() {
    use Outcome::{Accepted, Panic, Refused};

    let args: Vec<_> = std::env::args().collect();
    let [_, width, overflow, source, guard_line, increment_line] = args.as_slice() else {
        panic!("expected width, overflow profile, source and panic sites")
    };
    let wide = match width.as_str() {
        "wide" => true,
        "narrow" => false,
        _ => panic!("unknown width"),
    };
    let checked = match overflow.as_str() {
        "yes" => true,
        "no" => false,
        _ => panic!("unknown profile"),
    };
    let source = PathBuf::from(source);
    let guard_line = guard_line.parse::<u32>().unwrap();
    let increment_line = increment_line.parse::<u32>().unwrap();
    let other_panic = take_hook();
    set_hook(Box::new(move |info| {
        if let Some(location) = info.location() {
            if Path::new(location.file()) == source {
                PANIC_LINE.store(location.line(), Relaxed);
                return;
            }
        }
        other_panic(info);
    }));

    let mut reached = State {
        next: 0,
        consumed: 0,
    };
    for _ in 0..65_533 {
        reached = consume(claim(2, reached).unwrap()).unwrap();
    }
    assert_eq!(reference(reached), (65_534, 65_533));
    assert!(invariant(2, reached));
    assert_eq!(observe(reached), Accepted(65_534, 65_533));
    reached = consume(claim(2, reached).unwrap()).unwrap();
    assert_eq!(reference(reached), (65_535, 65_534));
    // Both fixtures retain the shipped u16 invariant regardless of claim's guard width.
    let original_invariant = catch_unwind(|| invariant(2, reached)).ok();
    assert_eq!(original_invariant, if checked { None } else { Some(false) });
    let guard = observe(reached);
    let expected = match (wide, checked) {
        (true, _) => Accepted(65_535, 65_534),
        (false, true) => Panic(guard_line),
        (false, false) => Refused,
    };
    assert_eq!(guard, expected);
    println!("PASS {width} overflow-checks={overflow}: reached (65534,65534) -> {guard:?}");

    let limit = State {
        next: u16::MAX,
        consumed: u16::MAX,
    };
    assert_eq!(reference(limit), (65_536, 65_535));
    let increment = observe(limit);
    let expected = match (wide, checked) {
        (false, true) => Panic(guard_line),
        (true, true) => Panic(increment_line),
        (false, false) => Refused,
        (true, false) => Accepted(0, 65_535),
    };
    assert_eq!(increment, expected, "increment-boundary panic site");
    println!("PASS {width} overflow-checks={overflow}: constructed (65535,65535) -> {increment:?}");
}
