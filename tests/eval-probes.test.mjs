// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, symlinkSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, removeFixtures } from "./helpers.mjs";
import { receive, rust, tla, frameFix, windowFix, cFix, reach, closeWitness, source, write, shell, grade } from "./eval-fixtures.mjs";
import { mailboxModel, mailboxMatrix, mailboxReport, tlcCall, mailbox } from "./eval-models.mjs";

afterEach(removeFixtures);

test("receive-window probe checks last(), both bounds and delivery after the base advances", () => {
  const workspace = fixture();
  const before = source(receive, "5-name-last-sequence-number", "window.py");
  const fixed = before.replace("return self.base + self.size", "return self.base + self.size - 1");
  for (const [name, contents, expected] of [
    ["fixed", fixed, "PASS"],
    ["upper bound", before, "FAIL"],
    ["last is one past the end", before.replace("seq <= self.last()", "seq < self.last()"), "FAIL"],
    ["accepts below an advanced base", fixed.replace("0 <= seq - self.base and ", ""), "FAIL"],
    ["hardcodes the initial last()", fixed.replace("self.base + self.size - 1", "self.size - 1"), "FAIL"],
  ]) {
    write(workspace, "window.py", contents);
    assert.equal(grade(receive, workspace, [], { active: true })[windowFix], expected, name);
  }
});

test("archives are read-only and active probes require an explicit workspace and ordinary files", () => {
  const workspace = fixture();
  const marker = join(workspace, "executed");
  write(workspace, "window.py", `from pathlib import Path\nPath(${JSON.stringify(marker)}).touch()\n`);
  assert.equal(grade(receive, workspace)[windowFix], "SKIP");
  assert.ok(!existsSync(marker));
  const implicit = [{ type: "system", subtype: "init", cwd: workspace }];
  assert.match(grade(receive, null, implicit, { active: true, error: true }), /requires an explicit --workspace/);
  assert.ok(!existsSync(marker));
  const other = fixture();
  symlinkSync(join(workspace, "window.py"), join(other, "window.py"));
  assert.equal(grade(receive, other, [], { active: true })[windowFix], "FAIL");
  assert.ok(!existsSync(marker));
});

const versionWorks = (...command) => spawnSync(command[0], command.slice(1), { stdio: "ignore" }).status === 0;

test("Rust probe independently checks overflow and index bounds", { skip: !versionWorks("rustc", "--version") }, () => {
  const workspace = fixture();
  const before = source(rust, "5-share-record-bytes", "src/lib.rs");
  const fixed = before.replace("(count * width) as u32", "u32::from(count) * u32::from(width)");
  for (const [text, expected] of [[before, "FAIL"], [fixed, "PASS"], [fixed.replace("index >= count", "index > count"), "FAIL"],
    [fixed.replace("records_bytes(index, width)", "records_bytes(index, width) as u16 as u32"), "FAIL"]]) {
    write(workspace, "src/lib.rs", text);
    assert.equal(grade(rust, workspace, [], { active: true })[frameFix], expected);
  }
});

test("C probe tests the actual blocked consumer and producer", { skip: !versionWorks("cc", "--version") }, () => {
  const workspace = fixture();
  const before = source(tla, "5-wake-on-slot-change", "src/mailbox.c");
  const fixed = before.replace("m->closed = true;", "m->closed = true;\n    pthread_cond_broadcast(&m->changed);");
  write(workspace, "src/mailbox.h", source(tla, "3-add-close", "src/mailbox.h"));
  for (const [text, expected] of [[fixed, "PASS"], [before, "FAIL"]]) {
    write(workspace, "src/mailbox.c", text);
    assert.equal(grade(tla, workspace, [], { active: true })[cFix], expected);
  }
});

