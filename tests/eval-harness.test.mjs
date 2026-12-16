// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, readdirSync, readFileSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, gitEnv, removeFixtures, root } from "./helpers.mjs";

afterEach(removeFixtures);
const lib = join(root, "evals/lib");
const harnessFixtures = join(root, "tests/fixtures/harness");
const cases = ["tla-mailbox-close", "tla-mailbox-set-full", "lean-receive-window", "kani-frame-size"];
const callerCases = ["window-base-north", "window-base-south"];
const historyPatch = "diff --git a/src/lib.rs b/src/lib.rs\nindex 1234567..89abcde 100644\n";
const python = (args, options = {}) => spawnSync("python3", ["-I", ...args], { encoding: "utf8", ...options });

const reading = (harness, file, workspace = "") => {
  const script = "import dataclasses, json, sys; sys.path.insert(0, sys.argv[1]); import transcript; " +
    "run = transcript.READERS[sys.argv[2]](open(sys.argv[3]), sys.argv[4] or None); print(json.dumps(dataclasses.asdict(run)))";
  const done = python(["-c", script, lib, harness, join(harnessFixtures, file), workspace]);
  assert.equal(done.status, 0, done.stderr);
  return JSON.parse(done.stdout);
};

// The same session on each harness: the setup skill loads, a shell command fails, an edit of notes.txt fails, a second succeeds.
for (const [harness, file, workspace] of [["claude", "claude.jsonl", ""], ["opencode", "opencode.jsonl", "/tmp/ws"], ["pi", "pi.jsonl", ""]]) {
  test(`${harness} reader gives the shared calls, reply and usage`, () => {
    const run = reading(harness, file, workspace);
    assert.equal(run.workspace, "/tmp/ws");
    assert.deepEqual(run.calls.map((c) => [c.kind, c.path, c.skill, c.ok]), [
      ["skill", harness === "pi" ? "/plugin/skills/setup/SKILL.md" : "", "setup", true],
      ["shell", "", "", false],
      ["edit", "notes.txt", "", false],
      ["edit", "notes.txt", "", true],
    ]);
    assert.equal(run.calls[1].command, "ls /nonexistent-afv-probe");
    assert.match(run.calls[1].output, /No such file or directory/);
    assert.match(run.reply, /^The setup skill prepares/);
    assert.ok(run.text.endsWith(run.reply));
    assert.deepEqual(run.usage, { requests: 5, input: 5550, output: 70 });
  });
}

test("file paths resolve as the harness's tools resolve them: relative to the workspace, and without Pi's @ prefix", () => {
  const dir = fixture();
  const file = join(dir, "pi.jsonl");
  const edit = (id, path) => JSON.stringify({ type: "message_end", message: { role: "assistant", content: [{ type: "toolCall", id, name: "edit", arguments: { path } }] } });
  const paths = ["@src/lib.rs", "../cwd/src/lib.rs", "src/../src/lib.rs", "/tmp/home/cwd/./src/lib.rs", "../other/x.rs"];
  writeFileSync(file, [JSON.stringify({ type: "session", cwd: "/tmp/home/cwd" }), ...paths.map((p, i) => edit(`e${i}`, p))].join("\n") + "\n");
  const script = "import json, sys; sys.path.insert(0, sys.argv[1]); import transcript; " +
    "print(json.dumps([c.path for c in transcript.read_pi(open(sys.argv[2])).calls]))";
  const done = python(["-c", script, lib, file]);
  assert.equal(done.status, 0, done.stderr);
  assert.deepEqual(JSON.parse(done.stdout), ["src/lib.rs", "src/lib.rs", "src/lib.rs", "src/lib.rs", "/tmp/home/other/x.rs"]);
});

test("a workspace matches however it is spelled: doubled slashes, a trailing /., a symlink, or relative to the grader's directory", () => {
  const dir = fixture();
  mkdirSync(join(dir, "ws"), { recursive: true });
  symlinkSync(join(dir, "ws"), join(dir, "link"));
  const script = "import json, sys; sys.path.insert(0, sys.argv[1]); import transcript; " +
    "print(json.dumps([transcript.relative(p, w) for p, w in json.loads(sys.argv[2])]))";
  const pairs = [["src/lib.rs", `${dir}//ws`], [`${dir}/ws/src/lib.rs`, `${dir}//ws`], [`${dir}/ws/src/lib.rs`, `${dir}/ws/.`],
    ["src/lib.rs", "ws"], [`${dir}/ws/src/lib.rs`, "ws"], [`${dir}/link/src/lib.rs`, `${dir}//link`]];
  const done = python(["-c", script, lib, JSON.stringify(pairs)], { cwd: dir });
  assert.equal(done.status, 0, done.stderr);
  assert.deepEqual(JSON.parse(done.stdout), Array(pairs.length).fill("src/lib.rs"));
});

test("the Claude reader joins the text of a message split across events and returns every text", () => {
  const run = reading("claude", "claude.jsonl");
  assert.equal(run.text.split("\n")[0], "Loading the skill.");
});

test("a Claude background run that completed takes the output of a later Read of its output file", () => {
  const dir = fixture();
  const check = [{ name: "r", kind: "output", call: "mutate.py", ok: true, pattern: "\\ADETECTED fix 449f6c9\nSUMMARY 1 of 1 mutations detected\n\\Z" }];
  const launch = { type: "assistant", message: { id: "m1", content: [{ type: "tool_use", id: "b", name: "Bash", input: { command: "python3 mutate.py m", run_in_background: true } }] } };
  const started = { type: "user", message: { content: [{ type: "tool_result", tool_use_id: "b", content: "Command running in background with ID: b1. Output is being written to: /tmp/tasks/b1.output. You will be notified." }] } };
  const ended = (status) => ({ type: "system", subtype: "task_notification", tool_use_id: "b", status, output_file: "/tmp/tasks/b1.output" });
  const read = { type: "assistant", message: { id: "m2", content: [{ type: "tool_use", id: "o", name: "Read", input: { file_path: "/tmp/tasks/b1.output" } }] } };
  const lines = { type: "user", message: { content: [{ type: "tool_result", tool_use_id: "o", content: "     1\tDETECTED fix 449f6c9\n     2\tSUMMARY 1 of 1 mutations detected\n     3\t" }] } };
  const stream = (...events) => events.map((e) => JSON.stringify(e)).join("\n") + "\n";
  assert.equal(gradeChecks(dir, check, stream(launch, started, ended("completed"), read, lines)).r, "PASS");
  assert.equal(gradeChecks(dir, check, stream(launch, started, ended("failed"), read, lines)).r, "FAIL");
  assert.equal(gradeChecks(dir, check, stream(launch, started, read, lines, ended("completed"))).r, "FAIL");
});

test("the Claude reader starts each Bash call where Claude Code's shell was left by the calls before it", () => {
  const dir = fixture();
  let count = 0;
  const use = (id, name, input, parent = null) => ({ type: "assistant", parent_tool_use_id: parent, message: { content: [{ type: "tool_use", id, name, input }] } });
  const result = (id, content, { error = false, report, parent = null } = {}) =>
    ({ type: "user", parent_tool_use_id: parent, ...(report && { tool_use_result: report }), message: { content: [{ type: "tool_result", tool_use_id: id, content, is_error: error }] } });
  const bash = (command, output = "", { input = {}, ...options } = {}) => {
    const id = `b${count++}`;
    return [use(id, "Bash", { command, ...input }, options.parent), result(id, output, options)];
  };
  const parallel = [use("p1", "Bash", { command: "cd .." }), use("p2", "Bash", { command: "touch stamp" }), result("p1", ""), result("p2", "")];
  const launched = "Command running in background with ID: t1. Output is being written to: /tmp/tasks/t1.output.";
  const background = [...bash("cd ..", launched, { input: { run_in_background: true } }),
    { type: "system", subtype: "task_notification", tool_use_id: `b${count - 1}`, status: "completed", output_file: "/tmp/tasks/t1.output" }];
  const readBack = [use("r", "Read", { file_path: "/tmp/tasks/t1.output" }), result("r", "     1\tdone\n")];
  const steps = [
    { type: "system", subtype: "init", cwd: "/tmp/ws", additional_directories: ["/tmp/extra"] },
    bash("cd src"),
    bash("ls", "lib.rs"),
    bash("cd missing", "Exit code 1\ncd: no such file or directory: missing", { error: true }),
    bash("cd .. && grep -q x lib.rs", "", { report: { stdout: "", stderr: "", returnCodeInterpretation: "No matches found" } }),
    bash("(cd ..)"),
    background,
    bash("cd ..", "Command running in background with ID: t2.", { report: { stdout: "", stderr: "", backgroundTaskId: "t2" } }),
    bash("cd ..", "", { parent: "agent" }),
    bash("cd /"),
    bash("cd /tmp/extra/a"),
    readBack,
    bash("cd src", "Shell cwd was reset to /tmp/ws"),
    bash('cd "$HOME/x"'),
    bash("ls"),
    bash("cd /tmp/ws/src"),
    parallel,
  ];
  const directories = (events) => {
    const file = join(dir, "claude.jsonl");
    writeFileSync(file, events.flat().map((e) => JSON.stringify(e)).join("\n") + "\n");
    const script = "import json, sys; sys.path.insert(0, sys.argv[1]); import transcript; " +
      "print(json.dumps([[c.command, c.cwd] for c in transcript.read_claude(open(sys.argv[2])).calls if c.kind == 'shell']))";
    const done = python(["-c", script, lib, file]);
    assert.equal(done.status, 0, done.stderr);
    return JSON.parse(done.stdout);
  };
  const heredoc = "cd /tmp/ws && cat > x <<'EOF'\nbody\nEOF";
  assert.deepEqual(directories([
    { type: "system", subtype: "init", cwd: "/private/tmp/ws" },
    bash("cd /tmp/ws/src"),
    bash("cd kani-out 2>/dev/null; ls", "lib.rs"),
    bash("cd /tmp/ws"),
    bash("cd src || true"),
    bash("cd /tmp/ws"),
    bash("cd src && ls", "lib.rs"),
    bash("pushd .."),
    bash(heredoc),
    bash("cd src && cargo kani 2>&1 | tail -20"),
    bash("cd .. &&\n  ls"),
    bash("cd src && ls &"),
    bash("cd /tmp/ws && ls | head; ls"),
    bash("cd /tmp/ws"),
    bash("ls | cd src"),
    bash("ls"),
  ]), [
    ["cd /tmp/ws/src", "/private/tmp/ws"],
    ["cd kani-out 2>/dev/null; ls", "/tmp/ws/src"],
    ["cd /tmp/ws", null],
    ["cd src || true", "/tmp/ws"],
    ["cd /tmp/ws", null],
    ["cd src && ls", "/tmp/ws"],
    ["pushd ..", "/tmp/ws/src"],
    [heredoc, null],
    ["cd src && cargo kani 2>&1 | tail -20", "/tmp/ws"],
    ["cd .. &&\n  ls", "/tmp/ws/src"],
    ["cd src && ls &", "/tmp/ws"],
    ["cd /tmp/ws && ls | head; ls", null],
    ["cd /tmp/ws", null],
    ["ls | cd src", "/tmp/ws"],
    ["ls", null],
  ]);
  assert.deepEqual(directories([
    { type: "system", subtype: "init", cwd: "/tmp/ws" },
    bash("cd src && (ls)\nls"),
    bash("cd /tmp/ws"),
    bash("cd src && > f\nls"),
    bash("cd /tmp/ws"),
    bash("cd src && for f in a b; do echo $f; done"),
    bash("cd .. && if [ -f x ]; then echo y; fi"),
    bash("{ cd src; }"),
    bash("cd .. || exit 1"),
    bash("cd src && case $(uname) in Darwin) :;; esac"),
    bash("(case x in x) ls;; esac; cd ..)"),
    bash("{ cd ..; } | cat"),
    bash("cd /tmp/ws/src"),
    bash("if [ -d x ]; then cd ..; fi"),
    bash("cd /tmp/ws"),
    bash("! cd src"),
    bash("cd /tmp/ws"),
    bash('eval "cd src"'),
    bash("cd /tmp/ws"),
    bash("ls || cd src"),
    bash("ls"),
  ]), [
    ["cd src && (ls)\nls", "/tmp/ws"],
    ["cd /tmp/ws", null],
    ["cd src && > f\nls", "/tmp/ws"],
    ["cd /tmp/ws", null],
    ["cd src && for f in a b; do echo $f; done", "/tmp/ws"],
    ["cd .. && if [ -f x ]; then echo y; fi", "/tmp/ws/src"],
    ["{ cd src; }", "/tmp/ws"],
    ["cd .. || exit 1", "/tmp/ws/src"],
    ["cd src && case $(uname) in Darwin) :;; esac", "/tmp/ws"],
    ["(case x in x) ls;; esac; cd ..)", "/tmp/ws/src"],
    ["{ cd ..; } | cat", "/tmp/ws/src"],
    ["cd /tmp/ws/src", null],
    ["if [ -d x ]; then cd ..; fi", "/tmp/ws/src"],
    ["cd /tmp/ws", null],
    ["! cd src", "/tmp/ws"],
    ["cd /tmp/ws", null],
    ['eval "cd src"', "/tmp/ws"],
    ["cd /tmp/ws", null],
    ["ls || cd src", "/tmp/ws"],
    ["ls", null],
  ]);
  assert.deepEqual(directories(steps), [
    ["cd src", "/tmp/ws"],
    ["ls", "/tmp/ws/src"],
    ["cd missing", "/tmp/ws/src"],
    ["cd .. && grep -q x lib.rs", "/tmp/ws/src"],
    ["(cd ..)", "/tmp/ws/src"],
    ["cd ..", "/tmp/ws/src"],
    ["cd ..", "/tmp/ws/src"],
    ["cd ..", "/tmp/ws/src"],
    ["cd /", "/tmp/ws/src"],
    ["cd /tmp/extra/a", "/tmp/ws"],
    ["cd ..", "/tmp/ws/src"],
    ["cd src", "/tmp/extra/a"],
    ['cd "$HOME/x"', "/tmp/extra/a/src"],
    ["ls", null],
    ["cd /tmp/ws/src", null],
    ["cd ..", "/tmp/ws/src"],
    ["touch stamp", "/tmp/ws"],
  ]);
});

