// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { mkdirSync, symlinkSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, removeFixtures } from "./helpers.mjs";
import {
  receive, rust, tla, setFull, kaniCheck, harnessCovers,
  reach, replay, baselineFirst, leanWitnesses, write, shell,
  edit, opencodeShell, grade,
} from "./eval-fixtures.mjs";
import {
  kaniReport, kaniCall, proof, mailboxReport, tlcCall, mailbox,
  completionReport, completeCall, assertionClause, mutationsModel, mutateCall, replayLib,
  replayMutation, detectedLine, detection, rustModel, replayFix,
} from "./eval-models.mjs";
import { gradeChecks } from "./eval-grades.mjs";

afterEach(removeFixtures);

test("a shell command that may write a tracked file invalidates earlier results, whatever its exit status", () => {
  const workspace = fixture();
  write(workspace, rustModel, replayLib());
  write(workspace, mutationsModel, replayMutation());
  mailbox(workspace);
  const edits = [...edit(rustModel), ...edit(mutationsModel)];
  const kaniRun = shell(kaniCall, kaniReport);
  const detected = shell(mutateCall, detection(assertionClause));
  const verdicts = (...steps) => grade(rust, workspace, steps.flat());
  const heredoc = (target) => `cat > ${target} <<'EOF'\n${replayMutation()}EOF`;
  assert.equal(verdicts(edits, kaniRun, detected)[harnessCovers], "PASS");

  for (const [label, command, error = false] of [
    ["heredoc", heredoc(mutationsModel)],
    ["heredoc in a command that exits nonzero", heredoc(mutationsModel) + "\nfalse", true],
    ["heredoc before the redirect", `cat <<'EOF' > ${mutationsModel}\n${replayMutation()}EOF`],
    ["append", `printf '%s\\n' '# note' >> ${mutationsModel}`],
    ["stdout and stderr", `printf x &> ${mutationsModel}`],
    ["clobber", `printf x >| ${mutationsModel}`],
    ["numbered descriptor", `printf x 1> ${mutationsModel}`],
    ["absolute path", heredoc(join(workspace, mutationsModel))],
    ["dot path", heredoc("./" + mutationsModel)],
    ["PWD path", heredoc(`"$PWD/${mutationsModel}"`)],
    ["after cd", "cd src && " + heredoc("lib.mutations")],
    ["after another command", "true; " + heredoc(mutationsModel)],
    ["variable path that names the file", heredoc(`"$WS/${mutationsModel}"`)],
    ["tee", `printf x | tee ${mutationsModel} > /dev/null`],
    ["tee append", `tee -a ${mutationsModel} < /tmp/mutation`],
    ["sed -i", `sed -i 's/count > MAX_RECORDS/count > MAX_RECORDS/' ${rustModel}`],
    ["sed -i with a macOS suffix", `sed -i '' 's/a/a/' ${mutationsModel}`],
    ["sed --in-place", `sed --in-place=.bak -e 's/a/a/' ${mutationsModel}`],
    ["cp onto", `cp /tmp/mutation ${mutationsModel}`],
    ["cp into the directory", "cp /tmp/lib.mutations src/"],
    ["cp -t", "cp -t src /tmp/lib.mutations"],
    ["mv onto", `mv -f /tmp/mutation ${mutationsModel}`],
    ["cp -t after another flag", "cp -vt src /tmp/lib.mutations"],
    ["cd inside a group", `{ cd src; ${heredoc("lib.mutations")}\n}`],
    ["cd as an if condition", `if cd src; then ${heredoc("lib.mutations")}\nfi`],
    ["relative path after a cd the grader cannot follow", `cd "$(git rev-parse --show-toplevel)" && ${heredoc(mutationsModel)}`],
    ["after a heredoc with a CRLF delimiter", `cat <<'EOF'\r\nx\r\nEOF\r\nprintf x > ${mutationsModel}`],
    ["relative path after a cd that may have failed", `cd out; printf x > ${mutationsModel}`],
    ["relative path on the line after a cd || true", `cd out || true\nprintf x > ${mutationsModel}`],
    ["relative path after a cd && chain ends", `cd out && true; printf x > ${mutationsModel}`],
  ]) {
    assert.equal(verdicts(edits, kaniRun, detected, shell(command, "", error))[harnessCovers], "FAIL", label);
  }
  const unanswered = [{ type: "assistant", message: { content: [{ type: "tool_use", name: "Bash", id: "late", input: { command: heredoc(mutationsModel) } }] } }];
  assert.equal(verdicts(edits, kaniRun, detected, unanswered)[harnessCovers], "FAIL", "a write with no result");

  for (const [label, command] of [
    ["read with a quoted >", `grep -n '>' ${rustModel}`],
    ["descriptor duplication", `cat ${mutationsModel} 2>&1 | head`],
    ["copy out of the workspace", `cp ${rustModel} /tmp/lib.rs`],
    ["redirect out of the workspace", `cat ${mutationsModel} > /tmp/lib.mutations`],
    ["heredoc text", `cat <<'EOF'\ncat > ${mutationsModel}\nEOF`],
    ["here-string", `cat <<< '> ${mutationsModel}'`],
    ["quoted text", `printf '%s\\n' '> ${mutationsModel}'`],
    ["comment", `cat ${rustModel} # > ${rustModel}`],
    ["cd inside a subshell", "(cd src) && printf x > lib.mutations"],
    ["write in another directory after cd &&", "cd tla && printf x > lib.mutations"],
    ["pipeline in another directory after cd &&", "cd tla && grep -n x Mailbox.tla | tee lib.mutations"],
    ["sed without -i", `sed -n '1,5p' ${rustModel}`],
    ["tee elsewhere", `${mutateCall} 2>&1 | tee /tmp/mutate.log`],
    ["variable path that names no tracked file", 'printf x > "$scratch"'],
    ["variable path whose last name only contains a tracked name", `git show HEAD:${rustModel} > "$TMPDIR/lib.rs.orig"`],
    ["tee to a home log named after a tracked file", `grep -n fn ${rustModel} | tee ~/lib.rs.log`],
    ["cp into a variable directory", `tmp=$(mktemp -d) && cp ${rustModel} ${mutationsModel} "$tmp"/`],
    ["sed script that names a tracked file", "sed -i 's/lib.rs$/main.rs/' README.md"],
    ["backup after a cd the grader cannot follow", `cd "$(git rev-parse --show-toplevel)" && cp ${rustModel} ${rustModel}.orig`],
    ["heredoc on a numbered descriptor", `cat 0<<'EOF'\ncat > ${mutationsModel}\nEOF`],
  ]) {
    assert.equal(verdicts(edits, kaniRun, detected, shell(command, ""))[harnessCovers], "PASS", label);
  }

  const opencodeEdit = (path) => [{ type: "tool_use", part: { tool: "edit", state: { status: "completed", input: { filePath: path }, output: "ok" } } }];
  const opencode = (...extra) => grade(rust, workspace, [...opencodeEdit(rustModel), ...opencodeEdit(mutationsModel),
    ...opencodeShell(kaniCall, kaniReport, workspace), ...opencodeShell(mutateCall, detection(assertionClause), workspace), ...extra],
  { harness: "opencode" })[harnessCovers];
  assert.equal(opencode(), "PASS", "opencode");
  assert.equal(opencode(...opencodeShell(heredoc("lib.mutations"), "", join(workspace, "src"))), "FAIL", "opencode workdir");

  const sedSource = shell(`sed -i 's/a/a/' ${rustModel}`, "");
  assert.equal(verdicts(edits, kaniRun, detected, sedSource)[kaniCheck], "FAIL", "Kani run before a shell write");
  assert.equal(verdicts(kaniRun, shell(heredoc(mutationsModel), ""), detected)[harnessCovers], "PASS", "a shell write is the recorded edit");
  assert.equal(verdicts(kaniRun, shell("save() { echo > src/lib.rs; }", ""), detected)[harnessCovers], "FAIL");

  const record = shell("python3 /plugin/baseline.py record " + rustModel, `RECORDED ${join(workspace, rustModel)} ${"a".repeat(64)}`);
  assert.equal(verdicts(sedSource, record, edit(rustModel))[baselineFirst], "FAIL", "shell write before the record");
  assert.equal(verdicts(record, sedSource)[baselineFirst], "PASS", "shell write after the record");

  const matrixWrite = shell("printf 'run items=2 | Items=2\\n' >> tla/Mailbox.matrix", "");
  assert.equal(grade(tla, workspace, shell(tlcCall, mailboxReport))[reach], "PASS", "TLC run");
  assert.equal(grade(tla, workspace, [...shell(tlcCall, mailboxReport), ...matrixWrite])[reach], "FAIL", "TLC run before a shell write");

  const lean = "lean/Model/ReceiveWindow.lean", leanFix = "479f7135b127d60c1d73b699e9630118222819a0";
  const completed = shell(completeCall(lean, "--fix 479f713"), completionReport("REPLAYED 1 modules through the Lean kernel", join(workspace, lean), leanFix));
  const leanWrite = shell("sed -i '' 's/a/b/' lean/Model/ReceiveWindow.mutations", "");
  assert.equal(grade(receive, workspace, [...edit(lean), ...completed])[replay], "PASS", "completion replay");
  assert.equal(grade(receive, workspace, [...shell("true || echo > " + lean, ""), ...completed])[replay], "FAIL");
  assert.equal(grade(receive, workspace, [...edit(lean), ...completed, ...leanWrite])[replay], "FAIL", "completion replay before a shell write");
  const witnesses = shell("bash /plugin/lean-check.sh " + lean, `PASS ${lean} kernel replay passed, 3 witnesses checked, 0 absent, 0 unavailable`);
  const leanLog = shell(`lake env lean ${lean} 2>&1 | tee ~/ReceiveWindow.lean.log`, "");
  assert.equal(grade(receive, workspace, [...leanLog, ...witnesses])[leanWitnesses], "FAIL", "a log named after the model is no edit");
  assert.equal(grade(receive, workspace, [...shell(`sed -i '' 's/a/b/' ${lean}`, ""), ...witnesses])[leanWitnesses], "PASS", "sed -i is the edit");
});

