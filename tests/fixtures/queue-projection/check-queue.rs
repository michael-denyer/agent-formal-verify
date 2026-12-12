// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only

use bounded_queue::{claim, consume, State};

fn show(result: Option<State>) -> String {
    match result {
        Some(state) => format!("some({},{})", state.next, state.consumed),
        None => "none".to_owned(),
    }
}

fn main() {
    for window in 1..=2 {
        for next in 0..=6 {
            for consumed in 0..=next {
                if next - consumed <= window {
                    let state = State { next, consumed };
                    println!(
                        "VECTOR w={window} input={next},{consumed} claim={} consume={}",
                        show(claim(window, state)),
                        show(consume(state)),
                    );
                }
            }
        }
    }
}