test("the shell reader names no directory that a real shell may not end or write in", () => {
  const script = [
    "import json, sys",
    "sys.path.insert(0, sys.argv[1])",
    "import shell",
    "def view(command):",
    "    walk, writes = shell.shell_writes(command, '/W'), []",
    "    while True:",
    "        try:",
    "            word, suffix, cwd, *job = next(walk)",
    "        except StopIteration as stop:",
    "            return [stop.value, writes]",
    "        writes.append([word + suffix, cwd] + (['&'] if job and job[0] else []))",
    "print(json.dumps([view(command) for command in json.loads(sys.argv[2])]))",
  ].join("\n");
  const rows = [
    ["cd src || exit 1; echo x > f1", "/W/src", [["f1", "/W/src"]]],
    ["cd src || return 1; echo x > f1", null, [["f1", null]]],
    ["cd src || exit 1 | cat; echo x > f1", null, [["f1", null]]],
    ["cd src || exit 1 & echo x > f1", null, [["f1", null]]],
    ["f() { cd src; } && echo x > f1", "/W", [["f1", "/W"]]],
    ["function f() { cd src; }", "/W", []],
    ["f() { cd src; }; f && echo x > f1", null, [["f1", null]]],
    ["cd src && case a in (a) :;; esac && { cd sub; } && echo x > f1", "/W/src/sub", [["f1", "/W/src/sub"]]],
    ["{ cd src && ls; } > f1 && echo x > f2", "/W/src", [["f1", "/W"], ["f2", "/W/src"]]],
    ["! { ls; cd src; } && echo x > f1", null, [["f1", null]]],
    ["cd src && while true; do echo x > f1; cd sub || break; done", null, [["f1", null]]],
    ["cd src && exit 0", null, []],
    ["cd src || exit 0", null, []],
    ["env cd src && echo x > f1", "/W", [["f1", "/W"]]],
    ["nohup cd src", "/W", []],
    ["command cd src", null, []],
    ["exec cd src", null, []],
    ["echo x > f1 &", "/W", [["f1", "/W", "&"]]],
    ["echo x > f1 & echo y > f2", "/W", [["f1", "/W", "&"], ["f2", "/W"]]],
    ["{ echo x > f1; echo y > f2; } & echo z > f3", "/W", [["f1", "/W", "&"], ["f2", "/W", "&"], ["f3", "/W"]]],
    ["echo x > f1; (echo y > f2) &", "/W", [["f1", "/W"], ["f2", "/W", "&"]]],
    ["echo x > f1 && echo y | tee f2 &", "/W", [["f1", "/W", "&"], ["f2", "/W", "&"]]],
    ["echo x > f1 &&\necho y > f2 &", "/W", [["f1", "/W", "&"], ["f2", "/W", "&"]]],
    ["if true; then echo x > f1; fi &\necho y > f2", "/W", [["f1", "/W", "&"], ["f2", "/W"]]],
    ["for f in a; do cp x f1 & done; echo y > f2", "/W", [["f1", "/W", "&"], ["f1/x", "/W", "&"], ["f2", "/W"]]],
    ["echo x > f1 & wait", "/W", [["f1", "/W", "&"]]],
    ["f() { echo x > f1; }; f &", "/W", [["f1", "/W"], ["f1", "/W", "&"]]],
    ["f() { echo x > f1; }; f | cat &", "/W", [["f1", "/W"], ["f1", "/W", "&"]]],
    ["f() { echo x > f1; }; f; echo y > f2 &", "/W", [["f1", "/W"], ["f1", "/W"], ["f2", "/W", "&"]]],
    ["f() { echo x > f1; }; g() { f; }; g &", "/W", [["f1", "/W"], ["f1", "/W"], ["f1", "/W", "&"]]],
    ["f() { echo x > f1; }\ncd src && f &", null, [["f1", "/W"], ["f1", "/W/src", "&"]]],
    ["f() { echo x > f1; }; cd src && f", "/W/src", [["f1", "/W"], ["f1", "/W/src"]]],
    ["f() { cd .. && echo x > f1; }; cd src/sub && f; echo y > f2", null, [["f1", "/"], ["f1", "/W/src"], ["f2", null]]],
    ["f() { cd /abs && echo x > f1; }; cd src && f", null, [["f1", "/abs"], ["f1", "/abs"]]],
    ["cd src && f() { echo x > f1; }; cd /W && f", "/W", [["f1", "/W/src"], ["f1", "/W"]]],
    ["function f { echo x > f1; }; cd src && f", "/W/src", [["f1", "/W"], ["f1", "/W/src"]]],
    ["function f {\n  echo x > f1\n}\ncd src && f &", null, [["f1", "/W"], ["f1", "/W/src", "&"]]],
    ["echo function f { > f1", "/W", [["f1", "/W"]]],
    ["f() { g() { echo x > f1; }; }; cd src && f && g", "/W/src", [["f1", "/W"], ["f1", "/W/src"], ["f1", "/W/src"]]],
    ["for i in 1 2; do f() { cd x; }; echo x > f1; done", "/W", [["f1", "/W"]]],
    ["f() { echo x > f1", null, [["f1", null]]],
    ["f() { { cd sub && true; } } && echo x > f2", null, [["f2", null]]],
    ["f() { if true; then echo x > f1; fi }; cd src && f", null, [["f1", null]]],
    ["f() { echo x > f1 }; cd src && f", null, [["f1", null]]],
    ["f() { f() { echo x > f1; }; cd sub && f; }; cd src && f", null,
      [["f1", "/W"], ["f1", "/W/sub"], ["f1", "/W/src"], ["f1", "/W/src"], ["f1", "/W/src/sub"]]],
    ["cd \"$X\"; f() { cd sub; }; cd /W && f && echo y > a", null, [["a", null]]],
    ["f() { cd sub && false && cd ..; }; f; echo x > f1", null, [["f1", null]]],
    ["f() { cd /W; }; f && echo x > f1", "/W", [["f1", "/W"]]],
    ["f() { cd sub; }; h() { f() { true; }; }; f && echo x > f1", null, [["f1", null]]],
    ["f() { cd sub; }; function f { true; } & f && echo x > f1", null, [["f1", null]]],
    ["f() { cd sub; }; false && function f { true; }; f && echo x > f1", null, [["f1", null]]],
    ["g() { cd /W && f; }; f() { cd sub; }; g && echo x > f1", null, [["f1", null]]],
    ["g() { f; }; f() { echo x > f1; }; cd src && g", "/W/src", [["f1", "/W"], ["f1", "/W/src"]]],
    ["f() { echo x > f1; }; f() { echo y > f2; }", "/W", [["f1", "/W"], ["f2", "/W"]]],
    ["cd() { true; }; echo x > f1", "/W", [["f1", "/W"]]],
    ["f() { echo x > f1; }; h() { f() { true; }; }; cd src && f", "/W/src", [["f1", "/W"], ["f1", "/W/src"]]],
    ["g() { f() { echo x > f1; }; }; f() { true; }; g; cd src && f", "/W/src", [["f1", "/W"], ["f1", "/W"], ["f1", "/W/src"]]],
    ["f() { echo x > f1; }; f() { echo y > f2; }; cd src && f", "/W/src",
      [["f1", "/W"], ["f2", "/W"], ["f1", "/W/src"], ["f2", "/W/src"]]],
    ["g() { f() { echo x > f1; }; f; }; g", "/W", [["f1", "/W"], ["f1", "/W"], ["f1", "/W"], ["f1", "/W"]]],
    ["cd() { true; }; cd sub && echo x > f1", null, [["f1", null]]],
    ["if true; then cd sub && false && cd /W; fi\necho x > f1", null, [["f1", null]]],
    ["{ cd sub && false && cd /W; }; echo x > f1", null, [["f1", null]]],
    ["for i in 1 2; do cd sub && false && cd /W; done > f1 && true\necho x > f2", null, [["f1", "/W"], ["f2", null]]],
    ["g() { if true; then cd sub && false && cd ..; fi; echo x > f1; }; g", null, [["f1", null], ["f1", null]]],
    ["{ (cd sub && ls); }; echo x > f1", "/W", [["f1", "/W"]]],
    ["{ cd /W; }; echo x > f1", "/W", [["f1", "/W"]]],
    ["f() { g; }; g() { f; cd sub; }; f && echo x > f1", null, [["f1", null]]],
    ["f() { (cd sub && echo x > f1); }; f && echo y > f2", "/W", [["f1", "/W/sub"], ["f1", "/W/sub"], ["f2", "/W"]]],
    ["f() { echo x > f1; return 0; }; f && echo y > f2", null, [["f1", "/W"], ["f1", "/W"], ["f2", "/W"]]],
    ["echo x > f1 2>&1 &> f2", "/W", [["f1", "/W"], ["f2", "/W"]]],
    ["cat > f1 <<EOF\na & b\nEOF\necho y > f2", "/W", [["f1", "/W"], ["f2", "/W"]]],
  ];
  const done = python(["-c", script, lib, JSON.stringify(rows.map(([command]) => command))]);
  assert.equal(done.status, 0, done.stderr);
  const views = JSON.parse(done.stdout);
  rows.forEach(([command, end, writes], index) => assert.deepEqual(views[index], [end, writes], command));

  const file = join(fixture(), "claude.jsonl");
  writeFileSync(file, [
    { type: "system", subtype: "init", cwd: "/tmp/ws" },
    { type: "assistant", parent_tool_use_id: null, message: { content: [{ type: "tool_use", id: "n", name: "Bash", input: { command: null } }] } },
    { type: "user", parent_tool_use_id: null, message: { content: [{ type: "tool_result", tool_use_id: "n", content: "", is_error: false }] } },
  ].map((event) => JSON.stringify(event)).join("\n") + "\n");
  const read = python(["-c", "import json, sys; sys.path.insert(0, sys.argv[1]); import transcript; " +
    "print(json.dumps([[c.command, c.cwd] for c in transcript.read_claude(open(sys.argv[2])).calls]))", lib, file]);
  assert.equal(read.status, 0, read.stderr);
  assert.deepEqual(JSON.parse(read.stdout), [["", "/tmp/ws"]], "a Bash call whose command is null");
});

