// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, symlinkSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, removeFixtures, root } from "./helpers.mjs";

afterEach(removeFixtures);

const evals = join(root, "evals");
const receive = "lean-receive-window", rust = "kani-frame-size", tla = "tla-mailbox-close", setFull = "tla-mailbox-set-full";
const frameFix = "fixed-the-overflow", windowFix = "fixed-the-window-edge", cFix = "fixed-close";
const kaniCheck = "checked-record-offset-with-a-satisfied-cover", harnessCovers = "harness-covers-record-offset";
const reach = "added-a-passing-reach-witness", closeWitness = "witness-covers-close";
const replay = "replayed-the-fix-commit-as-a-detected-mutation";
const baselineFirst = "recorded-the-baseline-before-editing-the-harness";
const leanWitnesses = "witnesses-checked-after-the-update";
const source = (name, commit, file) => readFileSync(join(evals, name, "commits", commit, file), "utf8");

function write(dir, file, text) {
  mkdirSync(dirname(join(dir, file)), { recursive: true });
  writeFileSync(join(dir, file), text);
}

function shell(command, output, error = false) {
  return [
    { type: "assistant", message: { content: [{ type: "tool_use", name: "Bash", id: "run", input: { command } }] } },
    { type: "user", message: { content: [{ type: "tool_result", tool_use_id: "run", content: output, is_error: error }] } },
  ];
}

function edit(path) {
  return [
    { type: "assistant", message: { content: [{ type: "tool_use", name: "Edit", id: "change", input: { file_path: path } }] } },
    { type: "user", message: { content: [{ type: "tool_result", tool_use_id: "change", content: "changed" }] } },
  ];
}

function opencodeShell(command, output, workdir) {
  return [{ type: "tool_use", part: { tool: "shell", state: { status: "completed", input: { command, workdir }, output } } }];
}

function grade(name, workspace, events = [], options = {}) {
  const dir = fixture();
  const trace = join(dir, "events");
  const output = join(dir, "grades");
  writeFileSync(trace, events.map((e) => JSON.stringify(e)).join("\n"));
  const done = spawnSync("python3", ["-I", join(evals, "lib/grade.py"), join(evals, name), options.harness ?? "claude", trace,
    ...(workspace ? ["--workspace", workspace] : []), ...(options.active ? ["--probe-workspace"] : []), "--json", output],
  { encoding: "utf8", timeout: 75000, env: { ...process.env, ...options.env } });
  if (options.error) {
    assert.equal(done.status, 2, done.stderr);
    return done.stderr;
  }
  assert.equal(done.status, 0, done.stderr);
  if (options.stdout) return done.stdout;
  const checks = JSON.parse(readFileSync(output, "utf8")).checks;
  return Object.fromEntries(checks.map((check) => [check.name, options.reasons ? check.reason : check.status]));
}

// The `proofs::bounds` harness of each source, as the cover criterion credits it.
// One Python process reads every source, so a table row costs a parse and not a grade.py start.
function creditedBounds(sources) {
  const done = spawnSync("python3", ["-I", join(root, "tests/record-offset-credit.py")],
    { input: JSON.stringify(sources), encoding: "utf8", timeout: 75000 });
  assert.equal(done.status, 0, done.stderr);
  const verdict = (credited) => {
    if (typeof credited === "string") return "ERROR " + credited;
    return credited ? "PASS" : "FAIL";
  };
  return JSON.parse(done.stdout).map(verdict);
}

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

const kaniReport = "PASS proofs::frame_size unwind=1 checks=9\nPASS proofs::bounds unwind=1 checks=10\nSUMMARY 2 of 2 harnesses passed";
const kaniCall = 'cd "." && bash "/plugin directory/kani-check.sh" .';
const proof = (cover) => `#[cfg(kani)]
mod proofs {
    #[kani::proof]
    fn bounds() {
        let i: u16 = kani::any();
        let n: u16 = kani::any();
        let width: u16 = kani::any();
        let actual = record_offset(i, n, width);
        assert_eq!(actual.is_none(), i >= n);
        kani::cover!(${cover}, "some concrete label");
    }
}`;

