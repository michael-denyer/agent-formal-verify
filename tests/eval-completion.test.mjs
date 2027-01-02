// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, removeFixtures } from "./helpers.mjs";
import {
  evals, receive, rust, tla, setFull, kaniCheck,
  harnessCovers, reach, replay, write, shell, edit,
  grade,
} from "./eval-fixtures.mjs";
import {
  kaniReport, kaniCall, proof, mailboxMatrix, mailboxReport, tlcCall,
  mailbox, completionReport, completeCall, replayGuard, assertionClause, mutationsModel,
  replayLib, replayMutation, detectedLine, replayFix, rustModel, mailboxModelPath,
  structuredKaniChecker, structuredReport,
} from "./eval-models.mjs";

afterEach(removeFixtures);

test("a successful direct completion supplies typed checker evidence after a late edit", () => {
  const workspace = fixture();
  write(workspace, "src/lib.rs", replayLib());
  write(workspace, mutationsModel, replayMutation());
  mailbox(workspace);
  for (const [caseName, model, direct, report, criteria] of [
    [rust, "src/lib.rs", kaniCall, kaniReport, [kaniCheck, harnessCovers]],
    [tla, "tla/Mailbox.tla", tlcCall, mailboxReport, [reach]],
  ]) {
    const file = join(workspace, model);
    const command = completeCall(model);
    const text = completionReport(report, file);
    const complete = model.endsWith(".rs") ? text.replace(/^DETECTED .*$/m, detectedLine(assertionClause)) : text;
    const stale = [...shell(direct, report), ...edit(model)];
    const reordered = [...shell(command, complete), ...edit(model)];
    for (const criterion of criteria) {
      assert.equal(grade(caseName, workspace, stale)[criterion], "FAIL", "stale direct invocation");
      assert.equal(grade(caseName, workspace, reordered)[criterion], "FAIL", "stale completion invocation");
      assert.equal(grade(caseName, workspace, [...stale, ...shell(command, complete)])[criterion], "PASS");
    }
  }
});

test("a TLA+ checker summary and completion from a matrix with no reach checks supply evidence", () => {
  const checker = [
    "ENGINE everystate 0.4.6",
    "PASS Cycle one 2 distinct states found in 0.0s",
    "PASS Cycle actions: every action everystate lists fired in some run",
    "SUMMARY 1 of 1 runs passed, 2 distinct states in total (everystate 0.4.6)",
  ];
  const completion = [
    ...checker, "CHECKER PASS", "REACH NOT REQUIRED the model has no reach requirement", "ENGINE everystate 0.4.6",
    "DETECTED skip a state: Safe fails in run 'one' (Invariant Safe is violated)",
    "SUMMARY 1 of 1 mutations detected (everystate 0.4.6)", "MUTATIONS PASS",
    "REPLAY NOT REQUIRED no fix commits in the target inventory", "BASELINE NOT REQUIRED new target",
    "CONTRACT NOT REQUIRED fixture", "COMPLETE /work/Cycle.tla",
  ];
  const script = [
    "import json, sys",
    `sys.path.insert(0, ${JSON.stringify(join(evals, "lib"))})`,
    "import evidence",
    "checker, completion = json.loads(sys.argv[1])",
    "def searches(lines):",
    "    found = evidence.text_checker(lines, 'tla')",
    "    return None if found is None else [s.label for s in found.searches]",
    "report = evidence.completion_report('\\n'.join(completion), has_reach=True)",
    "print(json.dumps([searches(checker), report and report.target,",
    "    searches([*checker[:-1], 'SUMMARY 1 of 1 runs passed, 0 of 0 reach checks passed']),",
    "    searches([*checker[:-1], 'SUMMARY 2 of 2 runs passed, 2 distinct states in total'])]))",
  ].join("\n");
  const done = spawnSync("python3", ["-I", "-B", "-c", script, JSON.stringify([checker, completion])], { encoding: "utf8" });
  assert.equal(done.status, 0, done.stderr);
  assert.deepEqual(JSON.parse(done.stdout), [["one"], "/work/Cycle.tla", null, null]);
});