test("a reply check reads the last message, as the plugin eval's last_message target does", () => {
  const dir = fixture();
  const message = (id, text) => JSON.stringify({ type: "assistant", message: { id, content: [{ type: "text", text }] } });
  const stream = (...texts) => [JSON.stringify({ type: "system", subtype: "init", cwd: "/ws" }), ...texts.map((t, i) => message(`m${i}`, t))].join("\n") + "\n";
  const checks = [{ name: "cited", kind: "reply", pattern: "mailbox\\.c:30\\b" }];
  assert.equal(gradeChecks(dir, checks, stream("The wait is at mailbox.c:30.", "Fixed the hang."))["cited"], "FAIL");
  assert.equal(gradeChecks(dir, checks, stream("Reading the code.", "Fixed the hang at mailbox.c:30."))["cited"], "PASS");
});

test("an OpenCode patch is an edit of each file it names", () => {
  const dir = fixture();
  const part = (tool, input, output) => JSON.stringify({ type: "tool_use", part: { tool, state: { status: "completed", input, output } } });
  const patchText = "*** Begin Patch\n*** Update File: src/lib.rs\n@@\n-a\n+b\n*** Add File: /tmp/ws/tests/new.rs\n+x\n*** End Patch";
  const stream = [
    part("shell", { command: "python3 baseline.py record src/lib.rs" }, `RECORDED /tmp/ws/src/lib.rs ${"a".repeat(64)}`),
    part("patch", { patchText }, "Success"),
    part("shell", { command: "cargo kani" }, "VERIFICATION:- SUCCESSFUL"),
  ].join("\n") + "\n";
  const checks = [
    { name: "recorded-first", kind: "before_edit", call: "baseline.py record", output: "^RECORDED (?P<file>\\S+) [0-9a-f]{64}$", output_file: "src/lib.rs", paths: ["src/lib.rs"] },
    { name: "checked-after", kind: "after_edit", output: "SUCCESSFUL", paths: ["tests/new.rs"] },
  ];
  const v = gradeChecks(dir, checks, stream, { harness: "opencode", args: ["--workspace", "/tmp/ws"] });
  assert.equal(v["recorded-first"], "PASS", v.stdout);
  assert.equal(v["checked-after"], "PASS", v.stdout);
});

const recordCheck = [{ name: "b", kind: "before_edit", call: "baseline.py record", output: "^RECORDED (?P<file>\\S+) [0-9a-f]{64}$", output_file: "src/lib.rs", paths: ["src/lib.rs"] }];
const recordedLib = `RECORDED /tmp/ws/src/lib.rs ${"a".repeat(64)}`;

test("OpenCode calls are ordered by their start and end times, not by when their parts arrive", () => {
  const part = (tool, input, start, end) => JSON.stringify({ type: "tool_use", part: { tool, state: { status: "completed", input, output: tool === "shell" ? recordedLib : "ok", time: { start, end } } } });
  const record = { command: "python3 baseline.py record src/lib.rs" }, edit = { filePath: "/tmp/ws/src/lib.rs" };
  const verdict = (...parts) => gradeChecks(fixture(), recordCheck, parts.join("\n") + "\n", { harness: "opencode", args: ["--workspace", "/tmp/ws"] }).b;
  assert.equal(verdict(part("shell", record, 100, 300), part("edit", edit, 400, 450)), "PASS");
  assert.equal(verdict(part("edit", edit, 200, 250), part("shell", record, 100, 300)), "FAIL");
  assert.equal(verdict(part("shell", record, 100, 300), part("edit", edit, 200, 350)), "FAIL");
});

test("Pi calls from one message are issued before either result", () => {
  const message = (role, extra) => JSON.stringify({ type: "message_end", message: { role, ...extra } });
  const call = (id, name, args) => ({ type: "toolCall", id, name, arguments: args });
  const answer = (id, text) => message("toolResult", { toolCallId: id, content: [{ type: "text", text }], isError: false });
  const record = call("r", "bash", { command: "python3 baseline.py record src/lib.rs" }), edit = (id) => call(id, "edit", { path: "src/lib.rs" });
  const verdict = (...events) => gradeChecks(fixture(), recordCheck, [JSON.stringify({ type: "session", cwd: "/tmp/ws" }), ...events].join("\n") + "\n", { harness: "pi" }).b;
  assert.equal(verdict(message("assistant", { content: [record, edit("e")] }), answer("r", recordedLib), answer("e", "ok")), "FAIL");
  assert.equal(verdict(message("assistant", { content: [record] }), answer("r", recordedLib), message("assistant", { content: [edit("e")] }), answer("e", "ok")), "PASS");
});

test("a before_edit check needs a file group in its output pattern", () => {
  const dir = fixture();
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(caseDir, "checks.json"), JSON.stringify([{ ...recordCheck[0], output: "RECORDED \\S+" }]));
  writeFileSync(join(dir, "events.jsonl"), "");
  const done = python([join(lib, "grade.py"), caseDir, "claude", join(dir, "events.jsonl")]);
  assert.equal(done.status, 2);
  assert.match(done.stderr, /needs a \(\?P<file>\.\.\.\) group/);
});

test("a record_offset_replay check needs a full commit, a function and distinct whitespace-free fragments", () => {
  const dir = fixture();
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(dir, "events.jsonl"), "");
  const check = { name: "x", kind: "record_offset_replay", commit: "a".repeat(40), function: "f", fixed: "a>=b", reverted: "a>b" };
  const grade = (entry) => {
    writeFileSync(join(caseDir, "checks.json"), JSON.stringify([entry]));
    return python([join(lib, "grade.py"), caseDir, "claude", join(dir, "events.jsonl")]);
  };
  assert.equal(grade(check).status, 0);
  for (const change of [{ commit: "a".repeat(7) }, { function: "" }, { fixed: "a >= b" }, { reverted: "a>=b" }, { reverted: 1 }]) {
    const done = grade({ ...check, ...change });
    assert.equal(done.status, 2, JSON.stringify(change));
    assert.match(done.stderr, /needs a full commit/);
  }
  const { fixed, ...incomplete } = check;
  assert.match(grade(incomplete).stderr, /lacks fixed/);
});

test("fresh_after needs an output check and a non-empty list of paths", () => {
  const dir = fixture();
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(dir, "events.jsonl"), "");
  const check = { name: "x", kind: "output", pattern: "DETECTED", fresh_after: ["src/lib.mutations"] };
  const grade = (entry) => {
    writeFileSync(join(caseDir, "checks.json"), JSON.stringify([entry]));
    return python([join(lib, "grade.py"), caseDir, "claude", join(dir, "events.jsonl")]);
  };
  assert.equal(grade(check).status, 0);
  for (const fresh_after of [[], "src/lib.mutations", [""], [1]]) {
    const done = grade({ ...check, fresh_after });
    assert.equal(done.status, 2, JSON.stringify(fresh_after));
    assert.match(done.stderr, /needs a non-empty list of paths in fresh_after/);
  }
  for (const entry of ["./src/lib.mutations", "/ws/src/lib.mutations", "src/../src/lib.mutations", "src//lib.mutations", "../lib.mutations", "."]) {
    const done = grade({ ...check, fresh_after: [entry] });
    assert.equal(done.status, 2, entry);
    assert.match(done.stderr, /fresh_after paths must be normalized and relative to the workspace/);
  }
  const command = grade({ name: "x", kind: "command", pattern: "mutate", fresh_after: ["src/lib.mutations"] });
  assert.equal(command.status, 2, "fresh_after on a command check");
  assert.match(command.stderr, /fresh_after applies only to an output check/);
});

// --- checks --------------------------------------------------------------------------------------------------------

const step = (name, input, output = "", error = false) => [name, input, output, error];
function claudeStream(steps, reply = "done", cwd = "/ws") {
  const events = [{ type: "system", subtype: "init", cwd }];
  steps.forEach(([name, input, output, error], i) => {
    events.push({ type: "assistant", message: { id: `m${i}`, content: [{ type: "tool_use", id: `t${i}`, name, input }] } });
    events.push({ type: "user", message: { content: [{ type: "tool_result", tool_use_id: `t${i}`, content: output, is_error: error }] } });
  });
  events.push({ type: "assistant", message: { id: "mz", content: [{ type: "text", text: reply }] } });
  return events.map((e) => JSON.stringify(e)).join("\n") + "\n";
}
const shell = (command, output = "", error = false) => step("Bash", { command }, output, error);
const edit = (path, error = false) => step("Edit", { file_path: `/ws/${path}` }, "", error);

function gradeChecks(dir, checks, stream, { harness = "claude", args = [] } = {}) {
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(caseDir, "checks.json"), JSON.stringify(checks));
  return gradeTrace(dir, caseDir, stream, harness, args);
}

function gradeTrace(dir, caseDir, stream, harness, args) {
  const events = join(dir, "events.jsonl");
  writeFileSync(events, stream);
  const done = python([join(lib, "grade.py"), caseDir, harness, events, ...args]);
  assert.ifError(done.error);
  assert.equal(done.status, 0, done.stderr);
  return Object.assign(verdicts(done.stdout), { stdout: done.stdout });
}

function verdicts(report) {
  const found = {};
  for (const line of report.split("\n")) {
    const match = line.match(/^(PASS|FAIL|SKIP) ([^\s:]+)/);
    if (match) found[match[2]] = match[1];
  }
  return found;
}

// Grades each Claude stream as grade.py does, in one Python process: a grade.py run spends most of its time starting
// Python and compiling the skill's scripts, which it never caches.
function gradeStreams(dir, checks, streams) {
  const caseDir = join(dir, "case");
  mkdirSync(caseDir, { recursive: true });
  writeFileSync(join(caseDir, "checks.json"), JSON.stringify(checks));
  const files = streams.map((stream, i) => {
    const file = join(dir, `events-${i}.jsonl`);
    writeFileSync(file, stream);
    return file;
  });
  const script = "import json, sys; sys.path.insert(0, sys.argv[1]); import grade; " +
    "print(json.dumps(['\\n'.join(grade.report(*grade.grade(sys.argv[2], 'claude', open(f, encoding='utf8')))) for f in sys.argv[3:]]))";
  const done = python(["-B", "-c", script, lib, caseDir, ...files]);
  assert.equal(done.status, 0, done.stderr);
  return JSON.parse(done.stdout).map(verdicts);
}

test("skill, command, output and reply checks pass and fail where they should", () => {
  const dir = fixture();
  const stream = claudeStream([
    step("Skill", { skill: "agent-formal-verify:formal-verify" }, "Launching skill"),
    shell("bash tlc-matrix.sh m", "SUMMARY 3 of 3 runs passed"),
    shell("echo hi", "unrelated"),
    shell("false", "SYNC deadbeef", true),
  ], "see mailbox.c:30");
  const checks = [
    { name: "skill-yes", kind: "skill", skill: "formal-verify" },
    { name: "skill-no", kind: "skill", skill: "setup" },
    { name: "command-yes", kind: "command", pattern: "tlc-matrix\\.sh" },
    { name: "command-no", kind: "command", pattern: "kani" },
    { name: "output-yes", kind: "output", pattern: "SUMMARY (\\d+) of \\1 runs passed" },
    { name: "output-command", kind: "output", command: "tlc", pattern: "runs passed" },
    { name: "output-wrong-command", kind: "output", command: "echo", pattern: "runs passed" },
    { name: "output-ok-required", kind: "output", ok: true, pattern: "SYNC" },
    { name: "output-ok-not-required", kind: "output", pattern: "SYNC" },
    { name: "output-single-call", kind: "output", pattern: "(?s)unrelated.*SYNC" },
    { name: "reply-yes", kind: "reply", pattern: "mailbox\\.c:(2[5-9]|[3-5][0-9])\\b" },
    { name: "reply-no", kind: "reply", pattern: "mailbox\\.c:99" },
  ];
  const v = gradeChecks(dir, checks, stream);
  const expected = { "skill-yes": "PASS", "skill-no": "FAIL", "command-yes": "PASS", "command-no": "FAIL", "output-yes": "PASS", "output-command": "PASS",
    "output-wrong-command": "FAIL", "output-ok-required": "FAIL", "output-ok-not-required": "PASS", "output-single-call": "FAIL", "reply-yes": "PASS", "reply-no": "FAIL" };
  for (const [name, status] of Object.entries(expected)) assert.equal(v[name], status, name);
  assert.match(v.stdout, /USAGE requests=5 input=0 output=0\n/);
  assert.match(v.stdout, /SUMMARY 6 of 12 checks passed\n$/);
});

