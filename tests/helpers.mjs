// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// Every test file imports this module, so the programs that a test starts see no setting of the developer's shell or of
// a git hook unless the test sets it. Add a name here only if a program cannot be found or started without it.
const kept = ["CARGO_HOME", "CI", "ELAN_HOME", "HOME", "JAVA_HOME", "LANG", "LOGNAME", "PATH", "RUSTUP_HOME", "SHELL", "TERM", "TMPDIR", "USER"];
for (const name of Object.keys(process.env)) {
  if (!kept.includes(name) && !name.startsWith("NODE_")) Reflect.deleteProperty(process.env, name);
}
// At its default, a checker warns on stderr when the disk is nearly full, and a test that reads stderr would fail.
process.env.FORMAL_MIN_FREE_GIB = "0";
// Tests copy and list the source folders while others run, so Python must not leave its caches there.
process.env.PYTHONDONTWRITEBYTECODE = "1";
// Node gives a program a socket as its stdin. Without this, Bash takes that for a remote login and reads bashrc.
process.env.SHLVL = "1";

export const root = fileURLToPath(new URL("..", import.meta.url));
// A relative path then means this checkout, wherever the tests are started.
process.chdir(root);
export const scripts = join(root, "skills/formal-verify/scripts");
export const logs = join(root, "tests/fixtures");

// The developer's git configuration, such as commit signing, stays out of the fixture repositories. git commit and git
// merge would also start a detached git maintenance run --auto. When git's estimate of the loose objects, taken from
// the objects/17 directory alone, passes 100, that run repacks the fixture while the test goes on committing to it and
// reading it, and has lost objects that the test then failed to read (#201).
export const gitEnv = {
  ...process.env,
  XDG_CONFIG_HOME: "/dev/null",
  GIT_ATTR_NOSYSTEM: "1",
  GIT_CONFIG_GLOBAL: "/dev/null",
  GIT_CONFIG_NOSYSTEM: "1",
  GIT_CONFIG_COUNT: "1",
  GIT_CONFIG_KEY_0: "maintenance.auto",
  GIT_CONFIG_VALUE_0: "false",
  GIT_AUTHOR_NAME: "Test",
  GIT_AUTHOR_EMAIL: "test@example.invalid",
  GIT_COMMITTER_NAME: "Test",
  GIT_COMMITTER_EMAIL: "test@example.invalid",
};
// A helper's output and exit status must be the same in a locale that has only ASCII and in a UTF-8 one.
export const locales = [{ PYTHONUTF8: "0", PYTHONCOERCECLOCALE: "0", LC_ALL: "C" }, { LC_ALL: "C.UTF-8" }];
export const includes = (text, part) => assert.ok(text.includes(part), `${JSON.stringify(text)} lacks ${JSON.stringify(part)}`);
export const excludes = (text, part) => assert.ok(!text.includes(part), `${JSON.stringify(text)} has ${JSON.stringify(part)}`);

// Write " in <t>s" for the " in 0.1s" that the matrix runner puts on a run's line, so two outputs compare equal when only
// the times differ, and still differ when one has a time and the other none.
export const untimed = (text) => text.replace(/ in \d+\.\ds(?=[:\n])/g, " in <t>s");

// Keep the checker's stdout separate while its stderr reader exits after the first progress line.
export function disconnectProgress(script, options) {
  const pipeline = 'exec 3>&1; python3 -B - 2>&1 >&3 3>&- | head -n 1 >&2; exit "${PIPESTATUS[0]}"';
  return spawnSync("bash", ["-c", pipeline], { ...options, input: script });
}

