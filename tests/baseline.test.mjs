// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { copyFileSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { removeFixtures, root, run } from "./helpers.mjs";
import { models, baseline, lines, compared, compiles, edit, rewriteStatements, recordedThenEdited, assertChanged, assertUnchanged, tla, rust, crate, harness, cargoToml } from "./baseline-fixture.mjs";

afterEach(removeFixtures);

test("a re-frozen Lean declaration is changed and named, whichever hash moved", () => {
  for (const field of ["typeHash", "valueHash"]) {
    const outcome = recordedThenEdited(null, "statements", ({ statements }) =>
      rewriteStatements(statements, (record) => {
        record.declarations.find((entry) => entry.name === "BoundedQueue.Invariant")[field] = "0".repeat(64);
      }));
    assertChanged(outcome, "statements", "changed declaration BoundedQueue.Invariant");
  }
});

test("a Lean declaration added after the record is allowed", () => {
  const outcome = recordedThenEdited(null, "statements", ({ statements }) =>
    rewriteStatements(statements, (record) => {
      record.declarations.push({ name: "BoundedQueue.helper", kind: "theorem", type: "True", typeHash: "1".repeat(64), valueHash: null });
    }));
  assertUnchanged(outcome, "statements");
});

test("changing the Lean statements format changes the baseline even when declarations match", () => {
  const withFormat = (format) => ({ statements }) => rewriteStatements(statements, (record) => { record.format = format; });
  const upgrade = recordedThenEdited(withFormat(1), "statements", withFormat(2));
  assertChanged(upgrade, "statements", "added statements-format");
  const downgrade = recordedThenEdited(withFormat(2), "statements", withFormat(1));
  assertChanged(downgrade, "statements", "removed statements-format");
  const same = recordedThenEdited(withFormat(2), "statements", withFormat(2));
  assertUnchanged(same, "statements");
});

test("a removed Lean declaration and a changed toolchain are changed", () => {
  const removed = recordedThenEdited(null, "statements", ({ statements }) =>
    rewriteStatements(statements, (record) => {
      record.declarations = record.declarations.filter((entry) => entry.name !== "BoundedQueue.claim");
    }));
  assertChanged(removed, "statements", "removed declaration BoundedQueue.claim");
  const toolchain = recordedThenEdited(null, "statements", ({ statements }) =>
    rewriteStatements(statements, (record) => {
      record.toolchain = "leanprover/lean4:v4.0.0";
    }));
  assertChanged(toolchain, "statements", "changed toolchain");
});

test("re-recording a changed file prints the previous digest, and compare then passes", () => {
  const files = models();
  const first = baseline(files.dir, "record", files.record, files.rust);
  const digest = lines(first)[0].split(" ").at(-1);
  edit(files.rust, "kani::assume(window > 0 && window <= 2);", "kani::assume(window > 0 && window <= 1);");
  const second = lines(baseline(files.dir, "record", files.record, files.rust));
  assert.ok(second[0].startsWith(`RECORDED ${files.rust} `));
  assert.equal(second[1], `  previous ${digest}`);
  assert.equal(baseline(files.dir, "compare", files.record).status, 0);
});

test("recording one file keeps the other entries, and a repeat record prints no previous digest", () => {
  const files = models();
  baseline(files.dir, "record", files.record, files.rust);
  const again = baseline(files.dir, "record", files.record, files.rust);
  assert.equal(lines(again).length, 1);
  baseline(files.dir, "record", files.record, files.matrix, files.statements);
  const result = baseline(files.dir, "compare", files.record);
  assert.equal(result.status, 0);
  assert.equal(lines(result).at(-1), "SUMMARY 3 unchanged, 0 changed");
});

test("a deleted model file is changed", () => {
  assertChanged(recordedThenEdited(null, "rust", ({ rust: path }) => rmSync(path)), "rust", "file is missing");
});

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

test("a malformed record fails", () => {
  const files = models();
  writeFileSync(files.record, "{}\n");
  const result = baseline(files.dir, "compare", files.record);
  assert.equal(result.status, 1);
  assert.ok(lines(result)[0].startsWith("FAIL baseline:"));
});

test("a record in an earlier format is refused by compare, record and move", () => {
  const files = models();
  assert.equal(baseline(files.dir, "record", files.record, files.rust).status, 0);
  const current = JSON.parse(readFileSync(files.record, "utf8"));
  const moved = join(files.dir, "moved.rs");
  for (const format of [1, 2, 3]) {
    const older = JSON.stringify({ ...current, format });
    writeFileSync(files.record, older);
    for (const args of [["compare", files.record], ["record", files.record, files.rust], ["move", files.record, files.rust, moved]]) {
      const result = baseline(files.dir, ...args);
      assert.equal(result.status, 1, `${format} ${args[0]}`);
      assert.ok(result.stdout.includes("unsupported record format; run record with a new record file"), result.stdout);
      assert.equal(readFileSync(files.record, "utf8"), older, `${format} ${args[0]}`);
    }
  }
});

