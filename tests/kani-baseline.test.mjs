// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { copyFileSync, mkdirSync, readFileSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, removeFixtures } from "./helpers.mjs";
import { models, baseline, lines, compared, compiles, edit, rewriteStatements, recordedThenEdited, assertChanged, assertUnchanged, rust, crate, harness, cargoToml } from "./baseline-fixture.mjs";

afterEach(removeFixtures);

test("an added Kani assume is changed", () => {
  const outcome = recordedThenEdited(null, "rust", rust("kani::assume(window > 0 && window <= 2);", "kani::assume(window > 0 && window <= 2);\n        kani::assume(state.next == 0);"));
  assertChanged(outcome, "rust", "changed module proofs", "+kani::assume(state.next == 0);");
});

test("a cfg that can switch a recorded Kani harness off is changed, and a cfg(kani) added in its module is changed as module text", () => {
  const guarded = recordedThenEdited(null, "rust", rust("    #[kani::proof]\n    #[kani::unwind(2)]\n    fn consume_keeps_invariant", "    #[cfg(feature = \"slow-proofs\")]\n    #[kani::proof]\n    #[kani::unwind(2)]\n    fn consume_keeps_invariant"));
  assertChanged(guarded, "rust", "changed harness proofs::consume_keeps_invariant", 'new: cfg(feature = "slow-proofs")');
  const module = recordedThenEdited(null, "rust", rust("#[cfg(kani)]\nmod proofs {", "#[cfg(kani)]\n#[cfg(not(miri))]\nmod proofs {\n    #![cfg(target_os = \"linux\")]"));
  assertChanged(module, "rust", "changed harness proofs::claim_keeps_invariant", 'new: cfg(not(miri)) cfg(target_os = "linux")');
  const file = recordedThenEdited(null, "rust", ({ rust: path }) => writeFileSync(path, `#![cfg(unix)]\n${readFileSync(path, "utf8")}`));
  assertChanged(file, "rust", "new: cfg(unix)");
  const setup = ({ rust: path }) => writeFileSync(path, "#[cfg(feature = \"a\")] #[kani::proof] fn first() {}");
  assertChanged(recordedThenEdited(setup, "rust", rust("#[cfg(feature = \"a\")] ", "")), "rust", 'old: cfg(feature = "a")');
  const nested = ({ rust: path }) => writeFileSync(path, "#[cfg(b)] mod m { #![cfg(c)] fn outer() { #[cfg(d)] #[kani::proof] fn inner() {} } }");
  const removed = recordedThenEdited(nested, "rust", rust("#[cfg(b)] ", ""));
  assertChanged(removed, "rust", "changed harness m::outer::inner");
  assert.ok(removed.out.includes("    old: cfg(b) cfg(c) cfg(d)"), JSON.stringify(removed.out));
  const attribute = recordedThenEdited(setup, "rust", rust("#[kani::proof]", "#[cfg_attr(kani, cfg(not(miri)))] #[kani::proof]"));
  assertChanged(attribute, "rust", 'new: cfg(feature = "a") cfg_attr(kani, cfg(not(miri)))');
  const marked = recordedThenEdited(setup, "rust", ({ rust: path }) => writeFileSync(path, `\ufeff#![cfg(unix)]\n${readFileSync(path, "utf8")}`));
  assertChanged(marked, "rust", 'new: cfg(unix) cfg(feature = "a")');
  const kani = recordedThenEdited(null, "rust", rust("    #[kani::proof]\n    #[kani::unwind(2)]\n    fn consume_keeps_invariant", "    #[cfg( kani )]\n    #[kani::proof]\n    #[kani::unwind(2)]\n    fn consume_keeps_invariant"));
  assertChanged(kani, "rust", "changed module proofs", "+#[cfg( kani )]");
});

test("a guard on the mod declaration that leads to a Kani harness file counts only through what Kani compiles", () => {
  const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "#[cfg(kani)]\nmod proofs;\n", "src/proofs.rs": harness });
  const [record, lib, proofs] = ["record.json", "src/lib.rs", "src/proofs.rs"].map((name) => join(dir, name));
  compiles(dir, "src/proofs.rs", ["proofs::a"]);
  assert.equal(baseline(dir, "record", record, proofs).status, 0);
  assert.equal(JSON.parse(readFileSync(record, "utf8")).models[proofs].surface["harness a"], "");
  // A guard that Kani's build satisfies, or a declaration moved into a macro, leaves the harness compiled.
  edit(lib, "mod proofs;", '#[cfg(feature = "slow-proofs")]\nmod proofs;');
  assertUnchanged(compared({ dir, record, rust: proofs }), "rust");
  writeFileSync(lib, 'cfg_if::cfg_if! { if #[cfg(feature = "slow")] { mod proofs; } }\n');
  assertUnchanged(compared({ dir, record, rust: proofs }), "rust");
  // A guard that switches it off is changed.
  compiles(dir, "src/proofs.rs", []);
  assert.deepEqual(lines(baseline(dir, "compare", record)), [`CHANGED ${proofs}`, "  not compiled harness a", "SUMMARY 0 unchanged, 1 changed"]);
});

test("a cfg after an attribute that holds fn or mod is read up to the item's own keyword", () => {
  const setup = ({ rust: path }) => writeFileSync(path, "#[cfg_attr(any(), doc(fn x))]\n#[kani::proof]\nfn first() {}\n");
  const added = recordedThenEdited(setup, "rust", rust("#[kani::proof]", '#[cfg(feature = "slow-proofs")]\n#[kani::proof]'));
  assertChanged(added, "rust", "changed harness first", 'new: cfg(feature = "slow-proofs")');
  const module = ({ rust: path }) => writeFileSync(path, "#[cfg_attr(any(), doc(mod y))]\n#[cfg(b)]\nmod m {\n    #[kani::proof]\n    fn a() {}\n}\n");
  assertChanged(recordedThenEdited(module, "rust", rust("#[cfg(b)]\n", "")), "rust", "changed harness m::a", "old: cfg(b)");
});

test("a harness that Kani compiles from two targets is recorded once for each, and losing one is changed", () => {
  const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "mod proofs;\n", "src/main.rs": '#[cfg(feature = "slow")]\nmod proofs;\nfn main() {}\n', "src/proofs.rs": harness });
  const [record, proofs] = ["record.json", "src/proofs.rs"].map((name) => join(dir, name));
  compiles(dir, "src/proofs.rs", ["proofs::a", "proofs::a"]);
  assert.equal(baseline(dir, "record", record, proofs).status, 0);
  const entry = JSON.parse(readFileSync(record, "utf8")).models[proofs];
  assert.deepEqual([entry.surface["harness a"], entry.compiled], ["", ["harness a", "harness a"]]);
  assertUnchanged(compared({ dir, record, rust: proofs }), "rust");
  compiles(dir, "src/proofs.rs", ["proofs::a"]);
  assert.deepEqual(lines(baseline(dir, "compare", record)), [`CHANGED ${proofs}`, "  not compiled harness a", "SUMMARY 0 unchanged, 1 changed"]);
});

test("a harness file that a symlink takes out of its Cargo package is checked against what Kani compiles there", () => {
  // The symlink is the file itself, or the folder around it.
  for (const [link, target, file] of [["src/proofs.rs", "proofs.rs", "src/proofs.rs"], ["src/checks", ".", "src/checks/proofs.rs"]]) {
    const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "mod proofs;\n" });
    const shared = realpathSync(fixture());
    writeFileSync(join(shared, "proofs.rs"), harness);
    symlinkSync(join(shared, target), join(dir, link));
    const [record, proofs] = [join(dir, "record.json"), join(dir, file)];
    compiles(dir, file, ["proofs::a"]);
    const recorded = baseline(dir, "record", record, proofs);
    assert.equal(recorded.status, 0, recorded.stdout + recorded.stderr);
    assert.deepEqual(JSON.parse(readFileSync(record, "utf8")).models[proofs]?.compiled, ["harness a"], recorded.stdout);
    assertUnchanged(compared({ dir, record, rust: proofs }), "rust");
    compiles(dir, file, []);
    assert.deepEqual(lines(baseline(dir, "compare", record)), [`CHANGED ${proofs}`, "  not compiled harness a", "SUMMARY 0 unchanged, 1 changed"]);
  }
});

test("a path that goes up from a symlinked folder is recorded as the file it opens", () => {
  const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "mod proofs;\n", "src/proofs.rs": harness });
  const outside = realpathSync(fixture());
  mkdirSync(join(outside, "checks"));
  writeFileSync(join(outside, "proofs.rs"), harness);
  symlinkSync(join(outside, "checks"), join(dir, "src/checks"));
  const recorded = baseline(dir, "record", join(dir, "record.json"), `${dir}/src/checks/../proofs.rs`);
  assert.equal(recorded.status, 0, recorded.stdout + recorded.stderr);
  assert.deepEqual(Object.keys(JSON.parse(readFileSync(join(dir, "record.json"), "utf8")).models), [join(outside, "proofs.rs")]);
});

