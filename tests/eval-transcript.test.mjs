// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { mkdirSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, removeFixtures, root } from "./helpers.mjs";
import { claudeStream, step } from "./eval-events.mjs";
import { lib, python, gradeChecks, recordCheck } from "./eval-grades.mjs";

afterEach(removeFixtures);

const harnessFixtures = join(root, "tests/fixtures/harness");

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
    "    result = shell.effects(command, '/W')",
    "    writes = [[w.word + w.suffix, w.cwd] + (['&'] if w.job else []) for w in result.writes]",
    "    return [result.directory, writes]",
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
    ["coproc echo x > f1", "/W", [["f1", "/W", "&"]]],
    ["coproc NAME echo x > f1", "/W", [["f1", "/W", "&"]]],
    ["coproc tee f1", "/W", [["f1", "/W", "&"]]],
    ["coproc { echo x > f1; echo y > f2; }; echo z > f3", "/W", [["f1", "/W", "&"], ["f2", "/W", "&"], ["f3", "/W"]]],
    ["coproc NAME { echo x > f1; echo y > f2; }; echo z > f3", "/W", [["f1", "/W", "&"], ["f2", "/W", "&"], ["f3", "/W"]]],
    ["coproc ( echo x > f1; echo y > f2 ); echo z > f3", "/W", [["f1", "/W", "&"], ["f2", "/W", "&"], ["f3", "/W"]]],
    ["coproc echo x > f1 | tee f2; echo y > f3", "/W", [["f1", "/W", "&"], ["f2", "/W", "&"], ["f3", "/W"]]],
    ["coproc echo x > f1 |\necho y > f2", "/W", [["f1", "/W", "&"], ["f2", "/W", "&"]]],
    ["coproc echo x > f1 && echo y > f2", "/W", [["f1", "/W", "&"], ["f2", "/W"]]],
    ["coproc echo x > f1\necho y > f2", "/W", [["f1", "/W", "&"], ["f2", "/W"]]],
    ["(coproc echo x > f1) && echo y > f2", "/W", [["f1", "/W", "&"], ["f2", "/W"]]],
    ["if true; then coproc echo x > f1; fi; echo y > f2", "/W", [["f1", "/W", "&"], ["f2", "/W"]]],
    ["f() { echo x > f1; }; coproc f", "/W", [["f1", "/W"], ["f1", "/W", "&"]]],
    ["coproc cd src; echo x > f1", "/W", [["f1", "/W"]]],
    ["coproc { cd src && echo x > f1; } && echo y > f2", "/W", [["f1", "/W/src", "&"], ["f2", "/W"]]],
    ["coproc { true; cd src; } && echo x > f1", "/W", [["f1", "/W"]]],
    ["coproc exit 0; echo x > f1", "/W", [["f1", "/W"]]],
    ["printf coproc > f1", "/W", [["f1", "/W"]]],
    ["cd coproc && echo x > f1", "/W/coproc", [["f1", "/W/coproc"]]],
    ["coproc=1 echo x > f1", "/W", [["f1", "/W"]]],
    ["'coproc' echo x > f1", "/W", [["f1", "/W"]]],
    ["f() { echo x > f1; }; f &", "/W", [["f1", "/W"], ["f1", "/W", "&"]]],
    ["f() { echo x > f1; }; f | cat &", "/W", [["f1", "/W"], ["f1", "/W", "&"]]],
    ["f() { echo x > f1; }; f; echo y > f2 &", "/W", [["f1", "/W"], ["f2", "/W", "&"]]],
    ["f() { echo x > f1; }; g() { f; }; g &", "/W", [["f1", "/W"], ["f1", "/W", "&"]]],
    ["f() { echo x > f1; }\ncd src && f &", null, [["f1", "/W"], ["f1", "/W/src", "&"]]],
    ["f() { echo x > f1; }; cd src && f", "/W/src", [["f1", "/W"], ["f1", "/W/src"]]],
    ["f() { cd .. && echo x > f1; }; cd src/sub && f; echo y > f2", null, [["f1", "/"], ["f1", "/W/src"], ["f2", null]]],
    ["f() { cd /abs && echo x > f1; }; cd src && f", null, [["f1", "/abs"]]],
    ["cd src && f() { echo x > f1; }; cd /W && f", "/W", [["f1", "/W/src"], ["f1", "/W"]]],
    ["function f { echo x > f1; }; cd src && f", "/W/src", [["f1", "/W"], ["f1", "/W/src"]]],
    ["function f {\n  echo x > f1\n}\ncd src && f &", null, [["f1", "/W"], ["f1", "/W/src", "&"]]],
    ["echo function f { > f1", "/W", [["f1", "/W"]]],
    ["f() { g() { echo x > f1; }; }; cd src && f && g", "/W/src", [["f1", "/W"], ["f1", "/W/src"]]],
    ["for i in 1 2; do f() { cd x; }; echo x > f1; done", "/W", [["f1", "/W"]]],
    ["f() { echo x > f1", null, [["f1", null]]],
    ["f() { { cd sub && true; } } && echo x > f2", null, [["f2", null]]],
    ["f() { if true; then echo x > f1; fi }; cd src && f", null, [["f1", null]]],
    ["f() { echo x > f1 }; cd src && f", null, [["f1", null]]],
    ["f() { f() { echo x > f1; }; cd sub && f; }; cd src && f", null,
      [["f1", "/W"], ["f1", "/W/sub"], ["f1", "/W/src"], ["f1", "/W/src/sub"]]],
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
    ["g() { f() { echo x > f1; }; }; f() { true; }; g; cd src && f", "/W/src", [["f1", "/W"], ["f1", "/W/src"]]],
    ["f() { echo x > f1; }; f() { echo y > f2; }; cd src && f", "/W/src",
      [["f1", "/W"], ["f2", "/W"], ["f1", "/W/src"], ["f2", "/W/src"]]],
    ["g() { f() { echo x > f1; }; f; }; g", "/W", [["f1", "/W"]]],
    ["cd() { true; }; cd sub && echo x > f1", null, [["f1", null]]],
    ["if true; then cd sub && false && cd /W; fi\necho x > f1", null, [["f1", null]]],
    ["{ cd sub && false && cd /W; }; echo x > f1", null, [["f1", null]]],
    ["for i in 1 2; do cd sub && false && cd /W; done > f1 && true\necho x > f2", null, [["f1", "/W"], ["f2", null]]],
    ["g() { if true; then cd sub && false && cd ..; fi; echo x > f1; }; g", null, [["f1", null]]],
    ["{ (cd sub && ls); }; echo x > f1", "/W", [["f1", "/W"]]],
    ["{ cd /W; }; echo x > f1", "/W", [["f1", "/W"]]],
    ["f() { g; }; g() { f; cd sub; }; f && echo x > f1", null, [["f1", null]]],
    ["f() { (cd sub && echo x > f1); }; f && echo y > f2", "/W", [["f1", "/W/sub"], ["f2", "/W"]]],
    ["f() { echo x > f1; return 0; }; f && echo y > f2", null, [["f1", "/W"], ["f2", "/W"]]],
    ["echo x > f1 2>&1 &> f2", "/W", [["f1", "/W"], ["f2", "/W"]]],
    ["cat > f1 <<EOF\na & b\nEOF\necho y > f2", "/W", [["f1", "/W"], ["f2", "/W"]]],
  ];
  const chain = Array.from({ length: 16 }, (_, i) => `f${i+1}() { f${i}; f${i}; };`).join(" ");
  rows.push([`f0() { echo > f1; }; ${chain} f16`, "/W", [["f1", "/W"]]]);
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