const fixtures = [];
export function removeFixtures() {
  for (const dir of fixtures.splice(0)) rmSync(dir, { recursive: true, force: true });
}
// Leave a fixture in place after the test, for a failure that needs its files to diagnose.
export function keepFixture(dir) {
  fixtures.splice(fixtures.indexOf(dir) >>> 0, 1);
}
export function fixture() {
  const dir = mkdtempSync(join(tmpdir(), "formal-tools-"));
  fixtures.push(dir);
  mkdirSync(join(dir, "bin"));
  return dir;
}
export function command(dir, name, body) {
  const path = join(dir, "bin", name);
  writeFileSync(path, "#!/bin/bash\n" + body + "\n");
  chmodSync(path, 0o755);
  return path;
}
export const KANI = "0.68.0";
export const TOOLCHAIN = "nightly-2026-08-21-aarch64-apple-darwin";
export const bundle = (dir) => join(dir, `kani/kani-${KANI}`);
export const python = spawnSync("python3", ["-c", "import sys; print(sys.executable)"], { encoding: "utf8" }).stdout.trim();
export const writeJson = (path, value) => writeFileSync(path, JSON.stringify(value));
// Behaves as the pinned kani-driver, configured by driver.json and report.json in the fixture directory.
export const DRIVER = readFileSync(join(logs, "kani-driver.py"), "utf8");
// Install a fake Kani bundle at dir/kani, for KANI_HOME, that driver.json in dir configures.
export function installKani(dir, config = {}) {
  for (const path of ["bin/kani-compiler", "bin/cbmc", "toolchain/bin/rustc", "toolchain/bin/cargo"]) {
    const file = join(bundle(dir), path);
    mkdirSync(join(file, ".."), { recursive: true });
    writeFileSync(file, "#!/bin/sh\nexit 0\n");
    chmodSync(file, 0o755);
  }
  for (const executable of ["bin/kani-driver", "toolchain/bin/cargo"]) {
    const path = join(bundle(dir), executable);
    // The real driver is no Python program: it reads and prints UTF-8 whatever the locale and Python's settings are.
    writeFileSync(path, `#!${python} -EXutf8\n${DRIVER}`);
    chmodSync(path, 0o755);
  }
  writeFileSync(join(bundle(dir), "bin/goto-instrument"), '#!/bin/sh\n[ "$1" = --show-symbol-table ] && cat "$2"\n', { mode: 0o755 });
  writeFileSync(join(bundle(dir), "rust-toolchain-version"), `${TOOLCHAIN}\n`);
  writeJson(join(dir, "driver.json"), { version: KANI, harnesses: {}, ...config });
  return dir;
}
// Both engines report the final queue after the success banner.
export const tlcSuccessBanner = 'echo "Model checking completed. No error has been found."';
export const tlcSuccess = (generated = 4, distinct = generated, queued = 0) =>
  `${tlcSuccessBanner}; echo "${generated} states generated, ${distinct} distinct states found, ${queued} states left on queue."`;
