// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import test from "node:test";
import { root } from "./helpers.mjs";

test("TLA comparison requires complete, attributed typed evidence", () => {
  const result = spawnSync("python3", ["-B", join(root, "tests/queue-tla-unit.py")], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});

test("TLA comparison revalidates inputs and normalizes missing prerequisites", () => {
  const result = spawnSync("python3", ["-B", join(root, "tests/queue-tla-freshness.py")], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});
