// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { root } from "./helpers.mjs";

export const lib = join(root, "evals/lib");
export const python = (args, options = {}) => spawnSync("python3", ["-I", "-B", ...args], { encoding: "utf8", ...options });
export const recordCheck = [{ name: "b", kind: "before_edit", call: "baseline.py record", output: "^RECORDED (?P<file>\\S+) [0-9a-f]{64}$", output_file: "src/lib.rs", paths: ["src/lib.rs"] }];

function writeCase(dir, checks) {
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(caseDir, "checks.json"), JSON.stringify(checks));
  return caseDir;
}

export function gradeChecks(dir, checks, stream, { harness = "claude", args = [] } = {}) {
  const caseDir = writeCase(dir, checks);
  return gradeTrace(dir, caseDir, stream, harness, args);
}

export function gradeTrace(dir, caseDir, stream, harness, args) {
  const events = join(dir, "events.jsonl");
  writeFileSync(events, stream);
  const done = python([join(lib, "grade.py"), caseDir, harness, events, ...args]);
  assert.ifError(done.error);
  assert.equal(done.status, 0, done.stderr);
  return Object.assign(verdicts(done.stdout), { stdout: done.stdout });
}

export function verdicts(report) {
  const found = {};
  for (const line of report.split("\n")) {
    const match = line.match(/^(PASS|FAIL|SKIP) ([^\s:]+)/);
    if (match) found[match[2]] = match[1];
  }
  return found;
}

// Grades each Claude stream as grade.py does, in one Python process: a grade.py run spends most of its time starting
// Python and compiling the skill's scripts, which it never caches.
export function gradeStreams(dir, checks, streams) {
  const caseDir = writeCase(dir, checks);
  const files = streams.map((stream, i) => {
    const file = join(dir, `events-${i}.jsonl`);
    writeFileSync(file, stream);
    return file;
  });
  const script = "import json, sys; sys.path.insert(0, sys.argv[1]); import grade; " +
    "print(json.dumps(['\\n'.join(grade.report(*grade.grade(sys.argv[2], 'claude', open(f, encoding='utf8')))) for f in sys.argv[3:]]))";
  const done = python(["-B", "-c", script, lib, caseDir, ...files]);
  assert.equal(done.status, 0, done.stderr);
  return JSON.parse(done.stdout).map(verdicts);
}
