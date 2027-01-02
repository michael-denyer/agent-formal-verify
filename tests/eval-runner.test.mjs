// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { appendFileSync, chmodSync, existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, symlinkSync, writeFileSync } from "node:fs";
import { join, relative } from "node:path";
import { afterEach, test } from "node:test";
import { assertProcessStopped, fixture, removeFixtures, root } from "./helpers.mjs";

afterEach(removeFixtures);
const lib = join(root, "evals/lib");
const harnessFixtures = join(root, "tests/fixtures/harness");
const python = (args, options = {}) => spawnSync("python3", ["-I", "-B", ...args], { encoding: "utf8", ...options });

// --- the runner ----------------------------------------------------------------------------------------------------

const fakeCase = (prompt, timeout) => `schema_version: "1.1"
name: fake
execution:
  max_turns: 5
  timeout_seconds: ${timeout}
  allowed_tools: [Read]
  prompt: |
    ${prompt}
    Second line.
context:
  scaffold_script: scaffold.sh
graders:
  - name: loaded
    type: tool_used
`;

function fakeRoot() {
  const dir = fixture();
  for (const name of ["fake", "slow"]) {
    const caseDir = join(dir, "repo/evals", name);
    mkdirSync(caseDir, { recursive: true });
    writeFileSync(join(caseDir, "case.yaml"), fakeCase(name === "slow" ? "HANG please" : "Do the work.", name === "slow" ? 1 : 60));
    writeFileSync(join(caseDir, "scaffold.sh"), "#!/bin/bash\nset -euo pipefail\necho alpha > notes.txt\npwd > scaffold-cwd.txt\necho \"$HOME\" > scaffold-home.txt\ncompgen -e | sort > scaffold-env-names.txt\n");
    writeFileSync(join(caseDir, "checks.json"), JSON.stringify([
      { name: "loaded-setup", kind: "skill", skill: "setup" },
      { name: "said-it", kind: "reply", pattern: "^The setup skill prepares" },
      { name: "edited-notes", kind: "file", path: "notes.txt", pattern: "beta" },
      { name: "judged", kind: "judge", criteria: "x", focus: "reply" },
    ]));
  }
  writeFileSync(join(dir, "repo/package.json"), JSON.stringify({ name: "fake", version: "1.0.0", files: ["opencode.mjs", "skills/", "!skills/**/.lake/", "README.md"] }));
  writeFileSync(join(dir, "repo/opencode.mjs"), "export default {};\n");
  writeFileSync(join(dir, "repo/README.md"), "readme\n");
  for (const skill of ["setup", "formal-verify"]) mkdirSync(join(dir, "repo/skills", skill, ".lake"), { recursive: true });
  writeFileSync(join(dir, "repo/skills/setup/SKILL.md"), "setup\n");
  writeFileSync(join(dir, "repo/skills/setup/.lake/big"), "x");
  // The fake agents record their arguments, environment and whether stdin is /dev/null, then play a canned session.
  // On HANG they wait on a child that adds a line to ticks.txt every 0.1 s, so a timeout that kills only the agent
  // leaves the file growing. On stub/background they start the same child and exit at once.
  // On stub/unreaped they leave an exited process in their group whose parent, in its own session, does not reap it.
  for (const [name, canned] of [["opencode", "opencode.jsonl"], ["pi", "pi.jsonl"]]) {
    const body = `case "$*" in
  *HANG*) while :; do echo tick >> ticks.txt; sleep 0.1; done & echo $! > child.pid; wait;;
  *stub/background*) while :; do echo tick >> ticks.txt; sleep 0.1; done & echo $! > child.pid;;
  *stub/unreaped*) python3 -I -c 'import os, time
ready, tell = os.pipe()
if os.fork():
    os.read(ready, 1)
elif os.fork():
    os.setsid()
    time.sleep(0.2)
    os.write(tell, b"x")
    time.sleep(2)';;
esac
case "$*" in
  *stub/exit*) echo "agent failed" >&2; exit 7;;
  *stub/empty*) echo "no events"; exit 0;;
esac
python3 -I -c 'import os; print(os.path.samestat(os.fstat(0), os.stat(os.devnull)))' > stdin-is-devnull.txt
printf '%s\\n' "$@" > argv.txt
env | grep -E '^(HOME|XDG_|OPENCODE_)' | sort > env.txt
compgen -e | sort > env-names.txt
echo beta > notes.txt
case "$*" in
  *stub/flaky*)
    if [ -f "${join(dir, "first-repeat")}" ]; then echo alpha > notes.txt; else touch "${join(dir, "first-repeat")}"; fi
    ;;
  *stub/pi-recover*)
    echo '{"type":"message_end","message":{"role":"assistant","stopReason":"error"}}'
    echo '{"type":"auto_retry_start"}'
    ;;
  *stub/pi-malformed*) echo '{"type":"message_end","message":{"role":"assistant","stopReason":"toolUse","content":[{"type":"toolCall","id":"m","name":"read","arguments":{"path":42}}]}}';;
  *stub/opencode-malformed*) echo '{"type":"tool_use","part":{"type":"tool","id":"m","tool":"read","state":{"status":"error","input":{"filePath":42},"error":"Invalid arguments"}}}';;
  *stub/nested*) python3 -I -c 'print("[" * 1000000)';;
esac
cat "${join(harnessFixtures, canned)}"
case "$*" in
  *stub/error-event*) echo '{"type":"error","error":{"name":"ProviderError"}}';;
  *stub/opencode-length*) echo '{"type":"step_finish","part":{"type":"step-finish","reason":"length"}}';;
  *stub/opencode-tool-*)
    echo '{"type":"step_finish","part":{"type":"step-finish","reason":"tool-calls"}}'
    if [[ "$*" == *stub/opencode-tool-start* ]]; then echo '{"type":"step_start"}'; fi
    ;;
  *stub/pi-recover*)
    echo '{"type":"message_end","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"The setup skill prepares tools."}]}}'
    echo '{"type":"auto_retry_end","success":true}'
    ;;
  *stub/pi-error*) echo '{"type":"message_end","message":{"role":"assistant","stopReason":"error"}}';;
  *stub/pi-aborted*) echo '{"type":"message_end","message":{"role":"assistant","stopReason":"aborted"}}';;
  *stub/pi-length*) echo '{"type":"message_end","message":{"role":"assistant","stopReason":"length"}}';;
  *stub/pi-tool-*)
    echo '{"type":"message_end","message":{"role":"assistant","stopReason":"toolUse"}}'
    if [[ "$*" == *stub/pi-tool-start* ]]; then echo '{"type":"message_start","message":{"role":"assistant"}}'; fi
    ;;
esac
`;
    const path = join(dir, "bin", name);
    writeFileSync(path, "#!/bin/bash\n" + body);
    chmodSync(path, 0o755);
  }
  return dir;
}

