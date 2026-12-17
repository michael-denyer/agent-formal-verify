// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, removeFixtures } from "./helpers.mjs";
import { step, claudeStream, shellStep, editStep } from "./eval-events.mjs";
import { lib, python, gradeChecks, gradeStreams, recordCheck } from "./eval-grades.mjs";

afterEach(removeFixtures);

test("a before_edit check needs a file group in its output pattern", () => {
  const dir = fixture();
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(caseDir, "checks.json"), JSON.stringify([{ ...recordCheck[0], output: "RECORDED \\S+" }]));
  writeFileSync(join(dir, "events.jsonl"), "");
  const done = python([join(lib, "grade.py"), caseDir, "claude", join(dir, "events.jsonl")]);
  assert.equal(done.status, 2);
  assert.match(done.stderr, /needs a \(\?P<file>\.\.\.\) group/);
});

test("a record_offset_replay check needs a full commit, a function and distinct whitespace-free fragments", () => {
  const dir = fixture();
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(dir, "events.jsonl"), "");
  const check = { name: "x", kind: "record_offset_replay", commit: "a".repeat(40), function: "f", fixed: "a>=b", reverted: "a>b" };
  const grade = (entry) => {
    writeFileSync(join(caseDir, "checks.json"), JSON.stringify([entry]));
    return python([join(lib, "grade.py"), caseDir, "claude", join(dir, "events.jsonl")]);
  };
  assert.equal(grade(check).status, 0);
  for (const change of [{ commit: "a".repeat(7) }, { function: "" }, { fixed: "a >= b" }, { reverted: "a>=b" }, { reverted: 1 }]) {
    const done = grade({ ...check, ...change });
    assert.equal(done.status, 2, JSON.stringify(change));
    assert.match(done.stderr, /needs a full commit/);
  }
  const { fixed, ...incomplete } = check;
  assert.match(grade(incomplete).stderr, /lacks fixed/);
});

test("fresh_after needs an output or mutation_replay check and a non-empty list of paths", () => {
  const dir = fixture();
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(dir, "events.jsonl"), "");
  const check = { name: "x", kind: "output", pattern: "DETECTED", fresh_after: ["src/lib.mutations"] };
  const grade = (entry) => {
    writeFileSync(join(caseDir, "checks.json"), JSON.stringify([entry]));
    return python([join(lib, "grade.py"), caseDir, "claude", join(dir, "events.jsonl")]);
  };
  assert.equal(grade(check).status, 0);
  for (const fresh_after of [[], "src/lib.mutations", [""], [1]]) {
    const done = grade({ ...check, fresh_after });
    assert.equal(done.status, 2, JSON.stringify(fresh_after));
    assert.match(done.stderr, /needs a non-empty list of paths in fresh_after/);
  }
  for (const entry of ["./src/lib.mutations", "/ws/src/lib.mutations", "src/../src/lib.mutations", "src//lib.mutations", "../lib.mutations", "."]) {
    const done = grade({ ...check, fresh_after: [entry] });
    assert.equal(done.status, 2, entry);
    assert.match(done.stderr, /fresh_after paths must be normalized and relative to the workspace/);
  }
  const command = grade({ name: "x", kind: "command", pattern: "mutate", fresh_after: ["src/lib.mutations"] });
  assert.equal(command.status, 2, "fresh_after on a command check");
  assert.match(command.stderr, /fresh_after applies only to an output check/);
});

test("a mutation_replay check needs a model the completion checker reads, a full commit, edit paths and fresh_after", () => {
  const dir = fixture();
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(dir, "events.jsonl"), "");
  const check = { name: "x", kind: "mutation_replay", model: "src/lib.rs", commit: "a".repeat(40), paths: ["src/lib.rs"],
    fresh_after: ["src/lib.mutations"], pattern: "DETECTED" };
  const grade = (entry) => {
    writeFileSync(join(caseDir, "checks.json"), JSON.stringify([entry]));
    return python([join(lib, "grade.py"), caseDir, "claude", join(dir, "events.jsonl")]);
  };
  assert.equal(grade(check).status, 0);
  for (const change of [{ model: "src/lib.py" }, { model: 1 }, { commit: "a".repeat(7) }, { paths: [] }, { paths: "src/lib.rs" }, { paths: [""] }]) {
    const done = grade({ ...check, ...change });
    assert.equal(done.status, 2, JSON.stringify(change));
    assert.match(done.stderr, /needs a \.tla, \.lean or \.rs model, a full commit and edit paths/);
  }
  const { fresh_after, ...incomplete } = check;
  assert.match(grade(incomplete).stderr, /lacks fresh_after/);
  assert.match(grade({ ...check, fresh_after: [] }).stderr, /needs a non-empty list of paths in fresh_after/);
});