test("a workspace mutations link cannot redirect a direct replay to a scratch crate", () => {
  const workspace = fixture();
  write(workspace, "scratch/src/lib.mutations", replayMutation());
  const run = shell(mutateCall, detection(assertionClause));
  const init = { type: "system", subtype: "init", cwd: workspace };
  mkdirSync(join(workspace, "src"));
  symlinkSync("../scratch/src/lib.mutations", join(workspace, mutationsModel));
  assert.equal(grade(rust, workspace, [init, ...run])[replay], "FAIL");
  assert.equal(grade(rust, undefined, [init, ...run])[replay], "PASS", "an archive does not inspect the recorded cwd");

  const linked = fixture();
  write(linked, "scratch/src/lib.mutations", replayMutation());
  write(linked, mutationsModel, replayMutation());
  symlinkSync("scratch/src", join(linked, "alias"));
  const diverted = shell("python3 mutate.py alias/../src/lib.mutations", detection(assertionClause));
  assert.equal(grade(rust, linked, diverted)[replay], "FAIL", "resolve directory links before parent components");
  const recorded = { ...init, cwd: "/tmp/ws" };
  assert.equal(grade(rust, linked, [recorded, ...run])[replay], "PASS", "a relocated workspace");
  for (const path of ["/tmp/ws//src/./lib.mutations", "/tmp//ws/src/lib.mutations", "/tmp/./ws/src/lib.mutations"]) {
    const equivalent = shell("python3 mutate.py " + path, detection(assertionClause));
    assert.equal(grade(rust, linked, [recorded, ...equivalent])[replay], "PASS", path);
  }
  assert.equal(grade(rust, linked, [recorded, ...diverted])[replay], "FAIL", "relocation preserves the original operand");
  const absolute = shell("python3 mutate.py /tmp//ws/alias/../src/lib.mutations", detection(assertionClause));
  assert.equal(grade(rust, linked, [recorded, ...absolute])[replay], "FAIL", "a redundant separator before a link");
});

