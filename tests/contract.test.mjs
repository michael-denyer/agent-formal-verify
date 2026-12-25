// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { copyFileSync, mkdtempSync, readFileSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { locales } from "./helpers.mjs";
import { freshProbe, observedWindow, variants } from "./window-fixture.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const skill = join(root, "skills", "formal-verify");
const script = join(skill, "scripts", "contract.py");
const example = join(skill, "examples", "receive-window-contract");
const run = (cwd, ...args) => spawnSync("python3", [script, ...args], { cwd, encoding: "utf8" });

function fixture(t) {
  const cwd = mkdtempSync(join(tmpdir(), "formal-contract-"));
  t.after(() => rmSync(cwd, { recursive: true, force: true }));
  return cwd;
}

function outcome(result, status, pattern) {
  assert.ifError(result.error);
  assert.equal(result.status, status, result.stdout + result.stderr);
  assert.match(result.stdout, pattern);
  return result.stdout;
}

function record(cwd) {
  return outcome(run(cwd, "record", "cases.json"), 0, /^RECORDED [\da-f]{64}\n$/).trim().split(" ")[1];
}

function check(cwd, digest, probeCode) {
  return run(cwd, "check", "cases.json", digest, "--", "python3", "-c", probeCode);
}

test("the receive-window contract catches either upper-edge regression after the base moves", (t) => {
  const cwd = fixture(t);
  for (const file of ["cases.json", "probe.py"]) copyFileSync(join(example, file), join(cwd, file));
  const digest = record(cwd);
  const buggy = readFileSync(join(root, "evals", "lean-receive-window", "commits", "5-name-last-sequence-number", "window.py"), "utf8");
  const sourcePath = join(cwd, "window.py");
  const stamp = new Date("2026-01-01T00:00:00Z");
  const writeWindow = (source) => {
    writeFileSync(sourcePath, source);
    utimesSync(sourcePath, stamp, stamp);
  };
  writeWindow(buggy);
  const staleCache = mkdtempSync(join(cwd, "primed-cache-"));
  const cached = spawnSync("python3", ["-E", "-X", `pycache_prefix=${staleCache}`, "-c", "import window"], { cwd, encoding: "utf8" });
  assert.equal(cached.status, 0, cached.stderr);
  const probeCache = mkdtempSync(join(cwd, "pycache-"));
  const checkWindow = (...options) => run(cwd, "check", "cases.json", digest, "--", "python3", "-B", ...options, "probe.py");
  const freshSource = ["-X", `pycache_prefix=${probeCache}`];

  const inclusive = outcome(checkWindow(...freshSource), 1, /^CONTRADICTION 3\/3 cases differed/);
  assert.match(inclusive, /'slid_window': expected .*true, false, false.*"last": 9.*observed .*true, true, false.*"last": 10/);

  // The stale .pyc still matches both the source size and timestamp after this edit.
  const exclusiveOnly = buggy.replace("seq <= self.last()", "seq <  self.last()");
  assert.equal(exclusiveOnly.length, buggy.length);
  writeWindow(exclusiveOnly);
  const stale = outcome(checkWindow("-E", "-X", `pycache_prefix=${staleCache}`), 1, /^CONTRADICTION 3\/3 cases differed/);
  assert.equal(stale, inclusive);
  const exclusive = outcome(checkWindow(...freshSource), 1, /^CONTRADICTION 3\/3 cases differed/);
  assert.match(exclusive, /'slid_window': expected .*true, false, false.*"last": 9.*observed .*true, false, false.*"last": 10/);

  const fixed = buggy.replace("return self.base + self.size\n", "return self.base + self.size - 1\n");
  writeWindow(fixed);
  outcome(checkWindow(...freshSource), 0, /^PASS 3\/3 recorded cases matched/);
});

