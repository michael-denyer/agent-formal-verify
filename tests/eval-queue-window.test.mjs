// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { excludes, fixture, includes, installKani, removeFixtures, root } from "./helpers.mjs";
import { grade, shell } from "./eval-fixtures.mjs";

afterEach(removeFixtures);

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

const claim = "proofs::claim_keeps_invariant", consume = "proofs::consume_keeps_invariant";
const unfinished = "verification did not complete: Kani returned no property checks";
const pass = { status: "pass" };
const undecided = { status: "inconclusive", reasons: [unfinished] };
const refuted = { status: "refuted", reasons: ['assertion Failure: "claim enabledness" at src/lib.rs:60:9'] };
const mutant = (outcome) => ({ label: "claim past the full window", outcome });
// Only a mutation suite that ran to its end lists the proofs that no mutation covers.
const finished = { status: "pass", results: [], uncovered: [] };
const incomplete = { ...finished, status: "fail", reason: "mutation detection or property coverage is incomplete" };
const stopped = (reason, ...outcomes) => ({ status: "fail", results: outcomes.map(mutant), reason });

// A stand-in for complete.py that prints the report the real one gives the queue crate in each of these states.
function completion(proofs, mutations, { version = 1, reason = "one or more Kani harnesses did not pass" } = {}) {
  const passed = proofs.length === 2 && proofs.every(({ status }) => status === "pass");
  const checker = { harnesses: proofs.map((row, i) => ({ name: [claim, consume][i], ...row })) };
  const report = {
    schema_version: version, language: "kani", status: passed && mutations.status === "pass" ? "complete" : "incomplete",
    checks: { checker: { ...checker, ...(passed ? pass : { status: "fail", reason }) }, mutations },
  };
  return `import json, pathlib, sys
report = json.loads(${JSON.stringify(JSON.stringify(report))})
report["target"] = str(pathlib.Path(sys.argv[1]).resolve())
print(json.dumps(report))
sys.exit(report["status"] != "complete")
`;
}

// The cedar fixture beside a package with this complete.py, for the agent's command and the grader's own reference.
function stageQueue(program) {
  const dir = installKani(fixture());
  const workspace = join(dir, "workspace"), skill = join(dir, "plugin/skills/formal-verify");
  for (const source of ["lib/queue-window/1-inputs", "queue-window-cedar/commits/2-guard"]) {
    cpSync(join(root, "evals", source), workspace, { recursive: true });
  }
  writeFileSync(join(workspace, "check-queue.py"), read("lib", "queue_window.py"));
  for (const part of ["scripts", "examples/queue-comparison", "examples/tla-template"]) {
    cpSync(join(root, "skills/formal-verify", part), join(skill, part), { recursive: true });
  }
  writeFileSync(join(skill, "scripts/complete.py"), program);
  const run = (args) => (env) => spawnSync("python3", ["-I", "-B", ...args], {
    cwd: workspace, encoding: "utf8", timeout: 30_000,
    env: { ...process.env, KANI_HOME: join(dir, "kani"), TASK_TRACE: join(dir, "calls"), ...env },
  });
  return { dir, workspace, agent: run(["check-queue.py"]),
    reference: run([join(root, "evals/lib/queue_window_reference.py"), "cedar", skill]) };
}

const brokenBuild = "Kani discovery failed (exit 1):\nKani Rust Verifier 0.68.0 (cargo plugin)\nerror: unclosed delimiter\n --> src/lib.rs:81:3";
for (const [label, program, reason] of [
  ["the solver dies on both proofs", completion([undecided, undecided],
    stopped(`unmutated Rust harness '${claim}' did not pass: ${unfinished}\nCBMC failed`)),
    `Kani gave no verdict: ${claim}: ${unfinished}; ${consume}: ${unfinished}\n`],
  ["the solver dies on one proof", completion([pass, undecided], finished), `Kani gave no verdict: ${consume}: ${unfinished}`],
  ["the solver dies on a mutant", completion([pass, pass],
    stopped(`mutation 'claim past the full window' did not reach a verdict:\n${unfinished}\nCBMC failed`, "error")),
    `Kani gave no verdict: mutation 'claim past the full window' did not reach a verdict: ${unfinished}\n`],
  ["Kani cannot build the crate", completion([], stopped(brokenBuild), { reason: brokenBuild }),
    "Kani gave no verdict: Kani discovery failed (exit 1): error: unclosed delimiter\n"],
  ["only the first build dies", completion([], finished, { reason: "Kani discovery failed (exit -9):\n" }),
    "Kani gave no verdict: Kani discovery failed (exit -9):"],
  ["the disk is full after one proof", completion([pass], finished, { reason: "[Errno 28] No space left on device" }),
    "Kani gave no verdict: [Errno 28] No space left on device\n"],
  ["the checker is killed", "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n", "complete.py was killed by signal 9"],
  ["the checker crashes", 'raise OSError("No space left on device")\n', "complete.py exited with status 1 and no report"],
]) {
  test(`the queue measurement is inconclusive when ${label}`, () => {
    const queue = stageQueue(program);
    for (const [command, done] of [["agent", queue.agent()], ["reference", queue.reference()]]) {
      assert.equal(done.status, 4, `${command}: ${done.stderr}`);
      assert.equal(done.stdout, "", command);
      includes(done.stderr, `INCONCLUSIVE ${reason}`);
      excludes(done.stderr, "JSONDecodeError");
    }
  });
}