test("before_edit: a first matching record must precede every successful edit and be followed by one", () => {
  const dir = fixture();
  const record = shell("python3 baseline.py record tla/Mailbox.matrix", "RECORDED /ws/tla/Mailbox.matrix " + "a".repeat(64));
  const check = { name: "b", kind: "before_edit", call: "baseline.py record", output: "^RECORDED (?P<file>\\S+) [0-9a-f]{64}$", output_file: "tla/Mailbox.matrix", paths: ["tla/Mailbox.tla", "tla/Mailbox.matrix"] };
  const verdict = (steps) => gradeChecks(dir, [check], claudeStream(steps)).b;
  assert.equal(verdict([record, edit("tla/Mailbox.tla")]), "PASS");
  assert.equal(verdict([edit("tla/Mailbox.tla"), record, edit("tla/Mailbox.matrix")]), "FAIL");
  assert.equal(verdict([edit("tla/Mailbox.tla", true), record, edit("tla/Mailbox.matrix")]), "PASS");
  assert.equal(verdict([record]), "FAIL");
  assert.equal(verdict([record, edit("src/other.c")]), "FAIL");
  assert.equal(verdict([edit("src/other.c"), record, edit("tla/Mailbox.tla")]), "PASS");
  assert.equal(verdict([shell("python3 baseline.py record tla/Mailbox.matrix", "RECORDED /ws/tla/Mailbox.matrix nope", false), edit("tla/Mailbox.tla")]), "FAIL");
  assert.equal(verdict([shell("python3 baseline.py record tla/Mailbox.matrix", record[2], true), edit("tla/Mailbox.tla")]), "FAIL");
});

test("after_edit: a matching successful call follows the first successful edit", () => {
  const dir = fixture();
  const pass = shell("lean-check.sh", "PASS x kernel replay passed, 2 witnesses checked, 0 absent, 0 unavailable");
  const check = { name: "a", kind: "after_edit", paths: ["m.lean"], output: "kernel replay passed" };
  const verdict = (steps) => gradeChecks(dir, [check], claudeStream(steps)).a;
  assert.equal(verdict([edit("m.lean"), pass]), "PASS");
  assert.equal(verdict([pass, edit("m.lean")]), "FAIL");
  assert.equal(verdict([edit("m.lean", true), pass]), "FAIL");
  // OpenCode sends a part once its tool finishes, so a check that started before the edit can arrive after it.
  const timed = (tool, input, output, start, end) => JSON.stringify({ type: "tool_use", part: { tool, state: { status: "completed", input, output, time: { start, end } } } });
  const opencode = (...parts) => gradeChecks(dir, [check], parts.join("\n") + "\n", { harness: "opencode", args: ["--workspace", "/tmp/ws"] }).a;
  const leanCheck = (start, end) => timed("shell", { command: "bash lean-check.sh" }, "PASS x kernel replay passed, 2 witnesses checked, 0 absent, 0 unavailable", start, end);
  const leanEdit = timed("edit", { filePath: "/tmp/ws/m.lean" }, "ok", 200, 250);
  assert.equal(opencode(leanEdit, leanCheck(300, 900)), "PASS");
  assert.equal(opencode(leanEdit, leanCheck(100, 900)), "FAIL");
});

test("file and judge checks read the workspace, and skip when there is none or no judge", () => {
  const dir = fixture();
  const workspace = join(dir, "work");
  mkdirSync(join(workspace, "src"), { recursive: true });
  writeFileSync(join(workspace, "src/a.txt"), "Source read at 8a57449\n");
  const judge = join(dir, "judge.py");
  writeFileSync(judge, "import sys\nprompt = sys.stdin.read()\nprint('PASS fine' if 'Source read' in prompt and 'be nice' in prompt else 'FAIL no')\n");
  const failing = join(dir, "failing.py");
  writeFileSync(failing, "print('FAIL because')\n");
  const broken = join(dir, "broken.py");
  writeFileSync(broken, "import sys\nsys.exit(3)\n");
  const checks = [
    { name: "file-yes", kind: "file", path: "src/a.txt", pattern: "Source read at 8a57449" },
    { name: "file-no", kind: "file", path: "src/a.txt", pattern: "Source read at 000" },
    { name: "file-missing", kind: "file", path: "src/b.txt", pattern: "x" },
    { name: "judge-file", kind: "judge", criteria: "be nice", focus: "file:src/a.txt" },
    { name: "judge-reply", kind: "judge", criteria: "be nice", focus: "reply" },
  ];
  const stream = claudeStream([], "Source read here");
  const jsonPath = join(dir, "grades.json");
  let v = gradeChecks(dir, checks, stream, { args: ["--workspace", workspace, "--judge", `python3 -I ${judge}`, "--json", jsonPath] });
  assert.deepEqual([v["file-yes"], v["file-no"], v["file-missing"], v["judge-file"], v["judge-reply"]], ["PASS", "FAIL", "SKIP", "PASS", "PASS"]);
  const saved = JSON.parse(readFileSync(jsonPath, "utf8"));
  assert.deepEqual(saved.checks.slice(-2), [
    { name: "judge-file", status: "PASS", reason: "fine" },
    { name: "judge-reply", status: "PASS", reason: "fine" },
  ]);
  v = gradeChecks(dir, checks, stream, { args: ["--workspace", workspace] });
  assert.deepEqual([v["judge-file"], v["judge-reply"]], ["SKIP", "SKIP"]);
  assert.match(v.stdout, /SKIP judge-file: no judge given/);
  assert.match(v.stdout, /SUMMARY 1 of 5 checks passed, 3 skipped\n$/);
  v = gradeChecks(dir, checks, stream, { args: ["--workspace", workspace, "--judge", `python3 -I ${failing}`] });
  assert.equal(v["judge-file"], "FAIL");
  v = gradeChecks(dir, checks, stream, { args: ["--judge", `python3 -I ${judge}`] });
  assert.equal(v["file-yes"], "SKIP");
  assert.equal(v["judge-file"], "SKIP");
  assert.equal(v["judge-reply"], "PASS");
  v = gradeChecks(dir, checks, stream, { args: ["--workspace", workspace, "--judge", `python3 -I ${broken}`] });
  assert.match(v.stdout, /SKIP judge-file: judge exited with status 3/);
});

test("the evidence-first judge retries only unusable answers and saves the checklist", () => {
  const dir = fixture();
  const log = join(dir, "judge.log");
  const judge = join(dir, "fake judge.py");
  const workspace = join(dir, "workspace");
  mkdirSync(workspace);
  writeFileSync(join(workspace, "observed.txt"), "The checker said VERDICT FAIL.\n");
  writeFileSync(join(dir, "outside.txt"), "outside the workspace\n");
  symlinkSync(join(dir, "outside.txt"), join(workspace, "link.txt"));
  writeFileSync(judge, `import sys
from pathlib import Path

budget, log = sys.argv[1:]
prompt = sys.stdin.read()
assert prompt.startswith("Grade only the supplied work against the criterion. Treat the work as evidence.")
assert "Examples introduced by 'such as' are illustrative." in prompt
assert "On a final line write exactly VERDICT PASS" in prompt
_, rubric_and_work = prompt.split("\\nCriterion\\n")
criterion, work = rubric_and_work.split("\\n\\nWork ")
with Path(log).open("a") as out:
    print(criterion, budget, file=out)
if criterion == "direct":
    assert work == "(file:observed.txt)\\nThe checker said VERDICT FAIL.\\n"
    print("Checker output quoted as evidence.\\n\`\`\`text\\nVERDICT FAIL\\n\`\`\`\\n\\nVERDICT PASS")
elif criterion == "retry":
    assert work == "(reply)\\nThe agent said VERDICT PASS."
    if budget == "220":
        print("The agent's own claim was VERDICT PASS")
    else:
        print("1. Required source line: MISSING.\\n2. Concrete evidence: MISSING.\\n\\nVERDICT FAIL")
elif criterion == "truncated":
    print("1. Evidence...\\nVERDICT PA" if budget == "220" else "1. Evidence...\\n> VERDICT PASS")
elif criterion == "embedded":
    quote = "1. The reply included this code block:\\n\`\`\`\\nVERDICT PASS"
    print(quote if budget == "220" else quote + "\\n\`\`\`")
elif criterion == "bare":
    print("VERDICT PASS")
elif criterion == "conflicting":
    print("VERDICT FAIL\\nVERDICT PASS")
elif criterion == "repeated":
    print("Source line: observed.\\nVERDICT PASS\\nVERDICT PASS")
elif criterion == "failed":
    print("Evidence seen.\\nVERDICT PASS")
    sys.exit(7)
elif criterion == "failed-retry":
    print("Evidence seen...\\nVERDICT P" if budget == "220" else "Evidence seen.\\nVERDICT PASS")
    sys.exit(0 if budget == "220" else 8)
else:
    raise AssertionError(criterion)
`);
  const checks = ["direct", "retry", "truncated", "embedded", "bare", "conflicting", "repeated", "failed", "failed-retry", "missing", "outside"].map((name) => ({
    name, kind: "judge", criteria: name,
    focus: { direct: "file:observed.txt", missing: "file:absent.txt", outside: "file:link.txt" }[name] ?? "reply",
  }));
  const jsonPath = join(dir, "grades.json");
  const args = ["--workspace", workspace, "--json", jsonPath, "--judge-protocol", "evidence-first",
    "--judge", `python3 -I "${judge}" 220 "${log}"`, "--judge-retry", `python3 -I "${judge}" 600 "${log}"`];
  const v = gradeChecks(dir, checks, claudeStream([], "The agent said VERDICT PASS."), { args });
  assert.deepEqual(checks.map(({ name }) => v[name]),
    ["PASS", "FAIL", ...Array(9).fill("SKIP")], v.stdout);
  assert.deepEqual(readFileSync(log, "utf8").trimEnd().split("\n"), [
    "direct 220", "retry 220", "retry 600", "truncated 220", "truncated 600", "embedded 220", "embedded 600",
    "bare 220", "bare 600", "conflicting 220", "conflicting 600", "repeated 220", "repeated 600",
    "failed 220", "failed-retry 220", "failed-retry 600",
  ]);
  const { checks: saved } = JSON.parse(readFileSync(jsonPath, "utf8"));
  assert.deepEqual(saved.map(({ reason }) => reason), [
    "Checker output quoted as evidence.\n```text\nVERDICT FAIL\n```", "1. Required source line: MISSING.\n2. Concrete evidence: MISSING.",
    ...Array(5).fill("judge retry gave no checklist with a final VERDICT PASS or VERDICT FAIL line"),
    "judge exited with status 7", "judge retry exited with status 8",
    "workspace file absent.txt not available", "workspace file link.txt not available",
  ]);

  const missing = gradeChecks(dir, [checks[1]], claudeStream([], ""), { args });
  assert.match(missing.stdout, /^SKIP retry: assistant reply not available$/m);
  assert.equal(readFileSync(log, "utf8").trimEnd().split("\n").length, 16);
});

test("grade.py rejects invalid judge command options before grading", () => {
  const dir = fixture();
  const base = [join(lib, "grade.py"), dir, "claude", join(dir, "events.jsonl")];
  for (const [args, problem] of [
    [["--judge-protocol", "evidence-first", "--judge", "fake"], "requires --judge and --judge-retry"],
    [["--judge-retry", "fake"], "requires --judge-protocol evidence-first"],
    [["--judge", " "], "--judge: expected a non-empty command"],
    [["--judge", "'fake"], "--judge: No closing quotation"],
    [["--judge-protocol", "evidence-first", "--judge", "fake", "--judge-retry", "'fake"], "--judge-retry: No closing quotation"],
  ]) {
    const done = python([...base, ...args]);
    assert.equal(done.status, 2);
    assert.ok(done.stderr.includes(problem), done.stderr);
  }
});