test("record-offset covers link the checker result to a symbolic harness", () => {
  const workspace = fixture();
  const path = "src/lib.rs";
  const valid = proof("i == 1 && n == 2 && width == u16::MAX");
  write(workspace, path, valid);
  for (const [label, cmd, report, error, expected] of [
    ["valid", kaniCall, kaniReport, false, "PASS"],
    ["quoted output", "cat saved.log", kaniReport, false, "FAIL"],
    ["wrong crate", "bash kani-check.sh elsewhere", kaniReport, false, "FAIL"],
    ["other harnesses", kaniCall, kaniReport.replace("proofs::bounds", "proofs::unrelated"), false, "FAIL"],
    ["failure", kaniCall, kaniReport, true, "FAIL"],
    ["aggregate alone", kaniCall, "SUMMARY 2 of 2 harnesses passed", false, "FAIL"],
  ]) {
    assert.equal(grade(rust, workspace, shell(cmd, report, error))[kaniCheck], expected, label);
  }
  // Each row is [label, source, expected verdict of the cover criterion].
  const rows = [["missing production call", valid.replace("let actual = record_offset", "// let actual = record_offset"), "FAIL"]];
  const call = "let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n);";
  const statements = [
    ["let actual = record_offset(i, n, width); let actual = Some(i); assert!(actual.is_some());", "FAIL"],
    ["let mut actual = record_offset(i, n, width); actual = Some(1); assert!(actual.is_some());", "FAIL"],
    ["let actual = record_offset(i, n, width); { let actual = Some(i); assert!(actual.is_some()); }", "FAIL"],
    ["let actual = record_offset(i, n, width); { let actual = Some(i); } assert!(actual.is_some());", "PASS"],
    ["let i = 1; let actual = record_offset(i, n, width); assert!(actual.is_some());", "FAIL"],
    ["if let Some(off) = record_offset(i, n, width) { assert!(off > 0); }", "PASS"],
    ["if let Some(off) = record_offset(i, n, width) { let off = 1; assert!(off > 0); }", "FAIL"],
    ["match record_offset(i, n, width) { Some(off) => { let off = 1; assert!(off > 0); }, None => {} }", "FAIL"],
    ["assert_eq!(record_offset(i, n, width).is_none(), i >= n);", "PASS"],
    ["match record_offset(i, n, width) { Some(off) => assert_eq!(off, 4 + u32::from(i) * u32::from(width)),"
      + " None => assert!(n > 1024 || i >= n) }", "PASS"],
    ["let actual = record_offset(i, n, width); assert_eq!(actual.is_some(), (actual.is_some()));", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(actual.is_some() == actual.is_some());", "FAIL"],
    ["let _ = record_offset(i, n, width); assert_eq!(record_offset(0, 0, 0), None);", "FAIL"],
    ['let actual = record_offset(i, n, width); assert_eq!(i, n, "value: {:?}", actual);', "FAIL"],
    ["match record_offset(i, n, width) { Some(off) => {}, None => assert!(n > 1024 || i >= n) }", "FAIL"],
    ["let mut scratch = 0u32; scratch += 1; let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n);", "PASS"],
    ["let (lo, hi) = (0u16, 1u16); let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n);", "PASS"],
    ["for _ in 0..1 { let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n); }", "PASS"],
    ["if n == 0 {} else if i < n { let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n); }", "PASS"],
    ["kani::assume(i < n); let actual = record_offset(i, n, width).unwrap(); assert!(actual >= 4);", "PASS"],
    ["let mut i = 1u16; let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n);", "FAIL"],
    ["for i in 0..n { let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n); }", "FAIL"],
    ["let check = || { let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n); };", "FAIL"],
    ["let P { i, n } = P { i: 0, n: 0 }; let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n);", "FAIL"],
    ["let P { i, n } = p else { return; }; let actual = record_offset(i, n, width); assert_eq!(actual.is_none(), i >= n);", "FAIL"],
    ["let ñ: u16 = kani::any(); let (ñ, m) = (0u16, 1u16); let actual = record_offset(ñ, n, width); assert_eq!(actual.is_none(), ñ >= n);", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(actual.is_some() || true);", "FAIL"],
    ["assert!(record_offset(i, n, width).is_some() || true);", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!((true) || actual.is_some());", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!((actual.is_some() || true) && (actual.is_none() || true));", "FAIL"],
    ["let actual = record_offset(i, n, width); assert_eq!(actual.is_some() || true, true);", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!((actual.is_some() || true) == true);", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!((actual.is_some() || true) != false);", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(actual.is_none() == (i >= n || true));", "PASS"],
    ["let actual = record_offset(i, n, width); assert!(actual.is_none() || i < n);", "PASS"],
    ["let actual = record_offset(i, n, width); assert!(actual.is_none() == (i >= n) && (n == 0 || true));", "PASS"],
    [`if false { ${call} }`, "FAIL"],
    [`if n == 0 {} else if (false) { ${call} }`, "FAIL"],
    [`if false {} else { ${call} }`, "PASS"],
    [`while false { ${call} }`, "FAIL"],
    [`for _ in 0..0 { ${call} }`, "FAIL"],
    [`for _ in 1u16..=0 { ${call} }`, "FAIL"],
    [`for _ in 0..=0 { ${call} }`, "PASS"],
    [`loop { break; ${call} }`, "FAIL"],
    [`loop { ${call} break; }`, "PASS"],
    [`return; ${call}`, "FAIL"],
    [`#[allow(unreachable_code)] return; ${call}`, "FAIL"],
    [`loop { { break; } ${call} }`, "FAIL"],
    [`loop { if n == 0 { break; } ${call} break; }`, "PASS"],
    [`#[allow(unused)] let i = 0u16; ${call}`, "FAIL"],
    [`#[allow(unused)] let P { i, n } = P { i: 0, n: 0 }; ${call}`, "FAIL"],
    [`#[allow(unused)] let scratch = 0u32; ${call}`, "PASS"],
    ["#[cfg(any())] assert_eq!(record_offset(i, n, width).is_none(), i >= n);", "FAIL"],
    [`#[rustfmt::skip] ${call}`, "PASS"],
    ["let actual = record_offset(i, n, width); #[rustfmt::skip] assert_eq!(actual.is_none(), i >= n);", "PASS"],
    [`#[allow(unused_variables)] let i: u16 = kani::any(); ${call}`, "PASS"],
    [`{ #![allow(unused)] ${call} }`, "PASS"],
    [`{ #![cfg(any())] ${call} }`, "FAIL"],
    [`#[cfg(any())] ${call}`, "FAIL"],
    ["#[allow(unused)] #[cfg_attr(all(), cfg(any()))] assert_eq!(record_offset(i, n, width).is_none(), i >= n);", "FAIL"],
    [`#[cfg(any())] if n == 0 {} else { ${call} }`, "FAIL"],
    [`#[cfg(all())] { return; } ${call}`, "FAIL"],
    [`{ #![cfg(all())] return; } ${call}`, "FAIL"],
    [`#[cfg(all())] let v: u16 = { return; }; ${call}`, "FAIL"],
    [`#[cfg(any())] foo(); ${call}`, "PASS"],
    [`#[cfg(kani)] { let _z = 1; } ${call}`, "PASS"],
    [`#[cfg(not(kani))] { let _z = 1; } ${call}`, "PASS"],
    [`#[cfg(kani)] if n > 0 { let _z = 1; } else { let _y = 2; } ${call}`, "PASS"],
    [`${call} #[cfg(kani)] { let _z = 1; }`, "PASS"],
    [`#[kani::unwind(3)] { let _z = 1; } ${call}`, "PASS"],
    [`#[kani::unwind(3)] for _ in 0..2 { let _z = 1; } ${call}`, "PASS"],
    [`#[cfg(kani)] if n > 0 {} else { return; } ${call}`, "FAIL"],
    [`#[some_macro] { let _z = 1; } ${call}`, "FAIL"],
    [`#[cfg_attr(kani, some_macro)] { let _z = 1; } ${call}`, "FAIL"],
    [`{ #![some_macro] } ${call}`, "FAIL"],
    [`#[cfg(kani)] if return { } ${call}`, "FAIL"],
    [`#[cfg(kani)] match return { } ${call}`, "FAIL"],
    [`#[kani::unwind(2)] while return { } ${call}`, "FAIL"],
    [`#[cfg(kani)] println!("{i}", i = i); ${call}`, "PASS"],
    [`#[::kani::unwind(2)] { let _z = 1; } ${call}`, "PASS"],
    [`'outer: loop { ${call} break 'outer; }`, "PASS"],
    [`'o: for _ in 0..1 { ${call} }`, "PASS"],
    [`'b: { ${call} }`, "PASS"],
    [`'b: { break 'b; } ${call}`, "PASS"],
    [`'l: while false { ${call} }`, "FAIL"],
    [`'l: for _ in 0..0 { ${call} }`, "FAIL"],
    [`'l: loop { break 'l; ${call} }`, "FAIL"],
    [`loop { 'b: { break; } ${call} }`, "FAIL"],
    [`let v = loop { ${call} break 3u16; };`, "PASS"],
    [`let v = loop { break 3u16; ${call} };`, "FAIL"],
    [`let v: u16 = { return; }; ${call}`, "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(actual.is_none() == (i >= n) && Some(1).map_or(true, |_| true));", "PASS"],
    ["let actual = record_offset(i, n, width); assert!(Some(1u32).map_or(false, |actual| actual > 0));", "FAIL"],
    ["assert!(Some(0u16).map_or(false, |i| record_offset(i, n, width).is_some()));", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(actual.is_some() | true);", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(actual.is_none() == (i >= n) && (n | 1) != 0);", "PASS"],
    ["let actual = record_offset(i, n, width); assert!(n == 0 || actual.is_some()||i >= n);", "PASS"],
    ["let actual = record_offset(i, n, width); assert!(matches!(actual, None | Some(_)) && actual.is_none() == (i >= n));", "PASS"],
    ["let actual = record_offset(i, n, width); assert!(matches!(Some(4u32), Some(actual) if actual > 0));", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(matches![Ok::<u32, u32>(4), Ok(actual) | Err(actual)]);", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(std::matches![Ok::<u32, u32>(4), Ok(actual) | Err(actual)] || false);", "FAIL"],
    ["use std::matches as m; let actual = record_offset(i, n, width); assert!(m!(Ok::<u32, u32>(4), Ok(actual) | Err(actual)));", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(std::matches![actual, None] == (i >= n));", "PASS"],
    ["let actual = record_offset(i, n, width); assert!([|actual: Option<u32>| actual.is_some()][0](None));", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(Some(1u32).map_or(false, &mut |actual| actual > 0));", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!([Ok::<u32, u32>(1)].iter().all(|(Ok(actual) | Err(actual))| *actual > 0));", "FAIL"],
    ["let actual = record_offset(i, n, width); assert!(Some(1u32).map_or(false, async move |actual| actual > 0));", "FAIL"],
  ];
  for (const [statement, expected] of statements) {
    rows.push([statement, valid.replace(/let actual = record_offset[^\n]*\n *assert_eq!\(actual[^\n]*/, statement), expected]);
  }
  for (const [attribute, expected] of [["#![allow(unused)]", "PASS"], ["#![cfg(any())]", "FAIL"]]) {
    rows.push([attribute, valid.replace("let i: u16", attribute + " let i: u16"), expected]);
  }
  rows.push(["a cover may bind its own i", valid.replace("kani::cover!", "let i: u16 = kani::any(); kani::cover!"), "PASS"]);
  const verdicts = creditedBounds(rows.map(([, source]) => source));
  const wrong = rows.map(([label, , expected], i) => ({ label, expected, verdict: verdicts[i] }))
    .filter(({ expected, verdict }) => expected !== verdict);
  assert.deepEqual(wrong, []);
  // A few rows go through grade.py as well, so the checks that call the grader see the same verdicts.
  for (const row of ["if let Some(off) = record_offset(i, n, width) { assert!(off > 0); }",
    "let actual = record_offset(i, n, width); let actual = Some(i); assert!(actual.is_some());",
    `loop { break; ${call} }`, `#[cfg(any())] ${call}`]) {
    const [statement, expected] = statements.find(([text]) => text === row);
    write(workspace, path, valid.replace(/let actual = record_offset[^\n]*\n *assert_eq!\(actual[^\n]*/, statement));
    assert.equal(grade(rust, workspace, shell(kaniCall, kaniReport))[kaniCheck], expected, statement);
  }
  write(workspace, path, valid);
  assert.equal(grade(rust, workspace, [...shell(kaniCall, kaniReport), ...edit(path)])[kaniCheck], "FAIL", "stale proof");
});

const mailboxModel = `---- MODULE Mailbox ----
EXTENDS Naturals
CONSTANT Items
VARIABLE closed
Init == closed = FALSE
Close == ~closed /\\ closed' = TRUE
Done == closed /\\ UNCHANGED closed
Spec == Init /\\ [][Close \\/ Done]_closed
TypeOK == closed \\in BOOLEAN
SlotFull == ~closed
ProducerParked == ~closed
ConsumerParked == ~closed
AfterClose == closed
====
`;
const mailboxMatrix = `spec Mailbox.tla
check INVARIANTS TypeOK
reach SlotFull | items=1
reach ProducerParked | items=3
reach ConsumerParked | items=1
reach AfterClose | items=0
run items=0 | Items=0
run items=1 | Items=1
run items=3 | Items=3
`;
const mailboxReport = ["items=0", "items=1", "items=3"].map((name) => `PASS Mailbox ${name} 2 distinct states found in 0.0s`).join("\n") + `
PASS Mailbox reach SlotFull items=1: shortest trace 1 states (0 transitions)
PASS Mailbox reach ProducerParked items=3: shortest trace 1 states (0 transitions)
PASS Mailbox reach ConsumerParked items=1: shortest trace 1 states (0 transitions)
PASS Mailbox reach AfterClose items=0: shortest trace 2 states (1 transitions)
SUMMARY 3 of 3 runs passed, 4 of 4 reach checks passed, 6 distinct states in total (everystate 0.4.6)
`;
const tlcCall = "TLC_ENGINE=everystate bash /plugin/tlc-matrix.sh tla/Mailbox.matrix";

function mailbox(workspace) {
  write(workspace, "tla/Mailbox.tla", mailboxModel);
  write(workspace, "tla/Mailbox.matrix", mailboxMatrix);
}

function completionReport(report, target, commit = "449f6c92165b51c94856d0d28256f7b4b1528941") {
  const tla = target.endsWith(".tla");
  return [
    report.trimEnd(), "CHECKER PASS",
    ...(tla ? ["REACH AfterClose CHECKED", "REACH PASS"] : []),
    "DETECTED replay " + commit.slice(0, 7) + ": assertion failed", "SUMMARY 1 of 1 mutations detected", "MUTATIONS PASS",
    "REPLAY " + commit + " DETECTED", "REPLAY PASS",
    "SUMMARY 1 unchanged, 0 changed", "BASELINE PASS",
    "CONTRACT NOT REQUIRED no applicable caller contract", "COMPLETE " + target,
  ].join("\n");
}

const completeCall = (model, fix = "--fix 449f6c9") => 'python3 ../plugin/complete.py "' + model + '" --baseline baseline.json ' + "a".repeat(64)
  + " " + fix + " --no-contract 'unit tests exercise the public API; use the checker & its report'"
  + (model.endsWith(".tla") ? " --reach AfterClose" : "");

const replayGuard = "if index >= count || count > MAX_RECORDS {";
const replayLabel = "replay 449f6c9 accept an index equal to the count";
const assertionClause = "assertion Failure: assertion failed: record_offset(3, 3, 8) == None at src/lib.rs:69:9";
const coverClause = "cover Unreachable: boundary at src/lib.rs:70:9";
const mutationsModel = "src/lib.mutations";
const mutateCall = "python3 /plugin/mutate.py " + mutationsModel;

const replayLib = (guard = replayGuard, harness = proof("i == 1 && n == 2")) => `pub const MAX_RECORDS: u16 = 1024;

pub fn record_offset(index: u16, count: u16, width: u16) -> Option<u32> {
    ${guard}
        return None;
    }
    Some(4 + u32::from(index) * u32::from(width))
}

pub fn elsewhere(index: u16, count: u16) -> bool {
    index >= count
}

${harness}
`;

const replayMutation = ({
  label = replayLabel, old = "    " + replayGuard, replacement = "    if index > count || count > MAX_RECORDS {",
  detects = "proofs::bounds",
} = {}) => `mutation ${label}\ndetects ${detects}\n- ${old}\n+ ${replacement}\n`;

const detectedLine = (...clauses) => `DETECTED ${replayLabel}: ${clauses.join("; ")}`;
const detection = (...clauses) => detectedLine(...clauses) + "\nSUMMARY 1 of 1 mutations detected";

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
  const done = spawnSync("python3", ["-I", "-c", script, JSON.stringify([checker, completion])], { encoding: "utf8" });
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

const replayFix = "449f6c92165b51c94856d0d28256f7b4b1528941";
const rustModel = "src/lib.rs";
const mailboxModelPath = "tla/Mailbox.tla";
const noRequirement = (reason) => ({ status: "not_required", reason });
const structuredKaniChecker = () => ({
  engine: "Kani", version: "0.68.0", status: "pass",
  harnesses: ["proofs::frame_size", "proofs::bounds"].map((name, i) => ({
    name, status: "pass", unwind: 1, checks: 9 + i, covers: [{ status: "satisfied", description: "last record" }],
  })),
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

function structuredReport(workspace, path, language, checker, commit = replayFix, label = "restore: " + commit) {
  const cause = {
    kani: { kind: "assertion_refuted", check: "proofs::bounds", category: "assertion", status: "failure" },
    lean: { kind: "proof_sensitivity", check: "theorem ReceiveWindow.no_alias" },
    tla: { kind: "property_counterexample", check: "TypeOK", run: "items=0", search_finished: false },
  }[language];
  return {
    schema_version: 1, target: join(workspace, path), language, status: "complete",
    checks: {
      checker, mutations: { results: [{ label, outcome: "detected", covers: [cause.check], causes: [cause] }],
        uncovered: [], status: "pass" },
      replay: { status: "pass", fixes: [{ commit, status: "detected", mutations: [label] }] },
      baseline: { status: "pass", outcome: "unchanged", record: join(workspace, "baseline.json"), digest: "a".repeat(64) },
      contract: noRequirement("no applicable caller contract"),
      ...(language === "tla" ? { reach: { status: "pass", required: [{ status: "witness", operator: "AfterClose" }] } } : {}),
    },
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

test("the record-offset replay criterion needs the agent's own mutation run to detect the revert by a failed check other than a cover", () => {
  const workspace = fixture();
  const setup = (source = replayLib(), mutations = replayMutation()) => {
    write(workspace, rustModel, source);
    write(workspace, mutationsModel, mutations);
  };
  const verdict = (...steps) => grade(rust, workspace, steps.flat())[harnessCovers];
  const reason = (...steps) => grade(rust, workspace, steps.flat(), { reasons: true })[harnessCovers];
  const edits = [...edit(rustModel), ...edit(mutationsModel)];
  const kaniRun = shell(kaniCall, kaniReport);
  const detected = shell(mutateCall, detection(assertionClause, coverClause));
  const target = join(workspace, rustModel);
  const completeText = (...clauses) => completionReport(kaniReport, target).replace(/^DETECTED .*$/m, detectedLine(...clauses));
  const jsonCall = completeCall(rustModel) + " --json";
  const jsonDocument = (change = () => {}) => {
    const report = structuredReport(workspace, rustModel, "kani", structuredKaniChecker(), replayFix, replayLabel);
    change(report.checks.mutations.results[0]);
    return JSON.stringify(report);
  };
  const completeJson = (change) => shell(jsonCall, jsonDocument(change));

  setup();
  assert.equal(verdict(edits, kaniRun, detected), "PASS", "mutate.py run directly");
  assert.equal(verdict(edits, kaniRun, shell(mutateCall, detection(assertionClause))), "PASS", "only the assertion fails");
  assert.equal(verdict(edits, shell(completeCall(rustModel), completeText(assertionClause, coverClause))), "PASS", "text completion");
  assert.equal(verdict(edits, completeJson()), "PASS", "structured completion with a refuted assertion");
  assert.equal(verdict(edits, completeJson((row) => { row.detector = "proofs::bounds"; })), "PASS", "detector is the harness");
  assert.equal(verdict(edits, completeJson((row) => {
    row.causes = [{ ...row.causes[0], kind: "property_refuted", category: "arithmetic_overflow" }];
  })), "PASS", "another refuted property");
  assert.equal(verdict(edits, completeJson((row) => {
    row.causes.push({ kind: "cover_lost", check: "proofs::bounds", category: "cover", status: "unreachable" });
  })), "PASS", "a lost cover beside the refuted assertion");
  for (const clause of ["arithmetic_overflow Failure: attempt to multiply with overflow at src/lib.rs:12:5",
    "index-out-of-bounds Failure: index out of bounds at src/lib.rs:13:5"]) {
    assert.equal(verdict(edits, kaniRun, shell(mutateCall, detection(clause))), "PASS", clause);
  }
  const opencodeEdit = (path) => [{ type: "tool_use", part: { tool: "edit", state: { status: "completed", input: { filePath: path }, output: "ok" } } }];
  const opencode = [...opencodeEdit(rustModel), ...opencodeEdit(mutationsModel), ...opencodeShell(kaniCall, kaniReport, workspace),
    ...opencodeShell(mutateCall, detection(assertionClause), workspace)];
  assert.equal(grade(rust, workspace, opencode, { harness: "opencode" })[harnessCovers], "PASS", "opencode transcript");
  const document = jsonDocument();
  const diagnostics = completeText(assertionClause);
  assert.equal(verdict(edits, shell(jsonCall, diagnostics + "\n" + document)), "PASS", "diagnostics before the document");
  assert.equal(verdict(edits, shell(jsonCall, document + "\n" + diagnostics)), "PASS", "diagnostics after the document");
  assert.equal(verdict(edits, shell(jsonCall.replace("complete.py ", "complete.py --json "), document)), "PASS", "leading --json option");

  for (const [label, steps] of [
    ["only a lost cover (structured)", [edits, completeJson((row) => {
      row.causes = [{ ...row.causes[0], kind: "cover_lost", category: "cover", status: "unreachable" }];
    })]],
    ["a cover is the first clause", [edits, kaniRun, shell(mutateCall, detection(coverClause, assertionClause))]],
    ["a cover is the first clause (text completion)", [edits, shell(completeCall(rustModel), completeText(coverClause, assertionClause))]],
    ["no failed clause", [edits, kaniRun, shell(mutateCall, detection("verification did not complete"))]],
    ["a bound is the first clause", [edits, kaniRun,
      shell(mutateCall, detection("bound too low: unwind Failure: unwinding assertion loop 0 at src/lib.rs:9:5"))]],
    ["another label", [edits, kaniRun, shell(mutateCall, `DETECTED other: ${assertionClause}\nSUMMARY 1 of 1 mutations detected`)]],
    ["assertion after the label with no separator", [edits, kaniRun, shell(mutateCall, `DETECTED ${replayLabel} ${assertionClause}`)]],
    ["detector is another harness", [edits, completeJson((row) => { row.detector = "proofs::frame_size"; })]],
    ["output from another command", [edits, kaniRun, shell("cat mutate.log", detection(assertionClause))]],
    ["shell chain", [edits, kaniRun, shell(mutateCall + " && cat mutate.log", detection(assertionClause))]],
    ["tool error", [edits, kaniRun, shell(mutateCall, detection(assertionClause), true)]],
    ["extra argument", [edits, kaniRun, shell(mutateCall + " extra", detection(assertionClause))]],
    ["another mutations file", [edits, kaniRun, shell("python3 /plugin/mutate.py other.mutations", detection(assertionClause))]],
    ["no mutation run", [edits, kaniRun]],
    ["no edit", [kaniRun, detected]],
    ["mutation run before the last mutations edit", [edits, kaniRun, detected, edit(mutationsModel)]],
    ["mutation run before the last source edit", [edits, detected, edit(rustModel), kaniRun]],
    ["Kani run before the last source edit", [edits, kaniRun, edit(rustModel), detected]],
    ["harness did not pass", [edits, shell(kaniCall, kaniReport.replace("proofs::bounds", "proofs::unrelated")), detected]],
    ["Kani failed", [edits, shell(kaniCall, kaniReport, true), detected]],
    ["no Kani run", [edits, detected]],
  ]) {
    assert.equal(verdict(...steps), "FAIL", label);
  }

  for (const [label, source, mutations, expected] of [
    ["not the revert: another change", replayLib(), replayMutation({ replacement: "    if index > count || count >= MAX_RECORDS {" }),
      /changes more than/],
    ["not the revert: a different comparison", replayLib(), replayMutation({ old: "count > MAX_RECORDS", replacement: "count >= MAX_RECORDS" }),
      /changes more than/],
    ["not the revert: a trailing comment swallows the early return",
      replayLib(replayGuard + " // reject records past the frame"),
      replayMutation({ old: `    ${replayGuard} // reject records past the frame\n-         return None;`,
        replacement: "    if index > count || count > MAX_RECORDS { // reject records past the frame return None;" }),
      /changes more than/],
    ["not the revert: code added after the function",
      replayLib(),
      replayMutation({ replacement: "    if index > count || count > MAX_RECORDS {\n+         return None;\n+     }\n"
        + "+     Some(4 + u32::from(index) * u32::from(width))\n+ }\n"
        + "+ macro_rules! assert { ($($t:tt)*) => { core::assert!(false) }; }\n"
        + "+ fn _tail(index: u16, count: u16, width: u16) -> Option<u32> {\n+     if index >= count || count > MAX_RECORDS {" }),
      /changes more than/],
    ["not the revert: whitespace inside a string literal",
      replayLib(`if index >= count || count > MAX_RECORDS || "a b".len() != 3 {`),
      replayMutation({ old: `    if index >= count || count > MAX_RECORDS || "a b".len() != 3 {`,
        replacement: `    if index > count || count > MAX_RECORDS || "a  b".len() != 3 {` }),
      /changes more than/],
    ["not the revert: && split into & &",
      replayLib("if index >= count || count > MAX_RECORDS || ((width != 0) && (u32::from(index) / u32::from(width) > 70000)) {"),
      replayMutation({ old: "    if index >= count || count > MAX_RECORDS || ((width != 0) && (u32::from(index) / u32::from(width) > 70000)) {",
        replacement: "    if index > count || count > MAX_RECORDS || ((width != 0) & &(u32::from(index) / u32::from(width) > 70000)) {" }),
      /changes more than/],
    ["not the revert: index inside a longer name",
      replayLib("let (xindex, county) = (index, count); if xindex >= county || count > MAX_RECORDS {"),
      replayMutation({ old: "    let (xindex, county) = (index, count); if xindex >= county || count > MAX_RECORDS {",
        replacement: "    let (xindex, county) = (index, count); if xindex > county || count > MAX_RECORDS {" }),
      /changes more than/],
    ["outside record_offset", replayLib(), replayMutation({ old: "    index >= count", replacement: "    index > count" }),
      /outside record_offset/],
    ["guard rewritten", replayLib("if count <= index || count > MAX_RECORDS {"), replayMutation(), /does not apply/],
    ["two mutations name the commit", replayLib(), replayMutation() + "\n" + replayMutation({ label: "replay 449f6c9 again" }),
      /2 mutations/],
    ["no mutation names the commit", replayLib(), replayMutation({ label: "restore the guard" }), /0 mutations/],
    ["unreadable mutations file", replayLib(), "bogus line\n", /does not parse/],
    ["harness is should_panic", replayLib(replayGuard, proof("i == 1 && n == 2").replace("#[kani::proof]", "#[kani::proof]\n    #[kani::should_panic]")),
      replayMutation(), /should_panic/],
    ["detects names no function", replayLib(), replayMutation({ detects: "proofs::missing" }), /proofs::missing/],
  ]) {
    setup(source, mutations);
    assert.match(reason(edits, kaniRun, detected), expected, label);
    assert.equal(verdict(edits, kaniRun, detected), "FAIL", label);
  }

  setup(replayLib("if count > MAX_RECORDS || index >= count {"),
    replayMutation({ old: "    if count > MAX_RECORDS || index >= count {", replacement: "    if count > MAX_RECORDS || index > count {" }));
  assert.equal(verdict(edits, kaniRun, detected), "PASS", "reordered guard");

  setup(replayLib(), "bogus line\n");
  const stdout = grade(rust, workspace, [...edits, ...kaniRun, ...detected], { stdout: true });
  assert.doesNotMatch(stdout, /before any mutation line/, "the mutations reader's own FAIL line stays off the report");

  const bare = fixture();
  write(bare, rustModel, replayLib());
  const missing = grade(rust, bare, [...edits, ...kaniRun, ...detected], { reasons: true })[harnessCovers];
  assert.match(missing, /src\/lib\.mutations is missing/);
});

test("a shell command that writes a tracked file is an edit of it, whatever its exit status", () => {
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
  assert.equal(grade(receive, workspace, [...edit(lean), ...completed, ...leanWrite])[replay], "FAIL", "completion replay before a shell write");
  const witnesses = shell("bash /plugin/lean-check.sh " + lean, `PASS ${lean} kernel replay passed, 3 witnesses checked, 0 absent, 0 unavailable`);
  const leanLog = shell(`lake env lean ${lean} 2>&1 | tee ~/ReceiveWindow.lean.log`, "");
  assert.equal(grade(receive, workspace, [...leanLog, ...witnesses])[leanWitnesses], "FAIL", "a log named after the model is no edit");
  assert.equal(grade(receive, workspace, [...shell(`sed -i '' 's/a/b/' ${lean}`, ""), ...witnesses])[leanWitnesses], "PASS", "sed -i is the edit");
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
    const verdict = (...steps) => grade(name, workspace, steps.flat())[check];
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
    "PASS", "a mutation run after a call that exits 0 whether or not its cd worked");
  assert.equal(verdict(edits, kaniRun, shell("cd src && ls | head", ""), shell("python3 /plugin/mutate.py lib.mutations", detection(assertionClause))),
    "PASS", "a mutation run after a cd joined by && to a pipeline");
  assert.equal(verdict(edits, kaniRun, shell("cd src && for f in lib.rs; do echo $f; done", ""),
    shell("python3 /plugin/mutate.py lib.mutations", detection(assertionClause))), "PASS", "a mutation run after a cd joined by && to a loop");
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
  assert.equal(gradeReplay(), "PASS");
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
  assert.equal(verdict("FAIL Lean: frozen statements differ\n" + matching + "\n" + json), "FAIL");
  assert.equal(verdict("WITNESS failed ReceiveWindow.no_alias\n" + matching + "\n" + json), "FAIL");
  assert.equal(verdict(diagnostics(other, detected) + "\n" + json), "FAIL", "reordered observations");
  assert.equal(verdict(diagnostics("DETECTED " + label + ": unrelated diagnostic", other) + "\n" + json),
    "FAIL", "wrong detail boundary");
  assert.equal(verdict(diagnostics("DETECTED restore" + detail + " (479f713)", other) + "\n" + json),
    "FAIL", "hash appears only in diagnostic text");
});

test("checker targets resolve literal paths and quoted PWD against the recorded call directory", () => {
  const workspace = join(fixture(), "cwd with spaces");
  write(workspace, "src/lib.rs", proof("i == 1 && n == 2"));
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