function runner(dir, args, extra = {}, script = "run.py") {
  return python([join(lib, script), "--root", join(dir, "repo"), "--real-home", join(dir, "real"), "--out", join(dir, "out"), ...args], {
    env: { ...process.env, ...extra, PATH: `${join(dir, "bin")}:${process.env.PATH}` }, timeout: 60000,
  });
}
const runDir = (done) => done.stdout.match(/^RUN (.+)$/m)[1];

// The case's timeout starts once the agent's process exists, so on a loaded machine one second can pass before the
// fake agent starts the child it waits on. Start that clock only once the child has ticked and its pid is written, or
// the agent has exited, so the timeout has a running child to stop. After 30 s the clock starts anyway.
function runnerAfterChildStarts(dir, args, then = []) {
  const program = [
    "import os, signal, sys, time",
    "from pathlib import Path",
    `sys.path.insert(0, ${JSON.stringify(lib)})`,
    "import run",
    "launch, guarded = run.launch, run.processes.guarded",
    "def guarded_after_child_starts(command, body, *, cwd, **options):",
    "    def after_start(process):",
    "        files = [Path(cwd, 'ticks.txt'), Path(cwd, 'child.pid')]",
    "        give_up = time.monotonic() + 30",
    "        while process.poll() is None and time.monotonic() < give_up and not all(f.exists() and f.stat().st_size for f in files):",
    "            time.sleep(0.01)",
    ...then.map((line) => `        ${line}`),
    "        return body(process)",
    "    return guarded(command, after_start, cwd=cwd, **options)",
    "def launch_after_child_starts(*args, **kwargs):",
    "    run.processes.guarded = guarded_after_child_starts",
    "    try:",
    "        return launch(*args, **kwargs)",
    "    finally:",
    "        run.processes.guarded = guarded",
    "run.launch = launch_after_child_starts",
    "run.start(run.main)",
  ].join("\n");
  return python(["-B", "-c", program, "--root", join(dir, "repo"), "--real-home", join(dir, "real"), "--out", join(dir, "out"), ...args], {
    env: { ...process.env, PATH: `${join(dir, "bin")}:${process.env.PATH}` }, timeout: 60000,
  });
}

