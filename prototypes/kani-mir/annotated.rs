// Annotations for Kani that change nothing that ships: contracts, a loop invariant, `Arbitrary` and `Invariant`.
#![cfg_attr(kani, feature(stmt_expr_attributes, proc_macro_hygiene))]
#[cfg_attr(kani, kani::requires(x < 100))]
#[cfg_attr(kani, kani::ensures(|result| *result > x))]
pub fn bounded(x: u8) -> u8 {
    if x > 50 {
        return x + 2;
    }
    x + 1
}

#[cfg_attr(kani, kani::modifies(slot))]
#[cfg_attr(kani, kani::requires(*slot < 100))]
#[cfg_attr(kani, kani::ensures(|_| *slot == old(*slot) + 1))]
pub fn raise(slot: &mut u8) {
    *slot += 1;
}

pub struct Counter(pub u32);
impl Counter {
    #[cfg_attr(kani, kani::requires(self.0 < 1000))]
    #[cfg_attr(kani, kani::ensures(|r| *r == old(self.0) + 1))]
    #[cfg_attr(kani, kani::modifies(&self.0))]
    pub fn next(&mut self) -> u32 {
        self.0 += 1;
        self.0
    }
}

#[cfg_attr(kani, kani::requires(n < 10))]
#[cfg_attr(kani, kani::recursion)]
#[cfg_attr(kani, kani::ensures(|r| *r >= 1))]
pub fn factorial(n: u32) -> u32 {
    if n == 0 { 1 } else { n * factorial(n - 1) }
}

pub fn count(limit: u8) -> u8 {
    let mut i = 0;
    #[cfg_attr(kani, kani::loop_invariant(i <= limit))]
    while i < limit {
        i += 1;
    }
    i
}

/// # Safety
/// `at` is valid.
#[cfg_attr(kani, kani::requires(kani::mem::can_dereference(at)))]
pub unsafe fn read(at: *const u8) -> u8 {
    unsafe { *at }
}

#[cfg_attr(kani, derive(kani::Arbitrary))]
#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Kind {
    Small,
    Large(u8),
}

#[cfg(kani)]
impl kani::Invariant for Kind {
    fn is_safe(&self) -> bool {
        true
    }
}

#[cfg(kani)]
mod proofs {
    use super::*;
    #[kani::proof_for_contract(bounded)]
    fn bounded_holds() { bounded(kani::any()); }
    #[kani::proof_for_contract(raise)]
    fn raise_holds() { let mut x = kani::any(); raise(&mut x); }
}