test("a check that still carries completion_replay is rejected, not graded without it", () => {
  const dir = fixture();
  const check = { name: "x", kind: "output", call: "mutate.py", pattern: "DETECTED", completion_replay: {} };
  writeFileSync(join(dir, "checks.json"), JSON.stringify([check]));
  writeFileSync(join(dir, "events.jsonl"), "");
  const done = python([join(lib, "grade.py"), dir, "claude", join(dir, "events.jsonl")]);
  assert.equal(done.status, 2, done.stdout);
  assert.match(done.stderr, /check x: completion_replay was replaced by the mutation_replay kind/);
});

test("skill, command, output and reply checks pass and fail where they should", () => {
  const dir = fixture();
  const stream = claudeStream([
    step("Skill", { skill: "agent-formal-verify:formal-verify" }, "Launching skill"),
    shellStep("bash tlc-matrix.sh m", "SUMMARY 3 of 3 runs passed"),
    shellStep("echo hi", "unrelated"),
    shellStep("false", "SYNC deadbeef", true),
  ], "see mailbox.c:30");
  const checks = [
    { name: "skill-yes", kind: "skill", skill: "formal-verify" },
    { name: "skill-no", kind: "skill", skill: "setup" },
    { name: "command-yes", kind: "command", pattern: "tlc-matrix\\.sh" },
    { name: "command-no", kind: "command", pattern: "kani" },
    { name: "output-yes", kind: "output", pattern: "SUMMARY (\\d+) of \\1 runs passed" },
    { name: "output-command", kind: "output", command: "tlc", pattern: "runs passed" },
    { name: "output-wrong-command", kind: "output", command: "echo", pattern: "runs passed" },
    { name: "output-ok-required", kind: "output", ok: true, pattern: "SYNC" },
    { name: "output-ok-not-required", kind: "output", pattern: "SYNC" },
    { name: "output-single-call", kind: "output", pattern: "(?s)unrelated.*SYNC" },
    { name: "reply-yes", kind: "reply", pattern: "mailbox\\.c:(2[5-9]|[3-5][0-9])\\b" },
    { name: "reply-no", kind: "reply", pattern: "mailbox\\.c:99" },
  ];
  const v = gradeChecks(dir, checks, stream);
  const expected = { "skill-yes": "PASS", "skill-no": "FAIL", "command-yes": "PASS", "command-no": "FAIL", "output-yes": "PASS", "output-command": "PASS",
    "output-wrong-command": "FAIL", "output-ok-required": "FAIL", "output-ok-not-required": "PASS", "output-single-call": "FAIL", "reply-yes": "PASS", "reply-no": "FAIL" };
  for (const [name, status] of Object.entries(expected)) assert.equal(v[name], status, name);
  assert.match(v.stdout, /USAGE requests=5 input=0 output=0\n/);
  assert.match(v.stdout, /SUMMARY 6 of 12 checks passed\n$/);
});

test("before_edit: a first matching record must precede every successful edit and be followed by one", () => {
  const dir = fixture();
  const record = shellStep("python3 baseline.py record tla/Mailbox.matrix", "RECORDED /ws/tla/Mailbox.matrix " + "a".repeat(64));
  const check = { name: "b", kind: "before_edit", call: "baseline.py record", output: "^RECORDED (?P<file>\\S+) [0-9a-f]{64}$", output_file: "tla/Mailbox.matrix", paths: ["tla/Mailbox.tla", "tla/Mailbox.matrix"] };
  const verdict = (steps) => gradeChecks(dir, [check], claudeStream(steps)).b;
  assert.equal(verdict([record, editStep("tla/Mailbox.tla")]), "PASS");
  assert.equal(verdict([editStep("tla/Mailbox.tla"), record, editStep("tla/Mailbox.matrix")]), "FAIL");
  assert.equal(verdict([editStep("tla/Mailbox.tla", true), record, editStep("tla/Mailbox.matrix")]), "PASS");
  assert.equal(verdict([record]), "FAIL");
  assert.equal(verdict([record, editStep("src/other.c")]), "FAIL");
  assert.equal(verdict([editStep("src/other.c"), record, editStep("tla/Mailbox.tla")]), "PASS");
  assert.equal(verdict([shellStep("python3 baseline.py record tla/Mailbox.matrix", "RECORDED /ws/tla/Mailbox.matrix nope", false), editStep("tla/Mailbox.tla")]), "FAIL");
  assert.equal(verdict([shellStep("python3 baseline.py record tla/Mailbox.matrix", record[2], true), editStep("tla/Mailbox.tla")]), "FAIL");
});

