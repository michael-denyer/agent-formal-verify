// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { mkdirSync, symlinkSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, removeFixtures, runPython, scripts } from "./helpers.mjs";

afterEach(removeFixtures);

function crate(files) {
  const dir = fixture();
  for (const [name, text] of Object.entries(files)) {
    mkdirSync(dirname(join(dir, name)), { recursive: true });
    writeFileSync(join(dir, name), text);
  }
  return [dir, Object.keys(files)];
}

// Return for each crate, a folder and its source files, the places where Kani compiles other code than it ships:
// `<file>:<line>`, followed by `<name>@<file>:<line>` for each version that Kani compiles instead.
function places(crates) {
  const script = `
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import kani_swaps

def places(folder, files):
    root = Path(folder).resolve()
    place = lambda path, line: f"{path.relative_to(root)}:{line}"
    return [
        " ".join([place(swap.path, swap.line), *sorted(f"{v.name}@{place(v.path, v.lines.start)}" for v in swap.versions)])
        for swap in kani_swaps.find([Path(folder, file) for file in files])
    ]

print(json.dumps([places(*crate) for crate in json.loads(sys.argv[2])]))
`;
  const result = runPython(script, scripts, JSON.stringify(crates));
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout);
}

function finds(cases) {
  const found = places(cases.map(([, files]) => crate(typeof files === "string" ? { "lib.rs": files } : files)));
  assert.deepEqual(cases.map(([name], i) => [name, found[i]]), cases.map(([name, , expected]) => [name, expected]));
}

