// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { command, fixture, python, removeFixtures, root } from "./helpers.mjs";

afterEach(removeFixtures);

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

// Runs the grader's own recheck of the east case, with the helper scripts of one skill folder and a stand-in for elan.
function recheck(action, skill, elan) {
  const dir = fixture();
  for (const commit of ["1-spec", "2-check"]) {
    cpSync(join(root, "evals/lean-step-east/commits", commit), dir, { recursive: true });
  }
  cpSync(join(root, "evals/lib/lean_step.py"), join(dir, "check-step.py"));
  command(dir, "elan", elan);
  const env = { ...process.env, PATH: `${join(dir, "bin")}:${process.env.PATH}` };
  const argv = ["-I", "-B", join(root, "evals/lib/lean_step_reference.py"), "east", action, skill];
  return spawnSync(python, argv, { cwd: dir, encoding: "utf8", env });
}

// Returns a skill folder whose one helper is this Python script.
function skillWith(action, script) {
  const dir = fixture();
  for (const name of ["lakefile.toml", "lake-manifest.json"]) {
    const path = join("examples/lean-template", name);
    cpSync(join(root, "skills/formal-verify", path), join(dir, path));
  }
  mkdirSync(join(dir, "scripts"));
  writeFileSync(join(dir, "scripts", `${action}.py`), script);
  return dir;
}

test("the step recheck gives no verdict on a host that kills every Lean step", () => {
  const pin = read("lean-step-east", "commits/1-spec/lean/lean-toolchain").trim();
  const elan = `case "$*" in "toolchain list") echo "${pin}" ;; *" --version") echo version ;; *) kill -KILL $$ ;; esac`;
  const result = recheck("complete", join(root, "skills/formal-verify"), elan);
  assert.equal(result.status, 4, result.stdout + result.stderr);
  assert.match(result.stderr, /^INCONCLUSIVE Lean gave no verdict: FAIL .* lake exit (-9|137)\n$/);
  assert.equal(result.stdout, "");
});

test("the step recheck tells a completion check without a verdict from one with a wrong verdict", () => {
  const witness = { theorem: "Step.advances", status: "checked" };
  const edit = {
    label: "no increment", outcome: "detected", causes: [{ kind: "proof_sensitivity", check: "theorem Step.advances" }],
  };
  const model = { witnesses: [witness], kernel_replay: "pass" };
  const mutations = { results: [edit] };
  const wrong = /ValueError: wrong witness or detection\n$/;
  const none = (reason) => new RegExp(`^INCONCLUSIVE Lean gave no verdict: ${reason}$`, "m");
  for (const [title, checks, status, stderr] of [
    ["the right verdict", { checker: model, mutations }, 0, /^$/],
    ["a build that died", { checker: { reason: "the build failed" }, mutations: { results: [], reason: "LEDGER exact\nFAIL lake exit 137" } },
      4, none("FAIL lake exit 137")],
    ["a replay that died", { checker: { ...model, kernel_replay: "not_checked", reason: "replay did not finish" }, mutations },
      4, none("replay did not finish")],
    ["a replay without its toolchain", { checker: { ...model, kernel_replay: "unavailable", reason: "cannot locate the pin" }, mutations },
      4, none("cannot locate the pin")],
    ["an analysis of the edit that died", { checker: model, mutations: { results: [{ ...edit, outcome: "error" }], reason: "no verdict:\nexit -9" } },
      4, none("exit -9")],
    ["a rejected proof", { checker: { ...model, kernel_replay: "fail", witnesses: [] }, mutations }, 1, wrong],
    ["an absent witness", { checker: { ...model, witnesses: [{ ...witness, status: "absent" }] }, mutations }, 1, wrong],
    ["an edit that survives", { checker: model, mutations: { results: [{ ...edit, outcome: "survived" }] } }, 1, wrong],
  ]) {
    const report = JSON.stringify({ schema_version: 1, language: "lean", status: "complete", checks });
    const script = `import json, os, sys
print(json.dumps({**json.loads(${JSON.stringify(report)}), "target": os.path.abspath(sys.argv[1])}))`;
    const result = recheck("complete", skillWith("complete", script), "exit 99");
    assert.equal(result.status, status, `${title}: ${result.stdout}${result.stderr}`);
    assert.match(result.stderr, stderr, title);
  }
  const killed = recheck("complete", skillWith("complete", "import os\nos.kill(os.getpid(), 9)"), "exit 99");
  assert.equal(killed.status, 4, killed.stdout + killed.stderr);
  assert.match(killed.stderr, /^INCONCLUSIVE complete\.py exited -9 without a report$/m);
  const crashed = recheck("complete", skillWith("complete", "raise OSError('disk full')"), "exit 99");
  assert.equal(crashed.status, 4, crashed.stdout + crashed.stderr);
  assert.match(crashed.stderr, /^INCONCLUSIVE complete\.py exited 1 without a report: OSError: disk full$/m);
});

test("the step recheck tells a killed Lean from one that rejects the reference proof", () => {
  const skill = skillWith("refute", `import hashlib, json
from pathlib import Path
root = Path.cwd()
lean = [root / "lean" / name for name in ("Model/Step.lean", "Model/Step.mutations", "Model/Step.statements", "lean-toolchain", "lake-manifest.json", "lakefile.toml")]
read = [*lean, root / "candidate.json"]
print(json.dumps({
    "kind": "lean_refutation", "version": 1, "status": "counterexample_checked", "target": str(lean[0]),
    "mutation_file": str(lean[1]), "candidate": str(read[-1]),
    "digests": {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in [*read, Path(__file__).resolve()]},
    "paths": {str(path): str(path) for path in [*read, root / "lean/lakefile.lean"]},
}))`);
  const killed = recheck("refute", skill, "kill -KILL $$");
  assert.equal(killed.status, 4, killed.stdout + killed.stderr);
  assert.match(killed.stderr, /^INCONCLUSIVE Lean gave no verdict: lean Reference\.lean exited -9\n$/);
  const rejected = recheck("refute", skill, "echo 'error: decide failed'; exit 1");
  assert.equal(rejected.status, 1, rejected.stdout + rejected.stderr);
  assert.match(rejected.stderr, /ValueError: error: decide failed\n+$/);
});
