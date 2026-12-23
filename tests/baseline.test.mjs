// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { removeFixtures } from "./helpers.mjs";
import { invalidRecords } from "./lean-fixture.mjs";
import { models, baseline, lines, compared, compiles, edit, rewriteStatements, recordedThenEdited, assertChanged, assertUnchanged, crate, harness, cargoToml } from "./baseline-fixture.mjs";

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

test("recording a Lean statements record with unreadable JSON, a non-integer format or a repeated field or declaration fails", () => {
  const files = models();
  for (const [label, text, reason] of invalidRecords(readFileSync(files.statements, "utf8"))) {
    writeFileSync(files.statements, text);
    const result = baseline(files.dir, "record", files.record, files.statements);
    assert.equal(result.status, 1, label);
    assert.equal(result.stdout.trim(), `FAIL baseline: ${files.statements}: ${reason}`, label);
  }
});

test("recording a Rust file that is not UTF-8 names the file", () => {
  const files = models();
  writeFileSync(files.rust, "// caf\xe9\n", "latin1");
  const result = baseline(files.dir, "record", files.record, files.rust);
  assert.equal(result.stdout, `FAIL baseline: ${files.rust}: 'utf-8' codec can't decode byte 0xe9 in position 6: invalid continuation byte\n`);
  assert.equal(result.status, 1);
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

test("a record that cannot be read is named", () => {
  const files = models();
  assert.equal(baseline(files.dir, "record", files.record, files.rust).status, 0);
  const valid = readFileSync(files.record, "utf8");
  for (const [data, reason] of [
    ["", "Expecting value: line 1 column 1 (char 0)"],
    [Buffer.from([0xff]), "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"],
    ["[".repeat(1_000_000), "JSON is nested too deeply"],
    [valid.replace('"format"', '"format": 9, "format"'), "duplicate field format"],
  ]) {
    writeFileSync(files.record, data);
    const result = baseline(files.dir, "compare", files.record);
    assert.equal(result.status, 1, reason);
    assert.equal(result.stdout.trim(), `FAIL baseline: ${files.record}: ${reason}`);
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