test("run.py runs a case on OpenCode with a staged home, a plugin copy and no stdin", () => {
  const dir = fakeRoot();
  const done = runner(dir, ["--harness", "opencode", "--model", "prov/m", "--case", "fake"]);
  assert.equal(done.status, 0, done.stderr);
  const run = runDir(done);
  assert.match(done.stdout, /^PASS loaded-setup$/m);
  assert.match(done.stdout, /^PASS said-it$/m);
  assert.match(done.stdout, /^PASS edited-notes$/m);
  assert.match(done.stdout, /^SKIP judged: no judge given$/m);
  assert.match(done.stdout, /^SUMMARY 3 of 4 checks passed, 1 skipped$/m);
  const workspace = join(run, "home/cwd");
  assert.equal(readFileSync(join(workspace, "stdin-is-devnull.txt"), "utf8").trim(), "True");
  assert.equal(readFileSync(join(workspace, "scaffold-home.txt"), "utf8").trim(), join(run, "home"));
  assert.equal(readFileSync(join(workspace, "scaffold-cwd.txt"), "utf8").trim(), realpathSync(workspace));
  assert.deepEqual(readdirSync(join(run, "home/plugin")).sort(), ["README.md", "opencode.mjs", "package.json", "skills"]);
  assert.ok(existsSync(join(run, "home/plugin/skills/setup/SKILL.md")));
  assert.ok(!existsSync(join(run, "home/plugin/skills/setup/.lake")));
  const argv = readFileSync(join(workspace, "argv.txt"), "utf8").split("\n");
  assert.deepEqual(argv.slice(0, 8), ["run", "--standalone", "--format", "json", "--auto", "--model", "prov/m", "Do the work."]);
  assert.equal(argv[8], "Second line.");
  const env = readFileSync(join(workspace, "env.txt"), "utf8");
  assert.match(env, new RegExp(`^HOME=${join(run, "home")}$`, "m"));
  assert.match(env, new RegExp(`^XDG_CONFIG_HOME=${join(run, "home/.config")}$`, "m"));
  for (const [variable, sub] of [["XDG_DATA_HOME", ".local/share"], ["XDG_CACHE_HOME", ".cache"], ["XDG_STATE_HOME", ".local/state"]]) {
    assert.match(env, new RegExp(`^${variable}=${join(dir, "real", sub)}$`, "m"));
  }
  assert.match(env, /^OPENCODE_DISABLE_CLAUDE_CODE=1$/m);
  const config = JSON.parse(env.match(/^OPENCODE_CONFIG_CONTENT=(.*)$/m)[1]);
  assert.deepEqual(config, { plugin: [`file://${join(run, "home/plugin")}`], permission: { question: "deny", subagent: "deny", execute: "deny" } });
  assert.equal(JSON.parse(readFileSync(join(run, "grades.json"), "utf8")).harness, "opencode");
  assert.ok(existsSync(join(run, "events.jsonl")) && existsSync(join(run, "stderr.txt")));
});

