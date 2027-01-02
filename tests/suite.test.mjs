// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
// Rules for the tests themselves. Each one stops a mistake that came back after it had been repaired.
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";

const files = readdirSync(join(root, "tests")).filter((name) => name.endsWith(".mjs") && name !== "suite.test.mjs");
const read = (name) => readFileSync(join(root, "tests", name), "utf8");
const lines = (pattern, names = files) => names.flatMap((name) =>
  read(name).split("\n").flatMap((line, i) => (pattern.test(line) ? [`tests/${name}:${i + 1}: ${line.trim()}`] : [])));

test("no test accepts just any failure", () => {
  assert.deepEqual(lines(/notEqual\(.*status, 0/), [],
    "Assert the exact exit status and the message, so that a crash or a missing tool does not count as the failure under test.");
});

test("only helpers.mjs asks whether a process has stopped", () => {
  const others = files.filter((name) => name !== "helpers.mjs");
  assert.deepEqual(lines(/process\.kill\([^)]*, 0\)|(?:spawn|exec)\w*\(["']ps["'].*\bstat=/, others), [],
    "Use assertProcessStopped, isStopped or assertProcessRuns from helpers.mjs. A killed process can stay listed for a moment, or as a zombie.");
});
