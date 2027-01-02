// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";

test("strict grading validates the case files and credits the typed forms of a baseline record", () => {
  const run = spawnSync("python3", ["-I", "-B", join(root, "tests/eval-strict-grading.py")], { encoding: "utf8", timeout: 60_000 });
  assert.ifError(run.error);
  assert.equal(run.status, 0, run.stdout + run.stderr);
});

test("evaluation JSON is independent of checker imports and refuses ambiguous values", () => {
  const code = `
import sys
sys.path.insert(0, sys.argv[1])
before = sys.path.copy()
import eval_json
assert before == sys.path
assert not {"evidence", "kani", "processes", "runner"} & sys.modules.keys()
assert eval_json.strict_json('{"z":[true],"a":"é"}') == {"z": [True], "a": "é"}
for invalid in ('{"a":1,"a":2}', 'NaN', 'Infinity', '-Infinity'):
    try:
        eval_json.strict_json(invalid)
    except ValueError:
        continue
    raise AssertionError(invalid)
`;
  const run = spawnSync("python3", ["-I", "-B", "-c", code, join(root, "evals/lib")], { encoding: "utf8" });
  assert.equal(run.status, 0, run.stdout + run.stderr);
});
