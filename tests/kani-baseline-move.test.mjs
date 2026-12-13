// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { copyFileSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { removeFixtures } from "./helpers.mjs";
import { models, baseline, lines, edit, rewriteStatements, assertChanged, assertUnchanged, harness, compared } from "./baseline-fixture.mjs";

afterEach(removeFixtures);

// A harness that an earlier run wrote at the root of a crate of its own, and the production file it
// moves into, where the same functions sit in `mod proofs` below the `use crate as prod;` that the
// Rust brief adds. A cover message holds " in ", and `inputs` repeats an assumption, so the record
// has a numbered duplicate.
const harnessBody = [
  "fn inputs() -> u8 { let n: u8 = kani::any(); kani::assume(n < 10); kani::assume(n < 10); n }",
  '#[kani::proof] #[kani::unwind(2)] fn first() { let n = inputs(); kani::cover!(n == 9, "n in range"); }',
  '#[kani::proof] #[kani::unwind(2)] fn second() { let n = inputs(); kani::cover!(n == 0, "n in range"); }',
].join("\n");
const production = "pub fn target(n: u8) -> u8 { n }\n";
const movedImports = "    use crate as prod;\n    use prod::*;\n";
// What such a move prints, since the module wraps the old file's text and adds a use that could shadow a name in other code.
const movedModule = [
  "  changed module proofs", "    --- recorded", "    +++ now", "    @@ -1,4 +1,8 @@",
  "    +#[cfg(kani)]", "    +{", "    +use crate as prod;", "     use prod::*;",
  ...harnessBody.split("\n").map((line) => `     ${line}`), "    +}",
];

function moved(change = (body) => body, module = ["--module", "crate", "proofs"]) {
  const files = models();
  const old = join(files.dir, "verify/lib.rs");
  mkdirSync(join(files.dir, "verify"));
  writeFileSync(old, `use prod::*;\n${harnessBody}\n`);
  assert.equal(baseline(files.dir, "record", files.record, old).status, 0);
  writeFileSync(files.rust, `${production}#[cfg(kani)]\nmod proofs {\n${movedImports}${change(harnessBody)}\n}\n`);
  rmSync(old);
  const move = baseline(files.dir, "move", files.record, old, files.rust, ...module);
  return { old, move, ...compared(files) };
}

test("a Kani harness moved into a module of its production file differs from its old record by the module wrapper and the added use", () => {
  const outcome = moved();
  assert.equal(outcome.move.status, 0, outcome.move.stdout);
  assert.deepEqual(lines(outcome.move), [`MOVED ${outcome.old} -> ${outcome.files.rust}`]);
  assert.deepEqual(outcome.out, [`CHANGED ${outcome.files.rust}`, ...movedModule, "SUMMARY 0 unchanged, 1 changed"]);
});

test("a moved Kani harness that gains an assumption or loses a harness is changed", () => {
  const narrowed = moved((body) => body.replace("let n = inputs();", "let n = inputs(); kani::assume(n == 9);"));
  assertChanged(narrowed, "rust", "changed module proofs", "kani::assume(n == 9);");
  const dropped = moved((body) => body.split("\n").filter((line) => !line.includes("fn second")).join("\n"));
  assertChanged(dropped, "rust", "removed harness proofs::second", "changed module proofs", '-#[kani::proof] #[kani::unwind(2)] fn second() { let n = inputs(); kani::cover!(n == 0, "n in range"); }');
});

test("a move without --module keeps each recorded qualified name", () => {
  const files = models();
  const old = join(files.dir, "verify/lib.rs");
  mkdirSync(join(files.dir, "verify"));
  copyFileSync(files.rust, old);
  assert.equal(baseline(files.dir, "record", files.record, old).status, 0);
  rmSync(old);
  assert.equal(baseline(files.dir, "move", files.record, old, files.rust).status, 0);
  assertUnchanged(compared(files), "rust");
});

test("a move into a recorded production file compares both harness modules", () => {
  const files = models();
  const old = join(files.dir, "verify/lib.rs");
  mkdirSync(join(files.dir, "verify"));
  writeFileSync(old, `use prod::*;\n${harnessBody}\n`);
  const existing = "#[cfg(kani)]\nmod existing {\n    #[kani::proof] #[kani::unwind(2)] fn third() { kani::assume(true); kani::cover!(true); }\n}\n";
  writeFileSync(files.rust, production + existing);
  assert.equal(baseline(files.dir, "record", files.record, old, files.rust).status, 0);
  writeFileSync(files.rust, `${production}${existing}#[cfg(kani)]\nmod proofs {\n${movedImports}${harnessBody}\n}\n`);
  rmSync(old);
  assert.equal(baseline(files.dir, "move", files.record, old, files.rust, "--module", "crate", "proofs").status, 0);
  assert.deepEqual(compared(files).out, [`CHANGED ${files.rust}`, ...movedModule, "SUMMARY 0 unchanged, 1 changed"]);
  edit(files.rust, "kani::assume(true);", "");
  assertChanged(compared(files), "rust", "changed module existing", "-#[kani::proof] #[kani::unwind(2)] fn third() { kani::assume(true); kani::cover!(true); }");
});