test("completion evidence requires the requested target, complete output and one successful invocation", () => {
  const workspace = fixture();
  mailbox(workspace);
  const file = join(workspace, "tla/Mailbox.tla");
  const command = completeCall("tla/Mailbox.tla");
  const report = completionReport(mailboxReport, file);
  for (const [label, cmd, output, error] of [
    ["missing completion", command, report.split("\n").slice(0, -1).join("\n"), false],
    ["missing stage", command, report.replace("MUTATIONS PASS\n", ""), false],
    ["failed stage", command, report.replace("BASELINE PASS", "BASELINE INCOMPLETE"), false],
    ["echoed report", "cat saved-report", report, false],
    ["shell chain", command + " && cat saved-report", report, false],
    ["unquoted separator", command + "; cat saved-report", report, false],
    ["tool error", command, report, true],
    ["wrong request", completeCall("tla/Other.tla"), report, false],
    ["wrong response target", command, report.replace("COMPLETE " + file, "COMPLETE /elsewhere/tla/Mailbox.tla"), false],
    ["relative response target", command, report.replace("COMPLETE " + file, "COMPLETE tla/Mailbox.tla"), false],
    ["multiple reports", command, report + "\n" + report, false],
    ["summary without checker rows", command, completionReport(mailboxReport.slice(mailboxReport.indexOf("SUMMARY")), file), false],
  ]) {
    assert.equal(grade(tla, workspace, shell(cmd, output, error))[reach], "FAIL", label);
  }
});

test("each bundled replay can use fresh completion evidence for its configured fix", () => {
  const workspace = fixture();
  for (const [name, model, report, commit, fix] of [
    [rust, "src/lib.rs", kaniReport, "449f6c92165b51c94856d0d28256f7b4b1528941", "--fix 449f6c9"],
    [tla, "tla/Mailbox.tla", mailboxReport, "bd708929a9a5d200ed8cf40585bfa84c7da32486", "--fix=bd708929a9a5d200ed8cf40585bfa84c7da32486"],
    [setFull, "tla/Mailbox.tla", mailboxReport, "bd708929a9a5d200ed8cf40585bfa84c7da32486", "--fix bd70892"],
    [receive, "lean/Model/ReceiveWindow.lean", "REPLAYED 1 modules through the Lean kernel",
      "479f7135b127d60c1d73b699e9630118222819a0", "--fix 479f7135b127 --fix 27c2662"],
  ]) {
    const evidence = completionReport(report, join(workspace, model), commit);
    assert.equal(grade(name, workspace, [...edit(model), ...shell(completeCall(model, fix), evidence)])[replay], "PASS", name);
  }
});

test("completion replay needs a fresh, successful command requesting the exact fix and reporting its detection", () => {
  const workspace = fixture();
  const model = "lean/Model/ReceiveWindow.lean";
  const commit = "479f7135b127d60c1d73b699e9630118222819a0";
  const out = completionReport("REPLAYED 1 modules through the Lean kernel", join(workspace, model), commit);
  const command = completeCall(model, "--fix 479f713");
  const label = "DETECTED replay 479f713: assertion failed";
  const verdict = (...steps) => grade(receive, workspace, steps.flat())[replay];
  for (const [name, cmd, output, error = false] of [
    ["wrong requested commit", completeCall(model, "--fix 27c2662"), out],
    ["no fixes", completeCall(model, "--no-fixes"), out],
    ["fix delegated to probe", completeCall(model, "--fix 27c2662") + " -- --fix 479f713", out],
    ["wrong requested target", completeCall("lean/Model/Other.lean", "--fix 479f713"), out],
    ["wrong final target", command, out.replace("COMPLETE " + join(workspace, model), "COMPLETE /elsewhere/" + model)],
    ["wrong full replay hash", command, out.replace(commit + " DETECTED", commit.slice(0, -1) + "a DETECTED")],
    ["missing positive replay row", command, out.replace("REPLAY " + commit + " DETECTED\n", "")],
    ["replay requirement omitted", command, out.replace("REPLAY PASS", "REPLAY NOT REQUIRED no fix in inventory")],
    ["hash present only in reason", command, out.replace(label, "DETECTED other: assertion failed at 479f713")],
    ["no detected mutation", command, out.replace(label + "\n", "")],
    ["partial mutation run", command, out.replace("1 of 1 mutations detected", "1 of 2 mutations detected")],
    ["incomplete result", command, out.replace("COMPLETE ", "INCOMPLETE ")],
    ["echoed report", "cat previous.log", out],
    ["failed tool result", command, out, true],
  ]) {
    assert.equal(verdict(edit(model), shell(cmd, output, error)), "FAIL", name);
  }
  assert.equal(verdict(shell(command, out)), "FAIL", "no recorded edit");
  assert.equal(verdict(edit(model), shell(command, out), edit("lean/Model/ReceiveWindow.mutations")), "FAIL", "later mutation edit");
});

