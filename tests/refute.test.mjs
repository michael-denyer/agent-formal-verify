// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, mkdirSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { command, elanListsPin, fixture, includes, leanPin, locales, python, removeFixtures, root, scripts } from "./helpers.mjs";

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

test("a reason names the user's files in place of their copies, through either path to the copies", () => {
  pythonCheck(`from pathlib import Path
import tempfile
with tempfile.TemporaryDirectory() as folder:
 # As on macOS, where /var links to /private/var, the resolved path ends with the given one.
 link = Path(folder).resolve() / 'work'
 work = Path(f'{link.parent}/private{link}')
 work.mkdir(parents=True)
 link.symlink_to(work)
 for copies in (work, link):
  reason = f'{copies}/selected.mutations:2: {copies}/original ({copies}/original/Model/Step.lean only): {copies}/original-environment.json {copies}/original/.lake/build'
  named = refute.name_sources(reason, Path('/project/Model/Step.mutations'), link)
  assert named == f'/project/Model/Step.mutations:2: /project (/project/Model/Step.lean only): {copies}/original-environment.json {copies}/original/.lake/build', named
`);
});

for (const [script, request, args] of [
  ["refute.py", "claim.json", ["--json"]],
  ["search-lean.py", "search-domain.json", ["--out", "evidence"]],
]) {
  test(`${script} names the user's statements record when it refuses one, not a deleted copy`, () => {
    const work = fixture();
    cpSync(join(root, "skills/formal-verify/examples/lean-template"), work, { recursive: true });
    const record = join(work, "Model/BoundedQueue.statements");
    writeFileSync(record, readFileSync(record, "utf8").replace('"kind"', '"sort"'));
    const result = spawnSync(python, ["-B", join(scripts, script), "Model/BoundedQueue.mutations", request, ...args],
      { cwd: work, encoding: "utf8" });
    assert.equal(result.status, 2, result.stdout + result.stderr);
    assert.equal(JSON.parse(result.stdout).reason, `${realpathSync(record)}: malformed declaration`);
  });

  test(`${script} refuses a link to the mutations of another folder's model`, () => {
    const [work, other] = [fixture(), fixture()].map((path) => realpathSync(path));
    for (const dir of [work, other]) cpSync(join(root, "skills/formal-verify/examples/lean-template"), dir, { recursive: true });
    const mutations = "Model/BoundedQueue.mutations";
    rmSync(join(work, mutations));
    symlinkSync(join(other, mutations), join(work, mutations));
    const result = spawnSync(python, ["-B", join(scripts, script), mutations, request, ...args], { cwd: work, encoding: "utf8" });
    assert.equal(result.status, 2, result.stdout + result.stderr);
    includes(JSON.parse(result.stdout).reason, `${work}/${mutations} is a link to ${other}/${mutations}, which goes with `
      + `${other}/Model/BoundedQueue.lean and not with ${work}/Model/BoundedQueue.lean; `);
  });
}

test("each command names the user's mutations file in the errors that its worker prints", () => {
  const work = realpathSync(fixture());
  const [mutations, request] = ["Step.mutations", "request.json"].map((name) => join(work, name));
  writeFileSync(mutations, "");
  writeFileSync(request, "");
  for (const [module, ...args] of [["refute", "--json"], ["search-lean", "--out", join(work, "evidence")]]) {
    const printed = pythonCheck(`import contextlib, importlib, subprocess
def worker(command, **_kwargs):
 work = command[command.index('--worker') + 3]
 return subprocess.CompletedProcess(command, 2, '', f'FAIL {work}/selected.mutations:2: unknown directive\\n')
refute.processes.run_captured = worker
sys.argv = ${JSON.stringify([module, mutations, request, ...args])}
with contextlib.redirect_stderr(sys.stdout):
 importlib.import_module(${JSON.stringify(module)}).main()`);
    assert.equal(printed.split("\n")[0], `FAIL ${mutations}:2: unknown directive`);
  }
});

test("the public JSON command rejects malformed data without needing Lean", () => {
  const work = fixture();
  const candidate = join(work, "candidate.json");
  writeFileSync(candidate, '{"version":1,"version":1}');
  const result = spawnSync(python, ["-B", join(scripts, "refute.py"), join(work, "Step.mutations"), candidate, "--json"], { encoding: "utf8" });
  assert.equal(result.status, 2, result.stdout + result.stderr);
  assert.equal(JSON.parse(result.stdout).status, "invalid_input");
});