test("a move by a path through a symlink finds the entry of the file that it leads to", () => {
  const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "" });
  const shared = realpathSync(fixture());
  writeFileSync(join(shared, "proofs.rs"), harness);
  symlinkSync(shared, join(dir, "src/checks"));
  const record = join(dir, "record.json");
  assert.equal(baseline(dir, "record", record, join(shared, "proofs.rs")).status, 0);
  renameSync(join(shared, "proofs.rs"), join(shared, "moved.rs"));
  const move = baseline(dir, "move", record, join(dir, "src/checks/proofs.rs"), join(dir, "src/checks/moved.rs"));
  assert.deepEqual(lines(move), [`MOVED ${join(shared, "proofs.rs")} -> ${join(dir, "src/checks/moved.rs")}`]);
});

test("a file from which Kani compiles none of its harnesses is recorded as not checked against Kani", () => {
  // No target loads the file, as with a missing mod declaration or a workspace root package that does not load it.
  const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "", "src/proofs.rs": harness });
  const [record, proofs] = ["record.json", "src/proofs.rs"].map((name) => join(dir, name));
  compiles(dir, "src/proofs.rs", []);
  const recorded = baseline(dir, "record", record, proofs);
  assert.equal(recorded.status, 0, recorded.stdout);
  assert.deepEqual(lines(recorded).slice(1), [`  not checked against Kani: Kani compiles none of this file's harnesses in ${dir}`]);
  assert.equal(JSON.parse(readFileSync(record, "utf8")).models[proofs].compiled, undefined);
  const notChecked = "  not checked against Kani at record, so compare cannot tell a harness that stopped compiling from one that never compiled";
  const compared = baseline(dir, "compare", record);
  assert.equal(compared.status, 0, compared.stdout);
  assert.deepEqual(lines(compared), [`NOT CHECKED ${proofs}`, notChecked, "  not compiled now harness a", "SUMMARY 0 unchanged, 0 changed, 1 not checked"]);
  compiles(dir, "src/proofs.rs", ["proofs::a"]);
  assert.deepEqual(lines(baseline(dir, "compare", record)), [`NOT CHECKED ${proofs}`, notChecked, "SUMMARY 0 unchanged, 0 changed, 1 not checked"]);
});

test("Kani's start line of a harness counts lines as rustc does, and a line that holds two matching harnesses is refused", () => {
  // rustc ends a line only at \n, so a lone \r in a comment does not move the harness.
  const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "mod proofs;\n", "src/proofs.rs": "// a\rb\rc\n#[kani::proof]\nfn a() {}\n" });
  const [record, proofs] = ["record.json", "src/proofs.rs"].map((name) => join(dir, name));
  compiles(dir, "src/proofs.rs", ["proofs::a"]);
  assert.equal(baseline(dir, "record", record, proofs).status, 0);
  assert.deepEqual(JSON.parse(readFileSync(record, "utf8")).models[proofs].compiled, ["harness a"]);
  // Kani names one line for both harnesses, and inner::check's name also ends with check's.
  writeFileSync(proofs, "#[kani::proof] fn check() {} #[cfg(kani)] mod inner { #[kani::proof] fn check() {} }\n");
  compiles(dir, "src/proofs.rs", ["proofs::check", "proofs::inner::check"]);
  const refused = baseline(dir, "record", join(dir, "other.json"), proofs);
  assert.equal(refused.status, 1);
  assert.equal(refused.stdout, `FAIL baseline: ${proofs}: Kani compiles proofs::inner::check from line 1 of this file, where more than one harness that the record reads matches that name; put each harness on lines of its own\n`);
});

test("a copy that Kani compiles under another name is changed, while a record without Kani's names counts copies alone", () => {
  const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "mod proofs;\n", "src/main.rs": "mod proofs;\nfn main() {}\n", "src/proofs.rs": harness });
  const [record, proofs] = ["record.json", "src/proofs.rs"].map((name) => join(dir, name));
  compiles(dir, "src/proofs.rs", ["proofs::a", "proofs::a"]);
  assert.equal(baseline(dir, "record", record, proofs).status, 0);
  assert.deepEqual(JSON.parse(readFileSync(record, "utf8")).models[proofs].copies, { "harness a": ["proofs::a", "proofs::a"] });
  // The binary's mod proofs; goes and the library loads the file a second time, as again.
  compiles(dir, "src/proofs.rs", ["proofs::a", "again::a"]);
  const swapped = baseline(dir, "compare", record);
  assert.equal(swapped.status, 1);
  assert.deepEqual(lines(swapped), [`CHANGED ${proofs}`, "  compiled harness a as again::a instead of proofs::a", "SUMMARY 0 unchanged, 1 changed"]);
  compiles(dir, "src/proofs.rs", ["again::a"]);
  assert.deepEqual(lines(baseline(dir, "compare", record)), [`CHANGED ${proofs}`, "  compiled harness a as again::a instead of proofs::a, proofs::a", "  not compiled harness a", "SUMMARY 0 unchanged, 1 changed"]);
  // Kani's names do not say which new copy replaced which old one, so the line names every one of each.
  compiles(dir, "src/proofs.rs", ["c5::a", "z9::a"]);
  assert.deepEqual(lines(baseline(dir, "compare", record)), [`CHANGED ${proofs}`, "  compiled harness a as c5::a, z9::a instead of proofs::a, proofs::a", "SUMMARY 0 unchanged, 1 changed"]);
  // A record whose copies disagree with its compiled list, as only a hand edit writes, is malformed.
  const disagreeing = JSON.parse(readFileSync(record, "utf8"));
  disagreeing.models[proofs].copies = { "harness a": ["proofs::a"] };
  writeFileSync(record, JSON.stringify(disagreeing));
  const malformed = baseline(dir, "compare", record);
  assert.equal(malformed.status, 1);
  assert.equal(malformed.stdout, `FAIL baseline: ${record}: malformed entry for ${proofs}\n`);
  disagreeing.models[proofs].copies = { "harness a": ["proofs::a", "proofs::a"] };
  const saved = JSON.stringify(disagreeing);
  // Discarding the names by hand must not keep the digest of the stronger record.
  delete disagreeing.models[proofs].copies;
  writeFileSync(record, JSON.stringify(disagreeing));
  const stripped = baseline(dir, "compare", record);
  assert.equal(stripped.status, 1);
  assert.match(stripped.stdout, /digest mismatch/);

  // An approved move counts the copies under its new digest until the names are recorded again.
  writeFileSync(record, saved);
  const moved = join(dir, "src/checks.rs");
  copyFileSync(proofs, moved);
  rmSync(proofs);
  assert.equal(baseline(dir, "move", record, proofs, moved).status, 0);
  const entry = JSON.parse(readFileSync(record, "utf8")).models[moved];
  assert.notEqual(entry.digest, disagreeing.models[proofs].digest);
  assert.deepEqual(entry.compiled, disagreeing.models[proofs].compiled);
  assert.equal(entry.copies, undefined);
  compiles(dir, "src/checks.rs", ["proofs::a", "again::a"]);
  assert.deepEqual(lines(baseline(dir, "compare", record)), [`UNCHANGED ${moved}`, "SUMMARY 1 unchanged, 0 changed"]);
  assert.equal(baseline(dir, "record", record, moved).status, 0);
  const repinned = JSON.parse(readFileSync(record, "utf8")).models[moved];
  assert.notEqual(repinned.digest, entry.digest);
  assert.deepEqual(repinned.copies, { "harness a": ["again::a", "proofs::a"] });
});

test("the Kani digest canonicalizes inventory ordering and rejects a changed module path", () => {
  const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": "mod proofs;\n", "src/proofs.rs": harness + harness.replace("fn a", "fn b") });
  const [record, proofs] = ["record.json", "src/proofs.rs"].map((name) => join(dir, name));
  compiles(dir, "src/proofs.rs", ["proofs::a", "proofs::b", "again::a"]);
  const recorded = baseline(dir, "record", record, proofs);
  assert.equal(recorded.status, 0, recorded.stdout);
  const data = JSON.parse(readFileSync(record, "utf8"));
  const entry = data.models[proofs];
  entry.compiled.reverse();
  entry.copies = Object.fromEntries(Object.entries(entry.copies).reverse().map(([item, names]) => [item, names.reverse()]));
  entry.surface = Object.fromEntries(Object.entries(entry.surface).reverse());
  writeFileSync(record, JSON.stringify(data));
  assertUnchanged(compared({ dir, record, rust: proofs }), "rust");
  compiles(dir, "src/proofs.rs", ["again::a", "proofs::b", "proofs::a"]);
  assert.deepEqual(lines(baseline(dir, "record", record, proofs)), lines(recorded));

  entry.copies["harness a"][0] = "replacement::a";
  const tampered = JSON.stringify(data);
  writeFileSync(record, tampered);
  const moved = join(dir, "src/moved.rs");
  for (const args of [["compare", record], ["record", record, proofs], ["move", record, proofs, moved]]) {
    const result = baseline(dir, ...args);
    assert.equal(result.status, 1, result.stdout);
    assert.match(result.stdout, /digest mismatch/);
    assert.equal(readFileSync(record, "utf8"), tampered);
  }
});