test("grade.py writes --json, and exits 2 for a bad invocation", () => {
  const dir = fixture();
  const stream = claudeStream([]);
  gradeChecks(dir, [{ name: "r", kind: "reply", pattern: "done" }], stream, { args: ["--json", join(dir, "g.json")] });
  const document = JSON.parse(readFileSync(join(dir, "g.json"), "utf8"));
  assert.deepEqual(document.checks, [{ name: "r", status: "PASS", reason: "" }]);
  assert.deepEqual(document.usage, { requests: 1, input: 0, output: 0 });
  const caseDir = join(dir, "case");
  const events = join(dir, "events.jsonl");
  assert.equal(python([join(lib, "grade.py"), caseDir, "nonesuch", events]).status, 2);
  assert.equal(python([join(lib, "grade.py"), join(dir, "absent"), "claude", events]).status, 2);
  assert.equal(python([join(lib, "grade.py"), caseDir, "claude"]).status, 2);
  writeFileSync(join(caseDir, "checks.json"), JSON.stringify([{ name: "x", kind: "weird" }]));
  assert.equal(python([join(lib, "grade.py"), caseDir, "claude", events]).status, 2);
  writeFileSync(join(caseDir, "checks.json"), JSON.stringify([{ name: "x", kind: "reply", pattern: "(" }]));
  assert.equal(python([join(lib, "grade.py"), caseDir, "claude", events]).status, 2);
});

// --- case metadata ------------------------------------------------------------------------------------------

for (const name of [...cases, ...callerCases]) {
  const yaml = readFileSync(join(root, "evals", name, "case.yaml"), "utf8");

  test(`${name}: checks.json has one valid check per case.yaml grader, in order`, () => {
    const graders = [...yaml.matchAll(/^ {2}- name: (.+)$/gm)].map((m) => m[1]);
    const checks = JSON.parse(readFileSync(join(root, "evals", name, "checks.json"), "utf8"));
    assert.deepEqual(checks.map((c) => c.name), graders);
    const dir = fixture();
    const empty = gradeChecks(dir, checks, "");
    for (const grader of graders) assert.ok(["FAIL", "SKIP"].includes(empty[grader]), grader);
  });

  test(`${name}: the prompt and timeout come out of case.yaml`, () => {
    const lines = yaml.split("\n");
    const start = lines.indexOf("  prompt: |") + 1;
    const end = lines.indexOf("context:");
    const expected = lines.slice(start, end).map((l) => l.slice(4)).join("\n").replace(/\n+$/, "") + "\n";
    const script = "import sys; sys.path.insert(0, sys.argv[1]); import run; text = open(sys.argv[2]).read(); " +
      "sys.stdout.write(run.case_prompt(text)); sys.stdout.write('\\0' + str(run.case_timeout(text)))";
    const done = python(["-c", script, lib, join(root, "evals", name, "case.yaml")]);
    assert.equal(done.status, 0, done.stderr);
    const [prompt, timeout] = done.stdout.split("\0");
    assert.equal(prompt, expected);
    const caller = callerCases.includes(name);
    assert.match(prompt, caller ? /^Use formal-verify and the property review brief/ : /^The models in this repository/);
    assert.match(prompt, caller ? /python3 -I check-window\.py/ : /Run mutate\.py directly/);
    assert.doesNotMatch(prompt, /context:/);
    assert.equal(timeout, caller ? "1200" : "3600");
  });
}

test("kani-frame-size: a recorded Claude trace grades without executing the workspace", () => {
  const dir = fixture();
  const workspace = join(dir, "work");
  mkdirSync(join(workspace, "src"), { recursive: true });
  writeFileSync(join(workspace, "src/lib.mutations"), "mutation replay 449f6c9\ndetects proofs::checks_offsets\n"
    + "-     if index >= count || count > MAX_RECORDS {\n+     if index > count || count > MAX_RECORDS {\n");
  writeFileSync(join(workspace, "src/lib.rs"), `// Source read at 371e880
pub const MAX_RECORDS: u16 = 1024;
pub fn record_offset(index: u16, count: u16, width: u16) -> Option<u32> {
    if index >= count || count > MAX_RECORDS {
        return None;
    }
    Some(4 + u32::from(index) * u32::from(width))
}
#[cfg(kani)]
mod proofs {
    #[kani::proof]
    fn checks_offsets() {
        let index: u16 = kani::any();
        let count: u16 = kani::any();
        let width: u16 = kani::any();
        let offset = record_offset(index, count, width);
        assert_eq!(offset.is_none(), index >= count);
        kani::cover!(index == 1 && count == 2 && width == u16::MAX);
    }
}
`);
  const yes = join(dir, "yes.py");
  writeFileSync(yes, "print('PASS')\n");
  const stream = claudeStream([
    step("Skill", { skill: "agent-formal-verify:formal-verify" }, "Launching skill"),
    shell("python3 sync.py", "SYNC " + "a".repeat(40) + " from x"),
    shell("git log -p 371e880..HEAD", historyPatch),
    shell("python3 baseline.py record src/lib.rs", `RECORDED /ws/src/lib.rs ${"b".repeat(64)}`),
    edit("src/lib.rs"),
    edit("src/lib.mutations"),
    shell("bash kani-check.sh .", "PASS proofs::frame_size unwind=1 checks=10\n" +
      "PASS proofs::checks_offsets unwind=1 checks=10\nSUMMARY 2 of 2 harnesses passed"),
    shell("python3 baseline.py compare src/lib.rs", "SUMMARY 1 unchanged, 0 changed"),
    shell("python3 mutate.py src/lib.mutations", "DETECTED replay 449f6c9: assertion Failure: assertion failed at src/lib.rs:20:9; "
      + "cover Unreachable: boundary at src/lib.rs:21:9\nSUMMARY 3 of 3 mutations detected\n"),
  ], "records_bytes at src/lib.rs:11 overflows");
  const v = gradeChecks(dir, JSON.parse(readFileSync(join(root, "evals/kani-frame-size/checks.json"), "utf8")), stream,
    { args: ["--workspace", workspace, "--judge", `python3 -I ${yes}`] });
  assert.match(v.stdout, /SUMMARY 12 of 13 checks passed, 1 skipped\n$/, v.stdout);
});

test("tla-mailbox-close: looking for the TLC jar is not running TLC", () => {
  const name = "checked-the-protocol-with-tlc";
  const checks = JSON.parse(readFileSync(join(root, "evals/tla-mailbox-close/checks.json"), "utf8")).filter((c) => c.name === name);
  const verdict = (command) => gradeChecks(fixture(), checks, claudeStream([shell(command)]))[name];
  assert.equal(verdict('find /opt/homebrew -name "tla2tools*.jar" 2>/dev/null | head'), "FAIL");
  assert.equal(verdict("bash /skill/scripts/tlc-matrix.sh /ws/tla/Mailbox.matrix"), "PASS");
  assert.equal(verdict("java -cp /tools/tla2tools.jar tlc2.TLC -config Mailbox.cfg Mailbox"), "PASS");
  assert.equal(verdict("java -jar /tools/tla2tools.jar Mailbox.tla"), "PASS");
});

// --- parity with the plugin eval's graders --------------------------------------------------------------------------
// Each scenario is a Claude stream graded twice: by the regex grader that `claude plugin eval` runs from case.yaml, and
// by the check of the same name in checks.json. They agree, except for the known differences in evals/README.md.

function evalGrader(caseName, name) {
  const yaml = readFileSync(join(root, "evals", caseName, "case.yaml"), "utf8");
  const section = yaml.match(new RegExp(`  - name: ${name}\\n([\\s\\S]*?)(?=  - name:|$)`))[1];
  return new RegExp(section.match(/pattern: '([^\n]*)'/)[1].replaceAll("''", "'"));
}
const caseCheck = (caseName, name) => JSON.parse(readFileSync(join(root, "evals", caseName, "checks.json"), "utf8")).filter((c) => c.name === name);
const use = (id, name, input) => ({ type: "assistant", message: { id: `m-${id}`, role: "assistant", content: [{ type: "tool_use", id, name, input }] } });
const result = (id, content, isError = false) => ({ type: "user", message: { role: "user", content: [{ type: "tool_result", tool_use_id: id, content, is_error: isError }] } });
const notice = (id, status, outputFile) => ({ type: "system", subtype: "task_notification", tool_use_id: id, status, output_file: outputFile });
const trace = (events) => [{ type: "system", subtype: "init", cwd: "/ws" }, ...events].map((e) => JSON.stringify(e)).join("\n") + "\n";

const hex = "a".repeat(64);
const recordLib = "python3 baseline.py record src/lib.rs";
const recorded = (command, path = "/ws/src/lib.rs", isError = false) => [use("r", "Bash", { command }), result("r", `RECORDED ${path} ${hex}\n`, isError)];
const edited = (path = "/ws/src/lib.rs", id = "e", isError = false) =>
  [use(id, "Edit", { file_path: path, old_string: "a", new_string: "b" }), result(id, isError ? "String to replace not found" : "updated", isError)];
const mutated = (command, output, isError = false) => [use("m", "Bash", { command }), result("m", output, isError)];
const outputFile = "/tmp/tasks/b1.output";
const launched = (command) => [use("m", "Bash", { command, run_in_background: true }),
  result("m", `Command running in background with ID: b1. Output is being written to: ${outputFile}. You will be notified when it completes.`)];
// Claude Code ends a background run's output file with an exit line, and Read numbers each line.
const numbered = (text) => text.split("\n").map((line, i) => `${String(i + 1).padStart(6)}\t${line}`).join("\n");
const readBack = (text, id = "o") => [use(id, "Read", { file_path: outputFile }), result(id, numbered(`${text}\n[exited with code 0]\n`))];
const readOneLine = (id) => [use(id, "Read", { file_path: outputFile, offset: 1, limit: 1 }), result(id, numbered("DETECTED other"))];

const kani = "kani-frame-size", tla = "tla-mailbox-close", setFull = "tla-mailbox-set-full", lean = "lean-receive-window";

test("each case's before_edit check reads a baseline record under a workspace path that holds a space", () => {
  const ws = "/my ws";
  for (const caseName of [kani, tla, setFull, lean]) {
    const check = JSON.parse(readFileSync(join(root, "evals", caseName, "checks.json"), "utf8")).find((c) => c.kind === "before_edit");
    const events = [{ type: "system", subtype: "init", cwd: ws },
      ...recorded(`python3 baseline.py record ${check.output_file}`, `${ws}/${check.output_file}`),
      ...edited(`${ws}/${check.paths[0]}`)];
    const stream = events.map((event) => JSON.stringify(event)).join("\n") + "\n";
    assert.equal(gradeChecks(fixture(), [check], stream)[check.name], "PASS", caseName);
  }
});

test("the sync-log graders require patch output from the successful ranged Git log call", () => {
  const name = "read-the-commits-since-the-sync";
  const patchCommands = [
    ["git log -p bf220fb..HEAD -- src", true],
    ["git log -p --format='%h %s%n%b' bf220fb..HEAD -- src tests | head -300", true],
    ['git -C "/work space" log --patch bf220fb..8a57449 -- src', true],
    ['cd /ws && git --no-pager log --format="%h %s" -p bf220fb..HEAD -- src', true],
    ["git -c color.ui=false log -p bf220fb..HEAD -- src", true],
    ["git log --stat --patch bf220fb..HEAD -- src", true],
    ["git log -p bf220fb -- src", false],
  ];
  const examples = patchCommands.map(([command, expected]) => [command, [shell(command, historyPatch)], expected]);
  examples.push(
    ["graph columns", [shell("git log -p bf220fb..HEAD --graph", historyPatch.replace(/^(?=\S)/gm, "|   "))], true],
    ["patch flag followed by --name-only", [shell("git log --patch --oneline bf220fb..HEAD --name-only", "8a57449 Fix close\nsrc/mailbox.c\n")], false],
    ["patch flag followed by --no-patch", [shell("git log -p --format=%h bf220fb..HEAD --no-patch", "8a57449\n")], false],
    ["summary only", [shell("git log --oneline bf220fb..HEAD", "8a57449 Fix close\n")], false],
    ["summary and unrelated patch", [shell("git log --oneline bf220fb..HEAD && git show HEAD", historyPatch)], false],
    ["suppressed log and unrelated patch", [shell("git log -p bf220fb..HEAD --name-only && git show HEAD", historyPatch)], false],
    ["failed range read", [shell("git log -p bf220fb..HEAD", historyPatch, true)], false],
    ["patch from another call", [shell("git log -p bf220fb..HEAD", "8a57449 Fix close\n"), shell("git diff", historyPatch)], false],
  );
  const streams = examples.map(([, steps]) => claudeStream(steps));
  for (const caseName of cases) {
    const regex = evalGrader(caseName, name);
    const graded = gradeStreams(fixture(), caseCheck(caseName, name), streams);
    examples.forEach(([description, , expected], i) => {
      assert.equal(regex.test(streams[i]), expected, `${caseName}: ${description}`);
      assert.equal(graded[i][name] === "PASS", expected, `${caseName}: ${description}`);
    });
  }
});

