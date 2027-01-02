// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { copyFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { bundle, DRIVER, fixture, installKani, KANI, logs, python, removeFixtures, root } from "./helpers.mjs";
import { rust, kaniCheck, harnessCovers, write, shell, edit, opencodeShell, grade } from "./eval-fixtures.mjs";
import {
  kaniReport, kaniCall, proof, completionReport, completeCall, replayGuard,
  replayLabel, assertionClause, coverClause, mutationsModel, mutateCall, replayLib,
  replayMutation, detectedLine, detection, replayFix, rustModel, structuredKaniChecker,
  structuredReport,
} from "./eval-models.mjs";

afterEach(removeFixtures);

const directKaniVariants = [
  ["tab-separated direct Kani check", "python3\t-I\tkani.py\tcheck\t."],
  ["leading space before a direct Kani check", " python3 kani.py check ."],
  ["double-quoted option separator", 'python3 kani.py check "--" .'],
  ["single-quoted option separator", "python3 kani.py check '--' ."],
];

// The `proofs::bounds` harness of each source, as the cover criterion credits it.
// One Python process reads every source, so a table row costs a parse and not a grade.py start.
function creditedBounds(sources) {
  const done = spawnSync("python3", ["-I", "-B", join(root, "tests/record-offset-credit.py")],
    { input: JSON.stringify(sources), encoding: "utf8", timeout: 75000 });
  assert.equal(done.status, 0, done.stderr);
  const verdict = (credited) => {
    if (typeof credited === "string") return "ERROR " + credited;
    return credited ? "PASS" : "FAIL";
  };
  return JSON.parse(done.stdout).map(verdict);
}