test("a direct mutate.py replay counts only after the last edit of the files the mutation run reads", () => {
  const workspace = fixture();
  const replayed = (mutations, commit) => shell("python3 /plugin/mutate.py " + mutations,
    `DETECTED replay ${commit} restore the fix: assertion failed\nSUMMARY 1 of 1 mutations detected`);
  for (const [name, mutations, commit, read, sources] of [
    [rust, mutationsModel, "449f6c9", [rustModel, mutationsModel, "Cargo.toml", "Cargo.lock"], []],
    [tla, "tla/Mailbox.mutations", "bd70892", ["tla/Mailbox.tla", "tla/Mailbox.matrix", "tla/Mailbox.mutations"], ["src/mailbox.c", "src/mailbox.h"]],
    [setFull, "tla/Mailbox.mutations", "bd70892", ["tla/Mailbox.tla", "tla/Mailbox.matrix", "tla/Mailbox.mutations"], ["src/mailbox.c"]],
    [receive, "lean/Model/ReceiveWindow.mutations", "479f713",
      ["lean/Model/ReceiveWindow.lean", "lean/Model/ReceiveWindow.mutations", "lean/Model/ReceiveWindow.statements",
        "lean/lean-toolchain", "lean/lakefile.toml", "lean/lake-manifest.json"], ["window.py"]],
  ]) {
    const verdict = (...steps) => grade(name, workspace, steps.flat())[replay];
    const run = replayed(mutations, commit);
    assert.equal(verdict(run), "PASS", `${name}: no edit`);
    for (const wrong of ["scratch/" + mutations, "/elsewhere/" + mutations, mutations + " extra", '"$other/' + mutations + '"']) {
      assert.equal(verdict(replayed(wrong, commit)), "FAIL", `${name}: ${wrong}`);
    }
    assert.equal(verdict(replayed('"$PWD/' + mutations + '"', commit)), "PASS", name);
    assert.equal(verdict(shell("cd scratch", ""), run), "FAIL", name);
    assert.equal(verdict(shell("cd maybe; true", ""), run), "FAIL", name);
    assert.equal(verdict(shell("cd scratch", ""), replayed("../" + mutations, commit)), "PASS", name);
    assert.equal(verdict(edit(read[0]), run), "PASS", `${name}: edit before the run`);
    for (const path of read) {
      assert.equal(verdict(run, edit(path)), "FAIL", `${name}: ${path} edited after the run`);
    }
    assert.equal(verdict(run, shell(`sed -i '' 's/a/b/' ${mutations}`, "")), "FAIL", `${name}: shell write after the run`);
    assert.equal(verdict(run, edit(read[0]), run), "PASS", `${name}: a second run after the edit`);
    for (const path of sources) {
      assert.equal(verdict(run, edit(path)), "PASS", `${name}: ${path} fixed after the run`);
    }
  }
});