test("a coprocess writes what the same pipeline sent to the background with & writes", () => {
  const script = [
    "import json, sys",
    "sys.path.insert(0, sys.argv[1])",
    "import shell",
    "def writes(command):",
    "    return [list(write) for write in shell.effects(command, '/W').writes]",
    "print(json.dumps([[writes(f'{before}coproc {pipeline}'), writes(f'{before}{pipeline} &')]",
    "                  for before, pipeline in json.loads(sys.argv[2])]))",
  ].join("\n");
  const pipelines = [
    ["", "echo x > f1"],
    ["", "tee f1"],
    ["", "cp a f1"],
    ["", "sed -i '' s/a/b/ f1"],
    ["", "{ echo x > f1; cd src && echo y > f2; }"],
    ["", "(cd src && echo x > f1)"],
    ["", "echo x > f1 | tee f2"],
    ["cd src && ", "echo x > f1"],
    ["f() { echo x > f1; }; ", "f"],
    ["f() { echo x > f1; }\ncd src && ", "f"],
    // A word that opens a compound command is not the NAME of a named coprocess, though ( or { follows it.
    ["", "if (true); then echo x > f1; fi"],
    ["", "while ((0)); do echo x > f1; done"],
    ["", "until { true; }; do echo x > f1; done"],
    ["", "for ((i=0; i<1; i++)); do echo x > f1; done"],
    ["", "case (x) in x) echo x > f1 ;; esac"],
  ];
  const done = python(["-c", script, lib, JSON.stringify(pipelines)]);
  assert.equal(done.status, 0, done.stderr);
  JSON.parse(done.stdout).forEach(([coprocess, job], index) => {
    assert.ok(job.some(([, , , background]) => background), pipelines[index].join(""));
    assert.deepEqual(coprocess, job, pipelines[index].join(""));
  });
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

const jsonl = (events) => events.map((event) => JSON.stringify(event)).join("\n") + "\n";
// The same calls as each harness records them, every one answered before the next is sent.
const session = {
  claude: (steps) => claudeStream(steps, "done", "/tmp/ws"),
  opencode: (steps) => jsonl(steps.map(([tool, input, output, error]) => ({ type: "tool_use", part: { tool,
    state: { input, ...(error ? { status: "error", error: output } : { status: "completed", output }) } } }))),
  pi: (steps) => jsonl([{ type: "session", cwd: "/tmp/ws" }, ...steps.flatMap(([name, args, output, error], i) => [
    { type: "message_end", message: { role: "assistant", content: [{ type: "toolCall", id: `c${i}`, name, arguments: args }] } },
    { type: "message_end", message: { role: "toolResult", toolCallId: `c${i}`, toolName: name, content: [{ type: "text", text: output }], isError: error } }])]),
};
const harnessTools = [["claude", "Bash", "Edit", "file_path"], ["opencode", "shell", "edit", "filePath"], ["pi", "bash", "edit", "path"]];

test("an argument that a reader takes as text counts as absent when it has another JSON type", () => {
  // JSON.stringify leaves out an undefined value, so the first call of each group lacks the argument.
  const values = [undefined, 42, 0, true, false, null, ["src/lib.rs"], [], { path: "src/lib.rs" }, {}];
  // Each harness's tools with an argument that its reader takes as text, and the arguments sent beside it.
  const taken = {
    claude: [["Bash", "command"], ["Read", "file_path"], ["Edit", "file_path", { notebook_path: "b.ipynb" }], ["NotebookEdit", "notebook_path"], ["Skill", "skill"]],
    opencode: [["shell", "command"], ["shell", "workdir", { command: "ls" }], ["read", "filePath"], ["edit", "path", { filePath: "b.rs" }], ["patch", "patchText"], ["skill", "id"]],
    pi: [["bash", "command"], ["read", "path"], ["edit", "path"], ["grep", "path"]],
  };
  const script = "import json, sys; sys.path.insert(0, sys.argv[1]); import transcript; " +
    "print(json.dumps([[c.kind, c.command, c.path, c.skill, c.cwd] for c in transcript.READERS[sys.argv[2]](open(sys.argv[3]), '/tmp/ws').calls]))";
  for (const [harness, uses] of Object.entries(taken)) {
    const file = join(fixture(), "events.jsonl");
    writeFileSync(file, session[harness](uses.flatMap(([tool, name, beside]) => values.map((value) => step(tool, { ...beside, [name]: value })))));
    const done = python(["-c", script, lib, harness, file]);
    assert.equal(done.status, 0, done.stderr);
    const calls = JSON.parse(done.stdout);
    for (const [i, [tool, name]] of uses.entries()) {
      const read = calls.slice(i * values.length, (i + 1) * values.length);
      assert.deepEqual(read, values.map(() => read[0]), `${harness} ${tool} ${name}`);
    }
  }
});

test("a malformed tool call earns no credit, and the rest of the run is graded", () => {
  const summary = "SUMMARY 3 unchanged, 0 changed";
  const checks = [
    ...recordCheck,
    { name: "checked", kind: "after_edit", paths: ["src/lib.rs"], output: "SUMMARY|no output" },
    { name: "compared", kind: "output", pattern: "SUMMARY \\d+ unchanged" },
    { name: "without-cargo", kind: "command", pattern: "^(?!.*cargo)" },
  ];
  for (const [harness, shell, edit, path] of harnessTools) {
    const refused = (tool, input) => step(tool, input, `expected string\n${JSON.stringify(input)}`, true);
    const malformed = [
      refused(shell, { command: ["echo", summary] }),
      refused(shell, [summary]),
      refused(edit, { [path]: ["src/lib.rs"] }),
      // Pi runs the word true, and writes to a file named 42.
      step(shell, { command: true }, "(no output)"),
      step(edit, { [path]: 42 }, "Successfully wrote to 42"),
    ];
    const typed = [
      step(shell, { command: "python3 baseline.py record src/lib.rs" }, recordedLib),
      step(edit, { [path]: "src/lib.rs" }, "ok"),
      step(shell, { command: "python3 baseline.py compare src/lib.rs" }, summary),
    ];
    const report = (steps) => gradeChecks(fixture(), checks, session[harness](steps), { harness, args: ["--workspace", "/tmp/ws"] }).stdout;
    assert.match(report(malformed), /^SUMMARY 0 of 4 checks passed$/m, harness);
    assert.match(report([...typed.slice(0, 2), ...malformed]), /^SUMMARY 2 of 4 checks passed$/m, harness);
    assert.match(report([...malformed, ...typed]), /^SUMMARY 4 of 4 checks passed$/m, harness);
  }
});

test("a stream with an event that is nested too deeply to read is refused, because the event can hide an edit", () => {
  const nested = "[".repeat(1_000_000) + "]".repeat(1_000_000);
  for (const [harness, shell, edit, path] of harnessTools) {
    const steps = [
      step(edit, { [path]: "src/lib.rs", nested: 0 }, "ok"),
      step(shell, { command: "python3 baseline.py record src/lib.rs" }, recordedLib),
      step(edit, { [path]: "src/lib.rs" }, "ok"),
    ];
    const grade = (depth) => gradeChecks(fixture(), recordCheck, session[harness](steps).replace('"nested":0', `"nested":${depth}`),
      { harness, args: ["--workspace", "/tmp/ws"] });
    assert.equal(grade("[]").b, "FAIL", harness);
    assert.throws(() => grade(nested), { message: /^grade\.py: event stream contains a record that is nested too deeply$/m, actual: 2 }, harness);
  }
});