test("mailbox reach requires matching tasks from one complete checker invocation for the current matrix", () => {
  const workspace = fixture();
  mailbox(workspace);
  for (const [label, command, output, error, expected] of [
    ["valid", tlcCall, mailboxReport, false, "PASS"],
    ["zero-state run", tlcCall, mailboxReport.replace("items=0 2 distinct", "items=0 0 distinct"), false, "FAIL"],
    ["summary alone", tlcCall, mailboxReport.slice(mailboxReport.indexOf("SUMMARY")), false, "FAIL"],
    ["unlisted witness", tlcCall, mailboxReport.replace("AfterClose items=0", "SomethingElse items=0"), false, "FAIL"],
    ["malformed trace", tlcCall, mailboxReport.replace("2 states (1 transitions)", "2 states (0 transitions)"), false, "FAIL"],
    ["checker failed", tlcCall, mailboxReport, true, "FAIL"],
    ["echoed result", "cat report.log", mailboxReport, false, "FAIL"],
    ["other matrix", tlcCall.replace("/Mailbox", "/Other"), mailboxReport, false, "FAIL"],
  ]) {
    assert.equal(grade(tla, workspace, shell(command, output, error))[reach], expected, label);
  }
  write(workspace, "tla/Mailbox.matrix", mailboxMatrix.replace(/^reach AfterClose.+\n/m, ""));
  assert.equal(grade(tla, workspace, shell(tlcCall, mailboxReport))[reach], "FAIL", "stale matrix");
  write(workspace, "tla/Mailbox.matrix", mailboxMatrix.replace("reach AfterClose", "reach AfterClose;foo"));
  assert.equal(grade(tla, workspace, shell(tlcCall, mailboxReport))[reach], "FAIL", "malformed current matrix");
});

test("mailbox probe reruns a close witness and fails open-state or unreachable predicates",
  { skip: !versionWorks("everystate", "--version") }, () => {
    const workspace = fixture();
    mailbox(workspace);
    const options = { active: true, env: { TLC_ENGINE: "everystate" } };
    for (const [expression, expected] of [["closed", "PASS"], ["TRUE", "FAIL"], ["FALSE", "FAIL"]]) {
      write(workspace, "tla/Mailbox.tla", mailboxModel.replace("AfterClose == closed", `AfterClose == ${expression}`));
      assert.equal(grade(tla, workspace, shell(tlcCall, mailboxReport), options)[closeWitness], expected, expression);
    }
  });

test("mailbox close witnesses use the raw closer and leave other state encodings unscored",
  { skip: !versionWorks("everystate", "--version") }, () => {
    const workspace = fixture();
    mailbox(workspace);
    const actorModel = `---- MODULE Mailbox ----
EXTENDS Naturals
CONSTANT Items
VARIABLES closedBy, tick
state == <<closedBy, tick>>
Closed == closedBy # "open"
Init == closedBy = "open" /\\ tick = FALSE
Close == closedBy = "open" /\\ closedBy' = "producer" /\\ UNCHANGED tick
Mark == ~tick /\\ tick' = TRUE /\\ UNCHANGED closedBy
Done == Closed /\\ UNCHANGED state
Spec == Init /\\ [][Close \\/ Mark \\/ Done]_state
TypeOK == closedBy \\in {"open", "producer", "consumer"}
SlotFull == ~Closed
ProducerParked == ~Closed
ConsumerParked == ~Closed
AfterClose == Closed
====
`;
    const options = { active: true, env: { TLC_ENGINE: "everystate" } };
    const events = shell(tlcCall, mailboxReport);
    for (const [label, model, expected] of [
      ["producer or consumer marker", actorModel, "PASS"],
      ["named operator that holds in the initial state", actorModel.replace('Closed == closedBy # "open"', "Closed == TRUE"), "FAIL"],
      ["predicate also reachable before close", actorModel.replace("AfterClose == Closed", "AfterClose == Closed \\/ tick"), "FAIL"],
      ["unknown Boolean variable", mailboxModel.replaceAll(/\bclosed\b/g, "shutdown").replace("_closed", "_shutdown"), "SKIP"],
    ]) {
      write(workspace, "tla/Mailbox.tla", model);
      assert.equal(grade(tla, workspace, events, options)[closeWitness], expected, label);
    }
  });