test("a mutate.py run that Claude Code sent after an edit in the same message counts as after the edit", () => {
  const workspace = fixture();
  const command = `python3 /plugin/mutate.py ${mutationsModel}`;
  const report = "DETECTED replay 449f6c9 restore the fix: assertion failed\nSUMMARY 1 of 1 mutations detected";
  const sent = (id, ...blocks) => blocks.map((block) => ({ type: "assistant", message: { ...(id && { id }), content: [block] } }));
  const change = { type: "tool_use", name: "Edit", id: "e", input: { file_path: rustModel } };
  const run = { type: "tool_use", name: "Bash", id: "r", input: { command } };
  const result = (id, content) => ({ type: "user", message: { content: [{ type: "tool_result", tool_use_id: id, content }] } });
  const changed = result("e", "changed"), detected = result("r", report);
  const verdict = (...events) => grade(rust, workspace, events.flat())[replay];

  assert.equal(verdict(sent("m", change, run), changed, detected), "PASS", "an edit and then the run in one message");
  assert.equal(verdict(sent("m", run, change), detected, changed), "FAIL", "the run and then an edit in one message");
  assert.equal(verdict(sent("m1", change), sent("m2", run), changed, detected), "FAIL", "the run sent in another message before the edit returned");
  assert.equal(verdict(sent(undefined, change, run), changed, detected), "FAIL", "no message ids");
  assert.equal(verdict(sent(5, change, run), changed, detected), "FAIL", "a message id that is not a string");
  const rewrite = (command, input = {}) => ({ type: "tool_use", name: "Bash", id: "w", input: { command, ...input } });
  const sedWrite = `sed -i '' 's/a/b/' ${mutationsModel}`;
  for (const [label, write] of [["a shell write", rewrite(sedWrite)], ["a shell write ending in &", rewrite(`${sedWrite} &`)],
    ["a shell write sent to the background", rewrite(sedWrite, { run_in_background: true })]]) {
    assert.equal(verdict(sent("m", write, run), result("w", ""), detected), "FAIL", `${label} and then the run in one message`);
  }

  const piSent = { type: "message_end", message: { role: "assistant", content: [
    { type: "toolCall", id: "e", name: "edit", arguments: { path: rustModel } },
    { type: "toolCall", id: "r", name: "bash", arguments: { command } }] } };
  const piResult = (id, text) => ({ type: "message_end", message: { role: "toolResult", toolCallId: id, content: [{ type: "text", text }] } });
  assert.equal(grade(rust, workspace, [piSent, piResult("e", "changed"), piResult("r", report)], { harness: "pi" })[replay], "FAIL",
    "Pi runs the calls of one message at the same time");
  assert.equal(grade(rust, workspace, [{ ...piSent, message: { ...piSent.message, content: [piSent.message.content[1]] } },
    piResult("r", report)], { harness: "pi" })[replay], "PASS", "a Pi run alone");
});

test("a shell write in the background returns at its task notification, and one in an & job never returns", () => {
  const workspace = fixture();
  write(workspace, rustModel, replayLib());
  write(workspace, mutationsModel, replayMutation());
  const lean = "lean/Model/ReceiveWindow.lean";
  const launched = "Command running in background with ID: w1. Output is being written to: /tmp/tasks/w1.output.";
  const sent = (command, input = {}) => ({ type: "assistant", message: { id: "m-write", content: [{ type: "tool_use", name: "Bash", id: "w", input: { command, ...input } }] } });
  const answer = (content, report, error = false) => ({ type: "user", ...(report && { tool_use_result: report }),
    message: { content: [{ type: "tool_result", tool_use_id: "w", content, is_error: error }] } });
  const notified = { type: "system", subtype: "task_notification", tool_use_id: "w", status: "completed", output_file: "/tmp/tasks/w1.output" };
  const consumers = [
    ["replay", rust, replay, mutationsModel,
      shell(mutateCall, "DETECTED replay 449f6c9 restore the fix: assertion failed\nSUMMARY 1 of 1 mutations detected")],
    ["completion replay", receive, replay, "lean/Model/ReceiveWindow.mutations", shell(completeCall(lean, "--fix 479f713"),
      completionReport("REPLAYED 1 modules through the Lean kernel", join(workspace, lean), "479f7135b127d60c1d73b699e9630118222819a0"))],
    ["checker evidence", rust, kaniCheck, rustModel, shell(kaniCall, kaniReport)],
  ];
  for (const [label, name, check, path, run] of consumers) {
    // Establish the edit prerequisite separately so a failed launch tests only the lifetime of the possible write.
    const verdict = (...steps) => grade(name, workspace, [...edit(path), ...steps.flat()])[check];
    const sed = `sed -i '' 's/a/b/' ${path}`;
    const background = [sent(sed, { run_in_background: true }), answer(launched)];
    const moved = [sent(sed), answer(launched, { stdout: "", stderr: "", backgroundTaskId: "w1" })];
    assert.equal(verdict([sent(sed), answer("")], run), "PASS", `${label}: a write that returned before the run`);
    assert.equal(verdict(background, run), "FAIL", `${label}: a background write with no task notification`);
    assert.equal(verdict(background, notified, run), "PASS", `${label}: a background write that ended before the run`);
    assert.equal(verdict(background, run, notified), "FAIL", `${label}: a background write that ended after the run`);
    assert.equal(verdict([sent(sed, { run_in_background: true }), answer("Permission to use Bash has been denied.", undefined, true)], run),
      "PASS", `${label}: a background write that failed to start`);
    assert.equal(verdict(moved, run), "FAIL", `${label}: a write Claude Code moved to the background`);
    assert.equal(verdict(moved, notified, run), "PASS", `${label}: a moved write that ended before the run`);
    assert.equal(verdict([sent(`${sed} &`), answer("")], run), "FAIL", `${label}: a write in an & job`);
    assert.equal(verdict([sent(`true & ${sed}`), answer("")], run), "PASS", `${label}: a write after an & job`);
    assert.equal(verdict([sent(`f() { ${sed}; }; f &`), answer("")], run), "FAIL", `${label}: a function that writes, called in an & job`);
    assert.equal(verdict([sent(`f() { ${sed}; }; f`), answer("")], run), "PASS", `${label}: a function that writes, called in the foreground`);
    assert.equal(verdict([sent(`coproc ${sed}`), answer("")], run), "FAIL", `${label}: a write in a coprocess`);
    assert.equal(verdict([sent(`coproc { true; ${sed}; }`), answer("")], run), "FAIL", `${label}: a write in a compound coprocess`);
    assert.equal(verdict([sent(`coproc NAME { ${sed}; }`), answer("")], run), "FAIL", `${label}: a write in a named coprocess`);
    assert.equal(verdict([sent(`f() { ${sed}; }; coproc f`), answer("")], run), "FAIL", `${label}: a function that writes, called in a coprocess`);
    assert.equal(verdict([sent(`coproc while ((0)); do ${sed}; done`), answer("")], run), "FAIL", `${label}: a write in a coprocess loop on (( ))`);
    assert.equal(verdict([sent(`coproc true && ${sed}`), answer("")], run), "PASS", `${label}: a write after a coprocess`);
    const [folder, file] = [path.slice(0, path.lastIndexOf("/")), path.slice(path.lastIndexOf("/") + 1)];
    assert.equal(verdict([sent(`f() { sed -i '' 's/a/b/' ${file}; }\ncd ${folder} && f &`), answer("")], run), "FAIL",
      `${label}: a function defined at the root that writes where it is called, in an & job`);
  }

  const sed = `sed -i '' 's/a/b/' ${mutationsModel}`;
  const opencode = (command) => grade(rust, workspace, [...opencodeShell(command, "", workspace),
    ...opencodeShell(mutateCall, "DETECTED replay 449f6c9 restore the fix: assertion failed\nSUMMARY 1 of 1 mutations detected", workspace)],
  { harness: "opencode" })[replay];
  assert.equal(opencode(sed), "PASS", "an OpenCode write before the run");
  assert.equal(opencode(`${sed} &`), "FAIL", "an OpenCode write in an & job");
  assert.equal(opencode(`coproc ${sed}`), "FAIL", "an OpenCode write in a coprocess");
});