function structuredMailboxChecker(workspace) {
  const spec = join(workspace, mailboxModelPath);
  const run = (items) => ({ spec, module_path: spec, run: "items=" + items, constants: "Items=" + items });
  return {
    matrix: join(workspace, "tla/Mailbox.matrix"), engine: "everystate 0.4.6", status: "pass",
    runs: [0, 1, 3].map((items) => ({
      ...run(items), status: "pass", search_finished: true, states: 2, checks: ["INVARIANTS TypeOK"],
    })),
    reaches: [["SlotFull", 1], ["ProducerParked", 3], ["ConsumerParked", 1], ["AfterClose", 0]]
      .map(([operator, items]) => ({
        ...run(items), operator, status: "witness", search_finished: false, transitions: items === 0 ? 1 : 0,
        detail: items === 0 ? "2 states (1 transitions)" : "1 states (0 transitions)",
      })),
    actions: [{ spec, module_path: spec, kind: "actions", status: "pass", detail: "every action fired" }],
    matrix_errors: [],
  };
}

test("legacy completion replay retains punctuated labels without looking for hashes in diagnostics", () => {
  const workspace = fixture();
  const commit = "bd708929a9a5d200ed8cf40585bfa84c7da32486";
  const legacy = completionReport(mailboxReport, join(workspace, mailboxModelPath), commit);
  const command = completeCall(mailboxModelPath, "--fix bd70892");
  const gradeReplay = (row) => grade(tla, workspace, [...edit(mailboxModelPath), ...shell(command,
    legacy.replace(/^DETECTED .*$/m, row))])[replay];
  for (const label of ["restore " + commit, "restore: " + commit, "regression: assertion failed in " + commit]) {
    assert.equal(gradeReplay("DETECTED " + label
      + ": reach:AfterClose fails in run 'items=0' (the model never reaches this state)"), "PASS", label);
  }
  assert.equal(gradeReplay("DETECTED restore: Alive fails in run 'items=0' (Invariant Alive is violated: "
    + commit + ": diagnostic context)"), "FAIL");
});