test("each harness that Kani compiles from a recorded file must be one that the record reads, and each copy must keep compiling", () => {
  const files = { "Cargo.toml": '[package]\nname = "p"\nversion = "0.1.0"\n', "src/lib.rs": '#[path = "proofs.rs"] mod readable;\n', "src/proofs.rs": "#[kani::proof]\nfn a() {}\n" };
  const compiledCrate = (compiled) => {
    const dir = realpathSync(fixture());
    for (const [name, text] of Object.entries(files)) {
      mkdirSync(join(dir, name, ".."), { recursive: true });
      writeFileSync(join(dir, name), text);
    }
    compiles(dir, "src/proofs.rs", compiled);
    return { dir, record: join(dir, "record.json"), proofs: join(dir, "src/proofs.rs") };
  };
  // A macro such as builders::declare!(proofs) compiles the file a second time, as proofs, so the record holds two
  // copies of its harness, and losing one is changed.
  const twice = compiledCrate(["readable::a", "proofs::a"]);
  assert.equal(baseline(twice.dir, "record", twice.record, twice.proofs).status, 0);
  assert.deepEqual(JSON.parse(readFileSync(twice.record, "utf8")).models[twice.proofs].compiled, ["harness a", "harness a"]);
  compiles(twice.dir, "src/proofs.rs", ["readable::a"]);
  assert.deepEqual(lines(baseline(twice.dir, "compare", twice.record)), [`CHANGED ${twice.proofs}`, "  not compiled harness a", "SUMMARY 0 unchanged, 1 changed"]);

  // Kani compiles a harness on a line where the record reads none of that name, such as one that a macro builds.
  const stray = "Kani compiles readable::b from line 1 of this file, where the record reads no harness of that name; put #[kani::proof] on a free function outside macro definitions";
  const unread = compiledCrate(["readable::a", "readable::b"]);
  const refused = baseline(unread.dir, "record", unread.record, unread.proofs);
  assert.equal(refused.status, 1);
  assert.equal(refused.stdout, `FAIL baseline: ${unread.proofs}: ${stray}\n`);

  const readable = compiledCrate(["readable::a"]);
  assert.deepEqual(lines(baseline(readable.dir, "record", readable.record, readable.proofs)).slice(1), []);
  assert.deepEqual(JSON.parse(readFileSync(readable.record, "utf8")).models[readable.proofs].compiled, ["harness a"]);
  assert.deepEqual(lines(baseline(readable.dir, "compare", readable.record)), [`UNCHANGED ${readable.proofs}`, "SUMMARY 1 unchanged, 0 changed"]);
  // Another copy adds a check, so it prints nothing.
  compiles(readable.dir, "src/proofs.rs", ["readable::a", "proofs::a"]);
  assertUnchanged(compared({ dir: readable.dir, record: readable.record, rust: readable.proofs }), "rust");
  compiles(readable.dir, "src/proofs.rs", ["readable::a", "readable::b"]);
  const added = lines(baseline(readable.dir, "compare", readable.record));
  assert.equal(added[0], `CHANGED ${readable.proofs}`);
  assert.ok(added[1].startsWith(`  FAIL ${stray}`), added[1]);
  // A cfg that the text does not show, such as a default feature removed from Cargo.toml, switches the harness off.
  compiles(readable.dir, "src/proofs.rs", []);
  assert.deepEqual(lines(baseline(readable.dir, "compare", readable.record)), [`CHANGED ${readable.proofs}`, "  not compiled harness a", "SUMMARY 0 unchanged, 1 changed"]);
  // A file checked against Kani at record needs Kani at compare.
  rmSync(join(readable.dir, "kani"), { recursive: true });
  const noKani = baseline(readable.dir, "compare", readable.record);
  assert.equal(noKani.status, 1);
  assert.equal(lines(noKani)[0], `CHANGED ${readable.proofs}`);
  assert.match(lines(noKani)[1], /^ {2}FAIL cannot ask Kani which harnesses it compiles in .*UNAVAILABLE Kani/);
  rmSync(join(readable.dir, "Cargo.toml"));
  assert.deepEqual(lines(baseline(readable.dir, "compare", readable.record)), [`CHANGED ${readable.proofs}`, "  not compiled harness a", "SUMMARY 0 unchanged, 1 changed"]);

  // Without Kani a harness file is recorded from its text alone. While its text parts are unchanged, compare prints
  // NOT CHECKED for it, since it cannot tell a harness that stopped compiling from one that never compiled.
  const missing = compiledCrate([]);
  rmSync(join(missing.dir, "kani"), { recursive: true });
  const unchecked = lines(baseline(missing.dir, "record", missing.record, missing.proofs));
  assert.equal(unchecked.length, 2);
  assert.match(unchecked[1], new RegExp(`^ {2}not checked against Kani: cannot ask Kani which harnesses it compiles in ${missing.dir}: UNAVAILABLE Kani`));
  const uncheckedEntry = JSON.parse(readFileSync(missing.record, "utf8")).models[missing.proofs];
  assert.equal(uncheckedEntry.compiled, undefined);
  assert.equal(uncheckedEntry.unchecked, true);
  const notChecked = "  not checked against Kani at record, so compare cannot tell a harness that stopped compiling from one that never compiled";
  const withoutKani = baseline(missing.dir, "compare", missing.record);
  assert.equal(withoutKani.status, 0, withoutKani.stdout);
  assert.deepEqual(lines(withoutKani).slice(0, 2), [`NOT CHECKED ${missing.proofs}`, notChecked]);
  assert.match(lines(withoutKani)[2], /^ {2}cannot ask Kani which harnesses it compiles in .*UNAVAILABLE Kani/);
  assert.equal(lines(withoutKani).at(-1), "SUMMARY 0 unchanged, 0 changed, 1 not checked");
  const manifest = join(missing.dir, "Cargo.toml");
  rmSync(manifest);
  assert.deepEqual(lines(baseline(missing.dir, "compare", missing.record)), [`NOT CHECKED ${missing.proofs}`, notChecked,
    "SUMMARY 0 unchanged, 0 changed, 1 not checked"]);
  const outside = join(missing.dir, "outside.rs"), outsideRecord = join(missing.dir, "outside.json");
  copyFileSync(missing.proofs, outside);
  assert.equal(baseline(missing.dir, "record", outsideRecord, outside).status, 0);
  const textOnly = JSON.parse(readFileSync(outsideRecord, "utf8")).models[outside];
  assert.deepEqual(textOnly.surface, uncheckedEntry.surface);
  assert.notEqual(textOnly.digest, uncheckedEntry.digest);
  assertUnchanged(compared({ dir: missing.dir, record: outsideRecord, rust: outside }), "rust");
  writeFileSync(manifest, files["Cargo.toml"]);
  compiles(missing.dir, "src/proofs.rs", ["readable::a"]);
  assert.deepEqual(lines(baseline(missing.dir, "compare", missing.record)), [`NOT CHECKED ${missing.proofs}`, notChecked, "SUMMARY 0 unchanged, 0 changed, 1 not checked"]);
  // A recorded harness that Kani no longer compiles, such as after a default feature is dropped, is named.
  compiles(missing.dir, "src/proofs.rs", []);
  const switchedOff = baseline(missing.dir, "compare", missing.record);
  assert.equal(switchedOff.status, 0, switchedOff.stdout);
  assert.deepEqual(lines(switchedOff), [`NOT CHECKED ${missing.proofs}`, notChecked, "  not compiled now harness a", "SUMMARY 0 unchanged, 0 changed, 1 not checked"]);
  // A removed harness is a change of its own and is not named again.
  writeFileSync(missing.proofs, "fn a() {}\n");
  assert.deepEqual(lines(baseline(missing.dir, "compare", missing.record)), [`CHANGED ${missing.proofs}`, "  removed harness a", "  removed module crate", notChecked, "SUMMARY 0 unchanged, 1 changed"]);
  writeFileSync(missing.proofs, files["src/proofs.rs"]);
  compiles(missing.dir, "src/proofs.rs", ["readable::a"]);
  // A changed text part, or a harness that Kani compiles where the record reads none, is still CHANGED.
  writeFileSync(missing.proofs, "#[kani::proof]\nfn a() { kani::assume(true); }\n");
  assert.deepEqual(lines(baseline(missing.dir, "compare", missing.record)), [`CHANGED ${missing.proofs}`, "  changed module crate", "    --- recorded", "    +++ now", "    @@ -1,2 +1,2 @@", "     #[kani::proof]", "    -fn a() {}", "    +fn a() { kani::assume(true); }", notChecked, "SUMMARY 0 unchanged, 1 changed"]);
  writeFileSync(missing.proofs, files["src/proofs.rs"]);
  compiles(missing.dir, "src/proofs.rs", ["readable::a", "readable::b"]);
  const strayNow = baseline(missing.dir, "compare", missing.record);
  assert.equal(strayNow.status, 1);
  assert.equal(lines(strayNow)[0], `CHANGED ${missing.proofs}`);
  assert.ok(lines(strayNow)[1].startsWith(`  FAIL ${stray}`), strayNow.stdout);
  // move onto a file that was checked against Kani keeps the merged entry unchecked, with that file's harnesses.
  const other = join(missing.dir, "src/other.rs");
  writeFileSync(other, "#[kani::proof]\nfn b() {}\n");
  writeFileSync(join(missing.dir, "src/lib.rs"), '#[path = "proofs.rs"] mod readable;\nmod other;\n');
  compiles(missing.dir, "src/other.rs", ["other::b"]);
  assert.equal(baseline(missing.dir, "record", missing.record, other).status, 0);
  assert.deepEqual(JSON.parse(readFileSync(missing.record, "utf8")).models[other].compiled, ["harness b"]);
  // A NOT CHECKED file does not hide a CHANGED one, and the summary counts each.
  assert.equal(lines(baseline(missing.dir, "compare", missing.record)).at(-1), "SUMMARY 1 unchanged, 0 changed, 1 not checked");
  writeFileSync(other, "fn b() {}\n");
  const both = baseline(missing.dir, "compare", missing.record);
  assert.equal(both.status, 1);
  assert.equal(lines(both).at(-1), "SUMMARY 0 unchanged, 1 changed, 1 not checked");
  writeFileSync(other, "#[kani::proof]\nfn b() {}\n#[kani::proof]\nfn a() {}\n");
  rmSync(missing.proofs);
  writeFileSync(join(missing.dir, "src/lib.rs"), "mod other;\n");
  assert.equal(baseline(missing.dir, "move", missing.record, missing.proofs, other).status, 0);
  const movedRecord = readFileSync(missing.record, "utf8");
  const merged = JSON.parse(movedRecord).models[other];
  assert.deepEqual([merged.compiled, merged.partial], [["harness b"], true]);
  rewriteStatements(missing.record, (record) => { delete record.models[other].partial; });
  const fullClaim = baseline(missing.dir, "compare", missing.record);
  assert.equal(fullClaim.status, 1, fullClaim.stdout);
  assert.match(fullClaim.stdout, /digest mismatch/);
  writeFileSync(missing.record, movedRecord);
  compiles(missing.dir, "src/other.rs", ["other::a", "other::b"]);
  assert.deepEqual(lines(baseline(missing.dir, "compare", missing.record)), [`NOT CHECKED ${other}`, notChecked, "SUMMARY 0 unchanged, 0 changed, 1 not checked"]);
  compiles(missing.dir, "src/other.rs", ["other::a"]);
  assert.deepEqual(lines(baseline(missing.dir, "compare", missing.record)), [`CHANGED ${other}`, "  not compiled harness b", notChecked, "SUMMARY 0 unchanged, 1 changed"]);
  rmSync(join(missing.dir, "kani"), { recursive: true });
  assert.match(lines(baseline(missing.dir, "compare", missing.record))[1], /^ {2}FAIL cannot ask Kani which harnesses it compiles in .*UNAVAILABLE Kani/);

  // A harness behind a feature that is not a default never compiles, so an unchecked file that holds one is named
  // under NOT CHECKED on every run and compare still exits 0.
  const gated = compiledCrate([]);
  rmSync(join(gated.dir, "kani"), { recursive: true });
  writeFileSync(gated.proofs, '#[kani::proof]\nfn quick() {}\n#[cfg(feature = "slow")]\n#[kani::proof]\nfn big() {}\n');
  assert.equal(baseline(gated.dir, "record", gated.record, gated.proofs).status, 0);
  compiles(gated.dir, "src/proofs.rs", ["readable::quick"]);
  for (const run of [1, 2]) {
    const result = baseline(gated.dir, "compare", gated.record);
    assert.equal(result.status, 0, `run ${run}: ${result.stdout}`);
    assert.deepEqual(lines(result), [`NOT CHECKED ${gated.proofs}`, notChecked, "  not compiled now harness big", "SUMMARY 0 unchanged, 0 changed, 1 not checked"]);
  }

  // A closure or a const _ block adds an anonymous segment to Kani's name.
  const closure = compiledCrate(["readable::f::{closure#0}::g", "readable::f::_::h"]);
  writeFileSync(closure.proofs, "fn f() {\n    let _c = || {\n        #[kani::proof]\n        fn g() {}\n    };\n    const _: () = {\n        #[kani::proof]\n        fn h() {}\n    };\n}\n");
  assert.equal(baseline(closure.dir, "record", closure.record, closure.proofs).status, 0);
  const anonymous = JSON.parse(readFileSync(closure.record, "utf8")).models[closure.proofs];
  assert.deepEqual([anonymous.compiled, anonymous.copies], [["harness f::g", "harness f::h"], { "harness f::g": ["readable::f::g"], "harness f::h": ["readable::f::h"] }]);
  // A closure added before g renumbers it, which changes no copy.
  compiles(closure.dir, "src/proofs.rs", ["readable::f::{closure#1}::g", "readable::f::_::h"]);
  assert.deepEqual(lines(baseline(closure.dir, "compare", closure.record)), [`UNCHANGED ${closure.proofs}`, "SUMMARY 1 unchanged, 0 changed"]);

  // move carries the compiled harnesses to the new file, renamed with --module, so compare still reports one switched off.
  const moved = compiledCrate(["readable::a"]);
  assert.equal(baseline(moved.dir, "record", moved.record, moved.proofs).status, 0);
  const checks = join(moved.dir, "src/checks.rs");
  writeFileSync(checks, "mod inner {\n    #[kani::proof]\n    fn a() {}\n}\n");
  writeFileSync(join(moved.dir, "src/lib.rs"), '#[path = "checks.rs"] mod readable;\n');
  assert.equal(baseline(moved.dir, "move", moved.record, moved.proofs, checks, "--module", "crate", "inner").status, 0);
  assert.deepEqual(JSON.parse(readFileSync(moved.record, "utf8")).models[checks].compiled, ["harness inner::a"]);
  compiles(moved.dir, "src/checks.rs", []);
  assert.deepEqual(lines(baseline(moved.dir, "compare", moved.record)), [`CHANGED ${checks}`, "  changed module inner", "    --- recorded", "    +++ now", "    @@ -1,2 +1,4 @@", "    +{", "     #[kani::proof]", "     fn a() {}", "    +}", "  not compiled harness inner::a", "SUMMARY 0 unchanged, 1 changed"]);
  // move renames each copy of a harness that Kani compiles twice.
  const copies = compiledCrate(["readable::a", "proofs::a"]);
  assert.equal(baseline(copies.dir, "record", copies.record, copies.proofs).status, 0);
  assert.deepEqual(JSON.parse(readFileSync(copies.record, "utf8")).models[copies.proofs].copies, { "harness a": ["proofs::a", "readable::a"] });
  const copied = join(copies.dir, "src/checks.rs");
  writeFileSync(copied, "mod inner {\n    #[kani::proof]\n    fn a() {}\n}\n");
  assert.equal(baseline(copies.dir, "move", copies.record, copies.proofs, copied, "--module", "crate", "inner").status, 0);
  // A move changes the module path that Kani names each copy by, so the moved entry counts copies alone.
  const movedCopies = JSON.parse(readFileSync(copies.record, "utf8")).models[copied];
  assert.deepEqual([movedCopies.compiled, movedCopies.copies], [["harness inner::a", "harness inner::a"], undefined]);
  compiles(copies.dir, "src/checks.rs", ["readable::inner::a"]);
  assert.ok(lines(baseline(copies.dir, "compare", copies.record)).includes("  not compiled harness inner::a"));
});