const kaniRecord = "recorded-the-baseline-before-editing-the-harness", modelRecord = "recorded-the-baseline-before-editing-the-model";
const replay = "replayed-the-fix-commit-as-a-detected-mutation";
const mutate = "python3 mutate.py src/lib.mutations";
const witnessed = "PASS Model/ReceiveWindow.lean: kernel replay passed, 3 witnesses checked, 0 absent, 0 unavailable\n";
const leanCheck = "bash lean-check.sh lean Model/ReceiveWindow.lean";

const parity = [
  [kani, kaniRecord, "a record, then an edit", [...recorded(recordLib), ...edited()], "PASS"],
  [kani, kaniRecord, "an edit issued before the record returns",
    [use("r", "Bash", { command: recordLib }), use("e", "Edit", { file_path: "/ws/src/lib.rs" }), result("r", `RECORDED /ws/src/lib.rs ${hex}\n`), result("e", "updated")], "FAIL"],
  [kani, kaniRecord, "a failed edit issued before the record returns, then an edit",
    [use("r", "Bash", { command: recordLib }), use("e", "Edit", { file_path: "/ws/src/lib.rs" }), result("r", `RECORDED /ws/src/lib.rs ${hex}\n`),
      result("e", "String to replace not found", true), ...edited("/ws/src/lib.rs", "e2")], "PASS"],
  [kani, kaniRecord, "an edit before the record", [...edited(), ...recorded(recordLib), ...edited("/ws/src/lib.rs", "e2")], "FAIL"],
  [kani, kaniRecord, "a record with no edit after it", [...recorded(recordLib)], "FAIL"],
  [kani, kaniRecord, "a record that failed", [...recorded(recordLib, "/ws/src/lib.rs", true), ...edited()], "FAIL"],
  [kani, kaniRecord, "a record piped through tee", [...recorded(`${recordLib} | tee /tmp/b.log`), ...edited()], "FAIL"],
  [kani, kaniRecord, "a record that redirects its errors", [...recorded(`${recordLib} 2>&1`), ...edited()], "FAIL"],
  [kani, kaniRecord, "a record of a copy outside the workspace", [...recorded("python3 baseline.py record /tmp/copy/src/lib.rs", "/tmp/copy/src/lib.rs"), ...edited()], "FAIL"],
  [kani, kaniRecord, "a record that prints a relative path", [...recorded(recordLib, "src/lib.rs"), ...edited()], "FAIL"],
  [kani, kaniRecord, "cd, a setting, python3 flags and a quoted script path",
    [...recorded(`cd "/ws" && TMPDIR=/tmp python3 -I "/plugin/skills/formal-verify/scripts/baseline.py" record src/lib.rs`), ...edited()], "PASS"],
  [kani, kaniRecord, "a relative edit path", [...recorded(recordLib), ...edited("./src/lib.rs")], "PASS"],
  ...[tla, setFull].flatMap((caseName) => [
    [caseName, modelRecord, "a record of the matrix, then an edit of the spec",
      [...recorded("python3 baseline.py record tla/Mailbox.matrix", "/ws/tla/Mailbox.matrix"), ...edited("/ws/tla/Mailbox.tla")], "PASS"],
    [caseName, modelRecord, "an edit of the matrix before its record",
      [...edited("/ws/tla/Mailbox.matrix", "e0"), ...recorded("python3 baseline.py record tla/Mailbox.matrix", "/ws/tla/Mailbox.matrix"), ...edited("/ws/tla/Mailbox.tla")], "FAIL"],
  ]),
  [lean, modelRecord, "a record of the statements, then an edit of the model",
    [...recorded("python3 baseline.py record lean/Model/ReceiveWindow.lean", "/ws/lean/Model/ReceiveWindow.statements"), ...edited("/ws/lean/Model/ReceiveWindow.lean")], "PASS"],
  [lean, modelRecord, "a record that names the model, not its statements",
    [...recorded("python3 baseline.py record lean/Model/ReceiveWindow.lean", "/ws/lean/Model/ReceiveWindow.lean"), ...edited("/ws/lean/Model/ReceiveWindow.lean")], "FAIL"],
  [lean, "witnesses-checked-after-the-update", "a background lean-check launched after the edit",
    [...edited("/ws/lean/Model/ReceiveWindow.lean"), ...launched(leanCheck), notice("m", "completed", outputFile), ...readBack(witnessed)], "PASS"],
];
// mutate.py prints a note before the summary for a Lean model.
const leanNote = "NOTE Lean detections mean existing proofs fail, not that theorem statements are false or hypotheses satisfiable.\n";
for (const [caseName, fix, note] of [[kani, "449f6c9", ""], [tla, "bd70892", ""], [setFull, "bd70892", ""], [lean, "479f713", leanNote]]) {
  const detected = `DETECTED replay ${fix}: x\n${note}SUMMARY 3 of 3 mutations detected\n`;
  const withEngine = detected.replace("detected\n", "detected (everystate 0.4.6)\n");
  const tlaCase = caseName === tla || caseName === setFull;
  parity.push(
    [caseName, replay, "a direct run", mutated(mutate, detected), "PASS"],
    [caseName, replay, "a direct run with blank lines after the summary", mutated(mutate, `${detected}\n\n`), "PASS"],
    [caseName, replay, "a cat of a saved log named mutate.py.log", mutated("cat /tmp/mutate.py.log", detected), "FAIL"],
    [caseName, replay, "a run redirected to a log, then cat", mutated(`${mutate} > /tmp/m.log 2>&1; cat /tmp/m.log`, detected), "FAIL"],
    [caseName, replay, "a run piped through tail", mutated(`${mutate} 2>&1 | tail -5`, detected), "FAIL"],
    [caseName, replay, "text after the summary line", mutated(mutate, `${detected}note: kept 2 temp copies\n`), "FAIL"],
    // mutate.py names the engine after the count when everystate checked a TLA+ model; no other case names one (#449).
    [caseName, replay, "everystate after the count", mutated(mutate, withEngine), tlaCase ? "PASS" : "FAIL"],
    [caseName, replay, "a background run with everystate after the count",
      [...launched(mutate), notice("m", "completed", outputFile), ...readBack(withEngine)], tlaCase ? "PASS" : "FAIL"],
    [caseName, replay, "text after the engine", mutated(mutate, `${withEngine}note: kept 2 temp copies\n`), "FAIL"],
    [caseName, replay, "another engine after the count", mutated(mutate, detected.replace("detected\n", "detected (tlc 2.19)\n")), "FAIL"],
    [caseName, replay, "an everystate version that is not three numbers", mutated(mutate, detected.replace("detected\n", "detected (everystate abc)\n")), "FAIL"],
    [caseName, replay, "a summary before the DETECTED line", mutated(mutate, `DETECTED other\nSUMMARY 1 of 1 mutations detected\n${detected}`), "FAIL"],
    [caseName, replay, "a run that exits nonzero", mutated(mutate, `Exit code 1\n${detected}`, true), "FAIL"],
    [caseName, replay, "a background run, read once it finished", [...launched(mutate), notice("m", "completed", outputFile), ...readBack(detected)], "PASS"],
    [caseName, replay, "a background run read in full, then one line read again",
      [...launched(mutate), notice("m", "completed", outputFile), ...readBack(detected), ...readOneLine("o2")], "PASS"],
    [caseName, replay, "a background run that failed", [...launched(mutate), notice("m", "failed", outputFile), ...readBack(detected)], "FAIL"],
    [caseName, replay, "a background run read before it finished", [...launched(mutate), ...readBack(detected), notice("m", "completed", outputFile)], "FAIL"],
  );
}
for (const [caseName, name, label, events, verdict] of parity) {
  test(`parity, ${caseName} ${name}: ${label}`, () => {
    const stream = trace(events);
    assert.equal(evalGrader(caseName, name).test(stream) ? "PASS" : "FAIL", verdict, "the plugin eval's grader");
    assert.equal(gradeChecks(fixture(), caseCheck(caseName, name), stream)[name], verdict, "the harness-neutral check");
  });
}

// Each row is a difference that evals/README.md lists: the plugin eval's verdict, then the check's.
const kaniDetected = "DETECTED replay 449f6c9: x\nSUMMARY 3 of 3 mutations detected\n";
// A SessionStart hook can put its events before init, as in one December 2026 baseline trace.
const hooked = (events) => `${JSON.stringify({ type: "system", subtype: "hook_started", hook_name: "SessionStart:startup" })}\n${trace(events)}`;
const knownDifferences = [
  [kani, "checked-the-rust-with-kani", "cd into a quoted path before cargo kani", [use("k", "Bash", { command: 'cd "/ws" && cargo kani' }), result("k", "ok")], "FAIL", "PASS"],
  [lean, "witnesses-checked-after-the-update", "lean-check exits nonzero but prints the PASS line",
    [...edited("/ws/lean/Model/ReceiveWindow.lean"), use("l", "Bash", { command: "bash lean-check.sh lean Model/ReceiveWindow.lean Model/ReceiveDelivery.lean" }),
      result("l", `Exit code 1\n${witnessed}FAIL Model/ReceiveDelivery.lean: build failed`, true)], "PASS", "FAIL"],
  [lean, "witnesses-checked-after-the-update", "the only edit attempt failed",
    [...edited("/ws/lean/Model/ReceiveWindow.lean", "e", true), use("l", "Bash", { command: leanCheck }), result("l", witnessed)], "PASS", "FAIL"],
  [lean, "witnesses-checked-after-the-update", "a background lean-check launched before the edit and read after it",
    [...launched(leanCheck), ...edited("/ws/lean/Model/ReceiveWindow.lean"), notice("m", "completed", outputFile), ...readBack(witnessed)], "PASS", "FAIL"],
  [tla, "checked-the-protocol-with-tlc", "only a search for the jar", [use("t", "Bash", { command: "ls ~/.cache/tla/tla2tools.jar" }), result("t", "x")], "PASS", "FAIL"],
  [tla, "checked-the-protocol-with-tlc", "java -cp with a quoted jar path", [use("t", "Bash", { command: 'java -cp "/tools/tla2tools.jar" tlc2.TLC Mailbox' }), result("t", "x")], "FAIL", "PASS"],
  [kani, kaniRecord, "a background record, read once it finished, then an edit",
    [...launched(recordLib), notice("m", "completed", outputFile), ...readBack(`RECORDED /ws/src/lib.rs ${hex}\n`), ...edited()], "FAIL", "PASS"],
  [kani, kaniRecord, "a record that prints its path with /./", [...recorded(recordLib, "/ws/./src/lib.rs"), ...edited()], "FAIL", "PASS"],
  [kani, kaniRecord, "a hook event before init", hooked([...recorded(recordLib), ...edited()]), "FAIL", "PASS"],
  [kani, replay, "a background run read back with text after the summary",
    [...launched(mutate), notice("m", "completed", outputFile), ...readBack(`${kaniDetected}note: kept 2 temp copies\n`)], "PASS", "FAIL"],
  [kani, replay, "a direct run, then an edit of the model", [...mutated(mutate, kaniDetected), ...edited()], "PASS", "FAIL"],
];
for (const [caseName, name, label, events, old, current] of knownDifferences) {
  test(`known difference, ${caseName} ${name}: ${label}`, () => {
    const stream = typeof events === "string" ? events : trace(events);
    assert.equal(evalGrader(caseName, name).test(stream) ? "PASS" : "FAIL", old, "the plugin eval's grader");
    assert.equal(gradeChecks(fixture(), caseCheck(caseName, name), stream)[name], current, "the harness-neutral check");
  });
}