test("Kani's own items, lints, contracts and code that never ships are no differences", () => {
  finds([
    ["a stub for Kani", "#[cfg(kani)]\nfn stub() {}\n", []],
    ["attributes", `#![cfg_attr(not(kani), forbid(unsafe_code))]
#[cfg_attr(kani, derive(kani::Arbitrary))]
struct S;
#[cfg_attr(kani, kani::requires(x < 3), kani::ensures(|r| *r > 0))]
fn f(x: u8) -> u8 { x + 1 }
`, []],
    ["a harness inside a shipped function", `pub fn f(x: u8) -> u8 {
    #[cfg(kani)]
    #[kani::proof]
    fn check() { f(1); }
    x
}
`, []],
    ["comments and strings", `// #[cfg(not(kani))] fn f() {}
/* cfg!(kani) */
#[doc = "#[cfg(not(kani))]"]
const A: &str = "#[cfg(not(kani))] fn g() {} cfg!(kani)";
`, []],
    ["a feature named kani", `#[cfg(not(feature = "kani"))]
fn f() -> u8 { 1 }
#[cfg(feature = "kani")]
fn f() -> u8 { 2 }
`, []],
    ["two versions in a test module", `#[cfg(any(test, kani))]
mod tests {
    #[cfg(kani)]
    fn f() -> u8 { 1 }
    #[cfg(not(kani))]
    fn f() -> u8 { if cfg!(kani) { 2 } else { 3 } }
}
`, []],
    ["checks in debug builds that leave only a loop, closure or function of their own", `fn f(v: &[u8], strict: bool) -> usize {
    #[cfg(debug_assertions)]
    for pair in v.windows(2) {
        if pair[0] == 0 { continue; }
        assert!(pair[0] < pair[1]);
    }
    if cfg!(debug_assertions) {
        assert!(v.iter().all(|x| { return *x < 9; }));
        fn small(x: u8) -> Option<u8> { Some(x.checked_add(1)?) }
        'rows: for x in v { while next() { break 'rows; } }
    }
    if strict && cfg!(debug_assertions) { assert!(v.len() < 100); }
    if strict || cfg!(debug_assertions) { assert!(v.len() < 100); }
    v.len()
}
`, []],
    ["checks in debug builds that log and that assign to their own variables, beside a macro call for Kani", `#[cfg(kani)]
proofs! { f }
fn f(v: &[u8]) {
    #[cfg(debug_assertions)]
    trace!(?v, size = ?v.len());
    #[cfg(debug_assertions)]
    {
        let mut sum = 0;
        let last;
        for x in v { sum += x; }
        last = sum;
        assert!(last <= 100 && matches!(sum, 0..=100));
    }
}
`, []],
    ["a check in debug builds in an arm of a macro", `cfg_select! {
    unix => {
        fn f(x: u8) -> u8 {
            #[cfg(debug_assertions)]
            assert!(x > 3);
            x
        }
    }
    _ => { fn f(x: u8) -> u8 { x } }
}
`, []],
    ["fields of Kani's own in a variant or a union", `enum E {
    A(#[cfg(kani)] u8),
    B { #[cfg(kani)] ghost: u8, a: u8 },
}
union U { #[cfg(kani)] ghost: u8, a: u8 }
`, []],
    ["checks in debug builds that take a value apart, or that a braced macro makes", `fn f(p: &P) -> u8 {
    if cfg!(debug_assertions) {
        let P { x, y } = *p;
        let size: Size<{ N }> = p.size();
        let points: Box<dyn Iterator<Item = u8>> = p.points();
        assert!(x <= y && size.fits());
    }
    #[cfg(debug_assertions)]
    if let P { x: 0, .. } | P { y: 0, .. } = p { panic!(); }
    #[cfg(debug_assertions)]
    if let Some(0 | 1) = p.low() { panic!(); }
    #[cfg(debug_assertions)]
    ::core::assert! { p.x < 200 }
    return p.y;
}
`, []],
    ["debug assertions that can only stop the program", `fn f(v: &[u8], sum: u8) -> Option<u8> {
    debug_assert!(sum > 3, "why {sum}?");
    debug_assert!(v.iter().all(|x| { return *x < 9; }));
    debug_assert!(|| -> bool { return sum < 200; }());
    debug_assert!(sum < 9 || v.is_empty(), "above {low}", low = 9);
    debug_assert ! (sum < 9 || v.is_empty() , "above {low}" , low = 9);
    debug_assert_eq!(v.iter().map(|x| x.checked_add(1)).sum::<Option<u8>>(), Some(sum), "of {len}", len = v.len());
    debug_assert_ne!({ let mut last = 0; for x in v { if *x > 3 { continue; } last = *x; } last }, 7);
    debug_assert_matches!(v.first(), Some(y) if *y == 3);
    // debug_assert!(v.first()?);
    Some(sum)
}
#[cfg(debug_assertions)]
fn g(x: Option<bool>) -> Option<u8> { debug_assert!(x?); None }
`, []],
    ["attributes with a name after a closure, in a block for debug builds", `fn f(x: u8) {
    #[cfg(debug_assertions)]
    {
        #[derive(Getters)]
        struct S { #[getter(with = |a| a + 1, name = first)] a: u8 }
        assert!(S { a: x }.first() > 3);
    }
    #[cfg(debug_assertions)]
    {
        #[derive(Getters)]
        struct S { #[cfg_attr(unix, getter(with = |a| a + 1, name = first))] a: u8 }
        assert!(S { a: x }.first() > 3);
    }
}
`, []],
    ["checks in debug builds with an optional message in a macro", `macro_rules! check {
    ($e:expr $(, $message:expr)?) => {
        debug_assert!($e $(, $message)?);
        #[cfg(debug_assertions)]
        assert!($e $(, $message)?);
    };
}
`, []],
    ["destructors and members of Kani's own with nothing that they replace", `#[cfg(kani)]
pub(crate) struct Model<'a>(&'a Cell<u8>);
#[cfg(kani)]
impl Drop for Model<'_> { fn drop(&mut self) { self.0.set(0); } }
#[cfg(kani)]
mod model {
    pub struct Token;
    impl Drop for Token { fn drop(&mut self) {} }
}
trait Shape {
    #[cfg(kani)]
    fn is_valid(&self) -> bool;
    #[cfg(kani)]
    const SIDES: u8;
    fn area(&self) -> u8 { 1 }
}
impl<T: Fn(u8) -> u8> Shape for Square<T> {
    #[cfg(kani)]
    fn is_valid(&self) -> bool { true }
    #[cfg(kani)]
    const SIDES: u8 = 4;
}
impl<T: for<'a> Fn(&'a u8)> Square<T> {
    #[cfg(kani)]
    fn corners(&self) -> u8 { 4 }
}
#[cfg(kani)]
impl Shape for Circle { const SIDES: u8 = 0; fn is_valid(&self) -> bool { true } fn area(&self) -> u8 { 3 } }
#[cfg(debug_assertions)]
impl Drop for Lock { fn drop(&mut self) { assert!(self.free); } }
struct Token;
`, []],
    ["layouts for a feature, a target or a type of Kani's own", `#[cfg_attr(feature = "ffi", repr(C))]
#[cfg_attr(kani, derive(Debug), doc = "repr(C)")]
struct A(u8, u32);
#[repr(C)]
#[cfg_attr(target_arch = "x86_64", repr(align(128)))]
struct B(u8, u32);
#[cfg(kani)]
#[cfg_attr(kani, repr(C))]
struct Model(u8, u32);
`, []],
    ["modules of Kani's own, with a file name", {
      "lib.rs": `#[cfg(kani)]
#[cfg_attr(kani, path = "model.rs")]
mod a;
#[cfg_attr(not(kani), cfg(any()), path = "real.rs")]
mod b;
`,
      "model.rs": "fn f() {}\n",
      "real.rs": "fn f() {}\n",
      "b.rs": "fn f() {}\n",
    }, []],
    ["two versions in a file that only Kani loads", {
      "lib.rs": "#[cfg(kani)]\nmod support;\n#[cfg(kani)]\nmod proofs { mod deep; }\n",
      "support.rs": "#[cfg(kani)]\nfn f() -> u8 { 1 }\n#[cfg(not(kani))]\nfn f() -> u8 { 2 }\n",
      "proofs/deep.rs": "#[cfg(not(kani))]\nfn g() {}\n",
    }, []],
  ]);
});