test("only a cfg_attr whose own attribute list applies cfg guards a Kani harness, while an edit to a recorded module's attributes is changed", () => {
  const docs = ({ rust: path }) => writeFileSync(path, '#[cfg_attr(docsrs, doc(cfg(feature = "x")))]\nmod proofs {\n    #[kani::proof]\n    fn a() { kani::cover!(true); }\n}\n');
  assertChanged(recordedThenEdited(docs, "rust", rust('feature = "x"', 'feature = "y"')), "rust", "changed module proofs", '-#[cfg_attr(docsrs, doc(cfg(feature = "x")))]', '+#[cfg_attr(docsrs, doc(cfg(feature = "y")))]');
  const guards = (attributes) => {
    const files = models();
    writeFileSync(files.rust, `${attributes}\n#[kani::proof]\nfn a() {}\n`);
    assert.equal(baseline(files.dir, "record", files.record, files.rust).status, 0);
    return JSON.parse(readFileSync(files.record, "utf8")).models[files.rust].surface["harness a"];
  };
  assert.equal(guards('#[cfg_attr(docsrs, doc(cfg(feature = "x")))]'), "");
  assert.equal(guards('#[cfg_attr(feature = "a,cfg(b)", doc(hidden))]'), "");
  assert.equal(guards("#[my(#[cfg(z)] q)]"), "");
  assert.equal(guards("#![my(#[cfg(z)] q)]"), "");
  assert.equal(guards("#[cfg_attr(a, doc(hidden), cfg(b))]"), "cfg_attr(a, doc(hidden), cfg(b))");
  assert.equal(guards("#[cfg_attr(a, cfg_attr(b, cfg(c)))]"), "cfg_attr(a, cfg_attr(b, cfg(c)))");
  assert.equal(guards("#[cfg_attr(a, cfg_attr(b, doc(cfg(c))))]"), "");
});

test("moving a Kani assumption from a helper into a harness is changed as module text", () => {
  const outcome = recordedThenEdited(null, "rust", ({ rust: path }) => {
    edit(path, "        kani::assume(window > 0 && window <= 2);\n", "");
    edit(path, "        let (window, state) = inputs();", "        let (window, state) = inputs();\n        kani::assume(window > 0 && window <= 2);");
  });
  assertChanged(outcome, "rust", "changed module proofs", "-kani::assume(window > 0 && window <= 2);", "+kani::assume(window > 0 && window <= 2);");
});

test("an assume that moves between harnesses in equally named nested modules changes both modules", () => {
  const setup = ({ rust: path }) => writeFileSync(path, [
    "mod outer { mod a { #[kani::proof] fn same() { kani::assume(true); } }",
    "mod b { #[kani::proof] fn same() {} } }", "",
  ].join("\n"));
  const outcome = recordedThenEdited(setup, "rust", ({ rust: path }) => {
    edit(path, "fn same() { kani::assume(true); }", "fn same() {}");
    edit(path, "mod b { #[kani::proof] fn same() {}", "mod b { #[kani::proof] fn same() { kani::assume(true); }");
  });
  assertChanged(outcome, "rust", "changed module outer::a", "changed module outer::b", "-{ #[kani::proof] fn same() { kani::assume(true); } }", "+{ #[kani::proof] fn same() { kani::assume(true); } }");
});

