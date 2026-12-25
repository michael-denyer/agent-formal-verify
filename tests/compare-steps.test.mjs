// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { copyFileSync, mkdtempSync, writeFileSync, rmSync, statSync, utimesSync, readFileSync, mkdirSync, symlinkSync, renameSync, existsSync, linkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync, spawn } from 'node:child_process';
import { assertProcessStopped, fakeTlc } from './helpers.mjs';

const helper = resolve('skills/formal-verify/scripts/compare-steps.py');
const driver = `def run(data, side):
    return {'settings': data['settings'], 'tools': {}, 'results': [
        {'input': c, 'outcome': 'accepted', 'value': VALUE, 'post': c['pre']} for c in data['cases']]}
`;
// Python accepts cached bytecode while the source keeps its size and its time in whole seconds. A time read as a Date is
// rounded to milliseconds, which can move it into the next second, so each version gets this time instead.
const stamp = new Date('2026-01-01T00:00:00Z');
const writeStamped = (path, text) => { writeFileSync(path, text); utimesSync(path, stamp, stamp); };
// Wait until a run has started its driver, or has ended. Only a hung run reaches the bound of a minute, so a loaded
// machine has time to start Python and the driver.
async function started(run, condition) {
  let ended = false;
  const end = () => { ended = true; };
  run.then(end, end);
  for (let i = 0; !ended && !condition() && i < 6000; i++) await new Promise(res => setTimeout(res, 10));
}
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
    writeStamped(module, 'VALUE = 1\n');
    // -E here and below keeps the stale cache beside the source whatever the caller's shell sets:
    // PYTHONDONTWRITEBYTECODE would stop it being written, and PYTHONPYCACHEPREFIX would put it elsewhere.
    const cached = spawnSync('python3', ['-E', '-c', 'import target; print(target.VALUE)'], { cwd: f.root, encoding: 'utf8' });
    assert.equal(cached.stdout.trim(), '1');
    writeStamped(module, 'VALUE = 2\n');
    assert.equal(spawnSync('python3', ['-E', '-B', '-c', 'import target; print(target.VALUE)'], { cwd: f.root, encoding: 'utf8' }).stdout.trim(), '1');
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
  for (const [body, expected, timeout = false] of [
    ["raise FileNotFoundError('missing-tool')", 3], ["raise RuntimeError('crash')", 4],
    ['import time; time.sleep(5)', 4, true],
    ["import subprocess, sys; subprocess.run([sys.executable, '-c', 'print(1)'])", 4],
  ]) {
    writeFileSync(join(f.root, 'code.py'), body);
    const r = f.run(timeout ? ['--timeout', '0.2'] : []);
    assert.equal(r.code, expected);
    if (timeout) assert.match(r.report.reason, /driver timed out/);
  }
});
test('a driver that raises is reported with the exception and its line of the source', t => {
  const f = fixture(t);
  f.data.sources.code.files.push('token.py');
  writeFileSync(join(f.root, 'token.py'), 'import json\ndef load(data):\n    return json.loads("")\n');
  for (const [body, reason] of [
    ["widths = data['width']", "KeyError: 'width' (code.py, line 2)"],
    ['assert not data', 'AssertionError (code.py, line 2)'],
    ['raise SystemExit(1)', 'SystemExit: 1 (code.py, line 2)'],
    ['from token import load; load(data)', 'JSONDecodeError: Expecting value: line 1 column 1 (char 0) (token.py, line 3)'],
    [')', "SyntaxError: unmatched ')' (code.py, line 2)"],
  ]) {
    writeFileSync(join(f.root, 'code.py'), `def run(data, side):\n    ${body}\n`);
    const r = f.run();
    assert.equal(r.code, 4);
    assert.equal(r.report.reason, `code driver failed: ${reason}`);
  }
  writeFileSync(join(f.root, 'code.py'), 'def runs(data, side):\n    pass\n');
  assert.equal(f.run().report.reason, 'code driver failed: ValueError: driver must define run(data, side)');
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
test('a TLA comparison names why TLC did not finish, whatever the locale can encode', t => {
  const f = fixture(t);
  const rows = JSON.parse(readFileSync(resolve('tests/fixtures/queue-comparison/rows.json'), 'utf8'));
  f.data.cases = rows.map(row => row.input);
  for (const side of ['code', 'model']) writeFileSync(join(f.root, `${side}.py`), `import json
ROWS = json.loads(${JSON.stringify(JSON.stringify(rows))})
def run(data, side):
    return {'settings': data['settings'], 'tools': {}, 'results': ROWS}
`);
  mkdirSync(join(f.root, 'bin'));
  writeFileSync(join(f.root, 'tools.jar'), 'user supplied');
  const env = { ...process.env, JAVA: fakeTlc(f.root, 'echo "Error: café is not a set"; exit 75'), TLC_JAR: join(f.root, 'tools.jar') };
  const tla = ['--tla', resolve('skills/formal-verify/examples/queue-comparison/QueueProjection.tla')];
  const reason = 'window 1 has no exact last-row witness: TLC did not complete the reach check: Error: café is not a set';
  const { code, report } = f.run(tla, env);
  assert.deepEqual([code, report.two_way.status, report.reason], [4, 'agree', reason]);
  // A crash exits 4 as well, but prints no reason to stdout.
  const text = spawnSync('python3', ['-I', '-S', '-B', '-X', 'utf8=0', ...f.args().filter(arg => arg !== '--json'), ...tla],
    { encoding: 'utf8', env: { ...env, LC_ALL: 'C' } });
  assert.equal(text.status, 4, text.stderr);
  assert.equal(text.stdout, `INCONCLUSIVE ${reason}\n`);
});
test('duplicate JSON fields are rejected', t => {
  const f = fixture(t); f.save();
  writeFileSync(join(f.root, 'cases.json'), JSON.stringify(f.data).replace('"version":1', '"version":1,"version":1'));
  const p = spawnSync('python3', f.args(), { encoding: 'utf8' });
  assert.equal(p.status, 2); assert.match(JSON.parse(p.stdout).reason, /duplicate/);
});

test('a reason that stdout cannot encode does not turn into the status for a difference', t => {
  const f = fixture(t);
  writeFileSync(join(f.root, 'cases.json'), '{"depth ≤ 4":1,"depth ≤ 4":2}');
  // The locale decides this encoding, and Linux CI has no locale with one that lacks the character.
  const program = `import io, runpy, sys
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='ascii')
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')`;
  const p = spawnSync('python3', ['-I', '-S', '-B', '-c', program, ...f.args().slice(0, -1)], { encoding: 'utf8' });
  assert.equal(p.status, 2, p.stderr);
  assert.match(p.stdout, /^INCONCLUSIVE .*duplicate .*'depth ≤ 4'\n$/);
});

test('a declared source cannot shadow a bootstrap module silently', t => {
  const f = fixture(t);
  writeFileSync(join(f.root, 'json.py'), 'VALUE = 2\n');
  f.data.sources.code.files.push('json.py');
  const r = f.run(); assert.equal(r.code, 4); assert.match(r.report.reason, /ambiguous source/);
});
test('shebang children and explicit external loaders cannot reuse stale bytecode', t => {
  const f = fixture(t);
  const target = join(f.root, 'target.py');
  writeStamped(target, 'VALUE = 1\n');
  assert.equal(spawnSync('python3', ['-E', '-c', 'import target; print(target.VALUE)'], { cwd: f.root, encoding: 'utf8' }).stdout.trim(), '1');
  writeStamped(target, 'VALUE = 2\n');
  assert.equal(spawnSync('python3', ['-E', '-B', '-c', 'import target; print(target.VALUE)'], { cwd: f.root, encoding: 'utf8' }).stdout.trim(), '1');
  const script = join(f.root, 'step');
  writeFileSync(script, '#!/usr/bin/env python3\nfrom target import VALUE\nprint(VALUE)\n', { mode: 0o755 });
  f.data.sources.code.files.push('target.py', 'step');
  writeFileSync(join(f.root, 'code.py'), `import subprocess\n${driver.replace('VALUE', `int(subprocess.check_output([${JSON.stringify(script)}]))`)}`);
  assert.equal(f.run().code, 4);
  const load = `import importlib.util\nspec = importlib.util.spec_from_file_location('target', ${JSON.stringify(target)})\nmodule = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n`;
  writeFileSync(join(f.root, 'code.py'), load + driver.replace('VALUE', 'module.VALUE'));
  assert.equal(f.run().code, 4);
  f.data.sources.code.files = ['code.py'];
  assert.equal(f.run().code, 4);
  // A file loader pointing at the declared staged source is supported and fresh.
  f.data.sources.code.files.push('target.py');
  writeFileSync(join(f.root, 'code.py'), load.replace(JSON.stringify(target), "__file__.replace('code.py', 'target.py')") + driver.replace('VALUE', 'module.VALUE'));
  const r = f.run(); assert.equal(r.code, 1); assert.equal(r.report.first_difference.code.value, 2);
  assert.ok(r.report.drivers.code.imports.includes('target.py'));
});
test('background native children are stopped after success, failure and timeout', t => {
  const f = fixture(t);
  for (const mode of ['pass', "raise RuntimeError('failed')", 'time.sleep(5)']) {
    const pid = join(f.root, 'child.pid');
    const body = `import subprocess, time\nfrom pathlib import Path\nchild = subprocess.Popen(['/bin/sleep', '30'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\nPath(${JSON.stringify(pid)}).write_text(str(child.pid))\n${mode}\n`;
    writeFileSync(join(f.root, 'code.py'), body + driver.replace('VALUE', '1'));
    const timed = mode === 'time.sleep(5)';
    const r = f.run(timed ? ['--timeout', '0.6'] : []);
    if (timed) assert.match(r.report.reason, /driver timed out/);
    assert.equal(r.code, mode === 'pass' ? 0 : 4);
    assertProcessStopped(Number(readFileSync(pid, 'utf8')));
  }
});
test('retargeting a release alias invalidates case, driver and root bindings', async t => {
  const f = fixture(t);
  const alias = join(f.root, 'current');
  const replacement = join(f.root, 'replacement');
  mkdirSync(replacement);
  symlinkSync(f.root, alias, 'dir');
  for (const side of ['code', 'model']) {
    f.data.sources[side].root = alias;
    writeFileSync(join(replacement, `${side}.py`), driver.replace('VALUE', '2'));
  }
  const marker = join(f.root, 'started');
  writeFileSync(join(f.root, 'code.py'), `import time\nfrom pathlib import Path\nPath(${JSON.stringify(marker)}).touch()\ntime.sleep(.5)\n${driver.replace('VALUE', '1')}`);
  f.save(); writeFileSync(join(replacement, 'cases.json'), JSON.stringify(f.data));
  const args = f.args().map(arg => arg.startsWith(f.root + '/') ? arg.replace(f.root + '/', alias + '/') : arg);
  const result = new Promise((res, rej) => {
    const p = spawn('python3', args); let out = '';
    p.stdout.on('data', b => { out += b; }); p.on('error', rej);
    p.on('close', code => res({ code, report: JSON.parse(out) }));
  });
  await started(result, () => existsSync(marker));
  assert.ok(existsSync(marker));
  symlinkSync(replacement, join(f.root, 'next'), 'dir'); renameSync(join(f.root, 'next'), alias);
  const r = await result; assert.equal(r.code, 4); assert.match(r.report.reason, /lexical input path changed/);
});
test('relative file loaders cannot read cached or undeclared project code', t => {
  const f = fixture(t);
  const target = join(f.root, 'target.py');
  writeStamped(target, 'VALUE = 1\n');
  assert.equal(spawnSync('python3', ['-E', '-c', 'import target; print(target.VALUE)'], { cwd: f.root, encoding: 'utf8' }).stdout.trim(), '1');
  writeStamped(target, 'VALUE = 2\n');
  assert.equal(spawnSync('python3', ['-E', '-B', '-c', 'import target; print(target.VALUE)'], { cwd: f.root, encoding: 'utf8' }).stdout.trim(), '1');
  const load = `import importlib.machinery, importlib.util, os, sys\nassert sys.pycache_prefix\nloader = importlib.machinery.SourceFileLoader('target', os.path.relpath(${JSON.stringify(target)}))\nspec = importlib.util.spec_from_loader('target', loader)\nmodule = importlib.util.module_from_spec(spec)\nloader.exec_module(module)\n`;
  writeFileSync(join(f.root, 'code.py'), load + driver.replace('VALUE', 'module.VALUE'));
  for (const files of [['code.py', 'target.py'], ['code.py']]) {
    f.data.sources.code.files = files;
    const r = f.run(); assert.equal(r.code, 4); assert.match(r.report.reason, /outside declared staging/);
  }
  f.data.sources.code.files.push('target.py');
  writeFileSync(join(f.root, 'code.py'), load.replace(JSON.stringify(target), "__file__.replace('code.py', 'target.py')") + driver.replace('VALUE', 'module.VALUE'));
  const r = f.run(); assert.equal(r.code, 1); assert.equal(r.report.first_difference.code.value, 2);
});
test('a killed driver retains its session until surviving children are stopped', async t => {
  const f = fixture(t);
  for (const [signal, exit] of [['SIGTERM', -15], ['SIGKILL', -9], ['exit', 7]]) {
    const ids = join(f.root, 'ids');
    rmSync(ids, { force: true });
    writeFileSync(join(f.root, 'code.py'), `import os, subprocess, time\nfrom pathlib import Path\nchild = subprocess.Popen(['/bin/sleep', '30'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\nPath(${JSON.stringify(ids)}).write_text(f'{os.getpid()} {child.pid}')\n${signal === 'exit' ? 'os._exit(7)' : 'time.sleep(30)'}\n${driver.replace('VALUE', '1')}`);
    f.save();
    const result = new Promise((res, rej) => {
      const p = spawn('python3', [...f.args(), '--timeout', '30']); let out = '';
      p.stdout.on('data', b => { out += b; }); p.on('error', rej);
      p.on('close', code => res({ code, report: JSON.parse(out) }));
    });
    await started(result, () => existsSync(ids) && readFileSync(ids, 'utf8').trim());
    const [leader, child] = readFileSync(ids, 'utf8').split(' ').map(Number);
    const killedAt = Date.now();
    if (signal !== 'exit') process.kill(leader, signal);
    const r = await result; assert.equal(r.code, 4); assert.equal(r.report.status, 'inconclusive');
    assert.equal(r.report.reason, `code driver exited ${exit} without a result`);
    assert.ok(Date.now() - killedAt < 15000, 'a dead driver should be reported before the timeout');
    assertProcessStopped(child);
  }
});
test('a driver that dies without a result reports what it wrote to stderr', t => {
  const f = fixture(t);
  writeFileSync(join(f.root, 'code.py'), `import os, sys\nprint('disk full', file=sys.stderr, flush=True)\nos._exit(7)\n${driver}`);
  const r = f.run(['--timeout', '30']);
  assert.equal(r.code, 4);
  assert.equal(r.report.reason, 'code driver exited 7 without a result: disk full');
});
test('child-specific PATH and working directories cannot change executable classification', t => {
  const f = fixture(t);
  mkdirSync(join(f.root, 'native'));
  symlinkSync('/usr/bin/true', join(f.root, 'native', 'step'));
  writeFileSync(join(f.root, 'step'), '#!/usr/bin/env python3\nprint(1)\n', { mode: 0o755 });
  for (const options of ["env={'PATH': " + JSON.stringify(f.root) + "}", 'cwd=' + JSON.stringify(f.root)]) {
    writeFileSync(join(f.root, 'code.py'), `import subprocess\n${driver.replace('VALUE', `int(subprocess.check_output(['step'], ${options}))`)}`);
    const r = f.run([], { ...process.env, PATH: join(f.root, 'native') + ':' + process.env.PATH });
    assert.equal(r.code, 4); assert.match(r.report.reason, /cwd or environment is unsupported/);
  }
});
test('a driver cannot start a shell through a link', t => {
  const f = fixture(t);
  // BusyBox is one program, and its shell and its other tools are links to it. A copy of true stands in for it.
  for (const name of ['busybox', 'dash']) copyFileSync('/usr/bin/true', join(f.root, name));
  for (const [link, target, code] of [['sh', 'busybox', 4], ['true', 'busybox', 0], ['tool', 'dash', 4]]) {
    symlinkSync(target, join(f.root, link));
    writeFileSync(join(f.root, 'code.py'), `import subprocess\n${driver.replace('VALUE', `1 + subprocess.call(['${link}'])`)}`);
    const r = f.run([], { ...process.env, PATH: f.root + ':' + process.env.PATH });
    assert.equal(r.code, code, `${link}: ${r.report.reason}`);
    if (code) assert.match(r.report.reason, /shell wrappers have no established provenance/);
  }
});
test('a driver can start a program by its path and cannot call posix_spawn itself', t => {
  const f = fixture(t);
  // Python starts such a program with posix_spawn on Linux from 3.13, and with close_fds=False on macOS too.
  const start = options => `subprocess.call(['/usr/bin/true']${options})`;
  for (const [value, code] of [
    [start(''), 0],
    [start(', close_fds=False'), 0],
    [`${start(', close_fds=False')} + os.posix_spawn('/usr/bin/true', ['true'], {})`, 4],
  ]) {
    writeFileSync(join(f.root, 'code.py'), `import os, subprocess\n${driver.replace('VALUE', `1 + ${value}`)}`);
    const r = f.run();
    assert.equal(r.code, code, `${value}: ${r.report.reason}`);
    if (code) assert.match(r.report.reason, /untracked process launch/);
  }
});
test('the helper runs through a link to it', t => {
  const f = fixture(t); f.save();
  const link = join(f.root, 'compare');
  symlinkSync(helper, link);
  const p = spawnSync('python3', [link, ...f.args().slice(1)], { encoding: 'utf8' });
  assert.equal(p.status, 0, p.stderr);
});
test('the same driver cannot supply both sides through a hardlink or symlink', t => {
  const f = fixture(t);
  assert.equal(f.run().code, 0);
  writeFileSync(join(f.root, 'model.py'), driver.replace('VALUE', '2'));
  assert.equal(f.run().code, 1);
  linkSync(join(f.root, 'code.py'), join(f.root, 'hard.py'));
  symlinkSync(join(f.root, 'code.py'), join(f.root, 'alias.py'));
  for (const name of ['code.py', 'hard.py', 'alias.py']) {
    f.data.sources.model.files = [name];
    const r = f.run(['--model', join(f.root, name)]);
    assert.equal(r.code, 2); assert.equal(r.report.status, 'inconclusive');
    assert.match(r.report.reason, /distinct drivers required/);
    assert.equal(r.report.first_difference, undefined);
  }
});
test('case-insensitive driver aliases are not independent evidence', t => {
  const f = fixture(t);
  const alias = join(f.root, 'Code.py');
  if (!existsSync(alias)) { t.skip('filesystem distinguishes filename case'); return; }
  assert.equal(statSync(alias).ino, statSync(join(f.root, 'code.py')).ino);
  f.data.sources.model.files = ['Code.py'];
  const r = f.run(['--model', alias]);
  assert.equal(r.code, 2); assert.equal(r.report.status, 'inconclusive');
  assert.match(r.report.reason, /distinct drivers required/);
});
test('an unavailable filesystem identity check cannot produce a verdict', t => {
  const f = fixture(t); f.save();
  const program = `import pathlib, runpy, sys\nfrom unittest.mock import patch\nsys.path.insert(0, str(pathlib.Path(sys.argv[1]).parent))\nsys.argv = sys.argv[1:]\nmodule = runpy.run_path(sys.argv[0])\nwith patch.object(pathlib.Path, 'samefile', side_effect=PermissionError('identity unavailable')):\n    sys.exit(module['main']())\n`;
  const p = spawnSync('python3', ['-B', '-c', program, ...f.args()], { encoding: 'utf8' });
  assert.equal(p.status, 4, p.stderr);
  const report = JSON.parse(p.stdout);
  assert.equal(report.status, 'inconclusive'); assert.match(report.reason, /identity unavailable/);
});