test("record-offset covers link the checker result to a symbolic harness", () => {
  const workspace = fixture();
  const path = "src/lib.rs";
  const valid = replayLib(replayGuard, proof("i == 1 && n == 2 && width == u16::MAX"));
  write(workspace, path, valid);
  for (const [label, cmd, report, error, expected] of [
    ["valid", kaniCall, kaniReport, false, "PASS"],
    ["direct Kani check", "python3 kani.py check .", kaniReport, false, "PASS"],
    ["direct Kani check with separator", "python3 kani.py check -- .", kaniReport, false, "PASS"],
    ...directKaniVariants.map(([label, command]) => [label, command, kaniReport, false, "PASS"]),
    ["different harness selection", "python3 kani.py check . proofs::bounds", kaniReport, false, "FAIL"],
    ["readiness is not a check", "python3 kani.py ready", kaniReport, false, "FAIL"],
    ["check in another crate", "python3 kani.py check elsewhere proofs::bounds", kaniReport, false, "FAIL"],
    ["redirected direct check", "python3 kani.py check . proofs::bounds > result.log", kaniReport, false, "FAIL"],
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
  const oracle = "mod oracle { pub fn record_offset(i: u16, n: u16, _: u16) -> Option<u32> { (i < n).then_some(0) } }\n";
  const shadow = "fn record_offset(i: u16, n: u16, _: u16) -> Option<u32> { (i < n).then_some(0) }";
  rows.push(
    ["missing production function", proof("i == 0"), "FAIL"],
    ["two crate functions", shadow + "\n" + valid, "FAIL"],
    ["no import", valid.replace("use super::*;", ""), "FAIL"],
    ["explicit import", valid.replace("super::*", "crate::record_offset"), "PASS"],
    ["grouped root import", valid.replace("super::*", "super::{record_offset, MAX_RECORDS}"), "PASS"],
    ["grouped crate import", valid.replace("super::*", "crate::{MAX_RECORDS, record_offset,}"), "PASS"],
    ["disabled production definition", oracle + valid
      .replace("pub fn record_offset", "#[cfg(kani)] pub use oracle::record_offset;\n#[cfg(not(kani))] pub fn record_offset")
      .replace("let actual = record_offset", "let actual = crate::record_offset"), "FAIL"],
    ["other import", oracle + valid.replace("super::*", "crate::oracle::record_offset"), "FAIL"],
    ["grouped shadow", oracle + valid.replace("use super::*;", "use super::*; use crate::oracle::{record_offset};"), "FAIL"],
    ["braced shadow", oracle + valid.replace("use super::*;", "use super::*; use {crate::oracle::record_offset};"), "FAIL"],
    ["braced local shadow", oracle + valid.replace("fn bounds() {", "fn bounds() { use{crate::oracle::record_offset};"), "FAIL"],
    ["shadowing import", oracle + valid.replace("fn bounds() {", "fn bounds() { use crate::oracle::record_offset;"), "FAIL"],
    ["module shadow", valid.replace("use super::*;", shadow), "FAIL"],
    ["local shadow", valid.replace("fn bounds() {", "fn bounds() { " + shadow), "FAIL"],
    ["variable shadow", valid.replace("let actual", "let record_offset = oracle; let actual"), "FAIL"],
  );
  const stub = "kani::stub(crate::record_offset, crate::oracle::record_offset)";
  const proofBody = valid.slice(valid.indexOf("#[kani::proof]"), valid.lastIndexOf("}"));
  const alternate = "#[cfg(not(kani))]\n" + proofBody + "#[cfg(kani)]\n" +
    proofBody.replace("let actual = record_offset", "let actual = crate::oracle::record_offset");
  rows.push(["two bounds harnesses", oracle + valid.replace(proofBody, alternate), "FAIL"]);
  for (const imported of ["use kani::stub as replace;", "use{kani::stub as replace};"]) {
    rows.push([imported, imported + "\n" + oracle + valid.replace("#[kani::proof]",
      "#[kani::proof]\n    #[replace(crate::record_offset, crate::oracle::record_offset)]"), "FAIL"]);
  }
  for (const attribute of [stub, `cfg_attr(kani, ${stub})`, "kani::stub(other_name, crate::oracle::record_offset)"]) {
    const source = valid.replace("let actual = record_offset", "let actual = crate::record_offset")
      .replace("#[kani::proof]", `#[kani::proof]\n    #[${attribute}]`);
    rows.push([attribute, oracle + source, "FAIL"]);
  }
  for (const [name, expected] of [["crate::record_offset", "PASS"], ["super :: record_offset", "PASS"],
    ["crate::oracle::record_offset", "FAIL"], ["oracle :: record_offset", "FAIL"], ["self::record_offset", "FAIL"],
    ["helper . record_offset", "FAIL"], ["<Other as Trait>::record_offset", "FAIL"]]) {
    const bound = oracle + valid.replace("let actual = record_offset", "let actual = " + name);
    rows.push([name, bound, expected], ["inline " + name,
      bound.replace(/let actual = (.*);\n *assert_eq!\(actual/, "assert_eq!($1"), expected]);
  }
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

// A KANI_HOME whose Kani passes every harness of every crate, except that it is killed whenever dies, a Python
// expression, holds. The grader passes no other setting on, so the driver names its own.
function recheckKani(dies, { harnesses = ["proofs::bounds"], report = "kani-success.json" } = {}) {
  const names = [...harnesses, "proofs::frame_size_counts_header_and_records"];
  const dir = installKani(fixture(), { harnesses: Object.fromEntries(names.map((name) => [name, 1])) });
  copyFileSync(join(logs, report), join(dir, "baseline.json"));
  const driver = `#!${python}
import os, pathlib, signal, sys
os.environ.update(TASK_TRACE=${JSON.stringify(join(dir, "calls"))})
building, solving = "--only-codegen" in sys.argv, "--harness" in sys.argv
submitted = "--manifest-path" in sys.argv and "fn bounds" in pathlib.Path(
    sys.argv[sys.argv.index("--manifest-path") + 1]).with_name("src").joinpath("lib.rs").read_text()
if ${dies}:
    print("Kani Rust Verifier 0.68.0 (cargo plugin)\\nerror: rustc is broken", flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
${DRIVER}`;
  for (const tool of ["bin/kani-driver", "toolchain/bin/cargo"]) writeFileSync(join(bundle(dir), tool), driver);
  return join(dir, "kani");
}

test("the Kani recheck is skipped only when Kani does not work on the fixture's own source either", () => {
  const workspace = fixture();
  write(workspace, "src/lib.rs", replayLib());
  const events = [...shell(kaniCall, kaniReport), ...edit("src/lib.rs")];
  const skipped = `SKIP ${kaniCheck}: verification recheck is unavailable or inconclusive: `;
  const refused = `${skipped}INCONCLUSIVE Kani gave no verdict on the fixture's own source either: `;
  for (const [label, KANI_HOME, expected] of [
    ["Kani works", recheckKani("False"), `PASS ${kaniCheck}`],
    ["Kani is missing", fixture(), `${skipped}UNAVAILABLE Kani ${KANI} bundle is incomplete; run cargo install`],
    ["the solver dies on every harness", recheckKani("solving"), `${refused}verification did not complete: `],
    ["the compiler dies on every crate", recheckKani("building"), `${refused}Kani discovery failed (exit -9): error: rustc is broken`],
    // The submitted crate can do each of these by itself.
    ["the solver dies on the submitted harness", recheckKani("solving and submitted"), `FAIL ${kaniCheck}`],
    ["the submitted crate does not compile", recheckKani("building and submitted"), `FAIL ${kaniCheck}`],
    ["the harness is refuted", recheckKani("False", { report: "kani-failure.json" }), `FAIL ${kaniCheck}`],
    ["no such harness, and a dead solver", recheckKani("solving", { harnesses: [] }), `FAIL ${kaniCheck}`],
  ]) {
    const report = grade(rust, workspace, events, { active: true, env: { KANI_HOME }, stdout: true });
    assert.ok(report.split("\n").some((line) => line.startsWith(expected)), `${label}: ${report}`);
  }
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
  for (const [label, command] of directKaniVariants) {
    assert.equal(verdict(edits, shell(command, kaniReport), detected), "PASS", label);
  }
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
