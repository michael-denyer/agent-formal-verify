// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, rmSync, statSync, utimesSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync, spawn } from 'node:child_process';

const helper = resolve('skills/formal-verify/scripts/compare-steps.py');
const driver = `def run(data, side):
    return {'settings': data['settings'], 'tools': {}, 'results': [
        {'input': c, 'outcome': 'accepted', 'value': VALUE, 'post': c['pre']} for c in data['cases']]}
`;
function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'comparison space '));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  for (const side of ['code', 'model']) writeFileSync(join(root, `${side}.py`), driver.replace('VALUE', '1'));
  const data = { version: 1, widths: { input: 16, output: 32 }, constants: {},
    sources: Object.fromEntries(['code', 'model'].map(side => [side, { root, files: [`${side}.py`] }])),
    settings: { code: {}, model: {} }, cases: [0, 1].map(i => ({ id: `c${i}`, operation: 'step', pre: [i], arguments: [2] })) };
  const args = () => [helper, join(root, 'cases.json'), '--code', join(root, 'code.py'), '--model', join(root, 'model.py'), '--json'];
  const save = () => writeFileSync(join(root, 'cases.json'), JSON.stringify(data));
  const run = (extra = [], env = process.env) => {
    save();
    const p = spawnSync('python3', [...args(), ...extra], { encoding: 'utf8', env });
    return { code: p.status, report: JSON.parse(p.stdout) };
  };
  return { root, data, run, save, args };
}
test('complete agreement and ordered mismatch', t => {
  const f = fixture(t);
  assert.equal(f.run().code, 0);
  writeFileSync(join(f.root, 'model.py'), driver.replace('VALUE', '2'));
  const r = f.run();
  assert.equal(r.code, 1);
  assert.equal(r.report.first_difference.id, 'c0');
  assert.equal(r.report.differences, 2);
});
for (const [name, edit] of [
  ['truncated', s => s.replace("data['cases']", "data['cases'][:1]")],
  ['reordered', s => s.replace("data['cases']", "reversed(data['cases'])")],
  ['wrong input', s => s.replace("'input': c", "'input': dict(c, arguments=[3])")],
  ['boolean output', s => s.replace('VALUE', 'True')],
  ['changed settings', s => s.replace("'settings': data['settings']", "'settings': {}")],
  ['unexpected field', s => s.replace("'value': VALUE", "'extra': 0, 'value': VALUE")],
]) test(`no verdict for ${name}`, t => {
  const f = fixture(t);
  writeFileSync(join(f.root, 'model.py'), edit(driver).replace('VALUE', '1'));
  const r = f.run(); assert.equal(r.code, 4); assert.equal(r.report.status, 'inconclusive');
});
test('strict case input validation', t => {
  const f = fixture(t);
  f.data.cases[0].pre = [true]; assert.equal(f.run().code, 2);
  f.data.cases[0].pre = [1.5]; assert.equal(f.run().code, 2);
  f.data.cases[0].pre = [65536]; assert.equal(f.run().code, 2);
  f.data.cases[0].pre = [0]; f.data.version = true; assert.equal(f.run().code, 2);
});
for (const side of ['code', 'model']) for (const indirect of [false, true]) {
  test(`timestamp-valid cache isolated on ${side}, indirect=${indirect}`, t => {
    const f = fixture(t);
    const module = join(f.root, 'target.py');
    writeFileSync(module, 'VALUE = 1\n');
    const cached = spawnSync('python3', ['-c', 'import target; print(target.VALUE)'], { cwd: f.root, encoding: 'utf8' });
    assert.equal(cached.stdout.trim(), '1');
    const old = statSync(module);
    writeFileSync(module, 'VALUE = 2\n'); utimesSync(module, old.atime, old.mtime);
    assert.equal(spawnSync('python3', ['-B', '-c', 'import target; print(target.VALUE)'], { cwd: f.root, encoding: 'utf8' }).stdout.trim(), '1');
    writeFileSync(join(f.root, 'bridge.py'), 'from target import VALUE\n');
    writeFileSync(join(f.root, `${side}.py`), `from ${indirect ? 'bridge' : 'target'} import VALUE\n${driver}`);
    f.data.sources[side].files.push('target.py', ...(indirect ? ['bridge.py'] : []));
    const r = f.run(); assert.equal(r.code, 1); assert.equal(r.report.first_difference[side].value, 2);
    assert.ok(r.report.drivers[side].imports.includes('target.py'));
  });
}
test('ambient imports ignored and undeclared transitive import inconclusive', t => {
  const f = fixture(t);
  writeFileSync(join(f.root, 'target.py'), 'VALUE = 2\n');
  writeFileSync(join(f.root, 'bridge.py'), 'from target import VALUE\n');
  writeFileSync(join(f.root, 'code.py'), `from bridge import VALUE\n${driver}`);
  f.data.sources.code.files.push('bridge.py');
  assert.equal(f.run([], { ...process.env, PYTHONPATH: f.root }).code, 4);
  f.data.sources.code.files.push('target.py');
  assert.equal(f.run([], { ...process.env, PYTHONPATH: '/does/not/exist' }).code, 1);
});
test('missing tool, crash, timeout and Python child are unresolved', t => {
  const f = fixture(t);
  for (const [body, expected] of [
    ["raise FileNotFoundError('missing-tool')", 3], ["raise RuntimeError('crash')", 4],
    ['import time; time.sleep(5)', 4],
    ["import subprocess, sys; subprocess.run([sys.executable, '-c', 'print(1)'])", 4],
  ]) {
    writeFileSync(join(f.root, 'code.py'), body);
    assert.equal(f.run(['--timeout', '0.2']).code, expected);
  }
});
test('simultaneous runs use separate staging', async t => {
  const f = fixture(t); f.save();
  const run = () => new Promise((res, rej) => {
    const p = spawn('python3', f.args()); let output = '';
    p.stdout.on('data', b => { output += b; }); p.on('error', rej);
    p.on('close', code => res({ code, result: JSON.parse(output) }));
  });
  for (const r of await Promise.all([run(), run()])) assert.equal(r.code, 0);
});
test('declared source drift is inconclusive', t => {
  const f = fixture(t);
  writeFileSync(join(f.root, 'target.txt'), 'before');
  f.data.sources.code.files.push('target.txt');
  writeFileSync(join(f.root, 'code.py'), `from pathlib import Path
${driver.replace('    return', "    (Path(data['sources']['code']['root']) / 'target.txt').write_text('after')\n    return").replace('VALUE', '1')}`);
  const r = f.run(); assert.equal(r.code, 4); assert.match(r.report.reason, /declared input changed/);
});
test('duplicate JSON fields are rejected', t => {
  const f = fixture(t); f.save();
  writeFileSync(join(f.root, 'cases.json'), JSON.stringify(f.data).replace('"version":1', '"version":1,"version":1'));
  const p = spawnSync('python3', f.args(), { encoding: 'utf8' });
  assert.equal(p.status, 2); assert.match(JSON.parse(p.stdout).reason, /duplicate/);
});

test('a declared source cannot shadow a bootstrap module silently', t => {
  const f = fixture(t);
  writeFileSync(join(f.root, 'json.py'), 'VALUE = 2\n');
  f.data.sources.code.files.push('json.py');
  const r = f.run(); assert.equal(r.code, 4); assert.match(r.report.reason, /ambiguous source/);
});