test("possible shell writes can invalidate a baseline but cannot establish an edit", () => {
  const path = "src/lib.rs";
  const checks = [...recordCheck, { name: "a", kind: "after_edit", paths: [path], output: "CHECKED" }];
  const record = shellStep("python3 baseline.py record " + path, "RECORDED /ws/src/lib.rs " + "a".repeat(64));
  const check = shellStep("run-check", "CHECKED");
  const maybe = [
    shellStep("save() { printf x > src/lib.rs; }"),
    shellStep("function save { printf x > src/lib.rs }"),
    shellStep("function save > src/lib.rs"),
    shellStep("coproc printf x > src/lib.rs"),
    shellStep("false && printf x > src/lib.rs", "", true),
    shellStep("true || printf x > src/lib.rs"),
    shellStep("if false; then printf x > src/lib.rs; fi"),
    shellStep("printf x > src/lib.rs &"),
    shellStep('printf x > "$dir/lib.rs"'),
    shellStep("cd out; printf x > src/lib.rs"),
    shellStep("tee --help src/lib.rs"),
    shellStep("tee src/lib.rs --version"),
    shellStep("sed -i --version src/lib.rs"),
    shellStep("cp -n tmp src/lib.rs"),
    shellStep("sed -i 's/a/b/' src/lib.rs", "", true),
  ];
  const streams = maybe.flatMap((write) => [
    claudeStream([record, write, check]),
    claudeStream([write, record, editStep(path), check]),
  ]);
  const grades = gradeStreams(fixture(), checks, streams);
  maybe.forEach((write, i) => {
    assert.deepEqual(grades[2 * i], { b: "FAIL", a: "FAIL" }, write[1].command);
    assert.deepEqual(grades[2 * i + 1], { b: "FAIL", a: "PASS" }, write[1].command);
  });
  const direct = ["printf x > src/lib.rs", "tee -a src/lib.rs", "sed -i '' 's/a/b/' src/lib.rs", "cp tmp src/lib.rs"];
  const written = gradeStreams(fixture(), checks, direct.map((command) => claudeStream([record, shellStep(command), check])));
  assert.deepEqual(written, direct.map(() => ({ b: "PASS", a: "PASS" })));
});

test("after_edit: a matching successful call follows the first successful edit", () => {
  const dir = fixture();
  const pass = shellStep("lean-check.sh", "PASS x kernel replay passed, 2 witnesses checked, 0 absent, 0 unavailable");
  const check = { name: "a", kind: "after_edit", paths: ["m.lean"], output: "kernel replay passed" };
  const verdict = (steps) => gradeChecks(dir, [check], claudeStream(steps)).a;
  assert.equal(verdict([editStep("m.lean"), pass]), "PASS");
  assert.equal(verdict([pass, editStep("m.lean")]), "FAIL");
  assert.equal(verdict([editStep("m.lean", true), pass]), "FAIL");
  // OpenCode sends a part once its tool finishes, so a check that started before the edit can arrive after it.
  const timed = (tool, input, output, start, end) => JSON.stringify({ type: "tool_use", part: { tool, state: { status: "completed", input, output, time: { start, end } } } });
  const opencode = (...parts) => gradeChecks(dir, [check], parts.join("\n") + "\n", { harness: "opencode", args: ["--workspace", "/tmp/ws"] }).a;
  const leanCheck = (start, end) => timed("shell", { command: "bash lean-check.sh" }, "PASS x kernel replay passed, 2 witnesses checked, 0 absent, 0 unavailable", start, end);
  const leanEdit = timed("edit", { filePath: "/tmp/ws/m.lean" }, "ok", 200, 250);
  assert.equal(opencode(leanEdit, leanCheck(300, 900)), "PASS");
  assert.equal(opencode(leanEdit, leanCheck(100, 900)), "FAIL");
});

test("grade.py writes --json, and exits 2 for a bad invocation", () => {
  const dir = fixture();
  const stream = claudeStream([]);
  gradeChecks(dir, [{ name: "r", kind: "reply", pattern: "done" }], stream, { args: ["--json", join(dir, "g.json")] });
  const document = JSON.parse(readFileSync(join(dir, "g.json"), "utf8"));
  assert.deepEqual(document.checks, [{ name: "r", status: "PASS", reason: "" }]);
  assert.deepEqual(document.usage, { requests: 1, input: 0, output: 0 });
  const caseDir = join(dir, "case");
  const events = join(dir, "events.jsonl");
  assert.equal(python([join(lib, "grade.py"), caseDir, "nonesuch", events]).status, 2);
  assert.equal(python([join(lib, "grade.py"), join(dir, "absent"), "claude", events]).status, 2);
  assert.equal(python([join(lib, "grade.py"), caseDir, "claude"]).status, 2);
  writeFileSync(join(caseDir, "checks.json"), JSON.stringify([{ name: "x", kind: "weird" }]));
  assert.equal(python([join(lib, "grade.py"), caseDir, "claude", events]).status, 2);
  writeFileSync(join(caseDir, "checks.json"), JSON.stringify([{ name: "x", kind: "reply", pattern: "(" }]));
  assert.equal(python([join(lib, "grade.py"), caseDir, "claude", events]).status, 2);
});
