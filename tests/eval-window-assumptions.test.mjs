// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, gitEnv, removeFixtures, root } from "./helpers.mjs";

afterEach(removeFixtures);

test("paired caller-assumption grades require real traces and bounded claims", { timeout: 125_000 }, () => {
  // Running the Python checks directly from a Git hook must leave the caller's staged files intact.
  const cwd = fixture();
  const git = (...args) => execFileSync("git", args, { cwd, env: gitEnv });
  git("init", "-q", "-b", "main");
  writeFileSync(join(cwd, "staged.txt"), "keep this change\n");
  git("add", "staged.txt");
  const index = join(cwd, ".git", "index");
  const staged = readFileSync(index);
  const run = spawnSync("python3", ["-I", "-B", join(root, "tests/eval-window-assumptions.py")], {
    encoding: "utf8", timeout: 120_000, env: { ...gitEnv, GIT_INDEX_FILE: index },
  });
  assert.deepEqual(readFileSync(index), staged);
  assert.ifError(run.error);
  assert.equal(run.status, 0, run.stdout + run.stderr);
});
