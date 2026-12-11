// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { excludes, fakeEverystate, fixture, gitEnv, includes, removeFixtures, run, scripts } from "./helpers.mjs";

afterEach(removeFixtures);

const spec = (name) => `---- MODULE ${name} ----\nSpec == TRUE\nGood == x = 1\nFull == x > 0\n====\n`;
const section = (name, reach = "") => `spec ${name}.tla\ncheck INVARIANT Good\n${reach}run n=4 | N=4\n`;
const mutation = (label) => `mutation ${label}\ndetects Good\n- x = 1\n+ x = 2 \\* BUG\n`;

function queue() {
  const dir = realpathSync(fixture());
  const model = join(dir, "One.tla"), matrix = join(dir, "One.matrix"), mutations = join(dir, "One.mutations");
  writeFileSync(model, spec("One"));
  writeFileSync(matrix, section("One", "reach Full | n=4\n"));
  writeFileSync(mutations, mutation("change value"));
  const everystate = fakeEverystate(dir, [
    'for last; do :; done',
    'inv=$(sed -n "s/^INVARIANT \\(Reach.*\\)/\\1/p" "$cfg")',
    '[ -z "$inv" ] || { echo "Error: Invariant $inv is violated by the initial state:"; exit 12; }',
    'if grep -q BUG "$last"; then echo "Error: Invariant Good is violated."; exit 12; fi',
    'echo "Model checking completed. No error has been found."',
  ].join("\n"));
  const complete = (args, extra = {}) => spawnSync("python3", [join(scripts, "complete.py"), model, ...args], {
    cwd: dir, encoding: "utf8", env: { ...gitEnv, TLC_ENGINE: "everystate", EVERYSTATE: everystate, ...extra },
  });
  return { dir, model, matrix, mutations, complete };
}

function status(outcome, code, ...evidence) {
  assert.equal(outcome.status, code, outcome.stdout + outcome.stderr);
  for (const line of evidence) includes(outcome.stdout, line);
  if (code !== 0) assert.doesNotMatch(outcome.stdout, /^COMPLETE /m);
}

test("completion checks the requested spec's reach, with a scoped opt-out", () => {
  const { dir, model, matrix, complete } = queue();
  const args = ["--new", "--no-fixes"];
  status(complete([...args, "--reach", "Full"]), 0, "REACH Full CHECKED", "MUTATIONS PASS", `COMPLETE ${model}`);
  status(complete(args), 2);
  writeFileSync(join(dir, "Other.tla"), spec("Other"));
  writeFileSync(matrix, section("One") + section("Other", "reach Full | n=4\n"));
  status(complete([...args, "--reach", "Full"]), 1, "CHECKER PASS", "required reach Full", `INCOMPLETE ${model}`);
  status(complete([...args, "--no-reach", "one stateless operation"]), 0, "REACH NOT REQUIRED", `COMPLETE ${model}`);
});

test("completion refuses a matrix link that would run a different spec", () => {
  const { dir, model, matrix, complete } = queue();
  const foreign = join(dir, "elsewhere"), foreignMatrix = join(foreign, "One.matrix");
  mkdirSync(foreign);
  writeFileSync(join(foreign, "One.tla"), spec("One"));
  writeFileSync(foreignMatrix, section("One", "reach Full | n=4\n"));
  rmSync(matrix);
  symlinkSync(foreignMatrix, matrix);
  const record = join(dir, "foreign.json");
  const recorded = run(dir, "baseline.py", ["record", record, foreignMatrix]);
  assert.equal(recorded.status, 0, recorded.stdout + recorded.stderr);
  const digest = recorded.stdout.match(/ ([0-9a-f]{64})\n/)[1];
  status(complete(["--new", "--no-fixes", "--reach", "Full"]), 1, "resolves outside the target's directory");
  status(complete(["--baseline", record, digest, "--no-fixes", "--no-reach", "stateless"]), 1,
    "resolves outside the target's directory", `INCOMPLETE ${model}`);
});

test("completion requires current mutation coverage", () => {
  const { matrix, mutations, complete } = queue();
  const args = ["--new", "--no-fixes", "--reach", "Full"];
  writeFileSync(matrix, section("One", "check INVARIANT Other\nreach Full | n=4\n"));
  status(complete(args), 1, "CHECKER PASS", "UNCOVERED Other", "MUTATIONS INCOMPLETE");
  rmSync(mutations);
  status(complete(args), 1, "MUTATIONS INCOMPLETE", `${mutations} does not exist`);
});

test("completion needs a fresh detection for the specific historical fix", () => {
  const { dir, model, mutations, complete } = queue();
  const git = (...args) => {
    const result = spawnSync("git", args, { cwd: dir, env: gitEnv, encoding: "utf8" });
    assert.equal(result.status, 0, result.stderr);
    return result.stdout.trim();
  };
  git("init", "-q");
  git("commit", "--allow-empty", "-qm", "Fix the guard");
  const hash = git("rev-parse", "HEAD");
  const args = ["--new", "--reach", "Full", "--fix", hash];
  status(complete(args), 1, "MUTATIONS PASS", `replay ${hash}: no detected mutation`);
  writeFileSync(mutations, mutation(`change value (${hash.slice(0, 8)})`));
  status(complete(args), 0, `REPLAY ${hash} DETECTED`, `COMPLETE ${model}`);
  status(complete(args, { TLC_ENGINE: "missing-engine" }), 3, "CHECKER UNAVAILABLE", `REPLAY ${hash} NOT CHECKED`);
  writeFileSync(mutations, mutation(`change value (${hash})`).replace("x = 2 \\* BUG", "x = 3"));
  const missed = complete(args);
  status(missed, 1, "MISSED change value", `replay ${hash}: no detected mutation`);
  excludes(missed.stdout, `REPLAY ${hash} DETECTED`);

  git("commit", "--allow-empty", "-qm", "Fix another guard");
  const second = git("rev-parse", "HEAD");
  writeFileSync(mutations, mutation(`change value (${hash} and ${second})`));
  status(complete([...args, "--fix", second]), 1, "names multiple required fixes", "REPLAY INCOMPLETE");
});

test("completion compares the target against the saved baseline digest", () => {
  const { dir, model, matrix, complete } = queue();
  const record = join(dir, "before.json"), wrong = join(dir, "wrong.json");
  const capture = (path, surface) => {
    const result = run(dir, "baseline.py", ["record", path, surface]);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    return result.stdout.match(/ ([0-9a-f]{64})\n/)[1];
  };
  const digest = capture(record, matrix);
  const args = ["--no-fixes", "--reach", "Full", "--baseline", record, digest];
  status(complete(args), 0, `UNCHANGED ${matrix}`, `COMPLETE ${model}`);
  const other = join(dir, "Other.matrix");
  writeFileSync(join(dir, "Other.tla"), spec("Other"));
  writeFileSync(other, section("Other"));
  status(complete([...args.slice(0, -2), wrong, capture(wrong, other)]), 1, `no entry for ${matrix}`);
  writeFileSync(matrix, section("One", "reach Full | n=4\n").replace("N=4", "N=5"));
  status(complete(args), 1, `CHANGED ${matrix}`);
  capture(record, matrix);
  status(complete(args), 1, "differs from the target inventory");
});