test("moving a Kani cover or stub between functions outside a harness module is unchanged", () => {
  for (const [first, second] of [
    ["fn a() { kani::cover!(true); } fn b() {}", "fn a() {} fn b() { kani::cover!(true); }"],
    ["#[kani::stub(real, fake)] fn a() {} fn b() {}", "fn a() {} #[kani::stub(real, fake)] fn b() {}"],
  ]) {
    const setup = ({ rust: path }) => writeFileSync(path, first);
    assertUnchanged(recordedThenEdited(setup, "rust", ({ rust: path }) => writeFileSync(path, second)), "rust");
  }
});

test("reordering functions with identical Kani assumptions is unchanged, and dropping one of them is changed", () => {
  const a = "fn a() { kani::assume(true); kani::assume(true); }";
  const b = "fn b() { kani::assume(true); }";
  const setup = ({ rust: path }) => writeFileSync(path, `${a}\n${b}\n`);
  assertUnchanged(recordedThenEdited(setup, "rust", ({ rust: path }) => writeFileSync(path, `${b}\n${a}\n`)), "rust");
  const removed = recordedThenEdited(setup, "rust", ({ rust: path }) => edit(path, a, "fn a() { kani::assume(true); }"));
  assertChanged(removed, "rust", "removed assume true #3");
});

test("moving an assume between conditional definitions with the same name is unchanged", () => {
  const setup = ({ rust: path }) => writeFileSync(path, "#[cfg(a)] fn same() { kani::assume(true); } #[cfg(b)] fn same() {}");
  const outcome = recordedThenEdited(setup, "rust", ({ rust: path }) => {
    edit(path, "{ kani::assume(true); }", "{}");
    edit(path, "#[cfg(b)] fn same() {}", "#[cfg(b)] fn same() { kani::assume(true); }");
  });
  assertUnchanged(outcome, "rust");
});

test("moving a duplicate assume between conditional definitions with the same name is unchanged", () => {
  const setup = ({ rust: path }) => writeFileSync(path,
    "#[cfg(a)] fn same() { kani::assume(true); kani::assume(true); } #[cfg(b)] fn same() { kani::assume(true); }");
  const outcome = recordedThenEdited(setup, "rust", ({ rust: path }) => writeFileSync(path,
    "#[cfg(a)] fn same() { kani::assume(true); } #[cfg(b)] fn same() { kani::assume(true); kani::assume(true); }"));
  assertUnchanged(outcome, "rust");
});

test("an edited assume in a generic free function outside a harness module is removed and added", () => {
  const setup = ({ rust: path }) => writeFileSync(path, "mod m { pub unsafe fn r#type<'a, const N: usize>(x: &'a [u8; N]) { if N > 0 { kani::assume(x[0] > 0); } } }");
  const outcome = recordedThenEdited(setup, "rust", ({ rust: path }) => edit(path, "x[0] > 0", "x[0] > 1"));
  assertChanged(outcome, "rust", "removed assume x[0] > 0", "added assume x[0] > 1");
});

test("a Kani proof, should_panic or unwind attribute in an unsupported Rust owner fails instead of being recorded without context", () => {
  for (const source of [
    "impl State { #[kani::proof] fn helper() {} }",
    "impl State { #[kani::should_panic] fn helper() {} }",
    "impl State { #[kani::unwind(2)] fn helper() {} }",
    "macro_rules! body { () => { #[kani::proof] fn helper() {} } }",
    "fn helper() { wrapper! { #[kani::proof] fn inner() {} } }",
  ]) {
    const files = models();
    writeFileSync(files.rust, source);
    const result = baseline(files.dir, "record", files.record, files.rust);
    assert.equal(result.status, 1, source);
    assert.ok(result.stdout.includes("cannot identify a function owner"), result.stdout);
  }
});

test("a Kani assume or stub in a method, trait, macro or outside any function is recorded as an item", () => {
  for (const [source, item] of [
    ["trait T { #[kani::stub(real, fake)] fn helper() {} }", "stub real, fake"],
    ["trait T { fn helper() { kani::assume(true); } }", "assume true"],
    ["mod m { impl<T: Copy> From<T> for S { fn from(t: T) -> Self { kani::assume(true); S } } }", "assume true"],
    ["impl State { fn helper() { kani::assume(true); } }", "assume true"],
    ["macro_rules! body { () => { kani::assume(true); } }", "assume true"],
    ["fn helper() { wrapper! { kani::assume(true); } }", "assume true"],
    ["fn helper() { wrapper!(kani::assume(true)); }", "assume true"],
    ["fn helper() { impl State { fn local() { kani::assume(true); } } }", "assume true"],
    ["kani::assume(true);", "assume true"],
  ]) {
    const files = models();
    writeFileSync(files.rust, source);
    assert.equal(baseline(files.dir, "record", files.record, files.rust).status, 0, source);
    assert.deepEqual(JSON.parse(readFileSync(files.record, "utf8")).models[files.rust].surface, { [item]: "" }, source);
  }
});

const multiline = rust("kani::assume(window > 0 && window <= 2);", "kani::assume(\n            window > 0\n            && window <= 2,\n        );");

test("an edit to one line of a multi-line Kani assume is changed", () => {
  const outcome = recordedThenEdited(multiline, "rust", rust("&& window <= 2,", "&& window <= 3,"));
  assertChanged(outcome, "rust", "changed module proofs", "-&& window <= 2,", "+&& window <= 3,");
});

test("a reformatted Kani assume is unchanged", () => {
  assertUnchanged(recordedThenEdited(multiline, "rust", rust("window > 0\n            && window <= 2,", "window > 0 && window <= 2,")), "rust");
});

test("whitespace inside Rust string literals is part of a Kani assumption", () => {
  for (const literal of ['"a b"', 'b"a b"', 'r##"a b"##', 'br#"a b"#', String.raw`r#"a \" b"#`, 'cr#"a " b " c"#']) {
    const value = literal.startsWith("cr") ? `${literal}.to_bytes()` : literal;
    const assumption = `kani::assume(${value}.len() == usize::from(window));`;
    const setup = rust("kani::assume(window > 0 && window <= 2);", assumption);
    assertChanged(recordedThenEdited(setup, "rust", rust(literal, literal.replace(" b", "  b"))), "rust", "changed module proofs", `-kani::assume(${value}.len() == usize::from(window));`);
    assertUnchanged(recordedThenEdited(setup, "rust", rust(assumption, `kani::assume(\n    ${value}.len() == usize::from(window)\n);`)), "rust");
  }
});

test("a removed Kani cover is changed, and so is an added literal cover in a harness module", () => {
  const cover = 'kani::cover!(!enabled && after.is_none(), "consume refuses an empty queue");';
  assertChanged(recordedThenEdited(null, "rust", rust(`        ${cover}\n`, "")), "rust", "changed module proofs", `-${cover}`);
  const check = '        assert!(after.is_some() == enabled, "consume enabledness");';
  assertChanged(recordedThenEdited(null, "rust", rust(check, `        kani::cover!(true, "three");\n${check}`)), "rust", "changed module proofs", '+kani::cover!(true, "three");');
});

test("an added Kani cover in a harness module is changed, whether its condition can run code or compares primitive literals", () => {
  const before = '        assert!(after.is_some() == enabled, "claim enabledness");';
  const added = (cover) => rust(before, `        ${cover}\n${before}`);
  // A bug that shows only when the window is 2, which the first cover hides by returning before the assertion.
  const bug = rust("    if state.next < state.consumed + window {", "    if state.next < state.consumed + window || window == 2 {");
  const covers = [
    "kani::cover!(if window > 1 { return } else { true });",
    "kani::cover!(window == 1 || return);",
    "kani::cover!(true && return);",
    "kani::cover!(claim(window, state).is_some());",
    "kani::cover!([window][0] == 1);",
  ];
  for (const cover of covers) {
    const outcome = recordedThenEdited(null, "rust", (files) => {
      bug(files);
      added(cover)(files);
    });
    assertChanged(outcome, "rust", "changed module proofs", "kani::cover!(");
  }
  assertChanged(recordedThenEdited(null, "rust", added('kani::cover!(2u16 < 3u16, "full (window) { return }");')), "rust", "changed module proofs", '+kani::cover!(2u16 < 3u16, "full (window) { return }");');
});

test("a cover added to a Kani harness at the file root is changed, whatever its comparison", () => {
  const source = `use std::cell::Cell;
struct Gate(Cell<bool>);
impl PartialEq for Gate {
    fn eq(&self, _: &Self) -> bool { self.0.set(true); true }
}
#[kani::proof]
fn valid() {
    let gate = Gate(Cell::new(false));
    let open = true;
    assert!(gate.0.get() == open);
}
`;
  const setup = ({ rust: path }) => writeFileSync(path, source);
  assertChanged(recordedThenEdited(setup, "rust",
    rust("    assert!", "    kani::cover!(gate == gate);\n    assert!")), "rust", "changed module crate", "+kani::cover!(gate == gate);");
  for (const condition of ['"left" == "right"', 'b"left" == b"right"', 'r#"left"# == "right"', "open", "open || false", "1u8 < 3u8", "'a' != 'z'", "b'x' != b'y'"]) {
    assertChanged(recordedThenEdited(setup, "rust",
      rust("    assert!", `    kani::cover!(${condition});\n    assert!`)), "rust", "changed module crate", `+kani::cover!(${condition});`);
  }
});