test("a probe receives inputs only and an edited expectation cannot pass with the pre-edit digest", (t) => {
  const cwd = fixture(t);
  writeFileSync(join(cwd, "cases.json"), JSON.stringify({ sample: { input: { first: 1, second: 2 }, expected: 1 } }));
  const digest = record(cwd);
  const probe = "import json, sys; inputs = json.load(sys.stdin); assert inputs == {'sample': {'first': 1, 'second': 2}}; print('{\"sample\": 1}')";
  outcome(check(cwd, digest, probe), 0, /^PASS 1\/1 recorded cases matched/);

  writeFileSync(join(cwd, "cases.json"), JSON.stringify({ sample: { input: { first: 1, second: 2 }, expected: 2 } }));
  const changed = check(cwd, digest, "import sys; sys.exit('probe ran after digest mismatch')");
  outcome(changed, 2, /^INVALID contract file changed since record/);
  assert.equal(changed.stderr, "");
});

test("a probe returning 2.0 contradicts an expected integer 2", (t) => {
  const cwd = fixture(t);
  writeFileSync(join(cwd, "cases.json"), JSON.stringify({ half: { input: 4, expected: 2 } }));
  const digest = record(cwd);
  const probe = "import json, sys; print(json.dumps({'half': json.load(sys.stdin)['half'] / 2}))";
  outcome(check(cwd, digest, probe), 1, /^CONTRADICTION 1\/1 cases differed\n  'half': expected 2, observed 2\.0\n$/);
});

test("a contradiction in a case that the locale cannot encode is still a contradiction", (t) => {
  const cwd = fixture(t);
  writeFileSync(join(cwd, "cases.json"), JSON.stringify({ "length ≥ capacity": { input: 0, expected: false } }));
  const args = ["check", "cases.json", record(cwd), "--", "python3", "-c", "import sys; print(sys.stdin.read().replace('0', 'true'))"];
  for (const locale of locales) {
    const result = spawnSync("python3", [script, ...args], { cwd, encoding: "utf8", env: { ...process.env, ...locale } });
    outcome(result, 1, /^CONTRADICTION 1\/1 cases differed\n  'length ≥ capacity': expected false, observed true\n$/);
  }
});

test("missing, malformed and inconclusive checks have distinct results", (t) => {
  const cwd = fixture(t);
  outcome(run(cwd, "record", "cases.json"), 4, /^MISSING contract file/);
  writeFileSync(join(cwd, "cases.json"), '{"sample": {"input": 0, "expected": 1, "expected": 2}}');
  outcome(run(cwd, "record", "cases.json"), 2, /^INVALID .*duplicate .*'expected'/);
  writeFileSync(join(cwd, "cases.json"), '{"sample": {"input": 0, "expected": true}}');
  const digest = record(cwd);

  outcome(check(cwd, digest, "print('{}')"), 4, /^MISSING observations for 'sample'/);
  outcome(check(cwd, digest, "print('diagnostics go to stderr')"), 2, /^INVALID probe output/);
  outcome(check(cwd, digest, "print('{\"typo\": true}')"), 2, /^INVALID probe returned unknown cases/);
  outcome(check(cwd, digest, "print('{\"sample\": true}'); raise SystemExit(1)"), 3, /^INCONCLUSIVE probe exited 1/);
  const binaryOutput = "import sys; sys.stdout.buffer.write(bytes([255]))";
  outcome(check(cwd, digest, binaryOutput), 2, /^INVALID probe output/);
  outcome(check(cwd, digest, `${binaryOutput}; raise SystemExit(1)`), 3, /^INCONCLUSIVE probe exited 1/);
  outcome(check(cwd, digest, "print('{\"sample\": 1}')"), 1, /^CONTRADICTION 1\/1 cases differed/);
});

