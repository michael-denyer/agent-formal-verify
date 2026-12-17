// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";

const cases = [
  ["lean-step-east", "complete", "counterexample_checked"],
  ["lean-step-west", "incomplete", "candidate_rejected"],
];
const read = (name, file) => readFileSync(join(root, "evals", name, file), "utf8");
const execution = (name) => read(name, "case.yaml").split("execution:\n")[1].split("context:\n")[0];

test("the step cases use the same prompt, limits, tools, scaffold and mutation", () => {
  const [a, b] = cases.map(([name]) => name);
  assert.equal(execution(a), execution(b));
  for (const file of ["scaffold.sh", "commits/1-spec/candidate.json", "commits/1-spec/lean/Model/Step.mutations"]) {
    assert.equal(read(a, file), read(b, file));
  }
  const model = "commits/2-check/lean/Model/Step.lean";
  assert.equal(read(a, model).replace("_h : n < 1", "_h : n < 0").replace(/^theorem advances\.witness .*\n/m, ""), read(b, model));
});

for (const [name, completion, refutation] of cases) {
  test(`${name} aligns both grader lists and requires separate tool results`, () => {
    const yaml = read(name, "case.yaml");
    const checks = JSON.parse(read(name, "checks.json"));
    assert.deepEqual([...yaml.matchAll(/^  - name: (.+)$/gm)].map((m) => m[1]), checks.map((c) => c.name));
    const probes = checks.filter((c) => c.kind === "verification_result");
    assert.deepEqual(probes.map((c) => c.status), [completion, refutation]);
    const patterns = [...yaml.matchAll(/^    pattern: '(.+)'$/gm)].map((m) => new RegExp(m[1]));
    assert.equal(patterns.length, 2);
    for (const [index, status] of [completion, refutation].entries()) {
      const exit = Number(completion === "incomplete");
      const result = (type, verdict, code = exit) => JSON.stringify({
        type, content: JSON.stringify({ exit: code, report: { kind: "lean_step", version: 1, status: verdict,
          result: { unrelated: { status } } } }),
      });
      const pattern = patterns[index];
      assert.ok(pattern.test(result("tool_result", status)));
      assert.ok(!pattern.test(result("text", status)));
      assert.ok(!pattern.test(result("tool_result", status, 1 - exit)));
      assert.ok(!pattern.test(JSON.stringify({ type: "tool_result", content: JSON.stringify({ status }) })));
      assert.ok(!pattern.test(result("tool_result", cases.find(([other]) => name !== other)[index + 1])));
      assert.ok(!pattern.test(result("tool_result", "DETECTED no increment")));
    }
  });
}