test("a removed Kani harness is changed", () => {
  const remove = rust("    #[kani::proof]\n    #[kani::unwind(2)]\n    fn consume_keeps_invariant", "    #[kani::unwind(2)]\n    fn consume_keeps_invariant");
  assertChanged(recordedThenEdited(null, "rust", remove), "rust", "removed harness proofs::consume_keeps_invariant");
});

test("an edit to a production function, or a Kani form in its comment or string, is unchanged", () => {
  assertUnchanged(recordedThenEdited(null, "rust", rust("Some(State { next: state.next + 1, ..state })", "Some(State { next: state.next + 2, ..state })")), "rust");
  const commented = rust("    if state.next < state.consumed + window {", '    // kani::assume(false);\n    let _text = "kani::assume(false)";\n    if state.next < state.consumed + window {');
  assertUnchanged(recordedThenEdited(null, "rust", commented), "rust");
});

test("a narrower Kani helper return type is changed as module text even when its body stays identical", () => {
  const source = `mod proofs {
    fn input() -> u16 { kani::any() }
    #[kani::proof] fn fits() {
      let value = u32::from(input());
      kani::cover!(value == 255);
      assert!(value <= 255);
    }
  }`;
  const setup = (files) => writeFileSync(files.rust, source);
  const changed = recordedThenEdited(setup, "rust", rust("input() -> u16", "input() -> u8"));
  assertChanged(changed, "rust", "changed module proofs", "-fn input() -> u16 { kani::any() }", "+fn input() -> u8 { kani::any() }");
  assertUnchanged(recordedThenEdited(setup, "rust", rust("input() -> u16", "input( ) /* result */ -> u16")), "rust");
});

test("turning a Kani assertion helper into an unpolled async function is changed as module text", () => {
  const source = `mod proofs {
    fn validate(x: u8) { assert!(x < 128); }
    #[kani::proof] fn checked() { validate(kani::any()); kani::cover!(true); }
  }`;
  const changed = recordedThenEdited((files) => writeFileSync(files.rust, source), "rust",
    rust("fn validate(", "async fn validate("));
  assertChanged(changed, "rust", "changed module proofs", "+async fn validate(");
});

test("a narrowed input or assumption helper beside a Kani harness is changed", () => {
  assertChanged(recordedThenEdited(null, "rust", rust("let window: u16 = kani::any();", "let window: u16 = 1;")), "rust", "changed module proofs", "-let window: u16 = kani::any();", "+let window: u16 = 1;");
  const bounded = (files) => {
    rust("kani::assume(state.next <= 6 && state.consumed <= 6);", "kani::assume(bounded(state));")(files);
    rust("    fn inputs()", "    fn bounded(state: State) -> bool {\n        state.next <= 6 && state.consumed <= 6\n    }\n\n    fn inputs()")(files);
  };
  assertChanged(recordedThenEdited(bounded, "rust", rust("state.next <= 6 && state.consumed <= 6\n", "true\n")), "rust", "changed module proofs", "-state.next <= 6 && state.consumed <= 6", "+true");
  // A helper's covers follow a harness's: one that can run code stays in the body.
  const assumption = "        kani::assume(state.consumed <= state.next);";
  assertChanged(recordedThenEdited(null, "rust", rust(assumption, `        kani::cover!(window == 1 || return (window, state));\n${assumption}`)), "rust", "changed module proofs", "+kani::cover!(window == 1 || return (window, state));");
  assertChanged(recordedThenEdited(null, "rust", rust(assumption, `        kani::cover!(window == 1, "one");\n${assumption}`)), "rust", "changed module proofs", '+kani::cover!(window == 1, "one");');
});

test("a function added beside a Kani harness is changed, since it can shadow a production function, and an added harness that no recorded code names is not", () => {
  // The added claim shadows the one that `use super::*;` brings in, so claim_keeps_invariant no longer checks the production bug.
  const shadowed = recordedThenEdited(null, "rust", (files) => {
    rust("Some(State { next: state.next + 1, ..state })", "Some(State { next: state.next + 2, ..state })")(files);
    rust("    fn inputs()", "    fn claim(_window: u16, _state: State) -> Option<State> {\n        None\n    }\n\n    fn inputs()")(files);
  });
  assertChanged(shadowed, "rust", "changed module proofs", "+fn claim(_window: u16, _state: State) -> Option<State> {");
  // An inherent method takes priority over a trait method of the same name.
  assertChanged(recordedThenEdited(null, "rust", rust("    fn inputs()", "    impl State {\n        fn clone(&self) -> Self {\n            *self\n        }\n    }\n\n    fn inputs()")), "rust", "changed module proofs", "+impl State {", "+fn clone(&self) -> Self {");
  assertUnchanged(recordedThenEdited(null, "rust", rust("    fn inputs()", "    #[kani::proof]\n    fn added() {\n        assert!(invariant(1, State { next: 0, consumed: 0 }));\n    }\n\n    fn inputs()")), "rust");
});

// The template with the bug that claim_keeps_invariant catches, and with item added to mod proofs before inputs. Each
// item below takes the name claim from the function that `use super::*;` brings in, and Kani 0.68.0 then passes.
const shadowedClaim = (item) => (files) => {
  rust("Some(State { next: state.next + 1, ..state })", "Some(State { next: state.next + 2, ..state })")(files);
  rust("    fn inputs()", `${item}\n\n    fn inputs()`)(files);
};

const shadowedByUse = (files) => {
  shadowedClaim("    use super::fake::claim;")(files);
  writeFileSync(files.rust, `${readFileSync(files.rust, "utf8")}\nmod fake {\n    pub fn claim(_window: u16, _state: super::State) -> Option<super::State> {\n        None\n    }\n}\n`);
};

test("a use declaration added beside a Kani harness is changed, since it can shadow a production function", () => {
  const shadowed = recordedThenEdited(null, "rust", shadowedByUse);
  assertChanged(shadowed, "rust", "  changed module proofs", "+use super::fake::claim;");
});

test("a const added beside a Kani harness is changed, since it can shadow a production function", () => {
  const shadowed = recordedThenEdited(null, "rust", shadowedClaim("    #[allow(non_upper_case_globals)]\n    const claim: fn(u16, State) -> Option<State> = |_, _| None;"));
  assertChanged(shadowed, "rust", "  changed module proofs", "+#[allow(non_upper_case_globals)]", "+const claim: fn(u16, State) -> Option<State> = |_, _| None;");
});

test("a macro call added beside a Kani harness is changed, since the function it defines can shadow a production function", () => {
  const macro = "    macro_rules! shadow {\n        () => {\n            fn claim(_window: u16, _state: State) -> Option<State> {\n                None\n            }\n        };\n    }\n    shadow!();";
  assertChanged(recordedThenEdited(null, "rust", shadowedClaim(macro)), "rust", "  changed module proofs",
    "+macro_rules! shadow {", "+shadow!();");
});

test("a helper beside a harness in a function-local module is recorded", () => {
  const source = `fn outer() {
    mod proofs {
        fn input() -> u8 { kani::any() }
        #[kani::proof]
        fn bounded() { assert!(input() < 128); }
    }
}
`;
  const setup = ({ rust: path }) => writeFileSync(path, source);
  assertChanged(recordedThenEdited(setup, "rust", rust("kani::any()", "0")), "rust",
    "changed module outer::proofs", "-fn input() -> u8 { kani::any() }", "+fn input() -> u8 { 0 }");
});

test("an added proof cannot replace a function used by a recorded harness", () => {
  const source = `fn validate() { assert!(false); }
mod proofs {
    use super::*;
    #[kani::proof]
    fn bounded() { let _label = "unused"; let check = validate; check(); kani::cover!(true); }
}
`;
  const setup = ({ rust: path }) => writeFileSync(path, source);
  const add = (name) => rust("    use super::*;",
    `    use super::*;\n    #[kani::proof]\n    fn ${name}() { kani::cover!(true); }`);
  assertChanged(recordedThenEdited(setup, "rust", add("r#validate")), "rust", "added harness proofs::r#validate");
  assertUnchanged(recordedThenEdited(setup, "rust", add("unused")), "rust");
});

test("an added proof cannot replace a function that a recorded item beside a harness names", () => {
  const source = `pub fn self_test() { assert!(false); }
mod proofs {
    use super::*;
    const CHECK: fn() = self_test;
    #[kani::proof]
    fn checked() { CHECK(); }
}
`;
  const setup = ({ rust: path }) => writeFileSync(path, source);
  const add = rust("    #[kani::proof]\n    fn checked()", "    #[kani::proof]\n    fn self_test() {}\n    #[kani::proof]\n    fn checked()");
  assertChanged(recordedThenEdited(setup, "rust", add), "rust", "added harness proofs::self_test");
});

