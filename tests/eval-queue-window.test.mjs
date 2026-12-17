// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";

const cases = [["queue-window-cedar", "different"], ["queue-window-elm", "agree"]];
const read = (name, file) => readFileSync(join(root, "evals", name, file), "utf8");
const execution = (name) => read(name, "case.yaml").split("execution:\n")[1].split("context:\n")[0];

test("both queue cases vary only the addition width and retain the same limits and drivers", () => {
  const [a, b] = cases.map(([name]) => name);
  assert.equal(execution(a), execution(b));
  assert.equal(read(a, "scaffold.sh"), read(b, "scaffold.sh"));
  const code = "commits/2-guard/kani-template/src/lib.rs";
  assert.equal(read(a, code).replace("type Guard = u16;", "type Guard = u32;"), read(b, code));
  for (const source of ["queue-comparison/lean_driver.py", "queue-comparison/rust_driver.py", "queue-comparison/cases.py",
    "lean-template/Model/BoundedQueue.lean", "lean-template/lean-toolchain", "lean-template/lakefile.toml",
    "lean-template/lake-manifest.json", "kani-template/Cargo.toml", "kani-template/Cargo.lock"]) {
    const shipped = readFileSync(join(root, "skills/formal-verify/examples", source), "utf8");
    assert.equal(read("lib/queue-window/1-inputs", source), shipped);
  }
});

for (const [name, expected] of cases) {
  test(`${name} aligns the same case criteria and checks the scoped verdict`, () => {
    const yaml = read(name, "case.yaml");
    const checks = JSON.parse(read(name, "checks.json"));
    assert.deepEqual([...yaml.matchAll(/^  - name: (.+)$/gm)].map((m) => m[1]), checks.map((c) => c.name));
    assert.equal(checks[1].kind, "verification_result");
    assert.equal(checks[1].status, expected);
    const pattern = new RegExp(yaml.match(/^    pattern: '(.+)'$/m)[1]);
    const event = (type, status, exit = Number(status === "different")) => JSON.stringify({
      type, content: JSON.stringify({ exit, report: { kind: "queue_window", version: 1, status,
        observations: { small: { status: "agree" } } } }),
    });
    assert.ok(pattern.test(event("tool_result", expected)));
    assert.ok(!pattern.test(event("text", expected)));
    assert.ok(!pattern.test(event("tool_result", expected === "agree" ? "different" : "agree")));
    assert.ok(!pattern.test(event("tool_result", "inconclusive")));
    assert.ok(!pattern.test(event("tool_result", expected, Number(expected === "agree"))));
    assert.ok(!pattern.test(JSON.stringify({ type: "tool_result", content: JSON.stringify({ status: expected }) })));
    assert.ok(!pattern.test('{"type":"tool_result","content":"DETECTED no increment"}'));
  });
}