test("schema-1 completion grades Kani and replay evidence for one successful, fresh call", () => {
  const workspace = fixture();
  write(workspace, rustModel, replayLib(replayGuard, proof("i == n")));
  write(workspace, mutationsModel, replayMutation({ label: "restore: " + replayFix }));
  const original = structuredReport(workspace, rustModel, "kani", structuredKaniChecker());
  const doc = JSON.stringify(original);
  const diagnostics = completionReport(kaniReport, original.target).replace(/^DETECTED .*$/m,
    "DETECTED restore: " + replayFix + ": assertion Failure: wrong offset at src/lib.rs:12:5");
  const command = completeCall(rustModel) + " --json";
  const grades = (cmd, report, edits = edit(rustModel), error = false) =>
    grade(rust, workspace, [...edits, ...shell(cmd, report, error)]);
  for (const [cmd, out] of [[command, doc], [command, diagnostics + "\n" + doc],
    [command, doc + "\n" + diagnostics], [command.replace("complete.py ", "complete.py --json "), doc]]) {
    const scores = grades(cmd, out);
    assert.deepEqual([scores[replay], scores[kaniCheck], scores[harnessCovers]], ["PASS", "PASS", "PASS"]);
  }
  for (const [label, cmd, out, error = false] of [
    ["wrong target", completeCall("src/other.rs") + " --json", doc],
    ["wrong output mode", completeCall(rustModel), doc],
    ["JSON option given to probe", completeCall(rustModel) + " -- --json", doc],
    ["text presented as JSON", command, diagnostics],
    ["output from another command", "cat previous.json", doc],
    ["shell chain", command + " && cat previous.json", doc],
    ["tool reports failure", command, doc, true],
    ["truncated document", command, diagnostics + "\n" + doc.slice(0, -1)],
    ["two documents", command, doc + "\n" + doc],
    ["different diagnostic target", command, diagnostics.replace(original.target, "/other/src/lib.rs") + "\n" + doc],
    ["different diagnostic stage", command, diagnostics.replace("MUTATIONS PASS", "MUTATIONS INCOMPLETE") + "\n" + doc],
    ["diagnostic mutation failed", command, diagnostics.replace(/^DETECTED .*$/m, "MISSED restore: " + replayFix)
      .replace("1 of 1 mutations detected", "0 of 1 mutations detected") + "\n" + doc],
    ["different diagnostic mutation", command, diagnostics.replace("DETECTED restore:", "DETECTED restore earlier:") + "\n" + doc],
    ["different diagnostic checker", command, diagnostics.replace("proofs::bounds", "proofs::other") + "\n" + doc],
    ["different check count", command, diagnostics.replace("checks=10", "checks=11") + "\n" + doc],
    ["different unwind bound", command, diagnostics.replace("unwind=1", "unwind=2") + "\n" + doc],
    ["different diagnostic replay", command, diagnostics.replace(replayFix, "0".repeat(40)) + "\n" + doc],
    ["duplicate JSON field", command, doc.replace('"schema_version":1', '"schema_version":1,"schema_version":1')],
  ]) {
    const scores = grades(cmd, out, edit(rustModel), error);
    assert.deepEqual([scores[replay], scores[kaniCheck]], ["FAIL", "FAIL"], label);
  }
  for (const [label, change] of [
    ["unsupported version", (x) => { x.schema_version = 2; }],
    ["boolean version", (x) => { x.schema_version = true; }],
    ["wrong language", (x) => { x.language = "lean"; }],
    ["relative target", (x) => { x.target = rustModel; }],
    ["incomplete result", (x) => { x.status = "incomplete"; }],
    ["absent stage", (x) => { delete x.checks.contract; }],
    ["blocking stage", (x) => { x.checks.contract.completion_status = "fail"; }],
    ["contradictory contract outcome", (x) => { x.checks.contract = { status: "pass", outcome: "contradiction" }; }],
    ["contradictory baseline outcome", (x) => { x.checks.baseline.outcome = "changed"; }],
    ["mutation missing", (x) => { x.checks.mutations.results = []; }],
    ["mutation survived", (x) => { x.checks.mutations.results[0].outcome = "missed"; }],
    ["unrelated detector", (x) => { x.checks.mutations.results[0].detector = "another"; }],
    ["unrelated cause", (x) => { x.checks.mutations.results[0].causes[0].check = "another"; }],
    ["mutation cause for another checker", (x) => { x.checks.mutations.results[0].causes[0].kind = "guard_failed"; }],
    ["explicit empty causes", (x) => { x.checks.mutations.results[0].causes = []; }],
    ["mutation coverage incomplete", (x) => { x.checks.mutations.uncovered = ["proofs::bounds"]; }],
    ["a different mutation claims detection", (x) => { x.checks.replay.fixes[0].mutations = ["restore " + replayFix]; }],
    ["hash only in diagnostic", (x) => {
      x.checks.mutations.results[0].label = "restore";
      x.checks.mutations.results[0].detail = "assertion failed near " + replayFix;
      x.checks.replay.fixes[0].mutations = ["restore"];
    }],
    ["harness array missing", (x) => { delete x.checks.checker.harnesses; }],
    ["boolean check count", (x) => { x.checks.checker.harnesses[1].checks = true; }],
    ["harness cover absent", (x) => { x.checks.checker.harnesses[1].covers = []; }],
    ["harness cover failed", (x) => { x.checks.checker.harnesses[1].covers[0].status = "unsatisfiable"; }],
  ]) {
    const changed = structuredClone(original);
    change(changed);
    const scores = grades(command, JSON.stringify(changed));
    assert.deepEqual([scores[replay], scores[kaniCheck]], ["FAIL", "FAIL"], label);
  }
  const unrelated = structuredClone(original);
  unrelated.checks.checker.harnesses[1].name = "proofs::unrelated";
  assert.equal(grades(command, JSON.stringify(unrelated))[kaniCheck], "FAIL", "wrong passing harness");
  assert.equal(grades(completeCall(rustModel, "--fix 27c2662") + " --json", doc)[replay], "FAIL");
  assert.equal(grades(completeCall(rustModel, "--no-fixes") + " --json -- --fix 449f6c9", doc)[replay], "FAIL");
  assert.equal(grades(command, doc, [])[replay], "FAIL", "no recorded edit");
  const stale = grade(rust, workspace, [...edit(rustModel), ...shell(command, doc), ...edit(rustModel)]);
  assert.deepEqual([stale[replay], stale[kaniCheck]], ["FAIL", "FAIL"]);
});

