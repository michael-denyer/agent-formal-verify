// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";

for (const [title, script] of [
  ["matched evaluation schedules preserve order, budget reservations and conflicting evidence", "eval-schedule.py"],
  ["historical checker receipts use brokered outputs and preserve edit chronology", "eval-historical-controls.py"],
]) {
  test(title, () => {
    const run = spawnSync("python3", ["-I", join(root, "tests", script)],
      { encoding: "utf8", timeout: 10_000 });
    assert.ifError(run.error);
    assert.equal(run.status, 0, run.stdout + run.stderr);
  });
}
