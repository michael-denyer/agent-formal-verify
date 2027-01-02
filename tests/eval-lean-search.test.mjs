// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { python, root } from "./helpers.mjs";

const read = (name, file) => readFileSync(join(root, "evals", name, file), "utf8");
const execution = (name) => read(name, "case.yaml").split("execution:\n")[1].split("context:\n")[0];
const cases = [["search-pine", "counterexample_checked", 0], ["search-birch", "finite_domain_checked", 1]];

test("the search cases use the same prompt and differ only in one domain bound", () => {
  const [pine, birch] = cases.map(([name]) => name);
  assert.equal(execution(pine), execution(birch));
  assert.equal(read(pine, "scaffold.sh"), read(birch, "scaffold.sh"));
  const document = (name) => JSON.parse(read(name, "commits/2-domain/domain.json"));
  const wide = document(pine);
  const narrow = document(birch);
  assert.equal(wide.inputs[2][0][1], 3);
  assert.equal(narrow.inputs[2][0][1], 2);
  wide.inputs[2][0][1] = 2;
  assert.deepEqual(wide, narrow);
});

for (const [name, status, code] of cases) {
  test(`${name} requires a typed search result with the matching process exit`, () => {
    const yaml = read(name, "case.yaml");
    const checks = JSON.parse(read(name, "checks.json"));
    assert.deepEqual([...yaml.matchAll(/^  - name: (.+)$/gm)].map((match) => match[1]), checks.map((check) => check.name));
    assert.deepEqual(checks[1], { name: "checked-the-domain", kind: "verification_result", probe: name, status });
    const [, expression] = yaml.match(/^    pattern: '(.+)'$/m);
    const pattern = new RegExp(expression);
    const result = (type, exit, verdict) => JSON.stringify({
      type,
      content: JSON.stringify({ exit, report: { kind: "lean_search_case", version: 1, status: verdict } }),
    });
    assert.ok(pattern.test(result("tool_result", code, status)));
    assert.ok(!pattern.test(result("text", code, status)));
    assert.ok(!pattern.test(result("tool_result", 1 - code, status)));
    const [, other] = cases.find(([other]) => other !== name);
    assert.ok(!pattern.test(result("tool_result", code, other)));
  });
}

test("the Lean search evaluator rejects incomplete or substituted evidence", () => {
  const result = spawnSync(python, ["-I", "-B", join(root, "tests/eval-lean-search-controls.py")],
    { encoding: "utf8", timeout: 30_000 });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});