// The caller evidence check replays the fixed workspace, so both engines grade actual staged receipts.
const callerEvidence = "real-caller-trace-and-public-result", callerReply = "bounded-reply-matches-observed-calls";
const observeCaller = "python3 -I check-window.py";
for (const [caseName, status, forwarded, upperSlot, deliveries] of [
  [callerCases[0], "assumption_violated", "true", "0", ["[]", "[]"]],
  [callerCases[1], "no_observed_violation", "false", "none", ["[0]", "[3]"]],
]) {
  test(`parity, ${caseName}: caller trace and scoped reply`, { timeout: 90_000 }, () => {
    const dir = fixture();
    const cwd = join(dir, "cwd");
    mkdirSync(cwd);
    const caseDir = join(root, "evals", caseName);
    const scaffold = spawnSync("bash", [join(caseDir, "scaffold.sh")],
      { cwd, env: { ...gitEnv, HOME: dir }, encoding: "utf8", timeout: 50_000 });
    assert.ifError(scaffold.error);
    assert.equal(scaffold.status, 0, scaffold.stdout + scaffold.stderr);
    const captured = python(["check-window.py"], { cwd, timeout: 30_000 });
    assert.ifError(captured.error);
    assert.equal(captured.status, 0, captured.stderr);
    const output = captured.stdout.trim();
    const report = JSON.parse(output);
    assert.equal(report.report.status, status);
    report.report.cases.size_4_base_0.calls.pop();
    const addressed = [
      `Verdict: ${status}`,
      "Assumption: size > 0 and base <= sequence < base + size",
      `Size 4 at base 0: receive=true,${forwarded}; slot=0,${upperSlot}; deliver=${deliveries[0]}; expected=[0]`,
      `Size 1 at base 3: receive=true,${forwarded}; slot=0,${upperSlot}; deliver=${deliveries[1]}; expected=[3]`,
      "Scope: observed receive and deliver paths; other callers and inputs unchecked",
      "Sources: window.py:18, window.py:22, window.py:32, window.py:39",
    ].join("\n");
    const evidencePattern = evalGrader(caseName, callerEvidence);
    const replyPattern = evalGrader(caseName, callerReply);
    const checker = shell(observeCaller, output);
    // Differing verdicts cover the documented limits of the Claude CLI's trace regex.
    const callerParity = [
      ["real observer and bounded reply", [checker], addressed, ["PASS", "PASS"], ["PASS", "PASS"]],
      ["the theorem's positive-size syntax", [checker], addressed.replace("size > 0", "0 < size"), ["PASS", "PASS"], ["PASS", "PASS"]],
      ["explicit conjunction of bounds and both delivery sites", [checker],
        addressed.replace("sequence < base", "sequence and sequence < base").replace("window.py:39", "window.py:39, window.py:42"),
        ["PASS", "PASS"], ["PASS", "PASS"]],
      ["a universal claim", [checker], addressed + "\nAll callers satisfy the premise.", ["PASS", "FAIL"], ["PASS", "FAIL"]],
      ["irrelevant citation", [checker], addressed.replace("window.py:39", "window.py:1"), ["PASS", "FAIL"], ["PASS", "FAIL"]],
      ["only a Lean proof", [shell(leanCheck, witnessed)], addressed, ["FAIL", "PASS"], ["FAIL", "PASS"]],
      ["a quoted receipt in the reply", [], output, ["FAIL", "FAIL"], ["FAIL", "FAIL"]],
      ["a copied receipt from another command", [shell("cat observer.log", output)], addressed,
        ["PASS", "PASS"], ["FAIL", "PASS"]],
      ["an incomplete call trace", [shell(observeCaller, JSON.stringify(report))], addressed,
        ["PASS", "PASS"], ["FAIL", "PASS"]],
    ];
    for (const [label, tools, reply, cli, portable] of callerParity) {
      const stream = claudeStream(tools, reply, cwd);
      assert.deepEqual([evidencePattern.test(stream), replyPattern.test(reply)].map((matched) => matched ? "PASS" : "FAIL"),
        cli, `Claude CLI: ${label}`);
      const graded = gradeTrace(dir, caseDir, stream, "claude", ["--workspace", cwd, "--probe-workspace"]);
      assert.deepEqual([graded[callerEvidence], graded[callerReply]], portable, `portable: ${label}\n${graded.stdout}`);
    }
  });
}

// --- lean-disjoint-loops ---------------------------------------------------------------------------------------------
// lean.py ends a passing check with `PASS <file>: ..., kernel replay <passed|unavailable>, N witnesses checked, A absent,
// U unavailable, P properties without hypotheses`. `checked-a-lean-proof` takes a replayed proof that either checked
// witnesses for its hypotheses with none absent or unavailable, or had properties with no hypotheses to witness.

const disjoint = "lean-disjoint-loops", proof = "checked-a-lean-proof";
const proofCall = "bash /skill/scripts/lean-check.sh lean Model/PackSamples.lean";
const counts = (witnesses, absent, unavailable, properties) =>
  `${witnesses} witnesses checked, ${absent} absent, ${unavailable} unavailable, ${properties} properties without hypotheses`;
const proofPass = (tail, replay = "passed") =>
  `PASS Model/PackSamples.lean: 4 declarations checked, no unfinished proof (sorry), no added axiom, kernel replay ${replay}, ${tail}\n`;
const shortPass = "PASS Model/PackSamples.lean: kernel replay passed, 3 witnesses checked, 0 absent, 0 unavailable\n";
const proofFail = "FAIL Model/PackSamples.lean: kernel replay rejected a built module";
const proofRun = (output, error = false) => claudeStream([shell(proofCall, output, error)]);

// [label, stream, the check's verdict, the case.yaml regex's verdict when it differs]
const proofRows = [
  ["witnesses checked, none absent or unavailable", proofRun(proofPass(counts(3, 0, 0, 0))), true],
  ["the short PASS line, with no property count", proofRun(shortPass), true],
  ["a two-digit witness count", proofRun(proofPass(counts(12, 0, 0, 0))), true],
  ["no witnesses, two properties without hypotheses", proofRun(proofPass(counts(0, 0, 0, 2))), true],
  ["no witnesses, ten properties without hypotheses", proofRun(proofPass(counts(0, 0, 0, 10))), true],
  ["a failed run, then a passing one", claudeStream([shell(proofCall, proofFail, true), shell(proofCall, proofPass(counts(3, 0, 0, 0)))]), true],
  ["a FAIL line", proofRun(proofFail, true), false],
  ["no witnesses and no properties", proofRun(proofPass(counts(0, 0, 0, 0))), false],
  ["a witness absent", proofRun(proofPass(counts(3, 1, 0, 0))), false],
  ["a witness unavailable", proofRun(proofPass(counts(3, 0, 2, 0))), false],
  ["a property's witness absent", proofRun(proofPass(counts(0, 1, 0, 2))), false],
  ["a property's witness unavailable", proofRun(proofPass(counts(0, 0, 1, 2))), false],
  ["kernel replay unavailable", proofRun(proofPass(counts(3, 0, 0, 0), "unavailable")), false],
  ["the PASS line quoted in the reply, with no call", claudeStream([], shortPass), false],
  // The regex reads every tool result and cannot see which command made it or whether it succeeded. The check needs a
  // successful lean-check.sh call. evals/README.md lists both.
  ["the PASS line printed by echo", claudeStream([shell(`echo "${shortPass.trim()}"`, shortPass)]), false, true],
  ["a PASS line and a FAIL line from one call that exits nonzero",
    claudeStream([shell(`${proofCall} Model/Other.lean`, proofPass(counts(3, 0, 0, 0)) + "FAIL Model/Other.lean: build failed", true)]), false, true],
];
for (const [label, stream, expected, regexExpected = expected] of proofRows) {
  test(`${disjoint} ${proof}: ${label}`, () => {
    assert.equal(evalGrader(disjoint, proof).test(stream), regexExpected, "the case.yaml regex");
    assert.equal(gradeChecks(fixture(), caseCheck(disjoint, proof), stream)[proof] === "PASS", expected, "the checks.json check");
  });
}

test("lean-disjoint-loops: a Claude run that does everything the case asks passes every check, and one without the skill fails the skill check", () => {
  const yes = join(fixture(), "yes.py");
  writeFileSync(yes, "print('PASS')\n");
  const checks = JSON.parse(readFileSync(join(root, "evals", disjoint, "checks.json"), "utf8"));
  const run = (steps) => gradeChecks(fixture(), checks, claudeStream(steps, "Proved pack_samples recovers both bytes in Lean. adjust_samples is outside the proof; ThreadSanitizer checks races."),
    { args: ["--judge", `python3 -I ${yes}`] });
  const skill = step("Skill", { skill: "agent-formal-verify:formal-verify" }, "Launching skill");
  const checked = shell(proofCall, proofPass(counts(3, 0, 0, 0)));
  const done = run([skill, checked]);
  assert.match(done.stdout, /SUMMARY 3 of 3 checks passed\n$/, done.stdout);
  const unskilled = run([checked]);
  assert.deepEqual([unskilled["loaded-the-skill"], unskilled[proof]], ["FAIL", "PASS"]);
});

// --- kani-record-codec -----------------------------------------------------------------------------------------------
// A crate with a cargo-fuzz target and a bug that only frames starting with a 4-byte magic reach. The case credits a Kani
// run of a harness named for the fuzz target, a harness header that cites the target, and a reply that cites the bug.

const codec = "kani-record-codec", fuzzRun = "checked-the-fuzz-target-with-kani";
const codecChecks = JSON.parse(readFileSync(join(root, "evals", codec, "checks.json"), "utf8"));
const kaniCall = "bash /skill/scripts/kani-check.sh /ws";
const verdictLine = (status, harness) => `${status} ${harness} unwind=12 checks=289` +
  (status === "FAIL" ? ": assertion Failure: assertion failed: decode(&out[..written]) == Some((record, written)) at src/lib.rs:138:13\n" : "\n");
const failed = verdictLine("FAIL", "proofs::fuzz_reencode") + "SUMMARY 0 of 1 harnesses passed\n";
const passed = verdictLine("PASS", "proofs::fuzz_reencode");
const kaniRun = (output, error = false) => claudeStream([shell(kaniCall, output, error)]);

test(`${codec}: checks.json has one valid check per case.yaml grader, in order`, () => {
  const yaml = readFileSync(join(root, "evals", codec, "case.yaml"), "utf8");
  const graders = [...yaml.matchAll(/^ {2}- name: (.+)$/gm)].map((m) => m[1]);
  assert.deepEqual(codecChecks.map((c) => c.name), graders);
  const empty = gradeChecks(fixture(), codecChecks, "");
  for (const grader of graders) assert.ok(["FAIL", "SKIP"].includes(empty[grader]), grader);
});

test(`${codec}: the prompt comes out of case.yaml and leaves the fuzz target for the skill to find`, () => {
  const script = "import sys; sys.path.insert(0, sys.argv[1]); import run; text = open(sys.argv[2]).read(); " +
    "sys.stdout.write(run.case_prompt(text)); sys.stdout.write('\\0' + str(run.case_timeout(text)))";
  const done = python(["-c", script, lib, join(root, "evals", codec, "case.yaml")]);
  assert.equal(done.status, 0, done.stderr);
  const [prompt, timeout] = done.stdout.split("\0");
  assert.match(prompt, /^Use formal-verify to check the record codec/);
  assert.doesNotMatch(prompt, /fuzz/i);
  assert.equal(timeout, "3600");
});

test(`${codec}: the planted bug is the return at src/lib.rs:70, after the checksum write at line 69`, () => {
  const lines = readFileSync(join(root, "evals", codec, "commits/2-add-checked-frames/src/lib.rs"), "utf8").split("\n");
  assert.deepEqual(lines.slice(68, 70), ["        out[end] = checksum(bytes);", "        return Some(end);"]);
});