test("shipped code that Kani leaves out, and Kani's statements in shipped functions, are differences", () => {
  finds([
    ["constants, fields and match arms", `#[cfg(kani)]
const N: usize = 4;
#[cfg(not(kani))]
const N: usize = if cfg!(unix) { 1024 } else { 512 };
struct S {
    #[cfg(kani)]
    ghost: u8,
    #[cfg(not(kani))]
    a: u32,
    #[cfg(not(kani))]
    b: u32,
}
fn f(x: u8) -> u8 {
    match x {
        #[cfg(kani)]
        0 => 2,
        #[cfg(not(kani))]
        0 => { 1 }
        _ => 3,
    }
}
`, ["lib.rs:4", "lib.rs:9", "lib.rs:11", "lib.rs:16", "lib.rs:18"]],
    ["public fields", `pub struct S {
    #[cfg(kani)]
    pub ghost: u8,
    #[cfg(not(kani))]
    pub a: u32,
}
`, ["lib.rs:5"]],
    ["code for one of several targets, or for one feature without another", `#[cfg(any(windows, all(unix, not(kani))))]
fn f() {}
#[cfg(all(feature = "a", not(feature = "b"), not(kani)))]
fn g() {}
`, ["lib.rs:2", "lib.rs:4"]],
    ["imports, foreign functions and macros", `#[cfg(kani)]
use model::clock;
#[cfg(not(kani))]
use real::clock;
#[cfg(kani)]
unsafe fn now() -> u64 { 1 }
#[cfg(not(kani))]
extern "C" { fn now() -> u64; }
#[cfg(all(not(kani), feature = "std"))]
macro_rules! log { () => {} }
`, ["lib.rs:4", "lib.rs:8", "lib.rs:10"]],
    ["statements and cfg!", `fn f(x: u8) -> u8 {
    #[cfg(kani)]
    kani::assume(x < 8);
    #[cfg(kani)]
    unsafe { g() }
    if cfg!(any(kani, miri)) { return 0; }
    #[cfg(not(kani))]
    { log(x); }
    x
}
`, ["lib.rs:3", "lib.rs:5", "lib.rs:6", "lib.rs:8"]],
    ["branches of a macro", `cfg_if::cfg_if! {
    if #[cfg(kani)] { fn f() -> u8 { 1 } } else { fn f() -> u8 { 2 } }
}
cfg_select! {
    kani => { fn g() -> u8 { 1 } }
    _ => { fn g() -> u8 { 2 } }
}
cfg_select! {
    unix => { fn h() { kani::any::<u8>(); } }
    _ => {}
}
`, ["lib.rs:2", "lib.rs:4"]],
    ["code for release builds, but no extra checks in debug builds", `#[cfg(debug_assertions)]
fn f() -> u8 { 1 }
#[cfg(not(debug_assertions))]
fn f() -> u8 { 2 }
fn g(x: u8) -> u8 {
    #[cfg(debug_assertions)]
    check(x);
    if cfg!(debug_assertions) { check(x); }
    #[cfg(not(any(debug_assertions, feature = "slow")))]
    { return x; }
    x
}
`, ["lib.rs:4", "lib.rs:10"]],
    ["cfg! for release builds", `fn f(x: u8) -> u8 {
    if cfg!(not(debug_assertions)) { return 1; }
    if !cfg!(debug_assertions) { return 2; }
    if cfg!(debug_assertions) { check(x); } else { return 3; }
    if cfg!(debug_assertions) && x > 3 { check(x); }
    if cfg!(debug_assertions) && x > 3 { check(x); } else { return 4; }
    let limit = if cfg!(debug_assertions) { 4 } else { 1024 };
    x.min(limit)
}
`, ["lib.rs:2", "lib.rs:3", "lib.rs:4", "lib.rs:6", "lib.rs:7"]],
    ["checks in debug builds that leave the function or loop", `fn f(x: u8) -> Result<u8, E> {
    if cfg!(debug_assertions) { return Ok(x / 2); }
    if cfg!(debug_assertions) && x > 3 { return Err(E); }
    #[cfg(debug_assertions)]
    check(x)?;
    #[cfg(debug_assertions)]
    if x > 3 { return Err(E); }
    while next() {
        if cfg!(debug_assertions) { break; }
        #[cfg(debug_assertions)]
        { assert!(x < 4); }
    }
    Ok(x + 1)
}
#[cfg(debug_assertions)]
fn g() -> u8 { return 1; }
`, ["lib.rs:2", "lib.rs:3", "lib.rs:5", "lib.rs:7", "lib.rs:9"]],
    ["checks in debug builds that leave after a pattern or in a later branch", `fn f(x: u8, size: Size) -> Option<u8> {
    #[cfg(debug_assertions)]
    if x == 0 {
    } else if x > 9 {
        return None;
    }
    #[cfg(debug_assertions)]
    if let Size { bytes: 9.. } = size {
        return None;
    }
    #[cfg(debug_assertions)]
    let Size { bytes: ..=8 } = size else {
        return None;
    };
    #[cfg(debug_assertions)]
    if unsafe { odd(x) } { return None; }
    #[cfg(debug_assertions)]
    all::<A, B>(x)?;
    'rows: while next() {
        #[cfg(debug_assertions)]
        for y in 0..x { if y > 3 { break 'rows; } }
    }
    Some(x)
}
`, ["lib.rs:3", "lib.rs:8", "lib.rs:12", "lib.rs:16", "lib.rs:18", "lib.rs:21"]],
    ["debug assertions that leave the function or loop, or that assign", `fn f(x: u8, mut count: u8) -> Result<u8, E> {
    debug_assert!(small(x)?);
    debug_assert_eq!(
        x,
        read()?,
    );
    while next() { debug_assert_ne!(x, match low() { Some(y) => y, None => break }); }
    debug_assert_matches!(read()?, 3 | 4);
    std::debug_assert!({ count += 1; count < 9 }, "too many");
    debug_assert!([1, 2].iter().for_each(|y| *slot::<u8, 4>(&mut count) += y) == ());
    Ok(x + count)
}
macro_rules! check {
    ($e:expr $(, $message:expr)?) => { debug_assert!($e? $(, $message)?) };
}
`, ["lib.rs:2", "lib.rs:3", "lib.rs:7", "lib.rs:8", "lib.rs:9", "lib.rs:10", "lib.rs:14"]],
    ["statements beside the name union", `fn f(a: &Set, b: &Set, union: u8) -> u8 {
    for x in a.union(b) {
        #[cfg(debug_assertions)]
        if x > 3 { return 0; }
    }
    if union as u16 > 1 {
        #[cfg(kani)]
        kani::assume(union < 4);
    }
    match a.union(b).next() {
        #[cfg(kani)]
        Some(9) => 0,
        _ => 1,
    }
}
`, ["lib.rs:4", "lib.rs:8", "lib.rs:12"]],
    ["a block with an attribute inside, a braced macro and an arm that starts with a bar", `fn f(x: u8) -> u8 {
    {
        #![cfg(kani)]
        kani::assume(x < 10);
    }
    fn g() -> u8 {
        #![cfg(kani)]
        1
    }
    #[cfg(not(kani))]
    ::log::trace! { "x" }
    #[cfg(kani)]
    kani::assume(x > 2);
    #[cfg(debug_assertions)]
    match x { | 0 | 1 => return 9, _ => {} }
    x
}
`, ["lib.rs:3", "lib.rs:11", "lib.rs:13", "lib.rs:15"]],
    ["statements in debug builds that assign", `fn f(&mut self, mut x: u8, v: &mut [u8]) -> u8 {
    #[cfg(debug_assertions)]
    { x = x.min(100); }
    if cfg!(debug_assertions) && x > 3 { x -= 1; }
    #[cfg(debug_assertions)]
    for y in v.iter_mut() { *y = 0; }
    #[cfg(debug_assertions)]
    match x { 0 => self.count <<= 1, _ => {} }
    #[cfg(debug_assertions)]
    v.iter_mut().for_each(|y| *y |= 1);
    if cfg!(debug_assertions) { self.r#type = 1; }
    x
}
`, ["lib.rs:3", "lib.rs:4", "lib.rs:6", "lib.rs:8", "lib.rs:10", "lib.rs:11"]],
    ["assignments in the arguments of a call or a macro, after a bar", `fn f(a: u8, mut count: u8, s: &mut S) -> u8 {
    if cfg!(debug_assertions) { g(a | 1, count += 1); }
    if cfg!(debug_assertions) { g(|| 0, count = 1); }
    #[cfg(debug_assertions)]
    g(a | 1, s.size += 1);
    if cfg!(debug_assertions) { both!(a | 1, count -= 1); }
    debug_assert!(same(a | 1, count = 2));
    count
}
`, ["lib.rs:2", "lib.rs:3", "lib.rs:5", "lib.rs:6", "lib.rs:7"]],
    ["statements in functions that a macro makes", `macro_rules! check {
    ($ty:ty) => {
        fn check(low: $ty) -> Result<(), Error> {
            #[cfg(debug_assertions)]
            if !low.is_finite() { return Err(Error); }
            #[cfg(kani)]
            kani::assume(low > 0.0);
            Ok(())
        }
    };
}
`, ["lib.rs:5", "lib.rs:7"]],
    ["arms and conditions in debug builds that choose a value", `fn f(x: u8) -> u8 {
    match x {
        #[cfg(debug_assertions)]
        0 => 1,
        1 if cfg!(debug_assertions) => 2,
        2 if x > 0 && cfg!(debug_assertions) => { 3 }
        _ => if same(x > 0 && cfg!(debug_assertions)) { 4 } else { 5 },
    }
}
`, ["lib.rs:4", "lib.rs:5", "lib.rs:6", "lib.rs:7"]],
    ["statements for the panic strategy of Kani", `fn f(mut x: u8) -> u8 {
    if cfg!(panic = "abort") { x = 1; }
    #[cfg(panic = "abort")]
    { x += 1; }
    x
}
`, ["lib.rs:2", "lib.rs:4"]],
    ["branches and conditions for release builds", `cfg_if::cfg_if! {
    if #[cfg(debug_assertions)] { fn f() -> u8 { 1 } } else { fn f() -> u8 { 2 } }
}
cfg_if::cfg_if! {
    if #[cfg(debug_assertions)] { fn check() {} }
}
cfg_select! {
    debug_assertions => { fn g() -> u8 { 1 } }
    _ => { fn g() -> u8 { 2 } }
}
#[cfg(any(not(debug_assertions), feature = "fast"))]
fn h() {}
#[cfg(any(not(debug_assertions), all(kani, feature = "fast")))]
fn i() {}
`, ["lib.rs:2", "lib.rs:7", "lib.rs:12", "lib.rs:14"]],
    ["module files for release builds", {
      "lib.rs": `#[cfg_attr(not(debug_assertions), path = "release.rs")]
mod a;
#[cfg_attr(debug_assertions, path = "debug.rs")]
mod b;
`,
      "a.rs": "fn f() {}\n",
      "release.rs": "fn f() {}\n",
      "b.rs": "fn f() {}\n",
      "debug.rs": "fn f() {}\n",
    }, ["lib.rs:2", "lib.rs:4"]],
    ["code for another panic strategy", `#[cfg(panic = "abort")]
fn f() -> u8 { 1 }
#[cfg(not(panic = "abort"))]
fn f() -> u8 { 2 }
fn g() -> bool { cfg!(panic = "unwind") }
`, ["lib.rs:4", "lib.rs:5"]],
    ["two attributes that leave the code to release builds, in both orders", `#[cfg(any(debug_assertions, kani))]
fn f() -> u8 { 1 }
#[cfg(not(debug_assertions))]
#[cfg(not(kani))]
fn f() -> u8 { 2 }
#[cfg(any(debug_assertions, kani))]
fn g() -> u8 { 1 }
#[cfg(not(kani))]
#[cfg(not(debug_assertions))]
fn g() -> u8 { 2 }
`, ["lib.rs:5", "lib.rs:10"]],
    ["a name that a build script sets for Kani", {
      "build.rs": `fn main() {
    // Cargo sets CARGO_CFG_KANI.
    println!("cargo::rerun-if-env-changed=CARGO_CFG_KANI");
    if std::env::var_os("CARGO_CFG_KANI").is_some() {
        println!("cargo::rustc-cfg=checked");
    }
}
`,
    }, ["build.rs:4"]],
    ["names in cfg_aliases!", {
      "build.rs": `use cfg_aliases::cfg_aliases;
fn main() {
    println!("cargo::rustc-check-cfg=cfg(kani)");
    cfg_aliases! {
        wide: { target_pointer_width = "64" },
        shipped: { all(wide, not(model)) },
        model: { any(kani, loom) },
        bare: {
            all(not(test), not(kani), target_os = "none")
        },
    }
}
`,
    }, ["build.rs:6", "build.rs:7", "build.rs:8"]],
    ["destructors for Kani, for one of two targets and in Kani's own code", `pub struct Slot<'a>(&'a Cell<u8>);
#[cfg(kani)]
impl Drop for Slot<'_> { fn drop(&mut self) { self.0.set(0); } }
#[cfg(any(kani, windows))]
unsafe impl<#[may_dangle] T: Fn(u8) -> u8> ::core::ops::Drop for Pool<T> { fn drop(&mut self) { free(self); } }
mod disk {
    pub union File { fd: u8 }
    #[cfg(kani)]
    impl Drop for self::File { fn drop(&mut self) {} }
}
#[cfg(not(kani))]
impl Drop for Lock { fn drop(&mut self) { open(self); } }
#[cfg(kani)]
impl Drop for Lock { fn drop(&mut self) {} }
#[cfg(kani)]
mod proofs {
    struct Token;
    impl Drop for Token { fn drop(&mut self) {} }
    impl Drop for super::Page { fn drop(&mut self) {} }
    const _: () = { impl Drop for crate::r#Ring { fn drop(&mut self) {} } };
}
pub struct Guard;
#[cfg(kani)]
impl Drop for Guard { fn drop(&mut self) {} }
fn work() { struct Guard; impl Drop for Guard { fn drop(&mut self) {} } }
#[cfg(not(kani))]
impl Drop for a::Conn { fn drop(&mut self) {} }
#[cfg(kani)]
impl Drop for b::Conn { fn drop(&mut self) {} }
#[cfg(any(kani, windows))]
impl Drop for Count { fn drop(&mut self) { debug_assert!({ self.0 += 1; true }); } }
`, ["lib.rs:3", "lib.rs:5", "lib.rs:9", "lib.rs:12 <impl Drop for Lock>::drop@lib.rs:14", "lib.rs:19", "lib.rs:20", "lib.rs:24", "lib.rs:27", "lib.rs:29", "lib.rs:31"]],
    ["destructors for the types of other files", {
      "lib.rs": "pub struct Page;\npub struct Board;\nmake!(Ring);\nmod disk;\n#[cfg(kani)]\nmod proofs;\n#[cfg(kani)]\nstruct Block;\n#[cfg(kani)]\nstruct Sector;\n",
      "disk.rs": `struct Token;
impl Drop for Token { fn drop(&mut self) {} }
#[cfg(kani)]
mod model {
    struct Board;
    impl Drop for crate::Board { fn drop(&mut self) {} }
    impl Drop for crate::Sector { fn drop(&mut self) {} }
}
`,
      "proofs.rs": `struct Token;
impl Drop for Token { fn drop(&mut self) {} }
impl Drop for crate::Page { fn drop(&mut self) {} }
impl Drop for crate::Ring { fn drop(&mut self) {} }
mod model;
impl Drop for model::Disk { fn drop(&mut self) {} }
impl Drop for crate::Block { fn drop(&mut self) {} }
struct Page;
`,
      "proofs/model.rs": "pub struct Disk;\n",
    }, ["disk.rs:6", "proofs.rs:3", "proofs.rs:4"]],
    ["members of an `impl` that replace a default", {
      "lib.rs": `mod shape;
pub trait Limit {
    const MAX: u8 = 200;
    fn limit(&self) -> u8 { 200 }
    fn low(&self) -> u8 { 0 }
    fn high(&self) -> u8 { 0 }
    fn is_valid(&self) -> bool { false }
    fn r#loop(&self) -> u8 { 0 }
    fn r#while(&self) -> u8 { 0 }
}
impl<T: Into<Vec<Option<T>>>> crate::Limit for A<T> {
    #[cfg(kani)]
    const MAX: u8 = 100;
    #[cfg(kani)]
    #[inline]
    fn limit(&self) -> u8 { 100 }
    #[cfg(any(kani, windows))]
    fn low(&self) -> u8 { 1 }
    #[cfg(all(unix, not(kani)))]
    fn low(&self) -> u8 { 2 }
}
impl Iterator for B {
    type Item = u8;
    fn next(&mut self) -> Option<u8> { None }
    #[cfg(kani)]
    fn size_hint(&self) -> (usize, Option<usize>) { (0, Some(9)) }
}
impl shape::Shape for B {
    #[cfg(kani)]
    fn is_valid(&self) -> bool { true }
    #[cfg(kani)]
    fn sides(&self) -> u8 { 4 }
}
impl Limit for B {
    #[cfg(kani)]
    fn is_valid(&self) -> bool { true }
    #[cfg(not(kani))]
    limits! { high }
    #[cfg(kani)]
    fn low(&self) -> u8 { 3 }
    #[cfg(kani)]
    fn r#loop(&self) -> u8 { 3 }
    #[cfg(not(kani))]
    fn r#while(&self) -> u8 { 3 }
}
impl<T>Limit for C<T> {
    #[cfg(kani)]
    fn low(&self) -> u8 { 3 }
}
`,
      "shape.rs": `pub trait Shape: Sized {
    #[cfg(kani)]
    fn is_valid(&self) -> bool;
    fn sides(&self) -> u8 { 0 }
}
`,
    }, ["lib.rs:13", "lib.rs:16", "lib.rs:18", "lib.rs:20 <impl<T:Into<Vec<Option<T>>>>crate::Limit for A<T>>::low@lib.rs:18", "lib.rs:26", "lib.rs:32", "lib.rs:36", "lib.rs:38", "lib.rs:40", "lib.rs:42", "lib.rs:44", "lib.rs:48"]],
    ["layouts", `#[cfg_attr(kani, repr(C))]
pub struct A(u8, u32);
#[derive(Clone)]
#[cfg_attr(not(kani), derive(Copy), repr(align(4096)))]
pub struct B(u8, u32);
#[cfg_attr(unix, cfg_attr(kani, repr(u8)))]
pub enum C { D, E }
#[cfg(unix)]
#[cfg_attr(debug_assertions, repr(C))]
pub union F { g: u8, h: u32 }
`, ["lib.rs:2", "lib.rs:5", "lib.rs:7", "lib.rs:10"]],
    ["a file without its code", { "lib.rs": "mod a;\n", "a.rs": "#![cfg(not(kani))]\npub fn f() {}\n" }, ["a.rs:1"]],
    ["versions with the same code", `#[cfg(kani)]
#[kani::requires(x < 9)]
pub fn f(x: u8) -> u8 { x + 1 }
#[cfg(not(kani))]
fn f(x: u8)  ->  u8 {
    // The same code.
    x + 1
}
`, ["lib.rs:5"]],
    ["one file for both versions of a module", {
      "lib.rs": "#[cfg(kani)]\npub mod a;\n#[cfg(not(kani))]\nmod a;\n#[cfg(kani)]\nmod b { mod c; }\n#[cfg(not(kani))]\nmod b { mod c; fn d() {} }\n",
      "a.rs": "pub fn f() {}\n",
      "b/c.rs": "pub fn g() {}\n",
    }, ["lib.rs:4", "lib.rs:8 b@lib.rs:6"]],
  ]);
});