test("the check shows the probe's diagnostics while it runs, and its answer stays the same when their reader leaves", async (t) => {
  const cwd = fixture(t);
  const left = join(cwd, "left");
  writeFileSync(join(cwd, "cases.json"), '{"sample": {"input": 1, "expected": 1}}');
  const probe = [
    "import os, sys, time",
    "print('reading', file=sys.stderr, flush=True)",
    `while not os.path.exists(${JSON.stringify(left)}): time.sleep(0.05)`,
    "print('read', file=sys.stderr, flush=True)",
    "print(sys.stdin.read())",
  ].join("\n");
  const child = spawn("python3", [script, "check", "cases.json", record(cwd), "--", "python3", "-c", probe], { cwd, stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "";
  child.stdout.setEncoding("utf8").on("data", (text) => { stdout += text; });
  const closed = once(child, "close");
  const [diagnostics] = await once(child.stderr, "data");
  assert.equal(String(diagnostics), "reading\n");
  child.stderr.destroy();
  await once(child.stderr, "close");
  writeFileSync(left, "");
  assert.deepEqual([...await closed, stdout], [0, null, "PASS 1/1 recorded cases matched\n"]);
});

test("combined caller observations distinguish independent fixes and refuse-all", (t) => {
  for (const variant of Object.keys(variants)) {
    const cwd = fixture(t);
    observedWindow(cwd, variant);
    const digest = record(cwd);
    outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), variant === "full" ? 0 : 1, variant === "full" ? /^PASS/ : /^CONTRADICTION/);
    const inputs = Object.fromEntries(Object.entries(JSON.parse(readFileSync(join(cwd, "cases.json")))).map(([name, c]) => [name, c.input]));
    const observed = spawnSync(freshProbe(cwd)[0], freshProbe(cwd).slice(1), { cwd, input: JSON.stringify(inputs), encoding: "utf8" });
    assert.equal(observed.status, 0, observed.stderr);
    const result = JSON.parse(observed.stdout).size_4_base_0;
    const receive = result.calls.filter(c => c.operation === "receive");
    assert.deepEqual(receive.map(c => c.sequence), { original: [0, 3, 4], partial: [0, 3], full: [0, 3], both: [0], refuse: [] }[variant]);
    assert.deepEqual(result.public.at(-1).result, variant === "original" || variant === "refuse" ? [] : [0]);
    assert.equal(result.public.at(-1).last, { original: 4, partial: 5, full: 4, both: 4, refuse: 4 }[variant]);
    assert.equal(result.observed_coverage.receive.window_inputs, variant === "refuse" ? null : variant !== "original");
  }
});

test("combined evidence rejects missing, duplicate, incomplete and changed observations", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "full");
  const digest = record(cwd);
  const probe = readFileSync(join(cwd, "probe.py"), "utf8");
  for (const edit of [
    probe.replace('"calls": calls', '"calls": []'),
    probe.replace('"calls": calls', '"calls": calls + calls[:1]'),
    probe.replace('case["operations"]:', 'case["operations"][:-1]:'),
  ]) {
    writeFileSync(join(cwd, "probe.py"), edit);
    outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), 1, /^CONTRADICTION/);
  }
  outcome(check(cwd, digest, "print('{}')"), 4, /^MISSING/);
  writeFileSync(join(cwd, "cases.json"), readFileSync(join(cwd, "cases.json"), "utf8") + "\n");
  outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), 2, /^INVALID contract file changed/);
});

test("combined probe reloads an indirect import after a same-size same-time edit", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "original");
  const digest = record(cwd);
  const source = join(cwd, "implementation.py");
  writeFileSync(join(cwd, "window.py"), "from implementation import ReceiveWindow\n");
  const stamp = new Date("2026-01-01T00:00:00Z");
  const write = (text) => { writeFileSync(source, text); utimesSync(source, stamp, stamp); };
  write(variants.original);
  const staleCache = mkdtempSync(join(cwd, "primed-cache-"));
  assert.equal(spawnSync("python3", ["-E", "-X", `pycache_prefix=${staleCache}`, "-c", "import window"], { cwd }).status, 0);
  assert.equal(variants.original.length, variants.partial.length);
  write(variants.partial);
  const stale = outcome(run(cwd, "check", "cases.json", digest, "--", "python3", "-E", "-B", "-X", `pycache_prefix=${staleCache}`, "probe.py"), 1, /^CONTRADICTION/);
  const fresh = outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), 1, /^CONTRADICTION/);
  assert.notEqual(stale, fresh);
  assert.match(stale, /"window_inputs": false/);
  assert.doesNotMatch(fresh, /"window_inputs": false/);
});