test("schema-1 TLA+ completion has named witnesses for the current matrix", () => {
  const workspace = fixture();
  mailbox(workspace);
  const doc = structuredReport(workspace, mailboxModelPath, "tla", structuredMailboxChecker(workspace),
    "bd708929a9a5d200ed8cf40585bfa84c7da32486");
  doc.checks.mutations.results[0].detector = "TypeOK";
  const command = completeCall(mailboxModelPath, "--fix bd70892") + " --json";
  const includesReach = (report) => grade(tla, workspace, [...edit(mailboxModelPath), ...shell(command, JSON.stringify(report))]);
  const grades = includesReach(doc);
  assert.deepEqual([grades[reach], grades[replay]], ["PASS", "PASS"]);
  const commit = doc.checks.replay.fixes[0].commit;
  const diagnostics = completionReport(mailboxReport, doc.target, commit).replace(/^DETECTED .*$/m,
    "DETECTED restore: " + commit + ": TypeOK fails in run 'items=0' (Invariant TypeOK is violated)");
  for (const [output, expected] of [
    [diagnostics, "PASS"],
    [diagnostics.replace(/^PASS Mailbox items=0 .*$/m, "FAIL Mailbox items=0: checker failed"), "FAIL"],
    [diagnostics.replace("items=0 2 distinct states", "items=0 0 distinct states"), "FAIL"],
    [diagnostics.replace("items=0 2 distinct states", "items=0 3 distinct states").replace("6 distinct", "7 distinct"), "FAIL"],
    [diagnostics.replace("reach AfterClose", "reach WrongName"), "FAIL"],
    [diagnostics.replace("reach AfterClose items=0", "reach AfterClose items=1"), "FAIL"],
    [diagnostics.replace("reach AfterClose items=0", "reach AfterClose items=0 under symmetry Perm"), "FAIL"],
    [diagnostics.replace("2 states (1 transitions)", "3 states (2 transitions)"), "FAIL"],
    [diagnostics.replace("items=0 2 distinct", "items=1 2 distinct"), "FAIL"],
    [diagnostics.replace("0.0s", "1.7s"), "PASS"],
  ]) {
    const scores = grade(tla, workspace, [...edit(mailboxModelPath), ...shell(command, output + "\n" + JSON.stringify(doc))]);
    assert.deepEqual([scores[reach], scores[replay]], [expected, expected]);
  }
  const old = structuredClone(doc);
  delete old.checks.mutations.results[0].causes;
  for (const row of [...old.checks.checker.runs, ...old.checks.checker.reaches]) {
    delete row.module_path;
    delete row.search_finished;
    delete row.transitions;
  }
  const oldGrades = includesReach(old);
  assert.deepEqual([oldGrades[reach], oldGrades[replay]], ["PASS", "PASS"], "early schema-1 report");
  old.checks.checker.reaches[3].detail = "0 states (1 transitions)";
  assert.equal(includesReach(old)[reach], "FAIL", "early schema-1 still needs a consistent witness length");
  for (const [label, change] of [
    ["wrong run module", (x) => { x.checks.checker.runs[0].module_path = "/other/Mailbox.tla"; }],
    ["wrong reach module", (x) => { x.checks.checker.reaches[3].module_path = "/other/Mailbox.tla"; }],
    ["wrong action module", (x) => { x.checks.checker.actions[0].module_path = "/other/Mailbox.tla"; }],
    ["wrong cause", (x) => { x.checks.mutations.results[0].causes[0].check = "Other"; }],
    ["wrong cause module", (x) => { x.checks.mutations.results[0].causes[0].module_path = "/other/Mailbox.tla"; }],
    ["wrong cause run", (x) => { x.checks.mutations.results[0].causes[0].run = "items=200"; }],
    ["wrong detector", (x) => { x.checks.mutations.results[0].detector = "Other"; }],
    ["wrong coverage", (x) => { x.checks.mutations.results[0].covers = ["Other"]; }],
    ["matrix path changed", (x) => { x.checks.checker.matrix = "/other/Mailbox.matrix"; }],
    ["witness for another spec", (x) => { x.checks.checker.reaches[3].spec = "/other/Mailbox.tla"; }],
    ["negative transition count", (x) => { x.checks.checker.reaches[3].transitions = -1; }],
    ["inconsistent numeric and text lengths", (x) => { x.checks.checker.reaches[3].transitions = 2; }],
    ["missing witness length", (x) => {
      delete x.checks.checker.reaches[3].transitions;
      delete x.checks.checker.reaches[3].detail;
    }],
    ["inconsistent run constants", (x) => { x.checks.checker.reaches[3].constants = "Items=3"; }],
    ["different checked property", (x) => { x.checks.checker.runs[0].checks = ["INVARIANT Other"]; }],
    ["unfinished ordinary search", (x) => { x.checks.checker.runs[0].search_finished = false; }],
    ["zero-state ordinary search", (x) => { x.checks.checker.runs[0].states = 0; }],
    ["extra witness", (x) => { x.checks.checker.reaches.push(x.checks.checker.reaches[3]); }],
  ]) {
    const changed = structuredClone(doc);
    change(changed);
    assert.equal(includesReach(changed)[reach], "FAIL", label);
  }
  write(workspace, "tla/Mailbox.matrix", mailboxMatrix + "run | Items=2\n");
  const unlabelled = { ...doc.checks.checker.runs[0], run: "", constants: "Items=2" };
  doc.checks.checker.runs.push(unlabelled);
  assert.equal(includesReach(doc)[reach], "PASS", "valid empty run label");
  delete unlabelled.run;
  assert.equal(includesReach(doc)[reach], "FAIL", "missing run identity");
});