const completed = tlcSuccess();
// One entry of TLC's coverage statistics as its -tool output sends it, under the code of a next-state step (2772) or of
// the initial predicate (2773): a name, its place, and the distinct states and the states it generated.
export const entry = (name, place, generated, code = 2772) => `@!@!@STARTMSG ${code}:0 @!@!@\n<${name} ${place}>: ${generated}:${generated}`;
export const covered = (name, generated, line = 1) => entry(name, `line ${line}, col 1 to line ${line}, col 4 of module One`, generated);
// The matrix runner asks what level a property has with a cfg that names it as an invariant and gives no specification.
// Each entry is what an engine answers about a state predicate: everystate 0.4.6 searches nothing and reports success.
export const statePredicate = {
  tlc: 'echo "Error: The configuration file did not specify the initial state predicate."; exit 151',
  "everystate 0.4.6": `${tlcSuccess(0)}; exit 0`,
};
// The fakes call every property temporal, unless a test sets FAKE_LEVEL to a script that answers for the property in $name.
const answersLevel = [
  'cfg=$(printf "%s\\n" "$@" | grep "MC.cfg$")',
  'if [ -n "$cfg" ] && ! grep -Eq "^(SPECIFICATION|INIT) " "$cfg"; then',
  '  name=$(sed -n "s/^INVARIANT //p" "$cfg")',
  '  eval "$FAKE_LEVEL"',
  '  echo "Error: The invariant $name is not a state predicate (one with no primes or temporal operators)."',
  '  exit 76',
  'fi',
].join("\n");
// The matrix runner lists a passing spec's actions and explores it again to see which fire. The fakes answer both
// with `explore`, apart from the body, which then sees only the matrix's own runs and reach checks.
// Action is TLC's own name for a step no operator surrounds, so the default needs no module that defines it.
export function fakeTlc(dir, body, explore = `echo "${covered("Action", 1)}"; ${completed}`) {
  return command(dir, "tlc-java", [
    'if [[ " $* " == *" -help "* ]]; then',
    '  echo "TLC - provides model checking and simulation of TLA+ specifications - Version 2.19 of 08 August 2024"',
    '  exit 0',
    'fi',
    '[ "$1" = "-version" ] && exit 0',
    answersLevel,
    'if [[ "$*" == *" -coverage "* ]]; then',
    explore,
    'exit 0',
    'fi',
    body,
  ].join("\n"));
}
// What everystate gives: for a listing, the actions its postcondition prints, each at column 1 of module One unless
// it names another, and for an exploration, a dump with one edge per fired label. The releases print the listing on one
// line; with wrapped, it is laid out as everystate's main branch prints it, which is TLC's way, a value to a line.
export const explored = (listed, labels, { wrapped = false } = {}) => {
  const [open, between, close] = wrapped ? ["<< ", ",\n        ", " >>"] : ["<<", ", ", ">>"];
  const tuple = ([name, line, module = "One"]) => `${open}${[`\\"${name}\\"`, line, 1, `\\"${module}\\"`].join(between)}${close}`;
  const set = wrapped ? `{ ${listed.map(tuple).join(",\n     ")} }` : `{${listed.map(tuple).join(", ")}}`;
  return [
    'graph=$(printf "%s\\n" "$@" | grep "graph.dot$")',
    'token=$(sed -n "s/^POSTCONDITION Listed//p" "$cfg")',
    wrapped ? `echo "<< \\"$token\\",\n   ${set} >>"` : `echo "<<\\"$token\\", ${set}>>"`,
    ...labels.map((label) => `[ -z "$graph" ] || printf '%s\\n' '1 -> 2 [label="${label}",color="black",fontcolor="black"];' >> "$graph"`),
    completed,
  ].join("\n");
};
export function fakeEverystate(dir, body, version = "0.4.6", explore = explored([["Step", 1]], ["Step"])) {
  return command(dir, "everystate", [
    `[ "$1" = "--version" ] && { echo "everystate ${version}"; exit 0; }`,
    answersLevel,
    'if [[ "$*" == *" -dump "* ]] || grep -q "^POSTCONDITION Listed" "$cfg" 2>/dev/null; then',
    explore,
    'exit 0',
    'fi',
    body,
  ].join("\n"));
}
export const leanPin = "leanprover/lean4:v4.34.1";
// A fake elan line that lists the pin as installed, as the Lean checker asks before any elan run.
export const elanListsPin = `[ "$1 $2" = "toolchain list" ] && { echo "${leanPin} (default)"; exit 0; }`;
export function writeLeanProject(project) {
  mkdirSync(project, { recursive: true });
  writeFileSync(join(project, "lakefile.toml"), 'name = "model"\n');
  writeFileSync(join(project, "lean-toolchain"), leanPin + "\n");
}
// Run Python code from the repository root, with any further arguments in sys.argv.
export const runPython = (code, ...args) => spawnSync("python3", ["-B", "-c", code, ...args], { cwd: root, encoding: "utf8" });

let held;
// Return the last call that build makes through run, for a test that starts it in its own way. run starts none of them.
export function heldCall(build) {
  held = [];
  try {
    build();
    return held.at(-1);
  } finally {
    held = undefined;
  }
}

// A limit counts from before the program starts, and on a loaded machine a start alone has taken more than a second.
export function refuseShortLimit(extra) {
  for (const [name, limit] of Object.entries(extra)) {
    const seconds = name.endsWith("_TIMEOUT") && /^(\d+)s?$/.exec(limit)?.[1];
    assert.ok(!(seconds > 0 && seconds < 3),
      `${name}=${limit} can pass before the program has started. Use 3 seconds or more, or runAfterStart from helpers.mjs.`);
  }
}

