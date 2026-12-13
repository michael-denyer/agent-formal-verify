// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { copyFileSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture, installKani, root, run } from "./helpers.mjs";

export const examples = join(root, "skills/formal-verify/examples");

export function models() {
  const dir = realpathSync(fixture());
  for (const folder of ["tla", "lean", "kani"]) mkdirSync(join(dir, folder));
  const paths = {
    matrix: join(dir, "tla/BoundedQueue.matrix"),
    spec: join(dir, "tla/BoundedQueue.tla"),
    statements: join(dir, "lean/BoundedQueue.statements"),
    rust: join(dir, "kani/lib.rs"),
    record: join(dir, "record.json"),
  };
  // The TLA+ cases edit this counter spec's exact text, so they read a fixed copy rather than the template.
  copyFileSync(join(root, "tests/fixtures/tla-baseline/BoundedQueue.matrix"), paths.matrix);
  copyFileSync(join(root, "tests/fixtures/tla-baseline/BoundedQueue.tla"), paths.spec);
  copyFileSync(join(examples, "lean-template/Model/BoundedQueue.statements"), paths.statements);
  copyFileSync(join(examples, "kani-template/src/lib.rs"), paths.rust);
  return { dir, ...paths };
}

// Kani is the fake that a test installs at dir/kani, or absent, whatever this machine has installed.
export const baseline = (dir, ...args) => run(dir, "baseline.py", args, { KANI_HOME: join(dir, "kani") });
export const lines = (result) => result.stdout.split("\n").filter(Boolean);
// Install the fake Kani at dir/kani, compiling each of names from target, once for each time names holds it.
export const compiles = (dir, target, names) => {
  const copies = {};
  for (const name of names) copies[name] = (copies[name] ?? 0) + 1;
  const each = (value) => Object.fromEntries(Object.keys(copies).map((name) => [name, value]));
  return installKani(dir, { harnesses: each(1), harnessCopies: copies, harnessSources: each(target) });
};

export function edit(path, from, to) {
  const text = readFileSync(path, "utf8");
  assert.ok(text.includes(from), `${path} lacks ${JSON.stringify(from)}`);
  writeFileSync(path, text.replace(from, to));
}

export function rewriteStatements(path, change) {
  const record = JSON.parse(readFileSync(path, "utf8"));
  change(record);
  writeFileSync(path, JSON.stringify(record, null, 2) + "\n");
}

export function recordedThenEdited(setup, target, change) {
  const files = models();
  setup?.(files);
  assert.equal(baseline(files.dir, "record", files.record, files[target]).status, 0);
  change(files);
  const result = baseline(files.dir, "compare", files.record);
  return { files, result, out: lines(result) };
}

export function assertChanged({ files, result, out }, target, ...details) {
  assert.equal(result.status, 1);
  assert.equal(out[0], `CHANGED ${files[target]}`);
  assert.equal(out.at(-1), "SUMMARY 0 unchanged, 1 changed");
  for (const detail of details) assert.ok(out.some((line) => line.includes(detail)), `${JSON.stringify(out)} lacks ${detail}`);
}

export function assertUnchanged({ files, result, out }, target) {
  assert.equal(result.status, 0);
  assert.deepEqual(out, [`UNCHANGED ${files[target]}`, "SUMMARY 1 unchanged, 0 changed"]);
}

export const tla = (from, to) => (change) => edit(change.spec, from, to);
export const rust = (from, to) => (change) => edit(change.rust, from, to);

export function crate(files) {
  const dir = realpathSync(fixture());
  for (const [name, text] of Object.entries(files)) {
    mkdirSync(join(dir, name, ".."), { recursive: true });
    writeFileSync(join(dir, name), text);
  }
  return dir;
}

export const harness = "#[kani::proof]\nfn a() { kani::cover!(true); }\n";
export const cargoToml = '[package]\nname = "p"\nversion = "0.1.0"\n';

export function compared(files) {
  const result = baseline(files.dir, "compare", files.record);
  return { files, result, out: lines(result) };
}