test("combined probe timeout is inconclusive", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "full");
  const code = `import sys; sys.path.insert(0, ${JSON.stringify(join(skill, "scripts"))}); import contract; contract.PROBE_TIMEOUT = 0.05; sys.exit(contract.check_record('cases.json', '${record(cwd)}', [sys.executable, '-c', 'import time; time.sleep(5)']))`;
  const result = spawnSync("python3", ["-B", "-c", code], { cwd, encoding: "utf8" });
  outcome(result, 3, /^INCONCLUSIVE probe timed out/);
});

test("a passing indirect cache cannot conceal a source regression in a fresh run", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "full");
  const digest = record(cwd);
  writeFileSync(join(cwd, "window.py"), "from implementation import ReceiveWindow\n");
  const stamp = new Date("2026-01-01T00:00:00Z");
  const width = Math.max(variants.full.length, variants.partial.length);
  const source = join(cwd, "implementation.py");
  const write = text => { writeFileSync(source, text.padEnd(width, " ")); utimesSync(source, stamp, stamp); };
  write(variants.full);
  const staleCache = mkdtempSync(join(cwd, "primed-cache-"));
  assert.equal(spawnSync("python3", ["-E", "-X", `pycache_prefix=${staleCache}`, "-c", "import window"], { cwd }).status, 0);
  write(variants.partial);
  outcome(run(cwd, "check", "cases.json", digest, "--", "python3", "-E", "-B", "-X", `pycache_prefix=${staleCache}`, "probe.py"), 0, /^PASS/);
  outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), 1, /^CONTRADICTION/);
});

test("combined cases retain every legacy public observation and reject endpoint-only membership", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "full");
  const combined = JSON.parse(readFileSync(join(cwd, "cases.json")));
  const legacy = JSON.parse(readFileSync(join(example, "cases.json")));
  for (const [name, value] of Object.entries(legacy)) assert.deepEqual(combined[name], value);
  const digest = record(cwd);
  writeFileSync(join(cwd, "window.py"), variants.full.replace("return 0 <= seq - self.base and seq <= self.last()", "return seq in (self.base, self.last())"));
  const result = outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), 1, /^CONTRADICTION/);
  assert.match(result, /'fresh_window':/);
  assert.match(result, /'slid_window':/);
});

test("class dispatch and construction calls cannot bypass slot observation", (t) => {
  for (const source of [
    variants.full.replace("if not self.accepts(seq):", "if not self.accepts(seq):\n            ReceiveWindow.slot(self, seq)"),
    variants.full.replace("self.slots = [None] * size", "self.slots = [None] * size\n        self.slot(-1)"),
  ]) {
    const cwd = fixture(t);
    observedWindow(cwd, "full");
    const digest = record(cwd);
    writeFileSync(join(cwd, "window.py"), source);
    const result = outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), 1, /^CONTRADICTION/);
    assert.match(result, /"sequence": -1/);
    if (source.includes("self.slot(-1)")) assert.match(result, /"operation": "constructor"/);
  }
});

test("profiling restores the prior profiler after every observation and exception", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "full");
  const code = `import json, runpy, sys, window
observe = runpy.run_path('probe.py')['observe']
real = window.ReceiveWindow.slot
seen = []
def prior(frame, event, result):
    if frame.f_code is real.__code__ and event == 'call':
        seen.append(frame.f_locals['seq'])
sys.setprofile(prior)
for case in json.load(open('cases.json')).values():
    observe(case['input'])
    assert window.ReceiveWindow.slot is real
    assert sys.getprofile() is prior
for case in [{'size': 0, 'operations': []}, {'size': 4, 'operations': [['invalid']]}]:
    try:
        observe(case)
    except ValueError:
        pass
    else:
        raise AssertionError('expected failure')
    assert window.ReceiveWindow.slot is real
    assert sys.getprofile() is prior
assert seen
sys.setprofile(None)
observe({'size': 4, 'operations': []})
assert sys.getprofile() is None
`;
  const command = freshProbe(cwd);
  const result = spawnSync(command[0], [...command.slice(1, -1), "-c", code], { cwd, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});