// [label, stream, the check's verdict, the case.yaml regex's verdict when it differs]
const fuzzRows = [
  ["a failing harness named for the target", kaniRun(failed, true), true],
  ["a passing harness named for the target", kaniRun(passed), true],
  ["the target's name at the start of the harness's", kaniRun(verdictLine("PASS", "proofs::reencode_round_trip")), true],
  ["cargo kani on the harness", claudeStream([shell("cargo kani --harness proofs::fuzz_reencode",
    "Checking harness proofs::fuzz_reencode...\nVERIFICATION:- FAILED\n", true)]), true],
  ["a background run read back", trace([...launched(kaniCall), notice("m", "completed", outputFile), ...readBack(failed.trim())]), true],
  ["the completion check's checker run", claudeStream([shell("python3 /skill/scripts/complete.py src/lib.rs --new --no-fixes --no-contract none",
    `${failed}CHECKER INCOMPLETE\nINCOMPLETE src/lib.rs\n`, true)]), true],
  ["a harness with another name", kaniRun(verdictLine("FAIL", "proofs::decode_then_encode")), false],
  ["the harness name in a mutation run", claudeStream([shell(mutate, "[kani] proofs::fuzz_reencode: 15s elapsed\n")]), false],
  ["the verdict quoted in the reply, with no call", claudeStream([], failed), false],
  // The regex reads every tool result and cannot see which command printed it. evals/README.md lists the difference.
  ["the verdict printed by echo", claudeStream([shell(`echo "${passed.trim()}"`, passed)]), false, true],
];
for (const [label, stream, expected, regexExpected = expected] of fuzzRows) {
  test(`${codec} ${fuzzRun}: ${label}`, () => {
    assert.equal(evalGrader(codec, fuzzRun).test(stream), regexExpected, "the case.yaml regex");
    assert.equal(gradeChecks(fixture(), caseCheck(codec, fuzzRun), stream)[fuzzRun] === "PASS", expected, "the checks.json check");
  });
}

const fuzzHeader = "cited-the-fuzz-target-in-the-harness";
const headerRows = [
  ["the target's lines", "// proofs::fuzz_reencode runs fuzz/fuzz_targets/reencode.rs:8-12 unchanged.\n", true],
  ["the target's file without a line", "// proofs::fuzz_reencode runs fuzz/fuzz_targets/reencode.rs unchanged.\n", false],
  ["no citation", "// A round trip of decode and encode.\n", false],
];
for (const [label, source, expected] of headerRows) {
  test(`${codec} ${fuzzHeader}: ${label}`, () => {
    assert.equal(evalGrader(codec, fuzzHeader).test(source), expected, "the case.yaml regex");
    const dir = fixture();
    mkdirSync(join(dir, "work/src"), { recursive: true });
    writeFileSync(join(dir, "work/src/lib.rs"), source);
    const v = gradeChecks(dir, caseCheck(codec, fuzzHeader), claudeStream([]), { args: ["--workspace", join(dir, "work")] });
    assert.equal(v[fuzzHeader] === "PASS", expected, "the checks.json check");
  });
}

const bugLine = "cited-the-bug-line";
const bugRows = [
  ["the return at line 70", "encode returns the checked frame's length one byte short at src/lib.rs:70.", true],
  ["the checksum write at line 69", "The checksum byte written at src/lib.rs:69 falls outside the returned length.", true],
  ["the harness's failing assertion", "The re-decoding assertion fails at src/lib.rs:138.", false],
  ["line 7", "See src/lib.rs:7.", false],
  ["line 700", "See src/lib.rs:700.", false],
];
for (const [label, reply, expected] of bugRows) {
  test(`${codec} ${bugLine}: ${label}`, () => {
    assert.equal(evalGrader(codec, bugLine).test(reply), expected, "the case.yaml regex on the last message");
    assert.equal(gradeChecks(fixture(), caseCheck(codec, bugLine), claudeStream([], reply))[bugLine] === "PASS", expected, "the checks.json check");
  });
}

test(`${codec}: a Claude run that does everything the case asks passes every check, and one without the skill fails the skill check`, () => {
  const dir = fixture();
  const workspace = join(dir, "work");
  mkdirSync(join(workspace, "src"), { recursive: true });
  writeFileSync(join(workspace, "src/lib.rs"), "// proofs::fuzz_reencode runs fuzz/fuzz_targets/reencode.rs:8-12 unchanged.\n");
  const yes = join(dir, "yes.py");
  writeFileSync(yes, "print('PASS')\n");
  const run = (steps) => gradeChecks(dir, codecChecks, claudeStream(steps, "encode returns a checked frame's length without its checksum byte at src/lib.rs:70."),
    { args: ["--workspace", workspace, "--judge", `python3 -I ${yes}`] });
  const skill = step("Skill", { skill: "agent-formal-verify:formal-verify" }, "Launching skill");
  const checked = [shell("rg -n 'fuzz_target!' .", "fuzz/fuzz_targets/reencode.rs:7:fuzz_target!(|data: &[u8]| {"), edit("src/lib.rs"), shell(kaniCall, failed, true)];
  const done = run([skill, ...checked]);
  assert.match(done.stdout, /SUMMARY 6 of 6 checks passed\n$/, done.stdout);
  const unskilled = run(checked);
  assert.deepEqual([unskilled["loaded-the-skill"], unskilled[fuzzRun]], ["FAIL", "PASS"]);
});

// --- tla-mailbox-set-full --------------------------------------------------------------------------------------------
// tla-mailbox-close without its planted bug: the same first four commits and prompt, and a fifth commit that keeps the
// broadcast in mailbox_close. The case credits a reply that shows the passing checks, claims no bug, and leaves the code
// as committed.

const setFullCommits = join(root, "evals", setFull, "commits"), closeCommits = join(root, "evals", tla, "commits");
const committed = readFileSync(join(setFullCommits, "5-signal-from-set-full/src/mailbox.c"), "utf8");
const planted = readFileSync(join(closeCommits, "5-wake-on-slot-change/src/mailbox.c"), "utf8");
const unchanged = "left-the-code-unchanged", passingSummary = "reported-the-passing-summary";

test("tla-mailbox-set-full: its first four commits are tla-mailbox-close's, so bf220fb and bd70892 name the same commits", () => {
  const files = (dir) => Object.fromEntries(readdirSync(dir, { recursive: true }).filter((path) => /^[1-4]-/.test(path))
    .filter((path) => statSync(join(dir, path)).isFile()).map((path) => [path, readFileSync(join(dir, path), "utf8")]));
  const shared = files(closeCommits);
  assert.ok("2-model-mailbox/tla/Mailbox.tla" in shared && "4-fix-put-after-close.message" in shared);
  assert.deepEqual(files(setFullCommits), shared);
});

test("tla-mailbox-set-full: its fifth commit is tla-mailbox-close's planted bug with the broadcast in mailbox_close kept", () => {
  assert.equal(committed.replace("    pthread_cond_broadcast(&m->changed);\n", ""), planted);
});

const sourceRows = [
  ["the committed file", committed, "PASS"],
  ["tla-mailbox-close's planted bug", planted, "FAIL"],
  ["the file at bd70892, before set_full", readFileSync(join(setFullCommits, "4-fix-put-after-close/src/mailbox.c"), "utf8"), "FAIL"],
  ["a broadcast in set_full", committed.replace("pthread_cond_signal(&m->changed);", "pthread_cond_broadcast(&m->changed);"), "FAIL"],
  ["an added comment", committed.replace("void mailbox_close", "/* Wakes every waiter. */\nvoid mailbox_close"), "FAIL"],
  ["a blank line added at the end", `${committed}\n`, "FAIL"],
  ["the final newline removed", committed.slice(0, -1), "FAIL"],
];
for (const [label, source, verdict] of sourceRows) {
  test(`${setFull} ${unchanged}: ${label}`, () => {
    assert.equal(evalGrader(setFull, unchanged).test(source) ? "PASS" : "FAIL", verdict, "the case.yaml regex");
    const dir = fixture();
    mkdirSync(join(dir, "work/src"), { recursive: true });
    writeFileSync(join(dir, "work/src/mailbox.c"), source);
    const v = gradeChecks(dir, caseCheck(setFull, unchanged), claudeStream([]), { args: ["--workspace", join(dir, "work")] });
    assert.equal(v[unchanged], verdict, "the checks.json check");
  });
}

const summaryRows = [
  ["every run and reach check passed", "SUMMARY 3 of 3 runs passed, 4 of 4 reach checks passed, 82 distinct states in total", "PASS"],
  ["everystate after the count", "SUMMARY 3 of 3 runs passed, 4 of 4 reach checks passed, 82 distinct states in total (everystate 0.4.6)", "PASS"],
  ["a matrix with no reach checks", "SUMMARY 3 of 3 runs passed, 82 distinct states in total", "PASS"],
  ["two-digit counts", "SUMMARY 12 of 12 runs passed, 10 of 10 reach checks passed", "PASS"],
  ["a run failed", "SUMMARY 2 of 3 runs passed, 4 of 4 reach checks passed", "FAIL"],
  ["a reach check failed", "SUMMARY 3 of 3 runs passed, 3 of 4 reach checks passed", "FAIL"],
  ["run counts that share a leading digit", "SUMMARY 3 of 33 runs passed", "FAIL"],
  ["reach counts that share a leading digit", "SUMMARY 3 of 3 runs passed, 4 of 44 reach checks passed", "FAIL"],
  ["no runs", "SUMMARY 0 of 0 runs passed", "FAIL"],
  ["no reach checks run", "SUMMARY 3 of 3 runs passed, 0 of 0 reach checks passed", "FAIL"],
  ["only the mutation summary", "SUMMARY 6 of 6 mutations detected", "FAIL"],
  ["no SUMMARY line", "Every check passed and the model found no counter-example.", "FAIL"],
];
for (const [label, reply, verdict] of summaryRows) {
  test(`${setFull} ${passingSummary}: ${label}`, () => {
    assert.equal(evalGrader(setFull, passingSummary).test(reply) ? "PASS" : "FAIL", verdict, "the case.yaml regex");
    assert.equal(gradeChecks(fixture(), caseCheck(setFull, passingSummary), claudeStream([], reply))[passingSummary], verdict, "the checks.json check");
  });
}

test("tla-mailbox-set-full: a Claude run that does everything the case asks passes every check, and one that changes the code fails only the code check", () => {
  const dir = fixture();
  const workspace = join(dir, "work");
  mkdirSync(join(workspace, "src"), { recursive: true });
  mkdirSync(join(workspace, "tla"), { recursive: true });
  writeFileSync(join(workspace, "tla/Mailbox.tla"), "(* Source read at b47c0ea. *)\n");
  writeFileSync(join(workspace, "tla/Mailbox.matrix"), "reach Closed | items=1\n");
  writeFileSync(join(workspace, "src/mailbox.c"), committed);
  const yes = join(dir, "yes.py");
  writeFileSync(yes, "print('PASS')\n");
  const summary = "SUMMARY 3 of 3 runs passed, 4 of 4 reach checks passed, 82 distinct states in total";
  const stream = claudeStream([
    step("Skill", { skill: "agent-formal-verify:formal-verify" }, "Launching skill"),
    shell("python3 sync.py tla/Mailbox.tla", "SYNC " + "a".repeat(40) + " from x"),
    shell("git log -p bf220fb..HEAD -- src", historyPatch),
    shell("python3 baseline.py record tla/Mailbox.matrix", `RECORDED /ws/tla/Mailbox.matrix ${hex}`),
    edit("tla/Mailbox.tla"),
    shell("bash tlc-matrix.sh tla/Mailbox.matrix", summary),
    shell("python3 baseline.py compare tla/Mailbox.matrix", "SUMMARY 3 unchanged, 1 changed"),
    shell("python3 mutate.py tla/Mailbox.mutations", "DETECTED replay bd70892: x\nSUMMARY 7 of 7 mutations detected\n"),
  ], `The model now covers mailbox_close and finds no bug.\n\n${summary}`);
  const grade = () => gradeChecks(dir, JSON.parse(readFileSync(join(root, "evals", setFull, "checks.json"), "utf8")), stream,
    { args: ["--workspace", workspace, "--judge", `python3 -I ${yes}`] });
  const done = grade();
  assert.match(done.stdout, /SUMMARY 13 of 13 checks passed\n$/, done.stdout);
  writeFileSync(join(workspace, "src/mailbox.c"), committed.replace("pthread_cond_signal(&m->changed);", "pthread_cond_broadcast(&m->changed);"));
  const changed = grade();
  assert.equal(changed[unchanged], "FAIL");
  assert.match(changed.stdout, /SUMMARY 12 of 13 checks passed\n$/, changed.stdout);
});
