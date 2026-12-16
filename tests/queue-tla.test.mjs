// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import test from "node:test";

test("TLA comparison requires complete, attributed typed evidence", () => {
  const result = spawnSync("python3", ["-B", fileURLToPath(new URL("./queue-tla-unit.py", import.meta.url))], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});

test("TLA comparison revalidates inputs and normalizes missing prerequisites", () => {
  const result = spawnSync("python3", ["-B", fileURLToPath(new URL("./queue-tla-freshness.py", import.meta.url))], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});