const runEnv = (dir, extra) => ({
  ...process.env,
  PATH: join(dir, "bin") + ":" + process.env.PATH,
  JAVA: command(dir, "java", "exit 0"),
  TLC_JAR: "",
  TASK_TRACE: join(dir, "calls"),
  ...extra,
});

export function run(dir, script, args = [], extra = {}) {
  refuseShortLimit(extra);
  const argv = [script.endsWith(".py") ? "python3" : "bash", join(scripts, script), ...args];
  const env = runEnv(dir, extra);
  if (held) {
    held.push({ dir, argv, env });
    return { status: 0, stdout: "", stderr: "" };
  }
  return spawnSync(argv[0], argv.slice(1), { encoding: "utf8", env });
}

// Runs a Python helper as run does, for a test whose limit must stop a program that has started. Each program that the
// helper starts is handed on only once it has written its own pid to TASK_PID_FILE or has ended. The limit is unchanged,
// so it may be short. After 30 s the program is handed on anyway.
export function runAfterStart(dir, script, args = [], extra = {}) {
  const program = [
    "import importlib, os, sys, time",
    "from pathlib import Path",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import processes, runner",
    "guarded = processes.guarded",
    "def started(process):",
    "    try:",
    "        return str(process.pid) in Path(os.environ.get('TASK_PID_FILE')).read_text().split()",
    "    except FileNotFoundError:",
    "        return False",
    "def guarded_after_start(command, body, **options):",
    "    def after_start(process):",
    "        give_up = time.monotonic() + 30",
    "        while process.poll() is None and time.monotonic() < give_up and not started(process):",
    "            time.sleep(0.01)",
    "        return body(process)",
    "    return guarded(command, after_start, **options)",
    "processes.guarded = guarded_after_start",
    `sys.argv = ${JSON.stringify([script, ...args])}`,
    `runner.run(importlib.import_module(${JSON.stringify(script.replace(/\.py$/, ""))}).main)`,
  ].join("\n");
  return spawnSync("python3", ["-B", "-c", program],
    { encoding: "utf8", env: runEnv(dir, { TASK_PID_FILE: join(dir, "started.pid"), ...extra }) });
}

function isGone(pid) {
  try {
    process.kill(pid, 0);
    return false;
  } catch (error) {
    return error.code === "ESRCH";
  }
}

export function isStopped(pid) {
  if (isGone(pid)) return true;
  try {
    const stat = readFileSync(`/proc/${pid}/stat`, "utf8");
    const afterName = stat.slice(stat.lastIndexOf(") ") + 2);
    if (afterName.startsWith("Z")) return true;
  } catch {
    // Non-Linux hosts have no /proc/<pid>/stat; fall back to ps below.
  }
  const ps = spawnSync("ps", ["-o", "stat=", "-p", String(pid)], { encoding: "utf8" });
  if (!ps.error && ps.status === 0 && (ps.stdout.trim() === "" || ps.stdout.trim().startsWith("Z"))) return true;
  // The parent can reap a zombie during the checks above, and ps then lists nothing and exits 1.
  return isGone(pid);
}

export function processesWhere(match) {
  const listing = spawnSync("ps", ["-A", "-ww", "-o", "pid=,command="], { encoding: "utf8" }).stdout;
  return listing.split("\n").map((line) => line.trim().split(/\s+/)).filter(([pid, ...command]) => pid && match(command.join(" "))).map(([pid]) => Number(pid));
}

export function waitFor(condition) {
  const deadline = Date.now() + 1000;
  while (!condition() && Date.now() < deadline) {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 25);
  }
  return condition();
}

export function assertProcessStopped(pid) {
  const deadline = Date.now() + 1000;
  while (!isStopped(pid) && Date.now() < deadline) {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 25);
  }
  assert.ok(isStopped(pid), `expected child process ${pid} to stop`);
}

// A process that a stop must leave alone is neither ended nor suspended.
export function assertProcessRuns(pid) {
  const state = spawnSync("ps", ["-o", "stat=", "-p", String(pid)], { encoding: "utf8" });
  assert.match(state.stdout, /^\s*[IRS]/, state.stderr);
}