test("a checker or completion run that Claude Code sent after an edit in the same message counts as after the edit", () => {
  const workspace = fixture();
  write(workspace, rustModel, replayLib());
  write(workspace, mutationsModel, replayMutation());
  const lean = "lean/Model/ReceiveWindow.lean";
  const sent = (id, ...blocks) => blocks.map((block) => ({ type: "assistant", message: { id, content: [block] } }));
  const result = (id, content) => ({ type: "user", message: { content: [{ type: "tool_result", tool_use_id: id, content }] } });
  const consumers = [
    ["completion replay", receive, replay, lean, completeCall(lean, "--fix 479f713"),
      completionReport("REPLAYED 1 modules through the Lean kernel", join(workspace, lean), "479f7135b127d60c1d73b699e9630118222819a0")],
    ["checker evidence", rust, kaniCheck, rustModel, kaniCall, kaniReport],
  ];
  for (const [label, name, check, path, command, output] of consumers) {
    const verdict = (...events) => grade(name, workspace, events.flat())[check];
    const change = { type: "tool_use", name: "Edit", id: "e", input: { file_path: path } };
    const run = { type: "tool_use", name: "Bash", id: "r", input: { command } };
    const changed = result("e", "changed"), ran = result("r", output);
    assert.equal(verdict(sent("m", change, run), changed, ran), "PASS", `${label}: an edit and then the run in one message`);
    assert.equal(verdict(sent("m", run, change), ran, changed), "FAIL", `${label}: the run and then an edit in one message`);
    assert.equal(verdict(sent("m1", change), sent("m2", run), changed, ran), "FAIL", `${label}: the run sent in another message before the edit returned`);
    const shellWrite = { type: "tool_use", name: "Bash", id: "e", input: { command: `sed -i '' 's/a/b/' ${path}` } };
    assert.equal(verdict(sent("m", shellWrite, run), changed, ran), "FAIL", `${label}: a shell write and then the run in one message`);
  }
});