test("a function, method or module with a version of its own for Kani is named with that version", () => {
  finds([
    ["functions", `#[cfg(kani)]
fn f() -> u8 { 1 }
#[cfg(not(kani))]
pub(crate) unsafe fn f() -> u8 { 2 }
#[cfg_attr(kani, cfg(any()))]
fn g() -> u8 { 1 }
#[cfg(kani)]
fn g() -> u8 { 2 }
`, ["lib.rs:4 f@lib.rs:2", "lib.rs:6 g@lib.rs:8"]],
    ["a portable version for Kani", `#[cfg(any(kani, not(target_arch = "x86_64")))]
fn f() -> u8 { 1 }
#[cfg(all(not(kani), target_arch = "x86_64"))]
#[target_feature(enable = "avx2")]
fn f() -> u8 { 2 }
`, ["lib.rs:5 f@lib.rs:2"]],
    ["a version for Kani beside one for some targets and one for the rest", `#[cfg(not(kani))]
#[cfg(target_arch = "x86_64")]
fn f() -> u8 { 1 }
#[cfg(not(target_arch = "x86_64"))]
fn f() -> u8 { 2 }
#[cfg(kani)]
#[cfg(target_arch = "x86_64")]
fn f() -> u8 { 3 }
`, ["lib.rs:3 f@lib.rs:8"]],
    ["a version for Kani on one of several targets", `#[cfg(any(windows, all(unix, not(kani))))]
fn f() -> u8 { 1 }
#[cfg(all(unix, kani))]
fn f() -> u8 { 2 }
`, ["lib.rs:2 f@lib.rs:4"]],
    ["a version for Kani and for builds without a feature", `#[cfg(all(feature = "simd", not(kani)))]
fn f() -> u8 { 1 }
#[cfg(any(not(feature = "simd"), all(kani, feature = "simd")))]
fn f() -> u8 { 2 }
`, ["lib.rs:2 f@lib.rs:4"]],
    ["versions in a module that a feature or a release build has", `#[cfg(any(feature = "fast", not(debug_assertions)))]
mod m {
    #[cfg(not(kani))]
    fn f() -> u8 { 1 }
    #[cfg(kani)]
    fn f() -> u8 { 2 }
}
`, ["lib.rs:2", "lib.rs:4 m::f@lib.rs:6"]],
    ["a version for Kani in one of two modules of a name", `#[cfg(unix)]
mod sys { pub fn page() -> u8 { 1 } }
#[cfg(not(unix))]
mod sys {
    #[cfg(not(kani))]
    pub fn page() -> u8 { 2 }
    #[cfg(kani)]
    pub fn page() -> u8 { 3 }
}
`, ["lib.rs:6 sys::page@lib.rs:8"]],
    ["versions for Kani beside ones that only release builds or one panic strategy hold", `#[cfg(kani)]
fn f() -> u8 { 1 }
#[cfg(all(not(kani), not(debug_assertions)))]
fn f() -> u8 { 2 }
#[cfg(kani)]
fn g() -> u8 { 1 }
#[cfg(all(not(kani), panic = "unwind"))]
fn g() -> u8 { 2 }
`, ["lib.rs:4 f@lib.rs:2", "lib.rs:8 g@lib.rs:6"]],
    ["a version under an alias that a build script sets for Kani", `#[cfg(feature = "std")]
mod disk {
    #[cfg(model)]
    pub fn read() -> u8 { 1 }
    #[cfg(not(kani))]
    pub fn read() -> u8 { 2 }
}
`, ["lib.rs:6 disk::read@lib.rs:4"]],
    ["methods", `impl Step for Counter {
    #[cfg(kani)]
    fn next(&self) -> u8 { 1 }
    #[cfg(not(kani))]
    fn next(&self) -> u8 { 2 }
}
#[cfg(kani)]
impl Counter { fn reset(&self) -> u8 { 1 } }
#[cfg(not(kani))]
impl Counter { fn reset(&self) -> u8 { 2 } fn only_shipped(&self) {} }
`, ["lib.rs:5 <impl Step for Counter>::next@lib.rs:3", "lib.rs:10 <impl Counter>::reset@lib.rs:8"]],
    ["inline modules", `#[cfg(kani)]
mod disk { pub fn read() -> u8 { 1 } pub fn any() {} }
#[cfg(not(kani))]
mod disk { pub fn read() -> u8 { 2 } }
`, ["lib.rs:4 disk::read@lib.rs:2 disk@lib.rs:2"]],
    ["a path for Kani", {
      "lib.rs": '#[cfg_attr(kani, path = "model.rs")]\npub mod disk;\n#[cfg_attr(not(kani), path = "real.rs")]\nmod net;\n',
      "model.rs": "pub fn read() {}\n",
      "net.rs": "pub fn send() {}\n",
    }, ["lib.rs:2 disk@model.rs:1", "lib.rs:4 net@net.rs:1"]],
    ["a file for Kani that ships for some targets", {
      "lib.rs": '#[cfg_attr(any(kani, windows), path = "portable.rs")]\nmod disk;\n' +
        '#[cfg_attr(any(windows, all(unix, not(kani))), path = "real.rs")]\nmod net;\n',
      "portable.rs": "pub fn read() {}\n",
      "net.rs": "pub fn send() {}\n",
    }, ["lib.rs:2 disk@portable.rs:1", "lib.rs:4 net@net.rs:1"]],
    ["paths in nested attributes", {
      "lib.rs": '#[cfg_attr(unix, cfg_attr(kani, path = "model.rs"))]\npub mod disk;\n' +
        '#[cfg_attr(unix, cfg_attr(not(kani), path = "real.rs"), cfg_attr(kani, path = "fake.rs"))]\nmod net;\n' +
        '#[cfg_attr(unix, tool(path = "real.rs"), cfg_attr(kani, path = "model.rs"))]\nmod log;\n',
      "model.rs": "pub fn read() {}\n",
      "fake.rs": "pub fn send() {}\n",
    }, ["lib.rs:2 disk@model.rs:1", "lib.rs:4 net@fake.rs:1", "lib.rs:6 log@model.rs:1"]],
    ["a path for Kani after the one that counts", {
      "lib.rs": '#[path = "real.rs"]\n#[cfg_attr(kani, path = "model.rs")]\nmod disk;\n' +
        '#[cfg_attr(unix, path = "real.rs", cfg_attr(kani, path = "model.rs"))]\nmod net;\n',
      "real.rs": "pub fn read() {}\n",
    }, []],
    ["a setting named path", {
      "lib.rs": '#[cfg_attr(path = "x", allow(dead_code))]\nmod disk;\n' +
        '#[cfg_attr(unix, cfg_attr(path = "x", cfg_attr(kani, path = "model.rs")))]\nmod net;\n',
      "disk.rs": "pub fn read() {}\n",
      "model.rs": "pub fn send() {}\n",
    }, ["lib.rs:4 net@model.rs:1"]],
    ["a path in a raw string", {
      "lib.rs": '#[cfg_attr(kani, path = r"model.rs")]\nmod disk;\n#[cfg_attr(kani, path = r#"fake.rs"#)]\nmod net;\n',
      "model.rs": "pub fn read() {}\n",
      "fake.rs": "pub fn send() {}\n",
    }, ["lib.rs:2 disk@model.rs:1", "lib.rs:4 net@fake.rs:1"]],
    ["a file for Kani and a file or an inline module for the rest", {
      "lib.rs": 'mod sub;\n#[cfg(kani)]\n#[path = "model.rs"]\nmod disk;\n#[cfg(not(kani))]\nmod disk { pub fn read() {} }\n',
      "model.rs": "pub fn read() {}\n",
      "sub.rs": '#[cfg(kani)]\n#[path = "sub_model.rs"]\nmod deep;\n#[cfg(not(kani))]\nmod deep;\n',
      "sub_model.rs": "pub fn read() {}\n",
    }, ["lib.rs:6 disk@model.rs:1", "sub.rs:5 deep@sub_model.rs:1"]],
    ["an inline module for Kani and a file for the rest", `#[cfg(kani)]
mod disk { pub fn read() {} }
#[cfg(not(kani))]
mod disk;
`, ["lib.rs:4 disk@lib.rs:2"]],
    ["modules that hold module files, one of them in both versions", {
      "lib.rs": '#[cfg(kani)]\nmod disk { mod read; mod both; }\n#[cfg(not(kani))]\nmod disk { #[path = "real.rs"] mod read; mod both; }\n' +
        '#[cfg_attr(kani, path = "model.rs")]\nmod net;\n',
      "disk/both.rs": "pub fn go() {}\n",
      "disk/read.rs": "mod deep;\n",
      "disk/read/deep.rs": "pub fn go() {}\n",
      "model.rs": "mod send;\n",
      "send.rs": "pub fn go() {}\n",
    }, ["lib.rs:4 disk@disk/read.rs:1 disk@disk/read/deep.rs:1 disk@lib.rs:2", "lib.rs:6 net@model.rs:1 net@send.rs:1"]],
  ]);
});

test("the modules of a linked source file are the files beside the link", () => {
  const [shared] = crate({ "lib.rs": "#[cfg(kani)]\nmod support;\n" });
  const [dir] = crate({ "support.rs": "#[cfg(not(kani))]\nfn f() {}\n" });
  symlinkSync(join(shared, "lib.rs"), join(dir, "lib.rs"));
  assert.deepEqual(places([[dir, ["lib.rs", "support.rs"]]]), [[]]);
});

test("a file that a replaced module ships too is not Kani's own version", () => {
  const [dir, files] = crate({
    "lib.rs": '#[cfg_attr(kani, path = "model.rs")]\nmod disk;\n',
    "model.rs": '#[path = "disk/read.rs"]\nmod read;\nmod write;\n',
    "write.rs": "pub fn go() {}\n",
    "disk/read.rs": "pub fn go() {}\n",
    "disk.rs": "mod read;\nmod write;\n",
    "disk/write.rs": "pub fn go() {}\n",
  });
  const compiled = files.filter((file) => !["disk.rs", "disk/write.rs"].includes(file));
  assert.deepEqual(places([[dir, compiled]]), [["lib.rs:2 disk@model.rs:1 disk@write.rs:1"]]);
});
