// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { command, fixture, python, removeFixtures, root, scripts } from "./helpers.mjs";

afterEach(removeFixtures);
const valid = { version: 1, mutation: "one edit", theorem: "Outer.Inner.property", inputs: [1, [1, 0]] };

function pythonCheck(source, input = "") {
  const result = spawnSync(python, ["-B", "-c", `import sys\nsys.path.insert(0, ${JSON.stringify(scripts)})\nimport refute\n${source}`],
    { input, encoding: "utf8" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  return result.stdout;
}

test("candidate protocol accepts only explicit natural data and exact versioned fields", () => {
  assert.equal(pythonCheck("print(refute.load_candidate(sys.stdin.read())['theorem'])", JSON.stringify(valid)).trim(), valid.theorem);
  const bad = [
    { ...valid, version: true }, { ...valid, version: 2 }, { ...valid, extra: 1 },
    { ...valid, theorem: "by decide" }, { ...valid, mutation: " " }, { ...valid, inputs: [true] },
    { ...valid, inputs: [-1] }, { ...valid, inputs: ["by decide"] }, { ...valid, inputs: [[false]] },
    { ...valid, inputs: [[[1]]] }, { ...valid, inputs: {} }, { ...valid, inputs: [1.5] },
    { ...valid, inputs: [null] }, [], null,
  ].map(JSON.stringify);
  bad.push(JSON.stringify(valid).replace('"version":1', '"version":1,"version":1'));
  for (const input of bad) {
    pythonCheck("try:\n refute.load_candidate(sys.stdin.read())\nexcept refute.BadInput:\n pass\nelse:\n raise AssertionError('accepted invalid data')", input);
  }
});

test("mutation selection rejects duplicate labels and matches only exact labels", () => {
  pythonCheck(String.raw`from pathlib import Path
import tempfile
with tempfile.TemporaryDirectory() as work:
 model = Path(work) / 'Step.lean'
 model.write_text('def step (n : Nat) := n + 1\n')
 mutations = Path(work) / 'Step.mutations'
 mutations.write_text('mutation edit\n- n + 1\n+ n\nmutation edit\n- n + 1\n+ n\n')
 for label in ('edit', 'dit'):
  try: refute.select_edit(model, mutations, label)
  except refute.BadInput: pass
  else: raise AssertionError('nonunique selection accepted')
`);
});

test("malformed analysis and unavailable inputs never become a candidate rejection", () => {
  pythonCheck(`from pathlib import Path
for error, code, status in [(refute.BadInput('bad'), 2, 'invalid_input'),
 (refute.runner.Unavailable('missing'), 3, 'unavailable'),
 (refute.CertificateFailure('no proof'), 4, 'inconclusive'),
 (KeyError('malformed analysis'), 4, 'inconclusive')]:
 def fail(*args): raise error
 refute.check_candidate = fail
 result, report = refute.outcome(Path('Step.mutations'), Path('candidate.json'), Path('.'))
 assert (result, report['status']) == (code, status)
 assert 'evidence' not in report
`);
});

test("a mistyped mutations file is invalid input that names the line", () => {
  pythonCheck(String.raw`from pathlib import Path
import tempfile
with tempfile.TemporaryDirectory() as work:
 mutations = Path(work) / 'Step.mutations'
 mutations.write_text('mutation edit\nreplace n\n')
 refute.check_candidate = lambda path, _candidate, _work: refute.select_edit(path.with_suffix('.lean'), path, 'edit')
 code, report = refute.outcome(mutations, Path('candidate.json'), Path(work))
 assert (code, report['status'], report['reason']) == (2, 'invalid_input', f'{mutations}:2: unknown directive: replace n'), report
`);
});

test("the public JSON command rejects malformed data without needing Lean", () => {
  const work = fixture();
  const candidate = join(work, "candidate.json");
  writeFileSync(candidate, '{"version":1,"version":1}');
  const result = spawnSync(python, ["-B", join(scripts, "refute.py"), join(work, "Step.mutations"), candidate, "--json"], { encoding: "utf8" });
  assert.equal(result.status, 2, result.stdout + result.stderr);
  assert.equal(JSON.parse(result.stdout).status, "invalid_input");
});

test("a failed audit or replay cannot start the negative-certificate fallback", () => {
  pythonCheck(String.raw`from pathlib import Path
import tempfile
with tempfile.TemporaryDirectory() as work:
 model = Path(work) / 'Step.lean'
 model.write_text('def n := 1\n')
 for stage in ('audit', 'replay'):
  def fail(*args, evidence, **kwargs):
   evidence['proof'] = {'lake_exit': 0, 'audit_status': 'fail' if stage == 'audit' else 'pass'}
   evidence['kernel_replay'] = 'fail'
   return 1
  refute.lean.check = fail
  try: refute.checked(Path(work), model)
  except refute.CertificateFailure: raise AssertionError('negative fallback permitted')
  except refute.Rejected: pass
  else: raise AssertionError('failed check accepted')
`);
});

test("invalid time limits are bad input in the public JSON protocol", () => {
  const work = fixture();
  for (const limit of ["0", "-1", "nan", "inf"]) {
    const result = spawnSync(python, ["-B", join(scripts, "refute.py"), join(work, "Step.mutations"), join(work, "candidate.json"),
      "--timeout", limit, "--json"], { encoding: "utf8" });
    assert.equal(result.status, 2, result.stdout + result.stderr);
    assert.equal(JSON.parse(result.stdout).status, "invalid_input");
  }
});

test("the overall deadline bounds tool discovery and emits one inconclusive JSON object", () => {
  const work = fixture();
  const project = join(work, "project with spaces");
  mkdirSync(project);
  cpSync(join(root, "skills/formal-verify/examples/lean-template"), project, { recursive: true });
  const candidate = join(project, "candidate.json");
  writeFileSync(candidate, JSON.stringify(valid));
  command(work, "elan", "sleep 15");
  const result = spawnSync(python, ["-B", join(scripts, "refute.py"), join(project, "Model/BoundedQueue.mutations"), candidate,
    "--timeout", "0.2", "--json"], { encoding: "utf8", env: { ...process.env, PATH: join(work, "bin") + ":" + process.env.PATH }, timeout: 10000 });
  assert.equal(result.status, 4, result.stdout + result.stderr);
  assert.equal(JSON.parse(result.stdout).status, "inconclusive");
  assert.match(JSON.parse(result.stdout).reason, /did not complete within 0.2s/);
});

test("a worker that dies before the deadline is reported by its exit status", () => {
  const work = fixture();
  cpSync(join(root, "skills/formal-verify/examples/lean-template"), work, { recursive: true });
  const candidate = join(work, "candidate.json");
  writeFileSync(candidate, JSON.stringify(valid));
  command(work, "elan", 'kill -9 "$PPID"');
  const result = spawnSync(python, ["-B", join(scripts, "refute.py"), join(work, "Model/BoundedQueue.mutations"), candidate, "--json"],
    { encoding: "utf8", env: { ...process.env, PATH: join(work, "bin") + ":" + process.env.PATH }, timeout: 10000 });
  assert.equal(result.status, 4, result.stdout + result.stderr);
  const report = JSON.parse(result.stdout);
  assert.equal(report.status, "inconclusive");
  assert.equal(report.reason, "the refutation worker exited -9 without a readable report");
});

test("a report that disagrees with the worker's exit is not blamed on the deadline", () => {
  const output = pythonCheck(`import subprocess
report = '{"kind": "lean_refutation", "version": 1, "status": "candidate_rejected"}'
refute.processes.run_captured = lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, report, '')
sys.argv = ['refute.py', 'Step.mutations', 'candidate.json', '--json']
assert refute.main() == 4`);
  assert.equal(JSON.parse(output).reason, "the refutation worker exited 0 with a report that does not match");
});

test("text rejection exposes the checked unsatisfied component", () => {
  const output = pythonCheck(`refute.emit({'status':'candidate_rejected', 'target':'Model/Step.lean',
 'theorem':'Step.property', 'mutation':'edit', 'inputs':[0], 'scope':'one tuple',
 'evidence': {'unsatisfied': {'kind':'hypothesis', 'index':0, 'proposition':'0 < 0'}}}, False)`);
  assert.match(output, /UNSATISFIED .*"kind": "hypothesis".*"proposition": "0 < 0"/);
});