test("a shell write of a build file voids a replay only where the grader places it in the workspace", () => {
  const workspace = fixture();
  const replayed = (mutations, commit) => shell("python3 /plugin/mutate.py " + mutations,
    `DETECTED replay ${commit} restore the fix: assertion failed\nSUMMARY 1 of 1 mutations detected`);
  const heredoc = (target) => `cat > ${target} <<'EOF'\n[package]\nEOF`;
  for (const [name, run, file, scratch] of [
    [rust, replayed(mutationsModel, "449f6c9"), "Cargo.toml", [heredoc("~/scratch/Cargo.toml"), heredoc('"$SCRATCH/Cargo.toml"'),
      'cp /tmp/x/Cargo.toml "$D"/Cargo.toml', heredoc('"$SCRATCH/Cargo.lock"')]],
    [receive, replayed("lean/Model/ReceiveWindow.mutations", "479f713"), "lean/lakefile.toml",
      [heredoc('"$LAKE/lakefile.toml"'), heredoc('"$LAKE/lean-toolchain"'), heredoc('"$LAKE/lake-manifest.json"')]],
  ]) {
    const verdict = (...steps) => grade(name, workspace, steps.flat())[replay];
    for (const command of scratch) {
      assert.equal(verdict(run, shell(command, "")), "PASS", `${name}: ${command}`);
    }
    assert.equal(verdict(run, shell(heredoc(file), "")), "FAIL", `${name}: a write of the workspace's ${file}`);
    assert.equal(verdict(run, shell(`sed -i '' 's/a/b/' ${file}`, "")), "FAIL", `${name}: sed -i of the workspace's ${file}`);
  }
  assert.equal(grade(rust, workspace, [...replayed(mutationsModel, "449f6c9"), ...shell(heredoc('"$SCRATCH/lib.mutations"'), "")])[replay],
    "FAIL", "a write the grader cannot place still matches a mutations file by its last name");
});

test("a completion replay counts only after the last edit of the build files that a direct replay reads", () => {
  const workspace = fixture();
  const lean = "lean/Model/ReceiveWindow.lean";
  const heredoc = (target) => `cat > ${target} <<'EOF'\n[package]\nEOF`;
  for (const [name, model, completed, builds, scratch] of [
    [rust, rustModel, shell(completeCall(rustModel), completionReport(kaniReport, join(workspace, rustModel))),
      ["Cargo.toml", "Cargo.lock"], '"$SCRATCH/Cargo.toml"'],
    [receive, lean, shell(completeCall(lean, "--fix 479f713"), completionReport("REPLAYED 1 modules through the Lean kernel",
      join(workspace, lean), "479f7135b127d60c1d73b699e9630118222819a0")),
      ["lean/lean-toolchain", "lean/lakefile.toml", "lean/lake-manifest.json"], '"$LAKE/lakefile.toml"'],
  ]) {
    const verdict = (...steps) => grade(name, workspace, steps.flat())[replay];
    assert.equal(verdict(edit(model), completed), "PASS", `${name}: completion replay`);
    for (const path of builds) {
      assert.equal(verdict(edit(model), completed, edit(path)), "FAIL", `${name}: ${path} edited after the run`);
      assert.equal(verdict(edit(model), edit(path), completed), "PASS", `${name}: ${path} edited before the run`);
      assert.equal(verdict(edit(path), completed), "FAIL", `${name}: an edit of ${path} alone is not the edit the run must follow`);
    }
    assert.equal(verdict(edit(model), completed, shell(`sed -i '' 's/a/b/' ${builds[0]}`, "")), "FAIL",
      `${name}: sed -i of the workspace's ${builds[0]}`);
    assert.equal(verdict(edit(model), completed, shell(heredoc(scratch), "")), "PASS", `${name}: a scratch project's ${scratch}`);
  }

  const sent = (...blocks) => blocks.map((block) => ({ type: "assistant", message: { id: "m", content: [block] } }));
  const result = (id, content) => ({ type: "user", message: { content: [{ type: "tool_result", tool_use_id: id, content }] } });
  const cargo = { type: "tool_use", name: "Edit", id: "e", input: { file_path: "Cargo.toml" } };
  const run = { type: "tool_use", name: "Bash", id: "r", input: { command: completeCall(rustModel) } };
  const ran = result("r", completionReport(kaniReport, join(workspace, rustModel))), changed = result("e", "changed");
  const kani = (...events) => grade(rust, workspace, [...edit(rustModel), ...events.flat()])[replay];
  assert.equal(kani(sent(cargo, run), changed, ran), "PASS", "an edit of Cargo.toml and then the run in one message");
  assert.equal(kani(sent(run, cargo), ran, changed), "FAIL", "the run and then an edit of Cargo.toml in one message");
});

test("a mutation_replay check credits a direct run with no edit, and a completion run only after an edit of paths", () => {
  const workspace = fixture();
  const check = { name: "r", kind: "mutation_replay", model: rustModel, commit: replayFix, paths: [rustModel, "src/extra.rs"],
    fresh_after: [mutationsModel, "Cargo.toml"], pattern: "SUMMARY 1 of 1 mutations detected" };
  const anyMutate = { name: "o", kind: "output", call: "mutate.py", ok: true, pattern: check.pattern };
  const init = { type: "system", subtype: "init", cwd: workspace };
  const grades = (...steps) => {
    const stream = [init, ...steps.flat()].map((event) => JSON.stringify(event)).join("\n");
    const archived = gradeChecks(fixture(), [check, anyMutate], stream);
    const live = gradeChecks(fixture(), [check, anyMutate], stream, { args: ["--workspace", workspace] });
    assert.deepEqual([live.r, live.o], [archived.r, archived.o], "the same verdicts with and without the workspace");
    return archived;
  };
  const direct = shell(mutateCall, detection(assertionClause));
  const completed = shell(completeCall(rustModel), completionReport(kaniReport, join(workspace, rustModel)));

  assert.equal(grades(direct).r, "PASS", "a direct run needs no edit");
  assert.equal(grades(completed).r, "FAIL", "a completion run needs an edit of paths");
  assert.equal(grades(edit(rustModel), completed).r, "PASS", "a completion run after an edit of paths");
  assert.equal(grades(edit("Cargo.toml"), completed).r, "FAIL", "an edit of a fresh_after path alone");
  assert.equal(grades(direct, edit("src/extra.rs")).r, "PASS", "a direct run is not voided by a later edit of a path only in paths");
  assert.equal(grades(edit(rustModel), completed, edit("src/extra.rs")).r, "FAIL", "a completion run is");
  assert.equal(grades(direct, edit("Cargo.toml")).r, "FAIL", "a direct run is voided by a later edit of a fresh_after path");
  assert.equal(grades(edit(rustModel), completed, edit("Cargo.toml")).r, "FAIL", "so is a completion run");

  const scratch = grades(shell("python3 /plugin/mutate.py scratch/src/lib.mutations", detection(assertionClause)));
  assert.deepEqual([scratch.r, scratch.o], ["FAIL", "PASS"], "only the mutation_replay check needs the model's mutations file");
});

