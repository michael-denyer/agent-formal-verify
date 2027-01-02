// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";

test("verification evidence binds result, exit, target, selected inputs and independent replay", { timeout: 65_000 }, () => {
  const run = spawnSync("python3", ["-I", "-B", join(root, "tests/eval-verification-results.py")],
    { encoding: "utf8", timeout: 60_000 });
  assert.ifError(run.error);
  assert.equal(run.status, 0, run.stdout + run.stderr);
});