test("a move into a recorded mod proofs joins the two module texts, the one recorded there first", () => {
  const files = models();
  const old = join(files.dir, "verify/lib.rs");
  mkdirSync(join(files.dir, "verify"));
  writeFileSync(old, `use prod::*;\n${harnessBody}\n`);
  const third = "    #[kani::proof] #[kani::unwind(2)] fn third() { kani::assume(true); kani::cover!(true); }\n";
  writeFileSync(files.rust, `${production}#[cfg(kani)]\nmod proofs {\n    use super::*;\n${third}}\n`);
  assert.equal(baseline(files.dir, "record", files.record, old, files.rust).status, 0);
  writeFileSync(files.rust, `${production}#[cfg(kani)]\nmod proofs {\n    use crate as prod;\n    use super::*;\n${third}    use prod::*;\n${harnessBody}\n}\n`);
  rmSync(old);
  const move = baseline(files.dir, "move", files.record, old, files.rust, "--module", "crate", "proofs");
  assert.equal(move.status, 0, move.stdout);
  assert.deepEqual(compared(files).out, [`CHANGED ${files.rust}`,
    "  changed module proofs", "    --- recorded", "    +++ now", "    @@ -1,9 +1,10 @@",
    "     #[cfg(kani)]", "     {", "    +use crate as prod;", "     use super::*;",
    "     #[kani::proof] #[kani::unwind(2)] fn third() { kani::assume(true); kani::cover!(true); }",
    "    -}", "     use prod::*;", ...harnessBody.split("\n").map((line) => `     ${line}`), "    +}",
    "SUMMARY 0 unchanged, 1 changed"]);
});

test("a move that nests a recorded module in a recorded mod proofs still compares the nested module's own text", () => {
  for (const narrow of [false, true]) {
    const files = models();
    const old = join(files.dir, "verify/lib.rs");
    mkdirSync(join(files.dir, "verify"));
    const inner = "mod inner {\n    #[kani::proof]\n    fn check() {\n        let n: u8 = kani::any();\n        kani::assume(n < 10);\n    }\n}\n";
    writeFileSync(old, inner);
    const third = "    #[kani::proof] fn third() {}\n";
    writeFileSync(files.rust, `${production}#[cfg(kani)]\nmod proofs {\n${third}}\n`);
    assert.equal(baseline(files.dir, "record", files.record, old, files.rust).status, 0);
    const moved = inner.replace(/^(?=.)/gm, "    ").replace("n < 10", narrow ? "n < 5" : "n < 10");
    writeFileSync(files.rust, `${production}#[cfg(kani)]\nmod proofs {\n${third}${moved}}\n`);
    rmSync(old);
    assert.equal(baseline(files.dir, "move", files.record, old, files.rust, "--module", "crate", "proofs").status, 0);
    const outcome = compared(files);
    if (narrow) assertChanged(outcome, "rust", "  changed module proofs::inner", "-kani::assume(n < 10);", "+kani::assume(n < 5);");
    else assertUnchanged(outcome, "rust");
  }
});

test("a move that re-indents a multi-line string literal shows the changed value in the module diff", () => {
  const files = models();
  const old = join(files.dir, "verify/lib.rs");
  mkdirSync(join(files.dir, "verify"));
  const harness = '#[kani::proof]\nfn check() {\n    let s = "ab\n    cd";\n    assert!(s.len() == 9);\n}\n';
  writeFileSync(old, harness);
  assert.equal(baseline(files.dir, "record", files.record, old).status, 0);
  writeFileSync(files.rust, `${production}#[cfg(kani)]\nmod proofs {\n${harness.replace(/^(?=.)/gm, "    ")}}\n`);
  rmSync(old);
  assert.equal(baseline(files.dir, "move", files.record, old, files.rust, "--module", "crate", "proofs").status, 0);
  assertChanged(compared(files), "rust", "changed module proofs", '-    cd";', '+        cd";');
});

test("a move of an unrecorded file or into another kind of model is a usage error", () => {
  const unrecorded = moved();
  const again = baseline(unrecorded.files.dir, "move", unrecorded.files.record, unrecorded.old, unrecorded.files.rust);
  assert.equal(again.status, 2);
  assert.ok(again.stdout.includes("has no record entry"), again.stdout);
  const kind = baseline(unrecorded.files.dir, "move", unrecorded.files.record, unrecorded.files.rust, unrecorded.files.matrix);
  assert.equal(kind.status, 2);
  assert.ok(kind.stdout.includes("not a kani model file"), kind.stdout);
});

test("a move cannot change an edited record's digest into a valid one", () => {
  const files = models();
  assert.equal(baseline(files.dir, "record", files.record, files.rust).status, 0);
  rewriteStatements(files.record, (record) => {
    record.models[files.rust].surface["edited by hand"] = "";
  });
  const before = readFileSync(files.record, "utf8");
  const result = baseline(files.dir, "move", files.record, files.rust, join(files.dir, "other.rs"), "--module", "crate", "inner");
  assert.equal(result.status, 1);
  assert.match(result.stdout, /digest mismatch/);
  assert.equal(result.stderr, "");
  assert.equal(readFileSync(files.record, "utf8"), before);
});