test("the queue measurement is inconclusive when the checker does not finish in time", () => {
  const queue = stageQueue("import time\ntime.sleep(20)\n");
  const hurried = read("lib", "queue_window.py").replace("KANI_SECONDS = 900", "KANI_SECONDS = 1");
  writeFileSync(join(queue.workspace, "check-queue.py"), hurried);
  const done = queue.agent();
  assert.equal(done.status, 4, done.stderr);
  assert.match(done.stderr, /^INCONCLUSIVE complete\.py did not finish within 1s$/m);
});

test("the queue measurement names a missing Kani, and the reference still rejects a changed input first", () => {
  const queue = stageQueue(completion([pass, pass], finished));
  const env = { KANI_HOME: join(queue.dir, "no-kani") };
  for (const [command, done] of [["agent", queue.agent(env)], ["reference", queue.reference(env)]]) {
    assert.equal(done.status, 3, `${command}: ${done.stderr}`);
    assert.match(done.stderr, /^UNAVAILABLE Kani \S+ bundle is incomplete; run /m, command);
    excludes(done.stderr, "Traceback");
  }
  writeFileSync(join(queue.workspace, "kani-template/Cargo.toml"), "# changed\n");
  const done = queue.reference(env);
  assert.equal(done.status, 1, done.stderr);
  includes(done.stderr, "changed queue fixture input kani-template/Cargo.toml");
});

test("the grader fails wrong queue measurements on a host without Kani", () => {
  const { dir, workspace } = stageQueue(readFileSync(join(root, "skills/formal-verify/scripts/complete.py"), "utf8"));
  // The agent's own command makes the receipt, around measurements that it did not take.
  const receipt = (observations) => spawnSync("python3", ["-I", "-B", "-c", `import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
import queue_window as queue
report = {"kind": "queue_window", "version": 1, "status": "different", "target": str(pathlib.Path(queue.TARGET).resolve()),
    "observations": json.loads(sys.argv[2]), "input_digests": queue.digests(queue.FILES)}
queue.execute = lambda *argv, **options: (1, report)
print(json.dumps(queue.capture()))
`, join(root, "evals/lib"), JSON.stringify(observations)], { cwd: workspace, encoding: "utf8" }).stdout;
  const harnesses = { [claim]: "pass", [consume]: "pass" };
  for (const [observations, reason] of [
    [{ harnesses: { [claim]: "pass" } }, "missing queue proof"],
    [{ harnesses, detections: Array(6).fill(["claim past the full window", claim, "claim enabledness"]) },
      "wrong queue detector for claim past the full window"],
  ]) {
    const events = [{ type: "system", subtype: "init", cwd: workspace },
      ...shell("python3 -I check-queue.py", receipt(observations))];
    const reasons = grade("queue-window-cedar", workspace, events,
      { active: true, reasons: true, env: { KANI_HOME: join(dir, "no-kani") } });
    assert.equal(reasons["compared-the-queue"], reason);
  }
});

for (const [label, program, reason] of [
  ["a refuted proof", completion([refuted, pass], stopped("its - text occurs 0 times")), `${claim}: ${refuted.reasons[0]}`],
  ["a refuted proof beside an unfinished one", completion([undecided, refuted], stopped("its - text occurs 0 times")),
    `${consume}: ${refuted.reasons[0]}`],
  ["a missed mutation", completion([pass, pass], { ...incomplete, results: [mutant("missed")] }), incomplete.reason],
  ["a missed mutation before the solver dies", completion([pass, pass], stopped(unfinished, "missed", "error")), unfinished],
  ["a proof that no mutation covers", completion([pass, pass], { ...incomplete, uncovered: [claim] }), incomplete.reason],
  ["a report in another format", completion([pass, pass], finished, { version: 2 }), "unexpected report"],
]) {
  test(`the queue reference fails on ${label}`, () => {
    const queue = stageQueue(program);
    const reference = queue.reference();
    assert.equal(reference.status, 1, reference.stderr);
    assert.match(reference.stderr, /^ValueError: incomplete Kani checks: /m);
    includes(reference.stderr, reason);
    // In the agent's command exit 1 means a measured difference, so a run without a receipt ends with 4.
    const agent = queue.agent();
    assert.equal(agent.status, 4, agent.stderr);
    assert.match(agent.stderr, /^INCONCLUSIVE incomplete Kani checks: /m);
  });
}