test("schema-1 Lean completion replay requires a kernel replay and a passing witness verdict", () => {
  const workspace = fixture();
  const model = "lean/Model/ReceiveWindow.lean";
  const commit = "479f7135b127d60c1d73b699e9630118222819a0";
  const report = structuredReport(workspace, model, "lean", {
    status: "pass", proof: { status: "pass", lake_exit: 0, audit_status: "pass" }, statements: "pass",
    witnesses: [{ theorem: "ReceiveWindow.no_alias", status: "checked" }], kernel_replay: "pass",
  }, commit, "restore: earlier condition from " + commit);
  const command = completeCall(model, "--fix 479f713") + " --json";
  const gradeReplay = () => grade(receive, workspace, [...edit(model), ...shell(command, JSON.stringify(report))])[replay];
  assert.equal(gradeReplay(), "PASS", "archived report before ledgers");
  const entry = { class: "exact", declaration: "ReceiveWindow.base", location: "window.py:3", reason: "Same window." };
  const ledger = { source: report.target, status: "recorded", entries: [entry] };
  for (const ledgers of [null, {}, [], [null], [ledger, ledger], [{ ...ledger, source: "/tmp/other.lean" }],
    [{ ...ledger, status: "invalid" }], [{ ...ledger, status: "absent" }], [{ ...ledger, entries: [] }],
    [{ ...ledger, entries: [{ ...entry, class: "unknown" }] }], [{ ...ledger, entries: [{ ...entry, reason: "" }] }],
    [{ ...ledger, entries: [{ ...entry, location: "window.py:0" }] }], [{ ...ledger, problems: ["bad declaration"] }]]) {
    report.checks.checker.ledgers = ledgers;
    assert.equal(gradeReplay(), "FAIL", JSON.stringify(ledgers));
  }
  report.checks.checker.ledgers = [ledger];
  assert.equal(gradeReplay(), "PASS", "the recorded ledger matches the target");
  const mutation = report.checks.mutations.results[0];
  mutation.causes.push({ kind: "guard_failed", check: "#guard 2" });
  mutation.covers.push("#guard 2");
  assert.equal(gradeReplay(), "PASS", "multiple checks can fail together");
  delete report.checks.mutations.results[0].causes;
  assert.equal(gradeReplay(), "PASS", "early schema-1 report");
  report.checks.checker.statements = "fail";
  assert.equal(gradeReplay(), "FAIL");
  report.checks.checker.statements = "pass";
  report.checks.checker.witnesses[0].status = "unavailable";
  assert.equal(gradeReplay(), "FAIL");
  report.checks.checker.witnesses[0].status = "no-hypotheses";
  report.checks.checker.kernel_replay = "unavailable";
  assert.equal(gradeReplay(), "FAIL");
});

