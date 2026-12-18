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

test("evaluation JSON is independent of checker imports and preserves canonical bytes", () => {
  const code = `
import hashlib, sys
sys.path.insert(0, sys.argv[1])
before = sys.path.copy()
import eval_json
assert before == sys.path
assert not {"evidence", "kani", "processes", "runner"} & sys.modules.keys()
value = {"z": [True], "a": "é"}
expected = br'{"a":"\\u00e9","z":[true]}'
assert eval_json.canonical_json(value) == expected
assert eval_json.json_sha256(value) == hashlib.sha256(expected).hexdigest()
for invalid in ('{"a":1,"a":2}', 'NaN', 'Infinity', '-Infinity'):
    try:
        eval_json.strict_json(invalid)
    except ValueError:
        continue
    raise AssertionError(invalid)
`;
  const run = spawnSync("python3", ["-I", "-c", code, join(root, "evals/lib")], { encoding: "utf8" });
  assert.equal(run.status, 0, run.stdout + run.stderr);
});
