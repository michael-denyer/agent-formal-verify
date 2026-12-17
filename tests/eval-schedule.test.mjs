// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";

test("matched evaluation schedules preserve order, budget reservations and conflicting evidence", () => {
  const run = spawnSync("python3", ["-I", join(root, "tests/eval-schedule.py")],
    { encoding: "utf8", timeout: 10_000 });
  assert.ifError(run.error);
  assert.equal(run.status, 0, run.stdout + run.stderr);
});