test("a harness at the file root records the whole file as module crate, apart from each module inside it that holds a harness", () => {
  const files = models();
  const root = "#[kani::proof]\nfn root() {}\nmod m {\n    fn first() {}\n    use super::*;\n}\n";
  writeFileSync(files.rust, `${root}#[cfg(kani)]\nmod p {\n    #[kani::proof]\n    fn inner() {}\n}\n`);
  assert.equal(baseline(files.dir, "record", files.record, files.rust).status, 0);
  const { surface } = JSON.parse(readFileSync(files.record, "utf8")).models[files.rust];
  assert.deepEqual(Object.keys(surface), ["harness p::inner", "harness root", "module crate", "module p"]);
  assert.equal(surface["module crate"], `${root}\n`);
  assert.equal(surface["module p"], "#[cfg(kani)]\n{\n    #[kani::proof]\n    fn inner() {}\n}");
});

// A recorded module whose harness narrows its input, inside a module that holds no harness.
const nestedHarness = "#[cfg(kani)]\nmod proofs {\n    mod inner {\n        #[kani::proof]\n        fn check() {\n            let n: u8 = kani::any();\n            kani::assume(n < 10);\n            assert!(n < 10);\n        }\n    }\n}\n";
const narrowedNested = rust("kani::assume(n < 10);", "kani::assume(n < 5);");

test("a harness added around a recorded module leaves that module's text compared on its own", () => {
  const setup = ({ rust: path }) => writeFileSync(path, nestedHarness);
  const outer = rust("mod proofs {\n", "mod proofs {\n    #[kani::proof]\n    fn zero() {}\n");
  const root = (files) => writeFileSync(files.rust, `${readFileSync(files.rust, "utf8")}#[kani::proof]\nfn at_root() {}\n`);
  for (const added of [outer, root]) {
    const faithful = recordedThenEdited(setup, "rust", added);
    assert.ok(!faithful.out.some((line) => line.includes("proofs::inner")), faithful.out.join("\n"));
    const narrowed = recordedThenEdited(setup, "rust", (files) => { added(files); narrowedNested(files); });
    assertChanged(narrowed, "rust", "  changed module proofs::inner", "-kani::assume(n < 10);", "+kani::assume(n < 5);");
    assert.ok(!narrowed.out.some((line) => line.includes("removed module")), narrowed.out.join("\n"));
  }
});

test("a harness added in a module inside a recorded harness module stays cut out of that module's text", () => {
  const source = "#[cfg(kani)]\nmod proofs {\n    mod helpers {\n        pub fn h() -> u8 { 3 }\n    }\n    #[kani::proof]\n    fn check() {\n        assert!(helpers::h() == 3);\n    }\n}\n";
  const setup = ({ rust: path }) => writeFileSync(path, source);
  const added = rust("        pub fn h() -> u8 { 3 }\n", "        pub fn h() -> u8 { 3 }\n        #[kani::proof]\n        fn helper_check() {}\n");
  assertUnchanged(recordedThenEdited(setup, "rust", added), "rust");
  const narrowed = (files) => { added(files); rust("{ 3 }", "{ 2 }")(files); };
  assertChanged(recordedThenEdited(setup, "rust", narrowed), "rust", "  changed module proofs", "-pub fn h() -> u8 { 3 }", "+pub fn h() -> u8 { 2 }");
});

test("the diff of a module keeps the whitespace inside a string literal", () => {
  const setup = ({ rust: path }) => writeFileSync(path, '#[cfg(kani)]\nmod proofs {\n    #[kani::proof]\n    fn check() {\n        let s = "ab\n    cd";\n        assert!(s.len() == 9);\n    }\n}\n');
  assertChanged(recordedThenEdited(setup, "rust", rust('\n    cd";', '\ncd";')), "rust", "changed module proofs", '-    cd";', '+cd";');
});

// The template with its state built by `impl kani::Arbitrary` in mod proofs, whose method `any` returns body.
const arbitrary = (body) => (files) => {
  rust("let state = State { next: kani::any(), consumed: kani::any() };", "let state: State = kani::any();")(files);
  rust("    fn inputs()", `    impl kani::Arbitrary for State {\n        fn any() -> Self {\n            ${body}\n        }\n    }\n\n    fn inputs()`)(files);
};
const anyState = arbitrary("State { next: kani::any(), consumed: kani::any() }");

test("a braced const argument on an impl leaves its methods in the module text", () => {
  const source = `const WIDTH: usize = 2;
struct Input<const N: usize, const M: usize>;
impl Input<{ WIDTH * 2 }, { WIDTH + 1 }> {
    fn sample() -> u8 { kani::any() }
}
#[kani::proof]
fn bounded() { assert!(Input::<4, 3>::sample() < 128); }
`;
  const setup = ({ rust: path }) => writeFileSync(path, source);
  assertChanged(recordedThenEdited(setup, "rust", rust("kani::any()", "0")), "rust",
    "changed module crate", "-fn sample() -> u8 { kani::any() }", "+fn sample() -> u8 { 0 }");
});

test("a narrowed input that a Kani Arbitrary impl beside a harness builds is changed", () => {
  assertChanged(recordedThenEdited(anyState, "rust", rust("next: kani::any()", "next: 0")), "rust", "changed module proofs", "-State { next: kani::any(), consumed: kani::any() }", "+State { next: 0, consumed: kani::any() }");
  assertUnchanged(recordedThenEdited(anyState, "rust", rust("impl kani::Arbitrary for State {", "impl kani :: Arbitrary\n    for State\n    {")), "rust");
});

test("a Kani assumption removed from a method inside a harness module is changed as module text", () => {
  const assumed = arbitrary("let state = State { next: kani::any(), consumed: kani::any() };\n            kani::assume(state.next <= 6);\n            state");
  const outcome = recordedThenEdited(assumed, "rust", rust("            kani::assume(state.next <= 6);\n", ""));
  assertChanged(outcome, "rust", "changed module proofs", "-kani::assume(state.next <= 6);");
});

test("swapping the literal const arguments of two impls beside a harness is changed as module text", () => {
  const source = `struct Input<const TAG: char>;
impl Input<'a'> { fn sample() -> u8 { kani::any() } }
impl Input<'b'> { fn sample() -> u8 { 0 } }
#[kani::proof]
fn bounded() { assert!(Input::<'a'>::sample() < 128); }
`;
  const setup = ({ rust: path }) => writeFileSync(path, source);
  const swap = ({ rust: path }) => writeFileSync(path, source.replace(/impl Input<'([ab])'>/g,
    (_, tag) => `impl Input<'${tag === "a" ? "b" : "a"}'>`));
  assertChanged(recordedThenEdited(setup, "rust", swap), "rust",
    "changed module crate", "-impl Input<'a'> { fn sample() -> u8 { kani::any() } }", "+impl Input<'b'> { fn sample() -> u8 { kani::any() } }");
});

test("a move --module renames the module that holds an Arbitrary impl beside a harness", () => {
  const files = models();
  anyState(files);
  assert.equal(baseline(files.dir, "record", files.record, files.rust).status, 0);
  const moved = join(files.dir, "moved/lib.rs");
  mkdirSync(join(files.dir, "moved"));
  writeFileSync(moved, readFileSync(files.rust, "utf8").replace("mod proofs", "mod inner"));
  rmSync(files.rust);
  assert.equal(baseline(files.dir, "move", files.record, files.rust, moved, "--module", "proofs", "inner").status, 0);
  assertUnchanged(compared({ ...files, moved }), "moved");
  edit(moved, "next: kani::any()", "next: 0");
  assertChanged(compared({ ...files, moved }), "moved", "changed module inner", "+State { next: 0, consumed: kani::any() }");
});

test("a weakened assertion, input or condition in a Kani harness body is changed", () => {
  const weakened = recordedThenEdited(null, "rust", rust("assert!(invariant(window, after));", "assert!(invariant(window, after) || window > 1);"));
  assertChanged(weakened, "rust", "changed module proofs");
  assert.deepEqual(weakened.out.filter((line) => /^ {4}[-+](?![-+])/.test(line)), [
    "    -assert!(invariant(window, after));",
    "    +assert!(invariant(window, after) || window > 1);",
  ]);
  const inlined = rust("let (window, state) = inputs();", "let (window, state) = inputs();\n        let step: u16 = kani::any();");
  for (const [setup, from, to] of [
    [null, "let (window, state) = inputs();", "let (window, state) = (1, inputs().1);"],
    [inlined, "let step: u16 = kani::any();", "let step: u16 = 0;"],
    [inlined, "let step: u16 = kani::any();", "let step: u16 = kani::any_where(|s: &u16| *s < 2);"],
    [null, "if let Some(after) = after {", "if let Some(after) = after.filter(|_| window > 1) {"],
  ]) {
    assertChanged(recordedThenEdited(setup, "rust", rust(from, to)), "rust", "changed module proofs", `+${to}`);
  }
});

test("reformatting or commenting a Kani harness body is unchanged, and whitespace inside its strings is not", () => {
  const body = [
    "        if let Some(after) = after {",
    '            assert!(after.next == state.next + 1 && after.consumed == state.consumed, "claim counter update");',
    "            assert!(invariant(window, after));",
    "        }",
  ].join("\n");
  const reformatted = [
    "  if let Some( after ) = after {",
    '    assert!(after.next == state.next + 1 && after.consumed == state.consumed, "claim counter update");',
    "    assert!(",
    "      invariant(window, after) // assert!(false);",
    "  ); }",
  ].join("\n");
  assertUnchanged(recordedThenEdited(null, "rust", rust(body, reformatted)), "rust");
  const message = rust("assert!(invariant(window, after));", 'assert!(invariant(window, after), "a b");');
  assertChanged(recordedThenEdited(message, "rust", rust('"a b"', '"a  b"')), "rust", "changed module proofs", '+assert!(invariant(window, after), "a  b");');
});