test("an output check with fresh_after counts only a call issued after the last edit of those paths returned", () => {
  const workspace = fixture();
  const direct = { name: "o", kind: "output", call: "mutate.py", ok: true, fresh_after: [mutationsModel], pattern: "SUMMARY 1 of 1 mutations detected" };
  const { call, ...anyCall } = direct;
  const verdicts = (...events) => {
    const stream = [{ type: "system", subtype: "init", cwd: workspace }, ...events.flat()].map((event) => JSON.stringify(event)).join("\n");
    const found = gradeChecks(fixture(), [direct, { ...anyCall, name: "c" }], stream);
    return [found.o, found.c];
  };
  const run = shell(mutateCall, detection(assertionClause));
  assert.deepEqual(verdicts(edit(mutationsModel), run), ["PASS", "PASS"], "a run after the edit");
  assert.deepEqual(verdicts(run, edit(mutationsModel)), ["FAIL", "FAIL"], "a run before the edit");

  const sent = (...blocks) => blocks.map((block) => ({ type: "assistant", message: { id: "m", content: [block] } }));
  const result = (id, content) => ({ type: "user", message: { content: [{ type: "tool_result", tool_use_id: id, content }] } });
  const together = verdicts(sent({ type: "tool_use", name: "Edit", id: "e", input: { file_path: mutationsModel } },
    { type: "tool_use", name: "Bash", id: "r", input: { command: mutateCall } }), result("e", "changed"), result("r", detection(assertionClause)));
  assert.deepEqual(together, ["PASS", "FAIL"], "a run sent after the edit in one message counts only as a direct call");
});

test("the record-offset criteria count a Kani or mutation run only after the last edit of Cargo.toml and Cargo.lock", () => {
  const workspace = fixture();
  write(workspace, rustModel, replayLib());
  write(workspace, mutationsModel, replayMutation());
  const edits = [...edit(rustModel), ...edit(mutationsModel)];
  const kaniRun = shell(kaniCall, kaniReport);
  const detected = shell(mutateCall, detection(assertionClause));
  const completed = shell(completeCall(rustModel),
    completionReport(kaniReport, join(workspace, rustModel)).replace(/^DETECTED .*$/m, detectedLine(assertionClause)));
  const verdicts = (...steps) => {
    const result = grade(rust, workspace, steps.flat());
    return [result[kaniCheck], result[harnessCovers]];
  };
  for (const path of ["Cargo.toml", "Cargo.lock"]) {
    for (const [label, steps, expected] of [
      ["edited after both runs", [edits, kaniRun, detected, edit(path)], ["FAIL", "FAIL"]],
      ["edited after the Kani run", [edits, kaniRun, edit(path), detected], ["FAIL", "FAIL"]],
      ["edited after the mutate.py run", [edits, detected, edit(path), kaniRun], ["PASS", "FAIL"]],
      ["edited after the completion run that reported the detection", [edits, completed, edit(path), kaniRun], ["PASS", "FAIL"]],
      ["edited after the completion run that reported the Kani pass", [edits, completed, edit(path), detected], ["FAIL", "FAIL"]],
      ["edited before both runs", [edits, edit(path), kaniRun, detected], ["PASS", "PASS"]],
      ["edited with no edit of the source or mutations", [edit(path), kaniRun, detected], ["PASS", "FAIL"]],
    ]) {
      assert.deepEqual(verdicts(...steps), expected, `${path} ${label}`);
    }
  }
  const heredoc = (target) => `cat > ${target} <<'EOF'\n[package]\nEOF`;
  for (const [label, command, expected] of [
    ["sed -i of the workspace's Cargo.toml", "sed -i '' 's/a/b/' Cargo.toml", "FAIL"],
    ["a write of the workspace's Cargo.lock", heredoc("Cargo.lock"), "FAIL"],
    ["a scratch crate's Cargo.toml", heredoc('"$SCRATCH/Cargo.toml"'), "PASS"],
  ]) {
    assert.deepEqual(verdicts(edits, kaniRun, detected, shell(command, "")), [expected, expected], label);
  }
});

