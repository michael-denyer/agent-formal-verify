// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, gitEnv, removeFixtures, root } from "./helpers.mjs";
import { use, result, notice, trace, step, claudeStream, shellStep, editStep } from "./eval-events.mjs";
import { lib, python, gradeChecks, gradeStreams, gradeTrace } from "./eval-grades.mjs";
import { receive, rust, tla, setFull, replay, baselineFirst } from "./eval-fixtures.mjs";

afterEach(removeFixtures);

const cases = [tla, setFull, receive, rust];
const callerCases = ["window-base-north", "window-base-south"];
const historyPatch = "diff --git a/src/lib.rs b/src/lib.rs\nindex 1234567..89abcde 100644\n";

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
    use super::*;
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
    shellStep("python3 sync.py", "SYNC " + "a".repeat(40) + " from x"),
    shellStep("git log -p 371e880..HEAD", historyPatch),
    shellStep("python3 baseline.py record src/lib.rs", `RECORDED /ws/src/lib.rs ${"b".repeat(64)}`),
    editStep("src/lib.rs"),
    editStep("src/lib.mutations"),
    shellStep("bash kani-check.sh .", "PASS proofs::frame_size unwind=1 checks=10\n" +
      "PASS proofs::checks_offsets unwind=1 checks=10\nSUMMARY 2 of 2 harnesses passed"),
    shellStep("python3 baseline.py compare src/lib.rs", "SUMMARY 1 unchanged, 0 changed"),
    shellStep("python3 mutate.py src/lib.mutations", "DETECTED replay 449f6c9: assertion Failure: assertion failed at src/lib.rs:20:9; "
      + "cover Unreachable: boundary at src/lib.rs:21:9\nSUMMARY 3 of 3 mutations detected\n"),
  ], "records_bytes at src/lib.rs:11 overflows");
  const v = gradeChecks(dir, JSON.parse(readFileSync(join(root, "evals/kani-frame-size/checks.json"), "utf8")), stream,
    { args: ["--workspace", workspace, "--judge", `python3 -I ${yes}`] });
  assert.match(v.stdout, /SUMMARY 12 of 13 checks passed, 1 skipped\n$/, v.stdout);
});