test("run.py, grade.py and compare.py combine an evidence-first retry with workspace probes", () => {
  const dir = fakeRoot();
  const caseDir = join(dir, "repo/evals/fake");
  const checksPath = join(caseDir, "checks.json");
  const checks = JSON.parse(readFileSync(checksPath, "utf8"));
  checks.push({ name: "probed", kind: "probe", probe: "receive-window" });
  writeFileSync(checksPath, JSON.stringify(checks));
  const windowSource = readFileSync(join(root, "evals/lean-receive-window/commits/5-name-last-sequence-number/window.py"), "utf8");
  const fixedWindow = windowSource.replace("return self.base + self.size", "return self.base + self.size - 1");
  appendFileSync(join(caseDir, "scaffold.sh"), "cat > window.py <<'PY'\n" + fixedWindow + "\nPY\n");
  const judge = join(dir, "judge.py");
  writeFileSync(judge, `import sys
prompt = sys.stdin.read()
assert "Grade only the supplied work against the criterion" in prompt
assert "Criterion\\nx\\n\\nWork (reply)\\nThe setup skill prepares" in prompt
if sys.argv[1] == "220":
    print("Checklist cut off before the verdict.")
else:
    assert sys.argv[1] == "600"
    print("The setup skill was loaded.\\nVERDICT PASS")
`);
  const gradingOptions = ["--probe-workspace", "--judge-protocol", "evidence-first",
    "--judge", `python3 -I ${judge} 220`, "--judge-retry", `python3 -I ${judge} 600`];
  const done = runner(dir, ["--harness", "opencode", "--model", "prov/m", "--case", "fake", ...gradingOptions]);
  assert.equal(done.status, 0, done.stderr);
  assert.match(done.stdout, /^PASS judged$/m);
  assert.match(done.stdout, /^PASS probed$/m);
  const run = runDir(done);
  const saved = JSON.parse(readFileSync(join(run, "grades.json"), "utf8"));
  assert.deepEqual(saved.checks.find(({ name }) => name === "judged"),
    { name: "judged", status: "PASS", reason: "The setup skill was loaded." });

  const archived = join(dir, "archived-grades.json");
  const replay = python([join(lib, "grade.py"), caseDir, "opencode", join(run, "events.jsonl"),
    "--workspace", join(run, "home/cwd"), "--json", archived, ...gradingOptions]);
  assert.equal(replay.status, 0, replay.stderr);
  assert.deepEqual(JSON.parse(readFileSync(archived, "utf8")), saved);

  const compared = compare(dir, ["--model", "prov/m", "--case", "fake", ...gradingOptions]);
  assert.equal(compared.status, 0, compared.stderr);
  const report = comparison(dir);
  assert.equal(report.judge_protocol, "evidence-first");
  assert.equal(report.probe_workspace, true);
  assert.deepEqual(report.runs[0].score, { passed: 4, failed: 0, skipped: 0 });
  assert.equal(report.summary[0].all_pass_runs, 1);
  assert.deepEqual(JSON.parse(readFileSync(report.runs[0].grades, "utf8")), saved);
});

test("run.py rejects partial judge configuration before starting the agent", () => {
  const dir = fakeRoot();
  const done = runner(dir, ["--harness", "opencode", "--model", "prov/m", "--case", "fake",
    "--judge-protocol", "evidence-first", "--judge", "fake"]);
  assert.equal(done.status, 2);
  assert.match(done.stderr, /evidence-first requires --judge and --judge-retry/);
  assert.ok(!existsSync(join(dir, "out")));
});

test("run.py runs a case on Pi with the real agent dir and the two skills", () => {
  const dir = fakeRoot();
  const done = runner(dir, ["--harness", "pi", "--model", "prov/m", "--case", "fake"]);
  assert.equal(done.status, 0, done.stderr);
  const run = runDir(done);
  assert.match(done.stdout, /^SUMMARY 3 of 4 checks passed, 1 skipped$/m);
  const argv = readFileSync(join(run, "home/cwd/argv.txt"), "utf8").split("\n");
  const plugin = join(run, "home/plugin");
  assert.deepEqual(argv.slice(0, -1), ["-p", "--mode", "json", "--model", "prov/m", "--agent-dir", join(dir, "real/.pi/agent"), "--no-session",
    "--no-context-files", "--no-skills", "--no-extensions", "--no-prompt-templates", "--no-themes", "--no-mcp",
    "--skill", join(plugin, "skills/formal-verify"), "--skill", join(plugin, "skills/setup"), "Do the work.\nSecond line."].flatMap((a) => a.split("\n")));
});

test("run.py refuses to run Pi when its agent dir would change the system prompt", () => {
  for (const name of ["SYSTEM.md", "APPEND_SYSTEM.md"]) {
    const dir = fakeRoot();
    mkdirSync(join(dir, "real/.pi/agent"), { recursive: true });
    writeFileSync(join(dir, "real/.pi/agent", name), "Always answer in French.\n");
    const done = runner(dir, ["--harness", "pi", "--model", "prov/m", "--case", "fake"]);
    assert.equal(done.status, 2, name);
    assert.ok(done.stderr.includes(`Pi would add ${join(dir, "real/.pi/agent", name)} to every run's system prompt`), done.stderr);
    assert.doesNotMatch(done.stdout, /^RUN /m, name);
    assert.equal(runner(dir, ["--harness", "opencode", "--model", "prov/m", "--case", "fake"]).status, 0, name);
  }
});

