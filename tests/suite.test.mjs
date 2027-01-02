// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
// Rules for the tests themselves. Each one stops a mistake that came back after it had been repaired.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fakeTlc, fixture, refuseShortLimit, removeFixtures, root, run } from "./helpers.mjs";

afterEach(removeFixtures);

const files = readdirSync(join(root, "tests")).filter((name) => name.endsWith(".mjs") && name !== "suite.test.mjs");
const read = (name) => readFileSync(join(root, "tests", name), "utf8");
const lines = (pattern, names = files) => names.flatMap((name) =>
  read(name).split("\n").flatMap((line, i) => (pattern.test(line) ? [`tests/${name}:${i + 1}: ${line.trim()}`] : [])));

test("no test accepts just any failure", () => {
  assert.deepEqual(lines(/not(?:Strict)?Equal\(.*status, 0|assert(?:\.ok)?\(.*status !==? 0/), [],
    "Assert the exact exit status and the message, so that a crash or a missing tool does not count as the failure under test.");
});

test("only helpers.mjs asks whether a process has stopped", () => {
  const others = files.filter((name) => name !== "helpers.mjs");
  assert.deepEqual(lines(/process\.kill\(.*, 0\)|(?:spawn|exec)\w*\(["']ps["'].*\bstat=/, others), [],
    "Use assertProcessStopped, isStopped or assertProcessRuns from helpers.mjs. A killed process can stay listed for a moment, or as a zombie.");
});

test("a limit that can pass before the program has started is refused", () => {
  for (const limit of ["1", "1s", "2"]) {
    assert.throws(() => run("/nowhere", "tlc.py", [], { TLC_TIMEOUT: limit }), /Use 3 seconds or more, or runAfterStart/, limit);
  }
  for (const limit of ["0", "3", "3s", "90s", "bogus"]) refuseShortLimit({ TLC_TIMEOUT: limit });
});

test("an isolated Python writes no caches into the source folders", () => {
  assert.deepEqual(lines(/^(?!.*["']-B["']).*["']-I["']/), [],
    "Pass -B after -I. Python ignores PYTHONDONTWRITEBYTECODE with -I, and another test may be copying the folder.");
});

test("a test sees no setting that the caller's shell or a git hook exports, and starts in this checkout", () => {
  const program = `await import(${JSON.stringify(new URL("helpers.mjs", import.meta.url))}); console.log(JSON.stringify({ cwd: process.cwd(), env: process.env }))`;
  const planted = {
    TLC_TIMEOUT: "0", TRY_CHANGES_TIMEOUT: "0", FORMAL_MIN_FREE_GIB: "999999", KANI_HOME: "/nowhere", GIT_DIR: "/nowhere",
    GIT_INDEX_FILE: "/nowhere", PYTHONPATH: "/nowhere", PYTHONSAFEPATH: "1", A_SETTING_ADDED_LATER: "1",
  };
  const result = spawnSync(process.execPath, ["--input-type=module", "-e", program], { cwd: tmpdir(), encoding: "utf8", env: { ...process.env, ...planted } });
  assert.equal(result.status, 0, result.stderr);
  const { cwd, env } = JSON.parse(result.stdout);
  assert.deepEqual(Object.keys(planted).filter((name) => name in env), ["FORMAL_MIN_FREE_GIB"]);
  assert.equal(env.FORMAL_MIN_FREE_GIB, "0");
  assert.equal(realpathSync(cwd), realpathSync(root));
});

test("Bash does not read the developer's bashrc when a test starts it", () => {
  const dir = fixture();
  writeFileSync(join(dir, ".bashrc"), "echo read bashrc >&2\n");
  const result = spawnSync("bash", ["-c", "echo started"], { encoding: "utf8", env: { ...process.env, HOME: dir } });
  assert.deepEqual([result.stdout, result.stderr], ["started\n", ""]);
});

test("the stand-in for TLC runs a check in a folder whose name contains -help", () => {
  const tlc = fakeTlc(fixture(), "echo checked");
  const answer = (...args) => spawnSync(tlc, args, { encoding: "utf8" }).stdout;
  assert.equal(answer("tlc2.TLC", "/tmp/formal-tools-help1A/One.tla"), "checked\n");
  assert.match(answer("tlc2.TLC", "-help"), /^TLC - provides model checking/);
});

test("every test file imports helpers.mjs, which clears the caller's settings", () => {
  assert.deepEqual(files.filter((name) => name.endsWith(".test.mjs")
    && !/from ["']\.\/helpers\.mjs["']/.test(read(name))), []);
});
