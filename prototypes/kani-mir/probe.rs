use std::cell::Cell;
// 1. A destructor of Kani's own.
pub struct Slot<'a>(pub &'a Cell<u8>);
#[cfg(kani)]
impl Drop for Slot<'_> { fn drop(&mut self) { self.0.set(0); } }
pub fn destructor(free: &Cell<u8>) { free.set(1); let _slot = Slot(free); }
// 2. A macro of Kani's own that hides one of the standard library.
pub mod hidden_macro {
    #[cfg(kani)]
    macro_rules! matches { ($value:expr, $pattern:pat) => { false }; }
    pub fn small(x: u8) -> bool { matches!(x, 0..=9) }
}
// 3. An import of Kani's own that hides one from a glob.
pub mod real { pub fn limit() -> u8 { 200 } }
#[cfg(kani)]
pub mod model { pub fn limit() -> u8 { 100 } }
pub mod hidden_import {
    #[allow(unused_imports)]
    use super::real::*;
    #[cfg(kani)]
    use super::model::limit;
    pub fn allowed(x: u8) -> bool { x <= limit() }
}
// 4. A `let` of debug builds that hides a variable.
pub fn hidden_variable(len: usize) -> usize {
    let limit = 10;
    #[cfg(debug_assertions)]
    let limit = if limit > 5 { 5 } else { limit };
    len.min(limit)
}
// 5. A debug check that assigns through its own reference.
pub struct State { pub count: u8 }
pub fn own_reference(state: &mut State) {
    #[cfg(debug_assertions)]
    { let own = &mut *state; own.count = 0; }
    let _ = &state;
}
// 6. A debug check that leaves through a macro.
macro_rules! ensure { ($condition:expr) => { if !$condition { return None; } }; }
pub fn macro_return(x: u8) -> Option<u8> {
    #[cfg(debug_assertions)]
    ensure!(x < 100);
    Some(x)
}
// 7. A debug check that leaves in an arm that starts with a bar.
pub fn leading_bar(x: u8) -> Option<u8> {
    #[cfg(debug_assertions)]
    match x { | 0 | 1 => return None, _ => {} }
    Some(x)
}
// 8. A debug check that changes a value through a call.
pub fn through_call(v: &mut Vec<u8>) {
    #[cfg(debug_assertions)]
    v.clear();
    let _ = &v;
}
// 9. An element of an array that only debug builds have.
pub fn element() -> usize { [#[cfg(debug_assertions)] 1u8, 2, 3].len() }
// 10. A field value that only debug builds set.
pub struct Config { pub limit: u8, pub other: u8 }
pub const BASE: Config = Config { limit: 200, other: 0 };
pub fn field() -> Config { Config { #[cfg(debug_assertions)] limit: 1, ..BASE } }
// The same in every build, or only stops the program in debug builds.
pub fn same(x: u8) -> u8 { x.wrapping_add(1) }
pub fn only_checks(x: u8) -> u8 {
    #[cfg(debug_assertions)]
    assert!(x > 3);
    x
}
pub fn arithmetic(x: u8) -> u8 { x + 1 }

// The first three pass a harness that is wrong about the shipped code.
#[cfg(kani)]
mod proofs {
    use super::*;
    #[kani::proof] #[kani::unwind(1)]
    fn a_destructor() { let c = Cell::new(9); destructor(&c); kani::cover!(c.get() == 0); assert!(c.get() == 0); }
    #[kani::proof] #[kani::unwind(1)]
    fn a_macro() { kani::cover!(!hidden_macro::small(5)); assert!(!hidden_macro::small(5)); }
    #[kani::proof] #[kani::unwind(1)]
    fn an_import() { kani::cover!(!hidden_import::allowed(150)); assert!(!hidden_import::allowed(150)); }
}

#[cfg(test)]
#[test]
fn shipped() {
    let c = Cell::new(9);
    destructor(&c);
    assert_eq!((c.get(), hidden_macro::small(5), hidden_import::allowed(150)), (1, true, true));
}
