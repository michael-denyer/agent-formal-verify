// Stand-ins that a crate gives Kani because the real code is slow to check. Shipped code does not say `cfg(not(kani))`
// anywhere, because without the stand-ins it gets the real code from the prelude, a trait or another module.

// 1. An import that hides a name of the prelude.
pub mod import {
    #[cfg(kani)]
    use crate::model::Vec;
    pub fn one() -> usize { let mut found = Vec::new(); found.push(1); found.push(2); found.len() }
}
// 2. A macro that hides one of the standard library.
pub mod message {
    #[cfg(kani)]
    macro_rules! format { ($($each:tt)*) => { String::new() } }
    pub fn two(x: u8) -> usize { format!("{x} items").len() }
}
// 3. An import of everything in a module, which hides a name of the prelude too.
pub mod everything {
    #[cfg(kani)]
    use crate::model::*;
    pub fn three() -> usize { let mut found = Vec::new(); found.push(1); found.push(2); found.len() }
}
// 4. A macro that comes from a module of Kani's own.
#[cfg(kani)]
#[macro_use]
mod macros { macro_rules! vec { ($($each:tt)*) => { [0u8; 0] } } }
pub fn four() -> usize { vec![1u8, 2].len() }
// 5. A method of a trait that Kani's build finds before the one of the slice inside.
pub struct Bytes(pub [u8; 2]);
impl std::ops::Deref for Bytes { type Target = [u8]; fn deref(&self) -> &[u8] { &self.0 } }
#[cfg(kani)]
mod fast { pub trait Fast { fn len(&self) -> usize; } impl Fast for super::Bytes { fn len(&self) -> usize { 0 } } }
#[cfg(kani)]
use fast::Fast;
pub fn five(bytes: &Bytes) -> usize { bytes.len() }

#[cfg(kani)]
mod model {
    /// Holds one element and forgets the others.
    pub struct Vec(Option<u8>);
    impl Vec {
        pub fn new() -> Self { Vec(None) }
        pub fn push(&mut self, each: u8) { self.0 = Some(each); }
        pub fn len(&self) -> usize { self.0.is_some() as usize }
    }
}

#[cfg(kani)]
mod proofs {
    use super::*;
    #[kani::proof] #[kani::unwind(3)]
    fn import_of_a_name() { kani::cover!(import::one() == 1); assert!(import::one() == 1); }
    #[kani::proof] #[kani::unwind(3)]
    fn macro_of_the_library() { kani::cover!(message::two(7) == 0); assert!(message::two(7) == 0); }
    #[kani::proof] #[kani::unwind(3)]
    fn import_of_a_module() { kani::cover!(everything::three() == 1); assert!(everything::three() == 1); }
    #[kani::proof] #[kani::unwind(3)]
    fn macro_of_a_module() { kani::cover!(four() == 0); assert!(four() == 0); }
    #[kani::proof] #[kani::unwind(3)]
    fn method_of_a_trait() { let b = Bytes([1, 2]); kani::cover!(five(&b) == 0); assert!(five(&b) == 0); }
}

#[cfg(test)]
#[test]
fn shipped() {
    assert_eq!((import::one(), message::two(7), everything::three(), four(), five(&Bytes([1, 2]))), (2, 7, 2, 2, 2));
}