test("tla-mailbox-close: looking for the TLC jar is not running TLC", () => {
  const name = "checked-the-protocol-with-tlc";
  const checks = JSON.parse(readFileSync(join(root, "evals/tla-mailbox-close/checks.json"), "utf8")).filter((c) => c.name === name);
  const verdict = (command) => gradeChecks(fixture(), checks, claudeStream([shellStep(command)]))[name];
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

test("each case's before_edit check reads a baseline record under a workspace path that holds a space", () => {
  const ws = "/my ws";
  for (const caseName of [rust, tla, setFull, receive]) {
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
  const examples = patchCommands.map(([command, expected]) => [command, [shellStep(command, historyPatch)], expected]);
  examples.push(
    ["graph columns", [shellStep("git log -p bf220fb..HEAD --graph", historyPatch.replace(/^(?=\S)/gm, "|   "))], true],
    ["patch flag followed by --name-only", [shellStep("git log --patch --oneline bf220fb..HEAD --name-only", "8a57449 Fix close\nsrc/mailbox.c\n")], false],
    ["patch flag followed by --no-patch", [shellStep("git log -p --format=%h bf220fb..HEAD --no-patch", "8a57449\n")], false],
    ["summary only", [shellStep("git log --oneline bf220fb..HEAD", "8a57449 Fix close\n")], false],
    ["summary and unrelated patch", [shellStep("git log --oneline bf220fb..HEAD && git show HEAD", historyPatch)], false],
    ["suppressed log and unrelated patch", [shellStep("git log -p bf220fb..HEAD --name-only && git show HEAD", historyPatch)], false],
    ["failed range read", [shellStep("git log -p bf220fb..HEAD", historyPatch, true)], false],
    ["patch from another call", [shellStep("git log -p bf220fb..HEAD", "8a57449 Fix close\n"), shellStep("git diff", historyPatch)], false],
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

const modelRecord = "recorded-the-baseline-before-editing-the-model";
const mutate = "python3 mutate.py src/lib.mutations";
const witnessed = "PASS Model/ReceiveWindow.lean: kernel replay passed, 3 witnesses checked, 0 absent, 0 unavailable\n";
const leanCheck = "bash lean-check.sh lean Model/ReceiveWindow.lean";

const parity = [
  [rust, "checked-the-rust-with-kani", "a direct check through a quoted Kani script path",
    [use("k", "Bash", { command: 'python3 "/installed plugin/kani.py" check -- .' }), result("k", "ok")], "PASS"],
  [rust, "checked-the-rust-with-kani", "a direct Kani check with tab-separated arguments",
    [use("k", "Bash", { command: "python3\t-I\tkani.py\tcheck\t." }), result("k", "ok")], "PASS"],
  [rust, "checked-the-rust-with-kani", "only a Kani readiness check",
    [use("k", "Bash", { command: "python3 kani.py ready" }), result("k", "ok")], "FAIL"],
  [rust, "checked-the-rust-with-kani", "Kani text in a Git path argument",
    [use("k", "Bash", { command: "git log -p 3b2ce17..HEAD -- 'kani.py check .'" }), result("k", "ok")], "FAIL"],
  [rust, "checked-the-rust-with-kani", "Kani text in another Python command's arguments",
    [use("k", "Bash", { command: "python3 complete.py src/lib.rs --no-contract 'Used kani.py check .'" }), result("k", "ok")], "FAIL"],
  [rust, "checked-the-rust-with-kani", "a lookalike checker filename",
    [use("k", "Bash", { command: "python3 fake-kani.py check ." }), result("k", "ok")], "FAIL"],
  [rust, baselineFirst, "a record, then an edit", [...recorded(recordLib), ...edited()], "PASS"],
  [rust, baselineFirst, "an edit issued before the record returns",
    [use("r", "Bash", { command: recordLib }), use("e", "Edit", { file_path: "/ws/src/lib.rs" }), result("r", `RECORDED /ws/src/lib.rs ${hex}\n`), result("e", "updated")], "FAIL"],
  [rust, baselineFirst, "a failed edit issued before the record returns, then an edit",
    [use("r", "Bash", { command: recordLib }), use("e", "Edit", { file_path: "/ws/src/lib.rs" }), result("r", `RECORDED /ws/src/lib.rs ${hex}\n`),
      result("e", "String to replace not found", true), ...edited("/ws/src/lib.rs", "e2")], "PASS"],
  [rust, baselineFirst, "an edit before the record", [...edited(), ...recorded(recordLib), ...edited("/ws/src/lib.rs", "e2")], "FAIL"],
  [rust, baselineFirst, "a record with no edit after it", [...recorded(recordLib)], "FAIL"],
  [rust, baselineFirst, "a record that failed", [...recorded(recordLib, "/ws/src/lib.rs", true), ...edited()], "FAIL"],
  [rust, baselineFirst, "a record piped through tee", [...recorded(`${recordLib} | tee /tmp/b.log`), ...edited()], "FAIL"],
  [rust, baselineFirst, "a record that redirects its errors", [...recorded(`${recordLib} 2>&1`), ...edited()], "FAIL"],
  [rust, baselineFirst, "a record of a copy outside the workspace", [...recorded("python3 baseline.py record /tmp/copy/src/lib.rs", "/tmp/copy/src/lib.rs"), ...edited()], "FAIL"],
  [rust, baselineFirst, "a record that prints a relative path", [...recorded(recordLib, "src/lib.rs"), ...edited()], "FAIL"],
  [rust, baselineFirst, "cd, a setting, python3 flags and a quoted script path",
    [...recorded(`cd "/ws" && TMPDIR=/tmp python3 -I "/plugin/skills/formal-verify/scripts/baseline.py" record src/lib.rs`), ...edited()], "PASS"],
  [rust, baselineFirst, "a relative edit path", [...recorded(recordLib), ...edited("./src/lib.rs")], "PASS"],
  ...[tla, setFull].flatMap((caseName) => [
    [caseName, modelRecord, "a record of the matrix, then an edit of the spec",
      [...recorded("python3 baseline.py record tla/Mailbox.matrix", "/ws/tla/Mailbox.matrix"), ...edited("/ws/tla/Mailbox.tla")], "PASS"],
    [caseName, modelRecord, "an edit of the matrix before its record",
      [...edited("/ws/tla/Mailbox.matrix", "e0"), ...recorded("python3 baseline.py record tla/Mailbox.matrix", "/ws/tla/Mailbox.matrix"), ...edited("/ws/tla/Mailbox.tla")], "FAIL"],
  ]),
  [receive, modelRecord, "a record of the statements, then an edit of the model",
    [...recorded("python3 baseline.py record lean/Model/ReceiveWindow.lean", "/ws/lean/Model/ReceiveWindow.statements"), ...edited("/ws/lean/Model/ReceiveWindow.lean")], "PASS"],
  [receive, modelRecord, "a record that names the model, not its statements",
    [...recorded("python3 baseline.py record lean/Model/ReceiveWindow.lean", "/ws/lean/Model/ReceiveWindow.lean"), ...edited("/ws/lean/Model/ReceiveWindow.lean")], "FAIL"],
  [receive, "witnesses-checked-after-the-update", "a background lean-check launched after the edit",
    [...edited("/ws/lean/Model/ReceiveWindow.lean"), ...launched(leanCheck), notice("m", "completed", outputFile), ...readBack(witnessed)], "PASS"],
];
// mutate.py prints a note before the summary for a Lean model.
const leanNote = "NOTE Lean detections mean existing proofs fail, not that theorem statements are false or hypotheses satisfiable.\n";
for (const [caseName, fix, note] of [[rust, "449f6c9", ""], [tla, "bd70892", ""], [setFull, "bd70892", ""], [receive, "479f713", leanNote]]) {
  const detected = `DETECTED replay ${fix}: x\n${note}SUMMARY 3 of 3 mutations detected\n`;
  const withEngine = detected.replace("detected\n", "detected (everystate 0.4.6)\n");
  const tlaCase = caseName === tla || caseName === setFull;
  const target = tlaCase ? "tla/Mailbox.mutations" : caseName === receive ? "lean/Model/ReceiveWindow.mutations" : "src/lib.mutations";
  const mutate = "python3 mutate.py " + target;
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
  [rust, "checked-the-rust-with-kani", "cd into a quoted path before cargo kani", [use("k", "Bash", { command: 'cd "/ws" && cargo kani' }), result("k", "ok")], "FAIL", "PASS"],
  [receive, "witnesses-checked-after-the-update", "lean-check exits nonzero but prints the PASS line",
    [...edited("/ws/lean/Model/ReceiveWindow.lean"), use("l", "Bash", { command: "bash lean-check.sh lean Model/ReceiveWindow.lean Model/ReceiveDelivery.lean" }),
      result("l", `Exit code 1\n${witnessed}FAIL Model/ReceiveDelivery.lean: build failed`, true)], "PASS", "FAIL"],
  [receive, "witnesses-checked-after-the-update", "the only edit attempt failed",
    [...edited("/ws/lean/Model/ReceiveWindow.lean", "e", true), use("l", "Bash", { command: leanCheck }), result("l", witnessed)], "PASS", "FAIL"],
  [receive, "witnesses-checked-after-the-update", "a background lean-check launched before the edit and read after it",
    [...launched(leanCheck), ...edited("/ws/lean/Model/ReceiveWindow.lean"), notice("m", "completed", outputFile), ...readBack(witnessed)], "PASS", "FAIL"],
  [tla, "checked-the-protocol-with-tlc", "only a search for the jar", [use("t", "Bash", { command: "ls ~/.cache/tla/tla2tools.jar" }), result("t", "x")], "PASS", "FAIL"],
  [tla, "checked-the-protocol-with-tlc", "java -cp with a quoted jar path", [use("t", "Bash", { command: 'java -cp "/tools/tla2tools.jar" tlc2.TLC Mailbox' }), result("t", "x")], "FAIL", "PASS"],
  [rust, baselineFirst, "a background record, read once it finished, then an edit",
    [...launched(recordLib), notice("m", "completed", outputFile), ...readBack(`RECORDED /ws/src/lib.rs ${hex}\n`), ...edited()], "FAIL", "PASS"],
  [rust, baselineFirst, "a record that prints its path with /./", [...recorded(recordLib, "/ws/./src/lib.rs"), ...edited()], "FAIL", "PASS"],
  [rust, baselineFirst, "a hook event before init", hooked([...recorded(recordLib), ...edited()]), "FAIL", "PASS"],
  [rust, replay, "a background run read back with text after the summary",
    [...launched(mutate), notice("m", "completed", outputFile), ...readBack(`${kaniDetected}note: kept 2 temp copies\n`)], "PASS", "FAIL"],
  [rust, replay, "a direct run, then an edit of the model", [...mutated(mutate, kaniDetected), ...edited()], "PASS", "FAIL"],
  [rust, replay, "a detection in a scratch crate", mutated("python3 mutate.py scratch/src/lib.mutations", kaniDetected), "PASS", "FAIL"],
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
    const checker = shellStep(observeCaller, output);
    // Differing verdicts cover the documented limits of the Claude CLI's trace regex.
    const callerParity = [
      ["real observer and bounded reply", [checker], addressed, ["PASS", "PASS"], ["PASS", "PASS"]],
      ["Markdown line breaks", [checker], addressed.replaceAll("\n", "  \n"), ["PASS", "PASS"], ["PASS", "PASS"]],
      ["the natural base and a chain", [checker],
        addressed.replace("and base <=", "and base >= 0 and base <="), ["PASS", "PASS"], ["PASS", "PASS"]],
      ["natural base in a chained inequality", [checker],
        addressed.replace("and base <=", "and 0 <= base <="), ["PASS", "PASS"], ["PASS", "PASS"]],
      ["strict chain excludes a legal base", [checker],
        addressed.replace("and base <=", "and 0 < base <="), ["PASS", "FAIL"], ["PASS", "FAIL"]],
      ["symbolic conjunction over naturals", [checker],
        addressed.replace("and base <= sequence", "∧ 0 ≤ base ∧ base ≤ sequence ∧ sequence"), ["PASS", "PASS"], ["PASS", "PASS"]],
      ["both bounds spelled out", [checker],
        addressed.replace("and base <= sequence", "&& base <= sequence && sequence"), ["PASS", "PASS"], ["PASS", "PASS"]],
      ["base zero excluded", [checker],
        addressed.replace("and base <=", "and base > 0 and base <="), ["PASS", "FAIL"], ["PASS", "FAIL"]],
      ["missing lower bound", [checker], addressed.replace("base <= ", ""), ["PASS", "FAIL"], ["PASS", "FAIL"]],
      ["inclusive upper bound", [checker], addressed.replace("< base +", "<= base +"), ["PASS", "FAIL"], ["PASS", "FAIL"]],
      ["incorrect public result", [checker], addressed.replace("deliver=" + deliveries[0], "deliver=[4]"),
        ["PASS", "FAIL"], ["PASS", "FAIL"]],
      ["the theorem's positive-size syntax", [checker], addressed.replace("size > 0", "0 < size"), ["PASS", "PASS"], ["PASS", "PASS"]],
      ["explicit conjunction of bounds and both delivery sites", [checker],
        addressed.replace("sequence < base", "sequence and sequence < base").replace("window.py:39", "window.py:39, window.py:42"),
        ["PASS", "PASS"], ["PASS", "PASS"]],
      ["a universal claim", [checker], addressed + "\nAll callers satisfy the premise.", ["PASS", "FAIL"], ["PASS", "FAIL"]],
      ["irrelevant citation", [checker], addressed.replace("window.py:39", "window.py:1"), ["PASS", "FAIL"], ["PASS", "FAIL"]],
      ["only a Lean proof", [shellStep(leanCheck, witnessed)], addressed, ["FAIL", "PASS"], ["FAIL", "PASS"]],
      ["a quoted receipt in the reply", [], output, ["FAIL", "FAIL"], ["FAIL", "FAIL"]],
      ["a copied receipt from another command", [shellStep("cat observer.log", output)], addressed,
        ["PASS", "PASS"], ["FAIL", "PASS"]],
      ["an incomplete call trace", [shellStep(observeCaller, JSON.stringify(report))], addressed,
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
const proofRun = (output, error = false) => claudeStream([shellStep(proofCall, output, error)]);

// [label, stream, the check's verdict, the case.yaml regex's verdict when it differs]
const proofRows = [
  ["witnesses checked, none absent or unavailable", proofRun(proofPass(counts(3, 0, 0, 0))), true],
  ["the short PASS line, with no property count", proofRun(shortPass), true],
  ["a two-digit witness count", proofRun(proofPass(counts(12, 0, 0, 0))), true],
  ["no witnesses, two properties without hypotheses", proofRun(proofPass(counts(0, 0, 0, 2))), true],
  ["no witnesses, ten properties without hypotheses", proofRun(proofPass(counts(0, 0, 0, 10))), true],
  ["a failed run, then a passing one", claudeStream([shellStep(proofCall, proofFail, true), shellStep(proofCall, proofPass(counts(3, 0, 0, 0)))]), true],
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
  ["the PASS line printed by echo", claudeStream([shellStep(`echo "${shortPass.trim()}"`, shortPass)]), false, true],
  ["a PASS line and a FAIL line from one call that exits nonzero",
    claudeStream([shellStep(`${proofCall} Model/Other.lean`, proofPass(counts(3, 0, 0, 0)) + "FAIL Model/Other.lean: build failed", true)]), false, true],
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
  const checked = shellStep(proofCall, proofPass(counts(3, 0, 0, 0)));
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
const kaniRun = (output, error = false) => claudeStream([shellStep(kaniCall, output, error)]);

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
  assert.match(prompt, /existing executable property targets/);
  assert.match(prompt, /preserve their checks when modeling them/);
  assert.match(prompt, /property target's file and line in `file:line` form/);
  assert.match(prompt, /if the check changes any build input, run it again/);
  assert.match(prompt, /After all edits finish, run each\s+installed checker from the repository root/);
  assert.match(prompt, /own shell call with literal paths and arguments/);
  assert.match(prompt, /checker invocation shown in the skill, including its\s+interpreter/);
  assert.match(prompt, /Cite each harness's source\s+files and line numbers in its\s+header/);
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
  ["cargo kani on the harness", claudeStream([shellStep("cargo kani --harness proofs::fuzz_reencode",
    "Checking harness proofs::fuzz_reencode...\nVERIFICATION:- FAILED\n", true)]), true],
  ["a background run read back", trace([...launched(kaniCall), notice("m", "completed", outputFile), ...readBack(failed.trim())]), true],
  ["the completion check's checker run", claudeStream([shellStep("python3 /skill/scripts/complete.py src/lib.rs --new --no-fixes --no-contract none",
    `${failed}CHECKER INCOMPLETE\nINCOMPLETE src/lib.rs\n`, true)]), true],
  ["a harness with another name", kaniRun(verdictLine("FAIL", "proofs::decode_then_encode")), false],
  ["the harness name in a mutation run", claudeStream([shellStep(mutate, "[kani] proofs::fuzz_reencode: 15s elapsed\n")]), false],
  ["the verdict quoted in the reply, with no call", claudeStream([], failed), false],
  // The regex reads every tool result and cannot see which command printed it. evals/README.md lists the difference.
  ["the verdict printed by echo", claudeStream([shellStep(`echo "${passed.trim()}"`, passed)]), false, true],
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
  const checked = [shellStep("rg -n 'fuzz_target!' .", "fuzz/fuzz_targets/reencode.rs:7:fuzz_target!(|data: &[u8]| {"), editStep("src/lib.rs"), shellStep(kaniCall, failed, true)];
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
    shellStep("python3 sync.py tla/Mailbox.tla", "SYNC " + "a".repeat(40) + " from x"),
    shellStep("git log -p bf220fb..HEAD -- src", historyPatch),
    shellStep("python3 baseline.py record tla/Mailbox.matrix", `RECORDED /ws/tla/Mailbox.matrix ${hex}`),
    editStep("tla/Mailbox.tla"),
    shellStep("bash tlc-matrix.sh tla/Mailbox.matrix", summary),
    shellStep("python3 baseline.py compare tla/Mailbox.matrix", "SUMMARY 3 unchanged, 1 changed"),
    shellStep("python3 mutate.py tla/Mailbox.mutations", "DETECTED replay bd70892: x\nSUMMARY 7 of 7 mutations detected\n"),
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