test("a surface-only format-4 digest cannot migrate a Kani record", () => {
  const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "mod proofs;\n", "src/proofs.rs": harness });
  const [record, proofs, fresh] = ["previous.json", "src/proofs.rs", "baseline.json"].map((name) => join(dir, name));
  compiles(dir, "src/proofs.rs", ["proofs::a", "again::a"]);
  assert.equal(baseline(dir, "record", fresh, proofs).status, 0);
  const current = JSON.parse(readFileSync(fresh, "utf8"));
  const entry = current.models[proofs];
  const legacy = JSON.stringify({
    format: 4,
    models: { [proofs]: { ...entry, digest: createHash("sha256").update(JSON.stringify(entry.surface)).digest("hex") } },
  });
  writeFileSync(record, legacy);
  for (const args of [["compare", record], ["record", record, proofs], ["move", record, proofs, join(dir, "moved.rs")]]) {
    const refused = baseline(dir, ...args);
    assert.equal(refused.status, 1, refused.stdout);
    assert.match(refused.stdout, /from trusted pre-edit inputs/);
    assert.equal(readFileSync(record, "utf8"), legacy);
  }
  // Changing only the format value cannot pass off the surface-only digest as the new one.
  writeFileSync(record, JSON.stringify({ ...JSON.parse(legacy), format: current.format }));
  assert.match(baseline(dir, "compare", record).stdout, /digest mismatch/);
  assertUnchanged(compared({ dir, record: fresh, rust: proofs }), "rust");
});

test("Lean and TLA+ entries reject Kani-only fields before checking their digests", () => {
  for (const field of ["statements", "matrix"]) {
    const files = models();
    const target = files[field];
    assert.equal(baseline(files.dir, "record", files.record, target).status, 0);
    const data = JSON.parse(readFileSync(files.record, "utf8"));
    const entry = data.models[target];
    for (const evidence of [{ copies: null }, { compiled: [] }, { partial: true }, { unchecked: true }]) {
      data.models[target] = { ...entry, ...evidence };
      writeFileSync(files.record, JSON.stringify(data));
      const result = baseline(files.dir, "compare", files.record);
      assert.equal(result.status, 1, result.stdout + result.stderr);
      assert.equal(result.stdout.trim(), `FAIL baseline: ${files.record}: malformed entry for ${target}`);
      assert.equal(result.stderr, "");
    }
  }
});

test("the digest binds the model kind", () => {
  const files = models();
  assert.equal(baseline(files.dir, "record", files.record, files.statements).status, 0);
  rewriteStatements(files.record, (record) => { record.models[files.statements].kind = "tla"; });
  const result = baseline(files.dir, "compare", files.record);
  assert.equal(result.status, 1, result.stdout);
  assert.match(result.stdout, /digest mismatch/);
});

test("an unknown extension and a missing record file are usage errors", () => {
  const files = models();
  writeFileSync(join(files.dir, "notes.txt"), "text\n");
  const unknown = baseline(files.dir, "record", files.record, join(files.dir, "notes.txt"));
  assert.equal(unknown.status, 2);
  assert.ok(unknown.stdout.includes("notes.txt"));
  const missing = baseline(files.dir, "compare", files.record);
  assert.equal(missing.status, 2);
  assert.ok(missing.stdout.includes("does not exist"));
  assert.equal(baseline(files.dir, "frobnicate").status, 2);
});

test("a helper narrowed beside a harness is changed when its signature holds const arguments or a braced type macro", () => {
  const prefix = [
    "struct Token<const N: usize> { ok: bool }",
    "trait Limit<const N: usize> {}",
    "impl Limit<2> for () {}",
    "macro_rules! token { () => { Token<2> }; }",
    "#[cfg(kani)] mod proofs { use super::*;",
  ].join("\n");
  for (const signature of [
    "fn input() -> Token<{ 1 + 1 }>",
    "fn input() -> Token<2> where (): Limit<{ 1 + 1 }>,",
    "fn input() -> token!{}",
  ]) {
    const setup = ({ rust: path }) => writeFileSync(path,
      prefix + "\n" + signature + " { Token { ok: true } }\n#[kani::proof] fn run() { assert!(input().ok); } }\n");
    assertChanged(recordedThenEdited(setup, "rust", rust("Token { ok: true }", "Token { ok: false }")),
      "rust", "changed module proofs", `+${signature} { Token { ok: false } }`);
  }
});

test("a never-returning helper narrowed beside a harness is changed", () => {
  const setup = ({ rust: path }) => writeFileSync(path,
    "#[cfg(kani)] mod proofs { fn stop() -> ! { panic!(\"stop\") } #[kani::proof] fn run() { kani::cover!(true); } }\n");
  assertChanged(recordedThenEdited(setup, "rust", rust('panic!("stop")', "loop {}")),
    "rust", "changed module proofs", "fn stop() -> ! { loop {} }");
});