// The agent runs with its tools approved and no sandbox, so a token exported in the caller's shell must not reach it.
const passedNames = new Set(["HOME", "PATH", "TMPDIR", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "NODE_USE_SYSTEM_CA",
  "PI_OFFLINE", "PI_SKIP_VERSION_CHECK", "PI_TELEMETRY", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
  "OPENCODE_DISABLE_CLAUDE_CODE", "OPENCODE_CONFIG_CONTENT", "PWD", "SHLVL", "OLDPWD"]);

test("run.py gives the scaffold and the agent none of the caller's other variables", () => {
  for (const harness of ["opencode", "pi"]) {
    const dir = fakeRoot();
    const done = runner(dir, ["--harness", harness, "--model", "prov/m", "--case", "fake"], { AFV_CALLER_ONLY: "must-not-pass" });
    assert.equal(done.status, 0, done.stderr);
    for (const file of ["scaffold-env-names.txt", "env-names.txt"]) {
      const names = readFileSync(join(runDir(done), "home/cwd", file), "utf8").split("\n").filter(Boolean);
      assert.ok(names.includes("HOME") && names.includes("PATH"), `${harness} ${file}`);
      assert.deepEqual(names.filter((name) => !passedNames.has(name)), [], `${harness} ${file}`);
    }
  }
});

test("run.py kills an agent that outlives the case's timeout, still grades, and exits 1", () => {
  const dir = fakeRoot();
  const done = runnerAfterChildStarts(dir, ["--harness", "pi", "--model", "prov/m", "--case", "slow"]);
  assert.equal(done.status, 1, done.stderr);
  assert.match(done.stderr, /PROBLEM slow: timed out after 1 seconds/);
  assert.match(done.stdout, /^SUMMARY /m);
  // A killed child can stay a zombie where nothing reaps it, as under a container's PID 1, so watch what it does.
  const workspace = join(runDir(done), "home/cwd");
  const ticks = () => readFileSync(join(workspace, "ticks.txt"), "utf8").length;
  const before = ticks();
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 600);
  const survived = ticks() > before;
  if (survived) process.kill(Number(readFileSync(join(workspace, "child.pid"), "utf8")), "SIGKILL");
  assert.ok(before > 0, "the child never ran");
  assert.ok(!survived, "the agent's child outlived the timeout");
});

test("a signal that ends run.py stops the agent first", () => {
  const dir = fakeRoot();
  const done = runnerAfterChildStarts(dir, ["--harness", "pi", "--model", "prov/m", "--case", "slow"], ["os.kill(os.getpid(), signal.SIGTERM)"]);
  assert.equal(done.signal, "SIGTERM", done.stderr);
  const [run] = readdirSync(join(dir, "out"));
  const child = Number(readFileSync(join(dir, "out", run, "home/cwd/child.pid"), "utf8"));
  try {
    assertProcessStopped(child);
  } catch (error) {
    process.kill(child, "SIGKILL");
    throw error;
  }
});

test("run.py stops the background jobs that an agent leaves when it exits normally", () => {
  const dir = fakeRoot();
  const done = runner(dir, ["--harness", "pi", "--model", "stub/background", "--case", "fake"]);
  assert.match(done.stdout, /^SUMMARY /m, done.stderr);
  const workspace = join(runDir(done), "home/cwd");
  const ticks = () => readFileSync(join(workspace, "ticks.txt"), "utf8").length;
  const before = ticks();
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 600);
  const survived = ticks() > before;
  if (survived) process.kill(Number(readFileSync(join(workspace, "child.pid"), "utf8")), "SIGKILL");
  assert.ok(before > 0, "the child never ran");
  assert.ok(!survived, "the agent's background job outlived the run");
});

// macOS answers EPERM, not ESRCH, for a group whose processes have all exited. Linux signals the exited process.
test("run.py completes when only an exited, unreaped process is left in the agent's group", () => {
  const dir = fakeRoot();
  const done = runner(dir, ["--harness", "pi", "--model", "stub/unreaped", "--case", "fake"]);
  assert.equal(done.status, 0, done.stderr);
  assert.match(done.stdout, /^SUMMARY 3 of 4 checks passed, 1 skipped$/m);
});