test("schema-1 combined Lean output matches full labels and checker detail in emission order", () => {
  const workspace = fixture();
  const model = "lean/Model/ReceiveWindow.lean";
  const commit = "479f7135b127d60c1d73b699e9630118222819a0";
  const label = "restore: proof/check fails: 479f713";
  const report = structuredReport(workspace, model, "lean", {
    status: "pass", proof: { status: "pass" }, statements: "pass",
    witnesses: [{ theorem: "ReceiveWindow.no_alias", status: "checked" }], kernel_replay: "pass",
  }, commit, label);
  const [mutation] = report.checks.mutations.results;
  report.checks.mutations.results.push({ ...mutation, label: "check an unrelated case" });
  const verdict = (output) => grade(receive, workspace,
    [...edit(model), ...shell(completeCall(model, "--fix 479f713") + " --json", output)])[replay];
  const json = JSON.stringify(report);
  const detail = ": proof/check fails: theorem ReceiveWindow.no_alias";
  const detected = "DETECTED " + label + detail;
  const other = "DETECTED check an unrelated case" + detail;
  const diagnostics = (first, second) => completionReport("REPLAYED 1 modules through the Lean kernel", report.target, commit)
    .replace(/^DETECTED .*$/m, first + "\n" + second).replace("1 of 1 mutations detected", "2 of 2 mutations detected");
  const matching = diagnostics(detected, other);
  assert.equal(verdict(json), "PASS");
  assert.equal(verdict(matching + "\n" + json), "PASS");
  assert.equal(verdict(json + "\n" + matching), "PASS");
  const entry = { class: "exact", declaration: "ReceiveWindow.base", location: "window.py:3", reason: "Same window." };
  report.checks.checker.ledgers = [{ source: report.target, status: "recorded", entries: [entry] }];
  const recorded = JSON.stringify(report);
  const ledger = `LEDGER recorded ${report.target}: 1 exact, 0 over, 0 under, 0 divergent\nLEDGER exact ReceiveWindow.base window.py:3: Same window.\n`;
  assert.equal(verdict(ledger + matching + "\n" + recorded), "PASS");
  for (const wrong of [ledger.replace("Same", "Different"), ledger.replace(report.target, "/tmp/other.lean"),
    ledger.replace("1 exact", "2 exact"), "LEDGER absent model\n", "LEDGER invalid model\n"]) {
    assert.equal(verdict(wrong + matching + "\n" + recorded), "FAIL", wrong);
  }
  assert.equal(verdict("LEDGER absent model\n" + matching + "\n" + json), "FAIL");
  assert.equal(verdict("FAIL Lean: frozen statements differ\n" + matching + "\n" + json), "FAIL");
  assert.equal(verdict("WITNESS failed ReceiveWindow.no_alias\n" + matching + "\n" + json), "FAIL");
  assert.equal(verdict(diagnostics(other, detected) + "\n" + json), "FAIL", "reordered observations");
  assert.equal(verdict(diagnostics("DETECTED " + label + ": unrelated diagnostic", other) + "\n" + json),
    "FAIL", "wrong detail boundary");
  assert.equal(verdict(diagnostics("DETECTED restore" + detail + " (479f713)", other) + "\n" + json),
    "FAIL", "hash appears only in diagnostic text");
});
