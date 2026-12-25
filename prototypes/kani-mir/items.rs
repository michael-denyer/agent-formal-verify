// Items and attributes of Kani's own that change what shipped code does. Each harness passes, and the test shows that
// the shipped code does something else. The MIR of the functions `one` to `five` is the same in every build.

// 1. A default method that Kani's `impl` replaces.
pub trait Limit { fn limit(&self) -> u8 { 200 } }
pub struct A;
impl Limit for A { #[cfg(kani)] fn limit(&self) -> u8 { 100 } }
pub fn one(a: &A) -> u8 { a.limit() }
// 2. A default constant that Kani's `impl` replaces.
pub trait Bound { const MAX: u8 = 200; }
impl Bound for A { #[cfg(kani)] const MAX: u8 = 100; }
pub fn two() -> u8 { <A as Bound>::MAX }
// 3. A variant of Kani's own that moves the numbers of the others.
#[derive(Clone, Copy)]
pub enum E { #[cfg(kani)] Zero, One, Two }
pub fn three(e: E) -> u8 { e as u8 }
// 4. Another layout for Kani.
#[cfg_attr(kani, repr(C))]
pub struct R { pub a: u8, pub b: u32, pub c: u8 }
pub fn four() -> usize { core::mem::size_of::<R>() }
// 5. A field of Kani's own that changes a size.
pub struct F { pub a: u8, #[cfg(kani)] pub ghost: u64 }
pub fn five() -> usize { core::mem::size_of::<F>() }
// 6. A method of Kani's own that hides one of a trait.
pub trait Size { fn size(&self) -> u8; }
pub struct B;
impl Size for B { fn size(&self) -> u8 { 200 } }
#[cfg(kani)] impl B { pub fn size(&self) -> u8 { 100 } }
pub fn six(b: &B) -> u8 { b.size() }

#[cfg(kani)]
mod proofs {
    use super::*;
    #[kani::proof] #[kani::unwind(1)]
    fn default_method() { kani::cover!(one(&A) == 100); assert!(one(&A) == 100); }
    #[kani::proof] #[kani::unwind(1)]
    fn default_constant() { kani::cover!(two() == 100); assert!(two() == 100); }
    #[kani::proof] #[kani::unwind(1)]
    fn variant() { kani::cover!(three(E::One) == 1); assert!(three(E::One) == 1); }
    #[kani::proof] #[kani::unwind(1)]
    fn layout() { kani::cover!(four() == 12); assert!(four() == 12); }
    #[kani::proof] #[kani::unwind(1)]
    fn field() { kani::cover!(five() == 16); assert!(five() == 16); }
    #[kani::proof] #[kani::unwind(1)]
    fn hidden_method() { kani::cover!(six(&B) == 100); assert!(six(&B) == 100); }
}

#[cfg(test)]
#[test]
fn shipped() {
    assert_eq!((one(&A), two(), three(E::One), four(), five(), six(&B)), (200, 200, 0, 8, 1, 200));
}