test("run.py reports a case whose package cannot be staged and starts nothing", () => {
  const dir = fakeRoot();
  writeFileSync(join(dir, "repo/package.json"), "{");
  const done = runner(dir, ["--harness", "pi", "--model", "prov/m", "--case", "fake"]);
  assert.equal(done.status, 1, done.stderr);
  assert.match(done.stderr, /^PROBLEM fake: could not prepare case: npm pack failed for /m);
  assert.doesNotMatch(done.stdout, /^SUMMARY /m);
  assert.ok(!existsSync(join(runDir(done), "events.jsonl")), "the agent ran without its plugin");
});

test("run.py takes --root and --out relative to the caller's directory", () => {
  const dir = fakeRoot();
  const from = (name) => relative(process.cwd(), join(dir, name));
  const done = runner(dir, ["--harness", "opencode", "--model", "stub/x", "--case", "fake", "--root", from("repo"), "--out", from("out")]);
  assert.equal(done.status, 0, done.stdout + done.stderr);
  assert.match(readFileSync(join(runDir(done), "home/cwd/env.txt"), "utf8"), /^HOME=\//m);
});

test("run.py and compare.py default to the package that holds a shared evals link", () => {
  const dir = fakeRoot();
  const shared = join(dir, "repo/evals/lib");
  symlinkSync(lib, shared);
  // The error for an unknown case lists the cases of the package in use.
  const cases = (script) => python([script, "--harness", "opencode", "--model", "m", "--case", "nonesuch", "--out", join(dir, "out")]).stderr;
  for (const script of ["run.py", "compare.py"]) assert.match(cases(join(shared, script)), /available: fake, slow$/m);
  // A link from a folder that is no package leads to the script's own package.
  symlinkSync(join(lib, "run.py"), join(dir, "bin/run"));
  symlinkSync(join(root, "evals"), join(dir, "evals"));
  symlinkSync(lib, join(dir, "lib"));
  for (const link of ["bin/run", "evals/lib/run.py", "lib/run.py"]) assert.match(cases(join(dir, link)), /available: .*kani-frame-size/, link);
});

test("run.py rejects an unknown case and a missing model with status 2", () => {
  const dir = fakeRoot();
  assert.equal(runner(dir, ["--harness", "pi", "--model", "m", "--case", "nonesuch"]).status, 2);
  assert.equal(runner(dir, ["--harness", "pi"]).status, 2);
  assert.equal(runner(dir, ["--harness", "claude", "--model", "m"]).status, 2);
});

test("run.py runs every case --runs times, each in its own directory", () => {
  const dir = fakeRoot();
  const done = runner(dir, ["--harness", "opencode", "--model", "prov/m", "--case", "fake", "--runs", "2"]);
  assert.equal(done.status, 0, done.stderr);
  assert.equal(new Set(done.stdout.match(/^RUN .+$/gm)).size, 2);
});

function compare(dir, args) {
  return runner(dir, ["--harness", "opencode", ...args], {}, "compare.py");
}
const comparison = (dir) => JSON.parse(readFileSync(join(dir, "out/comparison.json"), "utf8"));

test("compare.py reports exact repeat membership, score spread, skips and the skill verdict", () => {
  const dir = fakeRoot();
  const done = compare(dir, ["--model", "stub/steady", "--model", "stub/flaky", "--case", "fake", "--runs", "2"]);
  assert.equal(done.status, 0, done.stderr);
  const report = comparison(dir);
  assert.deepEqual(report.models, ["stub/steady", "stub/flaky"]);
  assert.deepEqual(report.cases, ["fake"]);
  assert.equal(report.repeats, 2);
  assert.deepEqual(report.runs.map((r) => [r.model, r.case, r.repeat, r.score]), [
    ["stub/steady", "fake", 1, { passed: 2, failed: 0, skipped: 1 }],
    ["stub/steady", "fake", 2, { passed: 2, failed: 0, skipped: 1 }],
    ["stub/flaky", "fake", 1, { passed: 2, failed: 0, skipped: 1 }],
    ["stub/flaky", "fake", 2, { passed: 1, failed: 1, skipped: 1 }],
  ]);
  assert.equal(new Set(report.runs.map((r) => r.run_dir)).size, 4);
  for (const run of report.runs) {
    assert.equal(run.criteria_total, 3);
    assert.equal(run.status, "completed");
    assert.deepEqual(run.skill_checks, [{ name: "loaded-setup", skill: "setup", status: "PASS" }]);
    assert.equal(run.workspace, join(run.run_dir, "home/cwd"));
    for (const artifact of [run.events, run.stderr, run.scaffold_log, run.grades]) assert.ok(existsSync(artifact));
  }
  assert.deepEqual(report.summary.map((s) => [
    s.model, s.score_min, s.score_max, s.passed_criteria, s.scored_criteria_total, s.skipped_criteria, s.all_pass_runs,
  ]), [
    ["stub/steady", 2, 2, 4, 6, 2, 0], ["stub/flaky", 1, 2, 3, 6, 2, 0],
  ]);
  assert.match(done.stdout, /stub\/flaky \| fake: 3\/6 substantive checks passed, 2 substantive skips across all attempts.*score range 1–2\/3/);
  const original = readFileSync(join(dir, "out/comparison.json"), "utf8");
  assert.equal(compare(dir, ["--model", "stub/steady", "--case", "fake"]).status, 2);
  assert.equal(readFileSync(join(dir, "out/comparison.json"), "utf8"), original);
});

test("compare.py retains failed and unscored attempts, including an OpenCode error on exit zero", () => {
  const dir = fakeRoot();
  const done = compare(dir, ["--model", "stub/error-event", "--model", "stub/exit", "--model", "stub/empty",
    "--model", "stub/opencode-length", "--case", "fake"]);
  assert.equal(done.status, 1, done.stderr);
  const { runs, summary } = comparison(dir);
  assert.deepEqual(runs.map((r) => [r.status, r.score]), [["failed", null], ["failed", null], ["unscored", null], ["unscored", null]]);
  assert.match(runs[0].problem, /OpenCode reported an error event/);
  assert.match(readFileSync(runs[0].events, "utf8"), /ProviderError/);
  assert.equal(runs[0].skill_checks[0].status, "PASS");
  assert.match(runs[1].problem, /exited with status 7/);
  assert.match(runs[2].problem, /no finished model request/);
  assert.match(runs[3].problem, /OpenCode truncated the final model response/);
  assert.ok(runs.every((r) => existsSync(r.grades)));
  assert.deepEqual(summary.map((s) => [s.scored_runs, s.failed_runs, s.unscored_runs, s.score_min]), [
    [0, 1, 0, null], [0, 1, 0, null], [0, 0, 1, null], [0, 0, 1, null],
  ]);
});

test("compare.py uses Pi's final assistant stop reason after possible retries", () => {
  const dir = fakeRoot();
  const done = compare(dir, ["--harness", "pi", "--case", "fake", "--model", "stub/pi-recover",
    "--model", "stub/pi-error", "--model", "stub/pi-aborted", "--model", "stub/pi-length"]);
  assert.equal(done.status, 1, done.stderr);
  const { runs } = comparison(dir);
  assert.deepEqual(runs.map((r) => [r.status, r.score]), [
    ["completed", { passed: 2, failed: 0, skipped: 1 }], ["failed", null], ["failed", null], ["unscored", null],
  ]);
  assert.match(runs[1].problem, /final stop reason of error/);
  assert.match(runs[2].problem, /final stop reason of aborted/);
  assert.match(runs[3].problem, /Pi truncated the final model response/);
});

test("compare.py scores a run with a malformed tool call, and the runs after one that is nested too deeply to read, on both harnesses", () => {
  const scored = ["completed", { passed: 2, failed: 0, skipped: 1 }, null];
  const refused = ["unscored", null, "event stream contains a record that is nested too deeply"];
  for (const harness of ["opencode", "pi"]) {
    const dir = fakeRoot();
    const done = compare(dir, ["--harness", harness, "--case", "fake",
      "--model", `stub/${harness}-malformed`, "--model", "stub/nested", "--model", "stub/steady"]);
    assert.equal(done.status, 1, done.stderr);
    assert.deepEqual(comparison(dir).runs.map((r) => [r.status, r.score, r.problem]), [scored, refused, scored]);
  }
});

test("compare.py leaves pending tool continuations unscored on both harnesses", () => {
  for (const harness of ["opencode", "pi"]) {
    const dir = fakeRoot();
    const done = compare(dir, ["--harness", harness, "--case", "fake",
      "--model", `stub/${harness}-tool-end`, "--model", `stub/${harness}-tool-start`]);
    assert.equal(done.status, 1, done.stderr);
    const { runs } = comparison(dir);
    assert.deepEqual(runs.map((r) => [r.status, r.score]), [["unscored", null], ["unscored", null]]);
    assert.match(runs[0].problem, /did not finish the model response after a tool call/);
    assert.match(runs[1].problem, /ended with an unfinished model request/);
  }
});

test("compare.py records scaffold failure, timeout and a completed run with all substantive checks skipped", () => {
  const dir = fakeRoot();
  const unavailable = join(dir, "repo/evals/fake/checks.json");
  writeFileSync(unavailable, JSON.stringify([{ name: "judged", kind: "judge", criteria: "x", focus: "reply" }]));
  const broken = join(dir, "repo/evals/broken");
  mkdirSync(broken);
  writeFileSync(join(broken, "case.yaml"), fakeCase("Do the work.", 60));
  writeFileSync(join(broken, "scaffold.sh"), "exit 8\n");
  writeFileSync(join(broken, "checks.json"), readFileSync(unavailable));
  const done = compare(dir, ["--model", "stub/steady", "--case", "fake", "--case", "slow", "--case", "broken"]);
  assert.equal(done.status, 1, done.stderr);
  const { runs, summary } = comparison(dir);
  assert.deepEqual(runs.map((r) => [r.case, r.status, r.score]), [
    ["fake", "unscored", null], ["slow", "timeout", null], ["broken", "failed", null],
  ]);
  assert.equal(runs[0].checks_skipped, 1);
  assert.equal(summary[0].skipped_criteria, 1);
  assert.match(done.stdout, /stub\/steady \| fake: 0\/0 substantive checks passed, 1 substantive skips across all attempts/);
  assert.equal(runs[1].problem, "timed out after 1 seconds");
  assert.match(runs[2].problem, /scaffold.sh exited with status 8/);
  assert.equal(runs[2].grades, null);
  assert.equal(runs[2].events, null);
  assert.ok(existsSync(runs[2].scaffold_log));
  assert.deepEqual(summary.map((s) => [s.failed_runs, s.timed_out_runs, s.unscored_runs]), [[0, 0, 1], [0, 1, 0], [1, 0, 0]]);
});

test("compare.py uses an explicit local provider and leaves other model configs alone", () => {
  const dir = fakeRoot();
  const done = compare(dir, ["--model", "stub/steady", "--local-qwen", "--case", "fake"]);
  assert.equal(done.status, 0, done.stderr);
  const { models, runs, local_qwen_url } = comparison(dir);
  const modelId = "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M";
  assert.deepEqual(models, ["stub/steady", `splash/${modelId}`]);
  assert.equal(local_qwen_url, "http://127.0.0.1:8000/v1");
  const [remote, local] = runs.map((r) => readFileSync(join(r.workspace, "env.txt"), "utf8"));
  assert.match(remote, new RegExp(`^XDG_DATA_HOME=${join(dir, "real/.local/share")}$`, "m"));
  assert.match(local, new RegExp(`^XDG_DATA_HOME=${join(runs[1].run_dir, "home/.local/share")}$`, "m"));
  assert.match(local, new RegExp(`^XDG_STATE_HOME=${join(runs[1].run_dir, "home/.local/state")}$`, "m"));
  const [remoteConfig, localConfig] = [remote, local].map((env) => JSON.parse(env.match(/^OPENCODE_CONFIG_CONTENT=(.*)$/m)[1]));
  assert.ok(!("provider" in remoteConfig));
  assert.deepEqual(localConfig.permission, remoteConfig.permission);
  assert.deepEqual(localConfig.provider, { splash: {
    name: "Local Qwen 4", npm: "@ai-sdk/openai-compatible", options: { baseURL: local_qwen_url },
    models: { [modelId]: { name: "Qwen 4", limit: { context: 131072, output: 8192 }, tool_call: true } },
  } });
  assert.deepEqual(readFileSync(join(runs[1].workspace, "argv.txt"), "utf8").split("\n").slice(5, 7), ["--model", `splash/${modelId}`]);
});

test("compare.py validates the selection before starting a run", () => {
  const dir = fakeRoot();
  for (const args of [
    [], ["--model", "stub/steady", "--case", "unknown"], ["--model", "stub/steady", "--runs", "0"],
    ["--harness", "pi", "--local-qwen"], ["--model", "stub/steady", "--judge-protocol", "evidence-first"],
  ]) {
    assert.equal(compare(dir, args).status, 2);
  }
  assert.ok(!existsSync(join(dir, "out")));
});