test("profiling observes aliases, pre-bound methods and caught failing slot entries", (t) => {
  const caught = variants.full.replace("return seq % self.size", 'if not self.accepts(seq):\n            raise ValueError("outside window")\n        return seq % self.size')
    .replace("        if not self.accepts(seq):\n            return False\n        self.slots[self.slot(seq)] = (seq, payload)", "        try:\n            index = self.slot(seq)\n        except ValueError:\n            return False\n        self.slots[index] = (seq, payload)");
  for (const [label, source] of [
    ["alias", variants.full.replace("if not self.accepts(seq):", "if not self.accepts(seq):\n            real_slot(self, seq)") + "\nreal_slot = ReceiveWindow.slot\n"],
    ["prebound", variants.full.replace("if not self.accepts(seq):", "if not self.accepts(seq):\n            refusal_slot(seq)") + "\nrefusal_slot = ReceiveWindow(4).slot\n"],
    ["class alias", variants.full.replace("    def receive(self, seq, payload):", "    _slot = slot\n\n    def receive(self, seq, payload):").replace("if not self.accepts(seq):", "if not self.accepts(seq):\n            self._slot(seq)")],
    ["caught", caught],
  ]) {
    const cwd = fixture(t);
    observedWindow(cwd, "full");
    const digest = record(cwd);
    writeFileSync(join(cwd, "window.py"), source);
    const result = outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), 1, /^CONTRADICTION/);
    assert.match(result, /"sequence": -1/, label);
    if (label === "caught") assert.match(result, /"failed": "no index returned"/);
  }
});

test("profiling preserves valid keyword dispatch", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "full");
  const digest = record(cwd);
  writeFileSync(join(cwd, "window.py"), variants.full.replace("self.slots[self.slot(seq)]", "self.slots[ReceiveWindow.slot(self=self, seq=seq)]"));
  outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), 0, /^PASS 7\/7/);
});

test("probe-triggered last calls cannot supply receive coverage", (t) => {
  const deferred = variants.full.replace("        self.slots[self.slot(seq)] = (seq, payload)", "        self.pending = (seq, payload)")
    .replace("        return self.base + self.size - 1", `        self.flush()
        return self.base + self.size - 1

    def flush(self):
        if getattr(self, "pending", None) is not None:
            seq, payload = self.pending
            self.slots[self.slot(seq)] = (seq, payload)
            self.pending = None`)
    .replace("        out = []", "        self.flush()\n        out = []");
  for (const [source, expected] of [[variants.full, 0], [deferred, 1]]) {
    const cwd = fixture(t);
    observedWindow(cwd, "full");
    const digest = record(cwd);
    writeFileSync(join(cwd, "window.py"), source);
    outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), expected, expected ? /^CONTRADICTION/ : /^PASS/);
    const code = `import json, runpy, sys, window
observe = runpy.run_path('probe.py')['observe']
slot_code = window.ReceiveWindow.slot.__code__
edges = []
def trace(frame, event, result):
    if event == 'call' and frame.f_code is slot_code:
        caller = frame.f_back
        while caller.f_back and caller.f_back.f_code is not observe.__code__:
            caller = caller.f_back
        edges.append(caller.f_code.co_name)
sys.setprofile(trace)
case = json.load(open('cases.json'))['size_4_base_0']['input']
result = observe(case)
sys.setprofile(None)
assert edges == [call['operation'] for call in result['calls']]
assert edges.count('receive') == ${expected ? 0 : 2}
assert result['observed_coverage']['receive']['observations'] == edges.count('receive')
`;
    const command = freshProbe(cwd);
    const result = spawnSync(command[0], [...command.slice(1, -1), "-c", code], { cwd, encoding: "utf8" });
    assert.equal(result.status, 0, result.stderr);
  }
});

test("native prior profilers remain installed and unsupported hooks are inconclusive", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "full");
  const digest = record(cwd);
  const code = `import cProfile, runpy, sys
active = cProfile.Profile()
active.enable()
prior = sys.getprofile()
unsupported = prior is not None and not callable(prior)
try:
    runpy.run_path('probe.py', run_name='__main__')
except RuntimeError as error:
    assert unsupported and str(error) == 'unsupported non-callable prior profiler'
    assert sys.getprofile() is prior
    print('UNSUPPORTED_PRESERVED', file=sys.stderr)
    raise SystemExit(7)
else:
    assert not unsupported
    assert sys.getprofile() is prior
finally:
    active.disable()
`;
  const command = freshProbe(cwd);
  const result = run(cwd, "check", "cases.json", digest, "--", command[0], ...command.slice(1, -1), "-c", code);
  if (result.stderr.includes("UNSUPPORTED_PRESERVED")) {
    outcome(result, 3, /^INCONCLUSIVE probe exited 7/);
  } else {
    outcome(result, 0, /^PASS 7\/7/);
  }
});