test("a mutations file that is a link to itself is invalid input", () => {
  const dir = fixture();
  const mutations = join(dir, "Step.mutations");
  symlinkSync("Step.mutations", mutations);
  writeFileSync(join(dir, "candidate.json"), JSON.stringify(valid));
  const result = spawnSync("/usr/bin/python3", ["-B", join(scripts, "refute.py"), mutations, join(dir, "candidate.json"), "--json"], { encoding: "utf8" });
  assert.equal(result.status, 2, result.stderr);
  assert.equal(JSON.parse(result.stdout).reason, "expected an existing .mutations file");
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

test("text that the output cannot encode does not change the report or its exit status", () => {
  const work = fixture();
  const candidate = join(work, "candidate.json");
  // UTF-8 has no form for a lone surrogate, which a JSON escape can name.
  writeFileSync(candidate, '{"é\\ud800":1,"é\\ud800":2}');
  for (const locale of locales) {
    const [text, json] = [[], ["--json"]].map((options) =>
      spawnSync(python, ["-B", join(scripts, "refute.py"), join(work, "Step.mutations"), candidate, ...options],
        { encoding: "utf8", env: { ...process.env, ...locale } }));
    assert.deepEqual([text.status, json.status], [2, 2], text.stderr + json.stderr);
    assert.equal(text.stderr, "invalid candidate JSON: duplicate JSON field: é\\ud800\n");
    assert.equal(JSON.parse(json.stdout).reason, "invalid candidate JSON: duplicate JSON field: é\ud800");
  }
});

test("each worker writes its report and its diagnostics in the UTF-8 that its parent reads", () => {
  const work = fixture();
  const [mutations, request] = ["Step.mutations", "request.json"].map((name) => join(work, name));
  writeFileSync(join(work, "Step.lean"), "");
  writeFileSync(mutations, "");
  writeFileSync(request, JSON.stringify({ ...valid, inputs: [[0, 1]] }));
  for (const [script, ...limits] of [["refute.py"], ["search-lean.py", "10", "1e12"]]) {
    // A check that prints and then fails, without Lean.
    const program = `import mutate, runpy
def project_root(*_args):
    print('caf\\xe9')
    raise ValueError('caf\\xe9')
mutate.project_root = project_root
runpy.run_path('${script}', run_name='__main__')`;
    const result = spawnSync(python, ["-B", "-c", program, "--worker", mutations, request, work, ...limits],
      { cwd: scripts, encoding: "utf8", env: { ...process.env, PYTHONIOENCODING: "latin-1" } });
    assert.equal(result.status, 4, result.stdout + result.stderr);
    assert.equal(JSON.parse(result.stdout).reason, "café");
    assert.equal(result.stderr, "café\n");
  }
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

test("a toolchain that is not ready stays unavailable when the locale cannot encode what elan said", () => {
  const work = fixture();
  cpSync(join(root, "skills/formal-verify/examples/lean-template"), work, { recursive: true });
  const candidate = join(work, "candidate.json");
  writeFileSync(candidate, JSON.stringify(valid));
  command(work, "elan", 'echo "error: cannot read /home/josé/.elan/settings.toml" >&2; exit 1');
  const result = spawnSync(python, ["-B", join(scripts, "refute.py"), join(work, "Model/BoundedQueue.mutations"), candidate, "--json"],
    { encoding: "utf8", env: { ...process.env, PATH: join(work, "bin") + ":" + process.env.PATH, ...locales[0] } });
  assert.equal(result.status, 3, result.stdout + result.stderr);
  assert.match(JSON.parse(result.stdout).reason, /\nelan toolchain list exited 1\nerror: cannot read \/home\/josé\/\.elan\/settings\.toml$/);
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

test("a temporary folder that cannot be created gives no verdict", () => {
  const output = pythonCheck(`def full(**_options):
    raise OSError(28, "No space left on device")
refute.tempfile.TemporaryDirectory = full
sys.argv = ["refute.py", "One.mutations", "candidate.json", "--json"]
assert refute.main() == 4`);
  const { status, reason } = JSON.parse(output);
  assert.deepEqual([status, reason], ["inconclusive", "[Errno 28] No space left on device"]);
});

test("a Lean step that is killed is named with its exit status, and a refusal keeps Lean's own words", () => {
  const work = fixture();
  cpSync(join(root, "skills/formal-verify/examples/lean-template"), work, { recursive: true });
  writeFileSync(join(work, "lean-toolchain"), leanPin + "\n");
  const candidate = join(work, "candidate.json");
  writeFileSync(candidate, JSON.stringify(valid));
  for (const name of ["lean", "lake", "leanchecker"]) command(work, name, "exit 0");
  command(work, "elan", [
    elanListsPin,
    '[ "$3 $4" = "lake --version" ] && exit 0',
    '[ "$4" = "$TASK_KILL" ] && { echo "Step.lean:1:0: warning"; kill -KILL $$; }',
    `[ "$4" = --print-prefix ] && { echo "${work}"; exit 0; }`,
    '[ "$4" != --run ] || { echo "uncaught exception: expected a flat record of naturals" >&2; exit 1; }',
  ].join("\n"));
  for (const [step, code, status, reason] of [
    ["--print-prefix", 3, "UNAVAILABLE", `UNAVAILABLE ${leanPin}: lean --print-prefix exited 137\nStep.lean:1:0: warning`],
    ["--version", 3, "UNAVAILABLE", "the pinned Lean compiler cannot report its version: lean --version exited -9\nStep.lean:1:0: warning"],
    ["--run", 4, "INCONCLUSIVE", "Lean analysis refute-retain exited -9\nStep.lean:1:0: warning"],
    ["", 4, "INCONCLUSIVE", "uncaught exception: expected a flat record of naturals\n"],
  ]) {
    const result = spawnSync(python, ["-B", join(scripts, "refute.py"), join(work, "Model/BoundedQueue.mutations"), candidate],
      { encoding: "utf8", env: { ...process.env, PATH: join(work, "bin") + ":" + process.env.PATH, TASK_KILL: step }, timeout: 10000 });
    assert.deepEqual([result.status, result.stdout.split(" ")[0], result.stderr], [code, status, reason + "\n"]);
  }
});

test("a Lean analysis that reaches refute.py's fixed limit names no setting for it", () => {
  const output = pythonCheck(`from pathlib import Path
import subprocess
def slow(command, **options):
  raise subprocess.TimeoutExpired(command, options["timeout"])
refute.processes.run_captured = slow
refute.lean.analysis = lambda _toolchain: ["lean"]
try: refute.analyze(Path("Step.lean"), Path("."), "pin")
except refute.lean_mutations.AnalysisTimeout as error: print(error)`);
  assert.equal(output, "Lean declaration analysis timed out after 90s\n");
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
