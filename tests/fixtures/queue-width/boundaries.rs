// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only

use bounded_queue::{claim, consume, State};
use std::panic::{catch_unwind, set_hook};

#[derive(Debug, PartialEq)]
enum Outcome {
    Accepted(u16, u16),
    Refused,
    Panic,
}

fn observe(state: State) -> Outcome {
    match catch_unwind(|| claim(2, state)) {
        Ok(Some(after)) => Outcome::Accepted(after.next, after.consumed),
        Ok(None) => Outcome::Refused,
        Err(_) => Outcome::Panic,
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
    let [_, width, overflow] = args.as_slice() else {
        panic!("expected width and overflow profile")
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
    set_hook(Box::new(|_| {}));

    let mut reached = State {
        next: 0,
        consumed: 0,
    };
    for _ in 0..65_533 {
        reached = consume(claim(2, reached).unwrap()).unwrap();
    }
    assert_eq!(reference(reached), (65_534, 65_533));
    assert_eq!(observe(reached), Accepted(65_534, 65_533));
    reached = consume(claim(2, reached).unwrap()).unwrap();
    assert_eq!(reference(reached), (65_535, 65_534));
    let guard = observe(reached);
    let expected = match (wide, checked) {
        (true, _) => Accepted(65_535, 65_534),
        (false, true) => Panic,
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
        (_, true) => Panic,
        (false, false) => Refused,
        (true, false) => Accepted(0, 65_535),
    };
    assert_eq!(increment, expected);
    println!("PASS {width} overflow-checks={overflow}: constructed (65535,65535) -> {increment:?}");
}
