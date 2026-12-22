// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { test } from "node:test";
import { python, root } from "./helpers.mjs";

test("finite Lean search rejects malformed bounds, excessive domains and incomplete screen output", () => {
  const fixture = join(root, "tests/fixtures/lean-refutation/search-controls.py");
  const result = spawnSync(python, ["-B", fixture], { encoding: "utf8", timeout: 30_000 });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});