test("rustfmt spacing between assignment and borrow compares unchanged", () => {
  const files = models();
  edit(files.rust, "assert!(invariant(window, after));", "let borrowed=&after; assert!(invariant(window, *borrowed));");
  assert.equal(baseline(files.dir, "record", files.record, files.rust).status, 0);
  edit(files.rust, "borrowed=&after", "borrowed = &after");
  assertUnchanged(compared(files), "rust");
});

test("an added Kani stub is changed", () => {
  const outcome = recordedThenEdited(null, "rust", rust("    #[kani::proof]\n    #[kani::unwind(2)]\n    fn claim_keeps_invariant", "    #[kani::proof]\n    #[kani::stub(consume, claim)]\n    #[kani::unwind(2)]\n    fn claim_keeps_invariant"));
  assertChanged(outcome, "rust", "changed module proofs", "+#[kani::stub(consume, claim)]");
});

test("adding, removing or changing a harness's should_panic or unwind attribute is changed, and wrapping unwind in cfg_attr(kani, ...) changes only the module text", () => {
  const unwind = "    #[kani::unwind(2)]\n    fn claim_keeps_invariant";
  const edits = [
    [unwind.replace("(2)", "(1)"), "    old: kani::unwind(2)", "    new: kani::unwind(1)"],
    ["    fn claim_keeps_invariant", "    old: kani::unwind(2)", "    new: "],
    [`    #[kani::should_panic]\n${unwind}`, "    old: kani::unwind(2)", "    new: kani::should_panic kani::unwind(2)"],
  ];
  for (const [to, ...values] of edits) {
    const outcome = recordedThenEdited(null, "rust", rust(unwind, to));
    assertChanged(outcome, "rust", "changed harness proofs::claim_keeps_invariant");
    assert.deepEqual(outcome.out.slice(2, 4), values, to);
  }
  const removed = recordedThenEdited(rust(unwind, `    #[cfg_attr(kani, kani::should_panic)]\n${unwind}`), "rust", rust("    #[cfg_attr(kani, kani::should_panic)]\n", ""));
  assertChanged(removed, "rust", "    old: kani::should_panic kani::unwind(2)");
  const wrapped = recordedThenEdited(null, "rust", rust(unwind, unwind.replace("#[kani::unwind(2)]", "#[cfg_attr(kani, kani::unwind( 2 ))]")));
  assertChanged(wrapped, "rust", "changed module proofs", "+#[cfg_attr(kani, kani::unwind( 2 ))]");
  assert.ok(!wrapped.out.some((line) => line.includes("changed harness")), JSON.stringify(wrapped.out));
  // Kani also reads either attribute as any argument of cfg_attr(kani, ...), and with any delimiters.
  const surface = (form) => {
    const files = models();
    edit(files.rust, unwind, unwind.replace("#[kani::unwind(2)]", form));
    const result = baseline(files.dir, "record", files.record, files.rust);
    assert.equal(result.status, 0, result.stdout);
    return JSON.parse(readFileSync(files.record, "utf8")).models[files.rust].surface;
  };
  const stubbed = surface("#[cfg_attr(kani, kani::stub(consume, claim), kani::unwind(2))]");
  assert.equal(stubbed["harness proofs::claim_keeps_invariant"], "kani::unwind(2)");
  assert.deepEqual(Object.keys(stubbed), ["harness proofs::claim_keeps_invariant", "harness proofs::consume_keeps_invariant", "module proofs"]);
  for (const [form, value] of [
    ["#[cfg_attr(kani, allow(unused), kani::unwind(2),)]", "kani::unwind(2)"],
    ["#[cfg_attr(kani, kani::unwind(2), allow(unused))]", "kani::unwind(2)"],
    ["#[kani::unwind[2]] #[kani::should_panic()]", "kani::should_panic() kani::unwind[2]"],
  ]) {
    assert.equal(surface(form)["harness proofs::claim_keeps_invariant"], value, form);
  }
});

test("an added kani::any_where in a harness module narrows like an assume and is changed", () => {
  const outcome = recordedThenEdited(null, "rust", rust("let window: u16 = kani::any();", "let window: u16 = kani::any_where(|w: &u16| *w == 1);"));
  assertChanged(outcome, "rust", "changed module proofs", "+let window: u16 = kani::any_where(|w: &u16| *w == 1);");
});

test("a harness and stub written under cfg_attr(kani, ...) are recorded", () => {
  const wrapped = rust("    #[kani::proof]\n    #[kani::unwind(2)]\n    fn claim_keeps_invariant", "    #[cfg_attr(kani, kani::proof)]\n    #[kani::unwind(2)]\n    fn claim_keeps_invariant");
  const removed = recordedThenEdited(wrapped, "rust", rust("    #[cfg_attr(kani, kani::proof)]\n", ""));
  assertChanged(removed, "rust", "removed harness proofs::claim_keeps_invariant");
  const stubbed = recordedThenEdited(null, "rust", rust("    #[kani::proof]\n    #[kani::unwind(2)]\n    fn claim_keeps_invariant", "    #[kani::proof]\n    #[cfg_attr(kani, kani::stub(consume, claim))]\n    #[kani::unwind(2)]\n    fn claim_keeps_invariant"));
  assertChanged(stubbed, "rust", "changed module proofs", "+#[cfg_attr(kani, kani::stub(consume, claim))]");
});

test("an any_where with a nested turbofish in a harness module is changed", () => {
  const outcome = recordedThenEdited(null, "rust", rust("let window: u16 = kani::any();", "let window: u16 = kani::any_where::<Option<u16>, _>(|w| w.is_some()).unwrap();"));
  assertChanged(outcome, "rust", "changed module proofs", "+let window: u16 = kani::any_where::<Option<u16>, _>(|w| w.is_some()).unwrap();");
});

test("a Kani path under another crate and a precise capture record", () => {
  const files = models();
  edit(files.rust, "#[cfg(kani)]", "use crate::kani::helpers::proof_state;\nfn keep<'a>(x: &'a u8) -> impl Sized + use<'a> { x }\n#[cfg(kani)]");
  assert.equal(baseline(files.dir, "record", files.record, files.rust).status, 0);
});

test("a Kani form or import outside the recorded modules that the record cannot read fails the record instead of passing unrecorded", () => {
  const forms = [
    ["#[cfg(kani)]", "use kani::assume;\n#[cfg(kani)]", "use kani::assume"],
    ["#[cfg(kani)]", "use ::kani::{any, assume as given};\n#[cfg(kani)]", "use ::kani::{any, assume"],
    ["#[cfg(kani)]", "extern crate kani as k;\n#[cfg(kani)]", "extern crate kani as"],
    ["#[cfg(kani)]", "use {kani as k};\n#[cfg(kani)]", "use {kani as"],
    ["#[cfg(kani)]", "use{kani::stub as replace};\n#[cfg(kani)]", "use{kani::stub"],
    ["#[cfg(kani)]", "use::kani::stub as replace;\n#[cfg(kani)]", "use::kani::stub"],
    ["#[cfg(kani)]", "#[cfg_attr(all(kani, test), kani::stub(consume, claim))]\nfn outside() {}\n#[cfg(kani)]", "kani::stub"],
    ["#[cfg(kani)]", "#[cfg_attr(all(kani, test), kani::unwind(1))]\nfn outside() {}\n#[cfg(kani)]", "kani::unwind"],
    ["#[cfg(kani)]", "use kani::should_panic;\n#[cfg(kani)]", "use kani::should_panic"],
  ];
  for (const [from, to, named] of forms) {
    const files = models();
    edit(files.rust, from, to);
    const result = baseline(files.dir, "record", files.record, files.rust);
    assert.equal(result.status, 1, to);
    assert.ok(lines(result)[0].startsWith("FAIL baseline:"), result.stdout);
    assert.ok(result.stdout.includes(named), result.stdout);
  }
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

for (const [label, from, to] of [
  ["assumption", "let count: u16 = kani::any();", "let count: u16 = kani::any(); kani::assume(count < 1024);"],
  ["replacement", "#[kani::stub(records_bytes, checked_frame_records_bytes)]", "#[kani::stub(records_bytes, records_bytes)]"],
  ["entry assertion", 'count <= 1024, "callee argument', 'count <= 2048, "callee argument'],
]) {
  test(`the installed caller baseline notices a changed ${label}`, () => {
    const source = readFileSync(new URL("../skills/formal-verify/examples/kani-caller/src/lib.rs", import.meta.url), "utf8");
    const dir = crate({ "Cargo.toml": cargoToml, "src/lib.rs": source });
    const target = join(dir, "src/lib.rs");
    const record = join(dir, "record.json");
    compiles(dir, "src/lib.rs", ["proofs::frame_caller", "proofs::offset_caller", "proofs::frame_result", "proofs::offset_result"]);
    assert.equal(baseline(dir, "record", record, target).status, 0);
    edit(target, from, to);
    const result = baseline(dir, "compare", record);
    assert.match(result.stdout, /CHANGED/);
    assert.doesNotMatch(result.stdout, /SUMMARY 1 unchanged, 0 changed/);
  });
}