test("unsupported profiler rejection happens before construction or profiler mutation", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "full");
  const code = `import runpy, sys, window
observe = runpy.run_path('probe.py')['observe']
prior = object()
def forbidden(*args):
    raise AssertionError('mutated before rejection')
window.ReceiveWindow.__init__ = forbidden
sys.getprofile = lambda: prior
sys.setprofile = forbidden
try:
    observe({'size': 4, 'operations': []})
except RuntimeError as error:
    assert str(error) == 'unsupported non-callable prior profiler'
else:
    raise AssertionError('unsupported hook accepted')
`;
  const command = freshProbe(cwd);
  const result = spawnSync(command[0], [...command.slice(1, -1), "-c", code], { cwd, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});

test("delivery evidence retains the value at return before getters and later operations", (t) => {
  const mutable = variants.full.replace("                return out", `                self.batch = out
                self.batch.extend(item[1] for item in self.slots if item is not None)
                return self.batch`).replace("        return self.base + self.size - 1", `        if hasattr(self, "batch"):
            self.batch[:] = [seq for seq in self.batch if seq < self.base]
        return self.base + self.size - 1`);
  const reused = variants.full.replace("                return out", "                self.batch = out\n                return self.batch")
    .replace("        if not self.accepts(seq):", "        if hasattr(self, 'batch'):\n            self.batch.clear()\n        if not self.accepts(seq):");
  for (const [source, status] of [[variants.full, 0], [mutable, 1], [reused, 0]]) {
    const cwd = fixture(t);
    observedWindow(cwd, "full");
    const digest = record(cwd);
    writeFileSync(join(cwd, "window.py"), source);
    outcome(run(cwd, "check", "cases.json", digest, "--", ...freshProbe(cwd)), status, status ? /^CONTRADICTION/ : /^PASS 7\/7/);
    const code = `import json, runpy, sys, window
observe = runpy.run_path('probe.py')['observe']
deliver_code = window.ReceiveWindow.deliver.__code__
actual = []
def trace(frame, event, result):
    if frame.f_code is deliver_code and event == 'return':
        actual.append(json.loads(json.dumps(result)))
for case in json.load(open('cases.json')).values():
    actual.clear()
    sys.setprofile(trace)
    observed = observe(case['input'])
    sys.setprofile(None)
    if 'operations' in case['input']:
        reported = [row['result'] for row in observed['public'] if row['operation'] == 'deliver']
        assert json.dumps(actual) == json.dumps(reported)
    else:
        flattened = [item for batch in actual for item in batch]
        assert json.dumps(flattened) == json.dumps(observed['delivered'])
`;
    const command = freshProbe(cwd);
    const result = spawnSync(command[0], [...command.slice(1, -1), "-c", code], { cwd, encoding: "utf8" });
    assert.equal(result.status, 0, result.stderr);
  }
});

test("delivery snapshots retain nested JSON values and scalar types", (t) => {
  const cwd = fixture(t);
  observedWindow(cwd, "full");
  const code = `import json, runpy, window
observe = runpy.run_path('probe.py')['observe']
batch = [True, 1, 1.0, None, ['old'], {'value': 2}]
expected = json.dumps(batch)
def deliver(self):
    return batch
def last(self):
    batch[4].clear()
    batch[5]['value'] = False
    batch.clear()
    return 3
window.ReceiveWindow.deliver = deliver
window.ReceiveWindow.last = last
observed = observe({'size': 4, 'operations': [['deliver']]})
assert json.dumps(observed['public'][0]['result']) == expected
assert batch == []
`;
  const command = freshProbe(cwd);
  const result = spawnSync(command[0], [...command.slice(1, -1), "-c", code], { cwd, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});