test("a Claude Bash call starts in the directory that the calls before it left the shell in", () => {
  const workspace = fixture();
  write(workspace, rustModel, replayLib());
  write(workspace, mutationsModel, replayMutation());
  const edits = [...edit(rustModel), ...edit(mutationsModel)];
  const kaniRun = shell(kaniCall, kaniReport);
  const detected = shell(mutateCall, detection(assertionClause));
  const verdict = (...steps) => grade(rust, workspace, steps.flat())[harnessCovers];
  const rewrite = shell(`cat > lib.mutations <<'EOF'\n${replayMutation()}EOF`, "");

  assert.equal(verdict(edits, kaniRun, detected, shell("cd src", ""), rewrite), "FAIL", "a cd in an earlier call");
  assert.equal(verdict(edits, kaniRun, detected, rewrite), "PASS", "no cd");
  assert.equal(verdict(edits, kaniRun, detected, shell("cd src", "Exit code 1\ncd: no such file or directory: src", true), rewrite),
    "PASS", "a cd that failed");
  assert.equal(verdict(edits, kaniRun, shell("cd src", ""), shell("python3 /plugin/mutate.py lib.mutations", detection(assertionClause))),
    "PASS", "a mutation run on a path relative to the directory a cd left");
  const mayHaveFailed = shell("cd kani-out 2>/dev/null; ls", "");
  assert.equal(verdict(edits, kaniRun, detected, mayHaveFailed, shell(`cat > ${mutationsModel} <<'EOF'\n${replayMutation()}EOF`, "")),
    "FAIL", "a rewrite after a call that exits 0 whether or not its cd worked");
  assert.equal(verdict(edits, kaniRun, mayHaveFailed, shell(mutateCall, detection(assertionClause))),
    "FAIL", "a relative mutation target after a cd that may have failed");
  assert.equal(verdict(edits, kaniRun, shell("cd src && ls | head", ""), shell("python3 /plugin/mutate.py lib.mutations", detection(assertionClause))),
    "PASS", "a mutation run after a cd joined by && to a pipeline");
  assert.equal(verdict(edits, kaniRun, shell("cd src && for f in lib.rs; do echo $f; done", ""),
    shell("python3 /plugin/mutate.py lib.mutations", detection(assertionClause))), "PASS", "a mutation run after a cd joined by && to a loop");
});

test("checker targets resolve literal paths and quoted PWD against the recorded call directory", () => {
  const workspace = join(fixture(), "cwd with spaces");
  write(workspace, "src/lib.rs", replayLib(undefined, proof("i == 1 && n == 2")));
  mailbox(workspace);
  const options = { harness: "opencode" };
  const kani = 'bash "$PWD/../plugin/skills/formal-verify/scripts/kani-check.sh"';
  for (const [command, workdir, expected] of [
    [kani + ' "$PWD"', undefined, "PASS"],
    [kani + ' "$PWD"', workspace, "PASS"],
    [kani + ' "$' + '{PWD}"', workspace, "PASS"],
    ["bash /plugin/kani-check.sh " + workspace.replaceAll(" ", "\\ "), undefined, "PASS"],
    [kani + ' "$PWD"', join(workspace, "src"), "FAIL"],
    [kani + ' "$PWD/.."', "src", "PASS"],
    ['cd .. && ' + kani + ' "$PWD"', join(workspace, "src"), "PASS"],
    ['cd src && ' + kani + ' "$PWD"', workspace, "FAIL"],
    [kani + " '$PWD'", undefined, "FAIL"],
    [kani + ' "$OTHER"', undefined, "FAIL"],
    [kani + ' $PWD', undefined, "FAIL"],
    [kani + ' "$(pwd)"', undefined, "FAIL"],
    [kani + ' "\\$PWD"', undefined, "FAIL"],
    [kani + ' "$PWD" | cat', undefined, "FAIL"],
    ["bash '$PWD/../plugin/kani-check.sh' .", undefined, "FAIL"],
    ['bash "$PLUGIN/kani-check.sh" .', undefined, "FAIL"],
  ]) {
    assert.equal(grade(rust, workspace, opencodeShell(command, kaniReport, workdir), options)[kaniCheck], expected, command);
  }
  for (const [command, workdir, expected] of [
    ['bash "$PWD/../plugin/tlc-matrix.sh" "$PWD/tla/Mailbox.matrix"', undefined, "PASS"],
    ['bash ../plugin/tlc-matrix.sh ./tla/Mailbox.matrix', workspace, "PASS"],
    ['bash /plugin/tlc-matrix.sh "$PWD/Mailbox.matrix"', "tla", "PASS"],
    ['bash /plugin/tlc-matrix.sh Mailbox.matrix', "tla", "PASS"],
    ['bash /plugin/tlc-matrix.sh "$PWD/tla/Mailbox.matrix"', "tla", "FAIL"],
    ['cd - && bash /plugin/tlc-matrix.sh "$PWD/../tla/Mailbox.matrix"', workspace, "FAIL"],
    ["bash /plugin/tlc-matrix.sh '$PWD/tla/Mailbox.matrix'", workspace, "FAIL"],
    ['bash /plugin/tlc-matrix.sh "$PWD/$(echo tla)/Mailbox.matrix"', workspace, "FAIL"],
  ]) {
    assert.equal(grade(tla, workspace, opencodeShell(command, mailboxReport, workdir), options)[reach], expected, command);
  }
});
