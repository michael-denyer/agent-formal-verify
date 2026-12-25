// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { chmodSync, existsSync, lutimesSync, mkdirSync, readdirSync, readFileSync, realpathSync, rmSync, symlinkSync, utimesSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { assertProcessStopped, command, disconnectProgress, elanListsPin, excludes, fixture, includes, leanPin, logs, removeFixtures, run, scripts, writeLeanProject } from "./helpers.mjs";
import { audited, ledgerModel, leanFixture, statement, statementAudit } from "./lean-fixture.mjs";

afterEach(removeFixtures);

// elan run installs a toolchain that is not installed, even without --install, so the checker never runs one.
test("Lean verification and Lean mutations refuse a toolchain that elan does not list, without running it", () => {
  const dir = realpathSync(fixture());
  const project = join(dir, "model");
  writeLeanProject(project);
  mkdirSync(join(project, "Model"));
  writeFileSync(join(project, "Model/Step.lean"), "def step (n : Nat) : Nat := n + 1\n");
  writeFileSync(join(project, "Model/Step.statements"), JSON.stringify({ format: 1, module: "Model.Step", toolchain: leanPin,
    declarations: [{ name: "step", kind: "definition", type: "Nat → Nat", typeHash: "0", valueHash: "0" }] }));
  writeFileSync(join(project, "Model/Step.mutations"), "mutation no step\n- n + 1\n+ n\n");
  command(dir, "elan", [
    'printf "%s\\n" "$*" >> "$TASK_TRACE"',
    '[ "$1" = run ] && echo "installing $2" >> "$TASK_TRACE"',
    'exit 0',
  ].join("\n"));
  for (const [script, args] of [["lean-check.sh", [project]], ["mutate.py", [join(project, "Model/Step.mutations")]]]) {
    const result = run(dir, script, args);
    assert.equal(result.status, 3, script + result.stdout + result.stderr);
    assert.equal(result.stdout, `UNAVAILABLE ${leanPin} is not ready; run bash ${scripts}/setup.sh lean ${project}\n`);
  }
  assert.deepEqual(readFileSync(join(dir, "calls"), "utf8").trim().split("\n"), ["toolchain list", "toolchain list"]);
});

test("a Lean toolchain that is not ready is reported with what elan or Lake said", () => {
  const dir = realpathSync(fixture());
  const project = join(dir, "model");
  writeLeanProject(project);
  const notReady = `UNAVAILABLE ${leanPin} is not ready; run bash ${scripts}/setup.sh lean ${project}\n`;
  const notWorking = `UNAVAILABLE ${leanPin} does not run after installation; check elan toolchain list and reinstall it\n`;

  command(dir, "elan", 'printf "%s\\n" "$*" >> "$TASK_TRACE"\necho "error: error parsing settings" >&2\nexit 1');
  const unlisted = run(dir, "lean-check.sh", [project]);
  assert.equal(unlisted.status, 3, unlisted.stdout + unlisted.stderr);
  assert.equal(unlisted.stdout, `${notReady}elan toolchain list exited 1\nerror: error parsing settings\n`);
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "toolchain list\n");

  // elan lists the toolchain and installs nothing, but Lake does not start.
  command(dir, "elan", [
    elanListsPin,
    '[ "$1" = toolchain ] && { echo "info: toolchain already installed"; exit 0; }',
    'echo "Could not start dynamically linked executable: lake" >&2; exit 127',
  ].join("\n"));
  const lake = `elan run ${leanPin} lake --version exited 127\nCould not start dynamically linked executable: lake\n`;
  for (const [script, args, expected] of [
    ["lean-check.sh", [project], notReady + lake],
    ["setup.sh", ["lean", project], `${notWorking}${lake}info: toolchain already installed\n`],
  ]) {
    const result = run(dir, script, args);
    assert.equal(result.status, 3, result.stdout + result.stderr);
    assert.equal(result.stdout, expected);
  }
});

test("the Lean checker finds a pin installed under the name elan gives it, and runs only that toolchain", () => {
  for (let [pinned, listed] of [["4.34.1", leanPin], ["v4.34.1", leanPin], ["leanprover/lean4:4.34.1", leanPin],
    ["nightly-2025-01-01", "leanprover/lean4-nightly:nightly-2025-01-01"], ["custom", "custom"], [null, "nothing"]]) {
    const dir = fixture();
    writeLeanProject(dir);
    // An absolute path names a toolchain directory, which elan never lists.
    pinned ??= join(dir, "toolchain");
    mkdirSync(join(dir, "toolchain"), { recursive: true });
    writeFileSync(join(dir, "lean-toolchain"), pinned + "\n");
    command(dir, "elan", [
      'printf "%s\\n" "$*" >> "$TASK_TRACE"',
      `[ "$1 $2" = "toolchain list" ] && { echo "${listed} (default)"; exit 0; }`,
      'exit 1',
    ].join("\n"));
    const result = run(dir, "lean-check.sh", [dir]);
    assert.equal(result.status, 3, pinned + result.stdout);
    const listing = listed === "nothing" ? [] : ["toolchain list"];
    assert.deepEqual(readFileSync(join(dir, "calls"), "utf8").trim().split("\n"), [...listing, `run ${pinned} lake --version`], pinned);
  }
});

test("a Lean pin that names a release channel fails, since elan resolves it online", () => {
  for (const pinned of ["stable", "leanprover/lean4:nightly", "beta", "acme/model:lean-toolchain"]) {
    const dir = fixture();
    writeLeanProject(dir);
    writeFileSync(join(dir, "lean-toolchain"), pinned + "\n");
    command(dir, "elan", 'printf "%s\\n" "$*" >> "$TASK_TRACE"; exit 0');
    for (const [script, args] of [["lean-check.sh", [dir]], ["setup.sh", ["lean", dir]]]) {
      const result = run(dir, script, args);
      assert.equal(result.status, 1, script + result.stdout);
      includes(result.stdout, `FAIL ${join(dir, "lean-toolchain")} pins ${pinned}, which elan resolves to a release online; pin a release`);
    }
    assert.equal(existsSync(join(dir, "calls")), false);
  }
});

test("Lean preparation reuses ready pins and installs a changed repository pin once", () => {
  const dir = fixture();
  const project = join(dir, "model with spaces");
  const installed = join(dir, "installed");
  const oldPin = "leanprover/lean4:v4.34.0";
  const newPin = leanPin;
  mkdirSync(project);
  writeFileSync(join(project, "lean-toolchain"), oldPin + "\n");
  writeFileSync(installed, oldPin + "\n");
  command(dir, "elan", [
    'printf "%s\\n" "$*" >> "$TASK_TRACE"',
    'case "$1 $2" in',
    '  "toolchain install") printf "%s\\n" "$3" >> "$TASK_INSTALLED" ;;',
    '  "toolchain list") cat "$TASK_INSTALLED" ;;',
    '  *) grep -Fxq "$2" "$TASK_INSTALLED" ;;',
    'esac',
  ].join("\n"));
  const extra = { TASK_INSTALLED: installed };
  assert.equal(run(dir, "setup.sh", ["lean", project], extra).status, 0);
  writeFileSync(join(project, "lean-toolchain"), newPin + "\n");
  const prepared = run(dir, "setup.sh", ["lean", project], extra);
  assert.equal(prepared.status, 0);
  includes(prepared.stdout, "READY Lean " + newPin);
  assert.equal(run(dir, "setup.sh", ["lean", project], extra).status, 0);
  const calls = readFileSync(join(dir, "calls"), "utf8").trim().split("\n");
  assert.deepEqual(calls.filter((line) => line.startsWith("toolchain install")), [
    "toolchain install " + newPin,
  ]);
});

test("Lean preparation reports failure when installation does not produce a working toolchain", () => {
  const dir = fixture();
  const project = join(dir, "model");
  writeLeanProject(project);
  // elan lists the toolchain and installs it, but it does not run.
  command(dir, "elan", [elanListsPin, 'if [ "$1" = "toolchain" ]; then exit 0; fi; exit 1'].join("\n"));
  const result = run(dir, "setup.sh", ["lean", project]);
  assert.equal(result.status, 3);
  excludes(result.stdout, "READY");
  includes(result.stdout, `UNAVAILABLE ${leanPin} does not run after installation`);
});

test("the Lean checker prints multi-line search output whole and ignores error text in output", () => {
  const { result } = leanFixture("lake-search.log");
  assert.equal(result.status, 0);
  includes(result.stdout, " ({ next := 3, consumed := 1 }, { next := 4, consumed := 1 })]\n");
  includes(result.stdout, "/model: 37 declarations checked, no unfinished proof (sorry), no added axiom, kernel replay unavailable");
});

test("the Lean checker fails a build that uses sorry", () => {
  const { result } = leanFixture("lake-sorry.log");
  assert.equal(result.status, 1);
  includes(result.stdout, "1 unfinished proofs (sorry)");
  includes(result.stdout, "warning: Model.lean:69:8: declaration uses `sorry`");
});

test("the Lean checker fails a declaration that the audit finds resting on a declared axiom", () => {
  const { result } = leanFixture("lake-search.log", { audit: "AXIOMS 'bogus' depends on axioms: #[cheat]\n" + audited });
  assert.equal(result.status, 1);
  includes(result.stdout, "1 declarations on an added axiom");
  includes(result.stdout, "AXIOMS 'bogus' depends on axioms: #[cheat]\n");
});

test("the Lean checker fails a definition that the audit finds running other code, also when freezing", () => {
  const replaced = "REPLACED 'Model.take' runs Model.shipped (implemented_by)\n";
  const { check, complete, project, result } = leanFixture("lake-search.log", { audit: replaced + audited });
  assert.equal(result.status, 1);
  includes(result.stdout, `FAIL ${project}: 0 unfinished proofs (sorry), 0 declarations on an added axiom, 1 definitions that run other code, lake exit 0\n${replaced}`);
  const frozen = check(["--freeze"]);
  assert.equal(frozen.status, 1);
  includes(frozen.stdout, replaced);
  const { proof } = JSON.parse(complete(replaced + audited, "--json").stdout).checks.checker;
  assert.deepEqual([proof.status, proof.definitions_that_run_other_code], ["fail", 1]);
});

test("the Lean checker fails when the audit reports no declarations", () => {
  for (const audit of ["error: unknown constant", "AUDITED 0 declarations"]) {
    const { result, complete } = leanFixture("lake-search.log", { audit });
    assert.equal(result.status, 1);
    includes(result.stdout, "the axiom audit did not run or found no declarations:\nmodule Model\nmodule Model.Sub\n" + audit);
    const structured = complete(audit, "--json");
    assert.equal(structured.status, 1, structured.stdout + structured.stderr);
    const { proof } = JSON.parse(structured.stdout).checks.checker;
    assert.equal(proof.audit_exit, 0);
    assert.equal(proof.audit_status, "fail");
  }
});

test("the Lean checker names the exit status of an audit that was killed", () => {
  const { result } = leanFixture("lake-search.log", { audit: "", env: { TASK_AUDIT_EXIT: "137" } });
  assert.equal(result.status, 1);
  includes(result.stdout, "the axiom audit did not run or found no declarations (exit 137):\n");
});

test("the Lean checker builds every project source by path and audits only the modules Lake reports for them", () => {
  const { dir, project, result } = leanFixture("lake-search.log", { audit: "AUDITED 0 declarations" });
  assert.equal(readFileSync(join(dir, "built"), "utf8"), `${project}/Model.lean:olean\n${project}/Model/Sub.lean:olean\n`);
  includes(result.stdout, "module Model\nmodule Model.Sub\nAUDITED 0");
});

test("the Lean checker skips the lock that Emacs keeps beside a file with unsaved edits, and no source or other dangling link", () => {
  const { dir, project, check } = leanFixture("lake-search.log");
  for (const name of [".#Sub.lean", ".#Sub.statements"]) symlinkSync("user@host.1234:1700000000", join(project, "Model", name));
  assert.equal(check().status, 0);
  const built = () => readFileSync(join(dir, "built"), "utf8");
  assert.equal(built(), `${project}/Model.lean:olean\n${project}/Model/Sub.lean:olean\n`);
  writeFileSync(join(project, "Model/.#Kept.lean"), "");
  symlinkSync("../missing/Lost.lean", join(project, "Model/Lost.lean"));
  check();
  for (const name of [".#Kept", "Lost"]) includes(built(), `${project}/Model/${name}.lean:olean\n`);
});

test("the Lean checker gives Lake the sources in a linked folder outside the project", () => {
  const { dir, project, check } = leanFixture("lake-search.log");
  const [shared, input] = [join(dir, "shared"), join(dir, "input")];
  for (const folder of [join(shared, "package/.lake"), input, join(project, ".direnv")]) mkdirSync(folder, { recursive: true });
  // A linked folder can hold a whole package. Its configuration and build folder are not sources.
  for (const source of ["Extra.lean", "package/Package.lean", "package/lakefile.lean", "package/.lake/Old.lean"]) writeFileSync(join(shared, source), "");
  writeFileSync(join(input, "Input.lean"), "");
  // Only Model/Shared leads to new sources. The others lead to a folder already seen, to one that holds the project, or
  // from a hidden folder.
  for (const [target, link] of [[shared, "Model/Shared"], [shared, "../shared/loop"], [".", "Model/loop"], ["Model", "Alias"], ["..", "up"], [input, ".direnv/input"]])
    symlinkSync(target, join(project, link));
  check();
  const sources = ["Model.lean", "Model/Shared/Extra.lean", "Model/Shared/package/Package.lean", "Model/Sub.lean"];
  assert.equal(readFileSync(join(dir, "built"), "utf8"), sources.map((source) => `${project}/${source}:olean\n`).join(""));
});

test("the Lean checker fails when it cannot read a folder of the project", { skip: process.getuid?.() === 0 }, () => {
  const { project, check } = leanFixture("lake-search.log");
  const closed = join(project, "Model/Closed");
  mkdirSync(closed, { mode: 0 });
  const [whole, named] = [check(), check(["Model.lean"])];
  chmodSync(closed, 0o700);
  assert.equal(whole.status, 1);
  assert.equal(whole.stdout, `FAIL ${project}: cannot read ${closed}: Permission denied\n`);
  assert.equal(named.status, 0);
});

test("the Lean checker fails when a checked module imports one of the project's that it did not audit", () => {
  const audit = ["IMPORTED Model", "IMPORTED Model.Sub", "IMPORTED Ghost", "IMPORTED Lean", audited].join("\n");
  const { project, check, result } = leanFixture("lake-search.log", { audit });
  assert.equal(result.status, 1);
  includes(result.stdout, `FAIL ${project}: the audit left out Ghost\n`);
  assert.equal(check(["Model.lean"]).status, 0);
  // A folder name can hold a dot.
  const hidden = join(project, ".lake/build/lib/lean/.h");
  mkdirSync(hidden);
  writeFileSync(join(hidden, "Extra.olean"), "");
  includes(check([], `${audit}\nIMPORTED .h.Extra`).stdout, `FAIL ${project}: the audit left out .h.Extra, Ghost\n`);
});

test("the Lean checker explains a source file that no library owns, without auditing", () => {
  const { dir, result } = leanFixture("lake-unowned.log", { status: 1 });
  assert.equal(result.status, 1);
  includes(result.stdout, "error: unknown module source path `/model/Scratch/Model.lean`\nno library owns that file");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the Lean checker names the minimum Lean version when the pin's Lake has no path targets", () => {
  for (const log of ["lake-no-query.log", "lake-no-path-target.log"]) {
    const { result } = leanFixture(log, { status: 1 });
    assert.equal(result.status, 1);
    includes(result.stdout, `${leanPin} cannot build a module by its source path; pin Lean 4.20.0 or later\n`);
  }
});

test("the Lean checker names a module path outside Lake's build layout instead of auditing it", () => {
  const dir = fixture();
  const project = join(dir, "model");
  writeLeanProject(project);
  writeFileSync(join(project, "Model.lean"), "");
  command(dir, "elan", [
    elanListsPin,
    '[ "$4" = "--version" ] && exit 0',
    '[ "$6" = "query" ] && { echo "/elsewhere/out/Model.olean"; exit 0; }',
    '[ "$7" = printenv ] && { echo "$LEAN_PATH"; exit 0; }',
    'echo audit >> "$TASK_TRACE"; exit 1',
  ].join("\n"));
  const result = run(dir, "lean-check.sh", [project]);
  assert.equal(result.status, 1);
  includes(result.stdout, "cannot identify the module of /elsewhere/out/Model.olean");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the Lean checker fails when Lake fails, without auditing", () => {
  const { dir, result } = leanFixture("lake-search.log", { status: 1 });
  assert.equal(result.status, 1);
  includes(result.stdout, "lake exit 1");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the Lean checker prints Lean's error messages from a failed build whose log goes on after them", () => {
  const { project, result } = leanFixture("lake-error-eval.log", { status: 1 });
  assert.equal(result.status, 1);
  const tail = readFileSync(join(logs, "lake-error-eval.log"), "utf8").trimEnd().split("\n").slice(-40);
  assert.equal(result.stdout, [
    `FAIL ${project}: 0 unfinished proofs (sorry), 0 declarations on an added axiom, lake exit 1`,
    "error: Model/BoundedQueue.lean:76:2: Type mismatch",
    "  rfl",
    "has type",
    "  2 = 2",
    "but is expected to have type",
    "  Invariant w init",
    "... 22 lines left out",
    ...tail,
  ].join("\n") + "\n");
});

test("the Lean checker prints at most 40 lines of error messages before the log's last 40 lines", () => {
  const log = join(fixture(), "lake.log");
  const errors = Array.from({ length: 45 }, (_, i) => `error: Model.lean:${i + 1}:0: Unknown identifier \`x${i}\``);
  const evaluated = ["info: Model.lean:60:0: 0", ...Array.from({ length: 49 }, (_, i) => `${i + 1}`)];
  writeFileSync(log, [...errors, ...evaluated, "error: build failed"].join("\n") + "\n");
  const { result } = leanFixture(log, { status: 1 });
  assert.equal(result.status, 1);
  const shown = result.stdout.trimEnd().split("\n").slice(1);
  assert.deepEqual(shown, [...errors.slice(0, 40), "... 16 lines left out", ...evaluated.slice(-39), "error: build failed"]);
});

test("the Lean checker ends an error message at the next positioned message or build job, not at text inside it", () => {
  const log = join(fixture(), "lake.log");
  const evaluated = ["info: /model/Model/B.lean:5:0: 0", ...Array.from({ length: 45 }, (_, i) => `${i + 1}`)];
  writeFileSync(log, [
    "✖ [2/3] Building Model.A",
    "error: /model/Model/A.lean:3:0: ❌️ Docstring on `#guard_msgs` does not match generated message:",
    "",
    "info: [1, 2, 3]",
    "info: /model/Model/A.lean:4:0: done",
    "error: /model/Model/A.lean:5:0: Unknown identifier `x`",
    "✖ [3/3] Building Model.B",
    "trace: .> lean /model/Model/B.lean",
    ...evaluated,
    "error: build failed",
  ].join("\n") + "\n");
  const { result } = leanFixture(log, { status: 1 });
  assert.equal(result.status, 1);
  assert.deepEqual(result.stdout.trimEnd().split("\n").slice(1), [
    "error: /model/Model/A.lean:3:0: ❌️ Docstring on `#guard_msgs` does not match generated message:",
    "info: [1, 2, 3]",
    "info: /model/Model/A.lean:4:0: done",
    "error: /model/Model/A.lean:5:0: Unknown identifier `x`",
    "... 9 lines left out",
    ...evaluated.slice(-39),
    "error: build failed",
  ]);
});

test("the Lean checker builds and audits only the files it is given, and says so", () => {
  const { dir, project, result } = leanFixture("lake-search.log", { files: ["Model/Sub.lean"] });
  assert.equal(result.status, 0);
  assert.equal(readFileSync(join(dir, "built"), "utf8"), `${project}/Model/Sub.lean:olean\n`);
  includes(result.stdout, `PASS ${project} (Model/Sub.lean only): 37 declarations checked`);
  const missing = leanFixture("lake-search.log", { files: ["Model/Gone.lean"] });
  assert.equal(missing.result.stdout, `FAIL ${missing.project}/Model/Gone.lean does not exist\n`);
});

test("the Lean checker replays the built modules through the kernel when the pin ships leanchecker", () => {
  const { dir, check } = leanFixture("lake-search.log");
  command(dir, "leanchecker", "exit 0");
  const result = check();
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "REPLAYED 2 modules through the Lean kernel\n");
  includes(result.stdout, "no added axiom, kernel replay passed");
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "audit\naudit\nreplay\n");
});

// A toolchain whose lean and leanc build a program that audits as the fixture's lake env does.
function nativeToolchain(dir) {
  const toolchain = join(dir, "toolchain");
  mkdirSync(join(toolchain, "bin"), { recursive: true });
  command(toolchain, "lean", 'echo "lean $*" >> "$TASK_TRACE"; [ "$1" = --stdin ] && [ "$2" = -c ] && tee "$TASK_TRACE.source" > "$3"');
  // leanc compiles C, then links the program.
  command(toolchain, "leanc", [
    'echo "leanc $1" >> "$TASK_TRACE"',
    '[ -z "$TASK_LEANC_ERROR" ] || { echo "$TASK_LEANC_ERROR" >&2; exit 1; }',
    'if [ "$1" = -c ]; then cp "$4" "$3"; exit 0; fi',
    `printf '%s\\n' '#!/bin/bash' 'echo native >> "$TASK_TRACE"' 'sed "s/^/module /" "\${@: -1}"' 'printf "%s\\n" "$TASK_AUDIT"' > "$2"`,
    'chmod +x "$2"',
  ].join("\n"));
  return toolchain;
}

test("the Lean checker builds the analysis once with the pin's compiler into its cache and runs that build", () => {
  // The fixture's first check runs lean-analysis.lean from source, since its toolchain has no leanc.
  const { dir, check, result: source } = leanFixture("lake-search.log");
  const toolchain = nativeToolchain(dir);
  // Building deletes a build that no check has used for a week, and nothing else in the directory.
  const cache = join(dir, "cache");
  mkdirSync(cache);
  const stale = join(cache, "lean-analysis-0000000000000000");
  mkdirSync(stale);
  for (const name of ["lean-analysis", ".agent-formal-verify-analysis"]) {
    writeFileSync(join(stale, name), "");
  }
  const interrupted = join(cache, "lean-analysis-build.abcdefgh");
  mkdirSync(interrupted);
  writeFileSync(join(interrupted, ".agent-formal-verify-analysis"), "");
  for (const name of ["LeanAnalysis.c", "LeanAnalysis.c.tmp53257", "LeanAnalysis-f7d64dd3.o.tmp", "lean-analysis.tmpe1a33ec"]) {
    writeFileSync(join(interrupted, name), "");
  }
  const preserved = ["build.gradle", "lean-analysis-notes.md", "lean-analysis-1111111111111111"];
  for (const name of preserved) writeFileSync(join(cache, name), "keep");
  const neighbors = ["lean-analysis-notes", "lean-analysis-2222222222222222", "lean-analysis-build.ijklmnop"];
  for (const name of neighbors) {
    mkdirSync(join(cache, name));
    writeFileSync(join(cache, name, "report.txt"), "keep");
  }
  writeFileSync(join(cache, neighbors[2], ".agent-formal-verify-analysis"), "");
  const longAgo = new Date("2026-01-01");
  for (const name of readdirSync(cache)) utimesSync(join(cache, name), longAgo, longAgo);
  const linked = join(cache, "lean-analysis-3333333333333333");
  symlinkSync(join(cache, neighbors[0]), linked);
  lutimesSync(linked, longAgo, longAgo);
  const extra = { TASK_PREFIX: toolchain, LEAN_ANALYSIS_CACHE: cache };
  const skill = readdirSync(scripts);
  writeFileSync(join(dir, "calls"), "");
  for (let i = 0; i < 2; i++) {
    const result = check(undefined, undefined, extra);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.equal(result.stdout, source.stdout);
    assert.equal(result.stderr, source.stderr);
  }
  const calls = readFileSync(join(dir, "calls"), "utf8").trim().split("\n");
  assert.equal(calls.filter((line) => line.startsWith("lean --stdin ")).length, 1);
  assert.deepEqual(calls.filter((line) => line.startsWith("leanc ")), ["leanc -c", "leanc -o"]);
  assert.deepEqual(calls.filter((line) => line === "native" || line === "audit"), ["native", "native"]);
  assert.equal(existsSync(stale), false);
  assert.equal(existsSync(interrupted), false);
  for (const name of preserved) assert.equal(readFileSync(join(cache, name), "utf8"), "keep");
  for (const name of neighbors) assert.equal(readFileSync(join(cache, name, "report.txt"), "utf8"), "keep");
  assert.equal(readFileSync(join(linked, "report.txt"), "utf8"), "keep");
  assert.deepEqual(readdirSync(scripts), skill);

  // A failed build runs the analysis from source, with the same output, and says why on stderr.
  rmSync(cache, { recursive: true });
  writeFileSync(join(dir, "calls"), "");
  const failed = check(undefined, undefined, { ...extra, TASK_LEANC_ERROR: "leanc: cannot link" });
  assert.equal(failed.status, 0, failed.stdout + failed.stderr);
  assert.equal(failed.stdout, source.stdout);
  includes(failed.stderr, "[lean] running lean-analysis.lean from source: native build step ");
  includes(failed.stderr, " exited 1\nleanc: cannot link\n");
  assert.deepEqual(readFileSync(join(dir, "calls"), "utf8").trim().split("\n").filter((line) => line === "native" || line === "audit"), ["audit"]);
  assert.deepEqual(readdirSync(cache), []);
});

test("a project-local analysis cache leaves the whole project's Lake targets unchanged", () => {
  const { dir, project, check } = leanFixture("lake-search.log");
  const cache = join(project, ".cache");
  const extra = { TASK_PREFIX: nativeToolchain(dir), LEAN_ANALYSIS_CACHE: cache };
  const targets = () => readFileSync(join(dir, "built"), "utf8").trimEnd().split("\n");
  const expected = targets();
  for (let pass = 0; pass < 2; pass++) {
    const result = check(undefined, undefined, extra);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.deepEqual(targets(), expected);
  }
  const [build] = readdirSync(cache);
  assert.deepEqual(readdirSync(join(cache, build)).sort(), [".agent-formal-verify-analysis", "lean-analysis"]);
  assert.deepEqual(readFileSync(join(dir, "calls.source")), readFileSync(join(scripts, "lean-analysis.lean")));

  // Even a cache-shaped directory can contain a real model with the old helper's name.
  const lookalike = join(cache, "lean-analysis-0123456789abcdef");
  mkdirSync(lookalike);
  const model = join(lookalike, "LeanAnalysis.lean");
  writeFileSync(model, "theorem genuine_model : True := trivial\n");
  const checked = check(undefined, undefined, extra);
  assert.equal(checked.status, 0, checked.stdout + checked.stderr);
  assert.deepEqual(targets(), [...expected, model + ":olean"].sort());
});

test("the Lean checker rebuilds the analysis when the toolchain's libraries or .olean files change and its lean does not", () => {
  const { dir, check, result: source } = leanFixture("lake-search.log");
  const toolchain = nativeToolchain(dir);
  // The program links Lean's libraries from lib/lean and reads the .olean files under it.
  const library = join(toolchain, "lib/lean");
  mkdirSync(join(library, "Lean"), { recursive: true });
  for (const name of ["libLean.a", "Init.olean", "Lean/Elab.olean", "Lean/Elab.ilean"]) writeFileSync(join(library, name), "1");
  const extra = { TASK_PREFIX: toolchain, LEAN_ANALYSIS_CACHE: join(dir, "cache") };
  writeFileSync(join(dir, "calls"), "");
  const builds = () => readFileSync(join(dir, "calls"), "utf8").split("\n").filter((line) => line.startsWith("lean --stdin ")).length;
  const counts = [];
  // Each change grows or adds a file, so it shows in the size even where the clock does not move between writes.
  for (const change of [
    () => {},
    () => {},
    () => writeFileSync(join(library, "libLean.a"), "12"),
    () => writeFileSync(join(library, "Lean/Elab.olean"), "12"),
    () => writeFileSync(join(library, "Lean/Meta.olean"), ""),
    () => writeFileSync(join(library, "Lean/Elab.ilean"), "12"),
  ]) {
    change();
    const result = check(undefined, undefined, extra);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.equal(result.stdout, source.stdout);
    counts.push(builds());
  }
  assert.deepEqual(counts, [1, 1, 2, 3, 4, 4]);
});

test("long Lake steps report their elapsed time on stderr without changing stdout", () => {
  const { dir, project, check } = leanFixture("lake-search.log");
  command(dir, "leanchecker", "exit 0");
  const quick = check();
  const script = [
    "import sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import lean, processes",
    "processes.PROGRESS_DELAY = 0.05",
    "processes.PROGRESS_INTERVAL = 0.05",
    `sys.argv = ['lean.py', 'check', ${JSON.stringify(project)}]`,
    "sys.exit(lean.main())",
  ].join("; ");
  const options = {
    encoding: "utf8",
    env: {
      ...process.env,
      PATH: join(dir, "bin") + ":" + process.env.PATH,
      TASK_TRACE: join(dir, "calls"),
      LEAN_PATH: join(project, ".lake/build/lib/lean"),
      TASK_AUDIT: audited,
      TASK_BUILT: join(dir, "built"),
      TASK_PROJECT: project,
      TASK_DELAY: "0.25",
    },
  };
  const result = spawnSync("python3", ["-B", "-c", script], options);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  for (const label of ["build", "audit", "replay"]) assert.match(result.stderr, new RegExp(`^\\[lean\\] ${label}: \\d+s elapsed$`, "m"));
  includes(result.stdout, "kernel replay passed");
  assert.equal(result.stdout, quick.stdout);
  excludes(quick.stderr, "elapsed");

  const disconnected = disconnectProgress(script, options);
  assert.match(disconnected.stderr, /\[lean\] build: \d+s elapsed/);
  assert.equal(disconnected.status, 0, disconnected.stdout);
  assert.equal(disconnected.stdout, quick.stdout);
});

test("a non-executable leanchecker still triggers replay through its Lean module", () => {
  const { dir, check } = leanFixture("lake-search.log");
  writeFileSync(join(dir, "bin/leanchecker"), "");
  const result = check();
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "kernel replay passed");
});

test("a named Lean replay includes imported project modules once", () => {
  const { dir, check } = leanFixture("lake-search.log");
  command(dir, "leanchecker", "exit 0");
  const audit = ["IMPORTED Model", "IMPORTED Model.Sub", "IMPORTED Lean", audited].join("\n");
  const result = check(["Model/Sub.lean"], audit);
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "REPLAYED 2 modules through the Lean kernel\n");
});

test("the Lean checker fails a module that kernel replay rejects, and names it", () => {
  const { dir, project, check } = leanFixture("lake-search.log");
  command(dir, "leanchecker", "exit 0");
  const result = check([], audited, { TASK_REPLAY: "leanchecker found a problem in Model.Sub" });
  assert.equal(result.status, 1);
  includes(result.stdout, `FAIL ${project}: kernel replay rejected a built module\n`);
  includes(result.stdout, "leanchecker found a problem in Model.Sub\n");
  excludes(result.stdout, "PASS ");
});

test("the Lean checker passes a pin without leanchecker and reports the replay as unavailable", () => {
  const { dir, result } = leanFixture("lake-search.log");
  assert.equal(result.status, 0);
  includes(result.stdout, `UNAVAILABLE kernel replay: ${leanPin} ships no leanchecker\n`);
  includes(result.stdout, "no added axiom, kernel replay unavailable");
  excludes(result.stdout, "REPLAYED");
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "audit\n");
});

test("an unsuccessful prefix lookup or invalid prefix fails before claiming a replay verdict", () => {
  const { dir, check } = leanFixture("lake-search.log");
  const empty = join(dir, "empty");
  mkdirSync(empty);
  for (const env of [{ TASK_PREFIX_STATUS: "17", TASK_PREFIX_ERROR: "lookup failed" }, { TASK_PREFIX: "" }, { TASK_PREFIX: join(dir, "missing") }, { TASK_PREFIX: empty }]) {
    const result = check([], audited, env);
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, "cannot locate " + leanPin + " for kernel replay");
    if (env.TASK_PREFIX_ERROR) includes(result.stdout, env.TASK_PREFIX_ERROR);
    excludes(result.stdout, "PASS ");
    excludes(result.stdout, "ships no leanchecker");
  }
});

test("freezing does not replay", () => {
  const { dir, check } = leanFixture("lake-search.log", { audit: statementAudit(statement("property")) });
  command(dir, "leanchecker", "exit 0");
  const frozen = check(["--freeze", "Model.lean"]);
  assert.equal(frozen.status, 0, frozen.stdout);
  excludes(frozen.stdout, "REPLAYED");
  excludes(readFileSync(join(dir, "calls"), "utf8"), "replay");
});

const witness = (status, theorem, reason = "") => "WITNESS " + JSON.stringify({ status, theorem, reason });

test("a malformed Lean witness never contributes to a completion count", () => {
  const { result } = leanFixture("lake-search.log", { audit: statementAudit(witness("checked", "ok"), "WITNESS checked bad") });
  assert.equal(result.status, 1, result.stdout);
  includes(result.stdout, "invalid witness record from Lean");
  excludes(result.stdout, "PASS ");
});

test("the Lean checker fails a witness that does not state its property's hypotheses, except when freezing", () => {
  const failed = "WITNESS failed Model.step: Model.step.witness must state ∃ (n : Nat), n < 3";
  const audit = statementAudit(statement("property"), witness("checked", "Model.other"),
    witness("failed", "Model.step", "Model.step.witness must state ∃ (n : Nat), n < 3"));
  const { project, check, result } = leanFixture("lake-search.log", { audit });
  assert.equal(result.status, 1);
  includes(result.stdout, `FAIL ${project}: 1 witnesses do not state their property's hypotheses\n`);
  includes(result.stdout, failed + "\n");
  excludes(result.stdout, "PASS ");
  const frozen = check(["--freeze", "Model.lean"]);
  assert.equal(frozen.status, 0, frozen.stdout);
  excludes(frozen.stdout, "WITNESS");
});

test("the Lean checker passes properties without a checked witness and counts each status", () => {
  const lines = [
    "WITNESS absent Model.a: no theorem Model.a.witness states ∃ (n : Nat), n < 3",
    "WITNESS checked Model.b",
    "WITNESS no-hypotheses Model.c",
    "WITNESS unavailable Model.d: the type of hz uses the proof of a hypothesis",
  ];
  const audit = statementAudit(witness("absent", "Model.a", "no theorem Model.a.witness states ∃ (n : Nat), n < 3"),
    witness("checked", "Model.b"), witness("no-hypotheses", "Model.c"),
    witness("unavailable", "Model.d", "the type of hz uses the proof of a hypothesis"));
  const { result } = leanFixture("lake-search.log", { audit });
  assert.equal(result.status, 0, result.stdout);
  for (const line of lines) includes(result.stdout, line + "\n");
  includes(result.stdout, "kernel replay unavailable, 1 witnesses checked, 1 absent, 1 unavailable, 1 properties without hypotheses\n");
});

const stepLedger = ledgerModel("- exact `step` model.c:3: the same increment.");
const step = statement("Model.step", "definition");

test("the Lean completion check requires a witness verdict from the target's audit", () => {
  const { dir, complete } = leanFixture("lake-search.log", { model: stepLedger });
  command(dir, "leanchecker", "exit 0");
  for (const verdict of ["checked", "no-hypotheses", "absent", "unavailable", "failed", ""]) {
    const result = complete(`${verdict ? witness(verdict, "Model.step") + "\n" : ""}${step}\n${audited}`);
    const passing = verdict === "checked" || verdict === "no-hypotheses";
    includes(result.stdout, passing ? "CHECKER PASS" : "CHECKER INCOMPLETE");
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, "MUTATIONS INCOMPLETE");
  }
});

test("Lean completion JSON distinguishes a built proof from its witnesses, ledger and kernel replay", () => {
  const { project, complete } = leanFixture("lake-search.log", { model: stepLedger });
  const evidence = (audit) => {
    const result = complete(`${audit}\n${step}\n${audited}`, "--json");
    assert.equal(result.status, 1, result.stdout + result.stderr);
    return JSON.parse(result.stdout).checks.checker;
  };
  const checked = evidence(witness("checked", "Model.step"));
  assert.equal(checked.status, "unavailable");
  assert.equal(checked.proof.status, "pass");
  assert.equal(checked.statements, "not_checked");
  assert.equal(checked.kernel_replay, "unavailable");
  assert.deepEqual(checked.witnesses, [{ theorem: "Model.step", status: "checked" }]);
  assert.deepEqual(checked.ledgers, [{
    source: `${project}/Model.lean`, status: "recorded",
    entries: [{ class: "exact", declaration: "Model.step", location: "model.c:3", reason: "the same increment." }],
  }]);
  const absent = evidence(witness("absent", "Model.«step: claim»", "no hypothesis witness"));
  assert.equal(absent.status, "fail");
  assert.equal(absent.proof.status, "pass");
  assert.equal(absent.kernel_replay, undefined);
  assert.deepEqual(absent.witnesses, [{ theorem: "Model.«step: claim»", status: "absent", reason: "no hypothesis witness" }]);
  assert.equal(absent.ledgers, undefined);
});

test("a kernel replay that did not finish fails the check, and only a rejection is called one", () => {
  for (const [env, reason, replayed] of [
    [{ TASK_REPLAY: "leanchecker found a problem in Model.Sub" }, "kernel replay rejected a built module", "fail"],
    [{ TASK_REPLAY: "INTERNAL PANIC: out of memory" }, "kernel replay did not finish (exit 1)", "not_checked"],
    [{ TASK_REPLAY_EXIT: "137" }, "kernel replay did not finish (exit 137)", "not_checked"],
  ]) {
    const { dir, project, check, complete } = leanFixture("lake-search.log", { model: stepLedger, env });
    command(dir, "leanchecker", "exit 0");
    const result = check();
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, `FAIL ${project}: ${reason}\nreplaying Model\nreplaying Model.Sub\n${env.TASK_REPLAY ?? ""}`);
    excludes(result.stdout, "PASS ");
    const completion = complete(`${witness("checked", "Model.step")}\n${step}\n${audited}`, "--json");
    assert.equal(completion.status, 1, completion.stdout + completion.stderr);
    const { checker } = JSON.parse(completion.stdout).checks;
    assert.deepEqual([checker.status, checker.reason, checker.kernel_replay], ["fail", reason, replayed]);
  }
});

test("the Lean checker prints each model's approximation ledger with its declarations qualified", () => {
  const model = ledgerModel("- exact `step` model.c:3-5: the same increment", "  and guard.",
    "- under `Model.State` model.c:1: no error path.", "- over `next` model.c:2: a `Nat` for a `uint8_t`.");
  const audit = statementAudit(step, statement("Model.State", "inductive"), statement("Model.State.next", "definition"));
  const { project, result } = leanFixture("lake-search.log", { audit, model });
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, [
    `LEDGER recorded ${project}/Model.lean: 1 exact, 1 over, 1 under, 0 divergent`,
    "LEDGER exact Model.step model.c:3-5: the same increment and guard.",
    "LEDGER under Model.State model.c:1: no error path.",
    "LEDGER over Model.State.next model.c:2: a `Nat` for a `uint8_t`.",
    "UNAVAILABLE kernel replay",
  ].join("\n"));
  includes(result.stdout, "\nPASS ");
  // Model/Sub.lean declares nothing, so it needs no ledger.
  excludes(result.stdout, "LEDGER absent");
});

test("a model without a ledger passes the Lean checker, which says so, and fails completion", () => {
  const { dir, project, result, complete } = leanFixture("lake-search.log",
    { audit: statementAudit(step), model: "/-!\nNo ledger.\n-/\n" });
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, `LEDGER absent ${project}/Model.lean: the header comment has no Approximations section\n`);
  command(dir, "leanchecker", "exit 0");
  const completion = complete(`${witness("checked", "Model.step")}\n${step}\n${audited}`, "--json");
  assert.equal(completion.status, 1, completion.stdout + completion.stderr);
  const { checker } = JSON.parse(completion.stdout).checks;
  assert.equal(checker.status, "fail");
  assert.equal(checker.reason, "the model's header records no Approximations section");
  assert.deepEqual(checker.ledgers, [{ source: `${project}/Model.lean`, status: "absent" }]);
  assert.equal(checker.kernel_replay, undefined);
  const text = complete(`${witness("checked", "Model.step")}\n${step}\n${audited}`);
  includes(text.stdout, `FAIL ${project} (${project}/Model.lean only): the model's header records no Approximations section\n` +
    "Add one headed ## Approximations, with an entry for each construct the model transcribes written as " +
    "- <class> `<declaration>` <path>:<line>: <reason>; the Lean brief explains it.\nCHECKER INCOMPLETE");
});

test("the Lean checker fails a ledger entry that is malformed or names no single declaration, except when freezing", () => {
  const model = ledgerModel(
    "- exact `step` model.c:3: fine.",
    "- unsure `step` model.c:3: an unknown class.",
    "- exact `step`: no location.",
    "- exact `step` model.c:4:",
    "- over `gone` model.c:5: renamed away.",
    "- under `State` model.c:7-6: two candidates and a reversed range.",
    "Text after the entries.",
  );
  const audit = statementAudit(step, statement("Model.State", "inductive"), statement("Model.Old.State", "inductive"));
  const { project, check, result } = leanFixture("lake-search.log", { audit, model });
  assert.equal(result.status, 1, result.stdout);
  const at = (line, problem) => `LEDGER invalid ${project}/Model.lean:${line}: ${problem}`;
  includes(result.stdout, [
    `FAIL ${project}: 1 approximation ledger is malformed or names a declaration the model lacks`,
    at(7, "unknown class unsure; use exact, over, under or divergent"),
    at(8, "write the entry as - <class> `<declaration>` <path>:<line>: <reason>"),
    at(9, "give the entry a reason after the location"),
    at(10, "`gone` names no declaration of the model"),
    at(11, "`State` names 2 declarations, Model.Old.State, Model.State; qualify it"),
    at(11, "model.c:7-6 is not a line or a range of lines"),
    at(12, "text after an entry must be an entry or indented under one"),
  ].join("\n") + "\n");
  excludes(result.stdout, "PASS ");
  const frozen = check(["--freeze", "Model.lean"]);
  assert.equal(frozen.status, 0, frozen.stdout);
  excludes(frozen.stdout, "LEDGER");
});

test("the ledger is the Approximations section of the first /-! comment, which may follow imports and nest comments", () => {
  const audit = statementAudit(step);
  const read = (model) => leanFixture("lake-search.log", { audit, model }).result;
  const nested = read([
    "-- License.", "import Model.Sub", "/-! Header with a /- nested -/ comment.", "### Approximations",
    "- divergent `step` model.c:3: wraps at 255.", "## Notes", "- exact `missing` model.c:9: after the section.", "-/",
    "/-!", "## Approximations", "- exact `missing` model.c:9: in a later comment.", "-/", "",
  ].join("\n"));
  assert.equal(nested.status, 0, nested.stdout);
  includes(nested.stdout, "LEDGER divergent Model.step model.c:3: wraps at 255.\n");
  excludes(nested.stdout, "missing");
  const empty = read(ledgerModel());
  assert.equal(empty.status, 1, empty.stdout);
  includes(empty.stdout, "/Model.lean:4: the Approximations section has no entries; write each as - <class>");
  const twice = read(ledgerModel("- exact `step` model.c:3: once.", "## Approximations", "- exact `step` model.c:3: twice."));
  assert.equal(twice.status, 1, twice.stdout);
  includes(twice.stdout, "/Model.lean:7: a second Approximations section; keep one\n");
});

test("the ledger reads entries under a lower heading and lines indented under an entry, and reports near misses", () => {
  const audit = statementAudit(step, statement("Model.State", "inductive"));
  const read = (...entries) => leanFixture("lake-search.log", { audit, model: ledgerModel(...entries) }).result;
  // A lower heading groups entries, so a stale entry under it still fails.
  const grouped = read("- exact `step` model.c:3: ok.", "### Arithmetic", "- divergent `renamed` model.c:9: stale.");
  assert.equal(grouped.status, 1, grouped.stdout);
  includes(grouped.stdout, "/Model.lean:8: `renamed` names no declaration of the model\n");
  // A line indented under an entry continues it even when it starts with #, and a fence hides a heading.
  const continued = read("- over `State` model.c:1: a `Nat` for the", "  # of pending items.", "",
    "```text", "# not a heading", "```", "- exact `step` model.c:3: after the fence.");
  assert.equal(continued.status, 1, continued.stdout);
  includes(continued.stdout, "/Model.lean:9: keep code fences out of the section, except indented under an entry\n");
  // An indented bullet continues the reason unless it reads as an entry, which counts.
  const nested = read("- over `State` model.c:1: a `Nat` for the", "  # of pending items, so", "  + 1 may pass 255.",
    "  - exact `step` model.c:3: nested.");
  assert.equal(nested.status, 0, nested.stdout);
  includes(nested.stdout, ["LEDGER over Model.State model.c:1: a `Nat` for the # of pending items, so + 1 may pass 255.",
    "LEDGER exact Model.step model.c:3: nested."].join("\n"));
  // An entry in a numbered list, or a location with a column, is reported.
  const numbered = read("- exact `step` model.c:3: ok.", "1. over `State` model.c:1: numbered.", "- exact `step` model.c:3:4: col.");
  assert.equal(numbered.status, 1, numbered.stdout);
  includes(numbered.stdout, "/Model.lean:7: write each entry as - <class> `<declaration>` <path>:<line>: <reason>, " +
    "outside any numbered list or quote\n");
  includes(numbered.stdout, "/Model.lean:8: model.c:3:4: give a line or a range of lines, without a column\n");
  // A fenced example elsewhere in the header, or a /-! inside an earlier comment, is not the ledger.
  const example = leanFixture("lake-search.log", { audit, model: ["/- An old note:", "  /-!", "  ## Approximations",
    "  - exact `gone` model.c:1: stale.", "  -/", "-/", "/-!", "```text", "## Approximations", "- exact `gone` model.c:1: x.",
    "```", "## Approximations", "- exact `step` model.c:3: real.", "-/", ""].join("\n") }).result;
  assert.equal(example.status, 0, example.stdout);
  includes(example.stdout, "LEDGER exact Model.step model.c:3: real.\n");
  excludes(example.stdout, "gone");
  // A fence left open inside an entry ends with the entry.
  const open = read("- exact `step` model.c:3: see", "  ```", "  # code", "- divergent `renamed` model.c:9: stale.");
  assert.equal(open.status, 1, open.stdout);
  includes(open.stdout, "/Model.lean:9: `renamed` names no declaration of the model\n");
  // The section ends at a heading of its own level or higher.
  const ended = read("- exact `step` model.c:3: ok.", "## Notes", "- exact `gone` model.c:9: not an entry.");
  assert.equal(ended.status, 0, ended.stdout);
  excludes(ended.stdout, "gone");
  const near = leanFixture("lake-search.log",
    { audit, model: "/-!\n## **approximations**\n- exact `step` model.c:3: ok.\n-/\n" }).result;
  assert.equal(near.status, 1, near.stdout);
  includes(near.stdout, "/Model.lean:2: write this heading as ## Approximations\n");
  const huge = read(`- exact \`step\` model.c:${"9".repeat(5000)}: too long.`);
  assert.equal(huge.status, 1, huge.stdout);
  includes(huge.stdout, "is not a line or a range of lines\n");
  excludes(huge.stdout + huge.stderr, "Traceback");
});

test("missing Lean project files stay model failures", () => {
  const dir = fixture();
  const result = run(dir, "lean-check.sh", [dir]);
  assert.equal(result.status, 1);
  includes(result.stdout, "FAIL " + dir + " has no lakefile");
  writeFileSync(join(dir, "lakefile.toml"), 'name = "model"\n');
  command(dir, "elan", "exit 0");
  const pin = run(dir, "lean-check.sh", [dir]);
  assert.equal(pin.status, 1);
  includes(pin.stdout, "FAIL " + dir + " has no lean-toolchain pin");
});

test("Lean installation output follows an unavailable result when installation fails", () => {
  const dir = fixture();
  writeFileSync(join(dir, "lean-toolchain"), leanPin + "\n");
  command(dir, "elan", 'if [ "$1" = "toolchain" ]; then echo "install log"; fi; exit 1');
  const result = run(dir, "setup.sh", ["lean", dir]);
  assert.equal(result.status, 3);
  assert.ok(result.stdout.startsWith("UNAVAILABLE "), result.stdout);
  includes(result.stdout, "install log");
});

test("frozen statements work with the existing system Python", () => {
  const audit = statementAudit(statement("property"));
  const { dir, check } = leanFixture("lake-search.log", { audit });
  command(dir, "python3", '/usr/bin/python3 "$@"');
  const frozen = check(["--freeze", "Model.lean"]);
  assert.equal(frozen.status, 0, frozen.stdout + frozen.stderr);
  assert.equal(check(["Model.lean"]).status, 0);
});

test("the Lean checker reports a python3 older than 3.9 as unavailable before building", () => {
  const { dir, check } = leanFixture("lake-search.log");
  command(dir, "python3", "echo 3.8.20\nexit 1");
  const result = check(["Model.lean"]);
  assert.equal(result.status, 3, result.stdout + result.stderr);
  assert.equal(result.stdout, "UNAVAILABLE python3 is Python 3.8.20; install Python 3.9 or later\n");
});

test("lean-check.sh honors TMPDIR, and on SIGTERM stops its build and the processes it started, cleans its temp dir and ends by SIGTERM", async () => {
  const dir = fixture();
  const project = join(dir, "lean");
  const leanTmp = join(dir, "lean-tmp");
  writeLeanProject(project);
  writeFileSync(join(project, "Model.lean"), "def x : Nat := 1\n");
  const readyFile = join(dir, "elan.ready");
  command(dir, "elan", [
    elanListsPin,
    '[ "$4" = "--version" ] && exit 0',
    'sleep 15 &',
    'echo "$$ $!" > "$TASK_READY_FILE"',
    'wait',
  ].join("\n"));
  const start = Date.now();
  const code = await new Promise((resolve) => {
    const child = spawn("bash", [join(scripts, "lean-check.sh"), project], {
      env: { ...process.env, PATH: join(dir, "bin") + ":" + process.env.PATH, TMPDIR: leanTmp, TASK_READY_FILE: readyFile, FORMAL_MIN_FREE_GIB: "0" },
    });
    const timer = setInterval(() => {
      if (existsSync(readyFile) && readFileSync(readyFile, "utf8").endsWith("\n")) {
        clearInterval(timer);
        child.kill("SIGTERM");
      }
    }, 20);
    child.on("close", (exitCode, signalName) => {
      clearInterval(timer);
      resolve({ exitCode, signalName });
    });
  });
  assert.ok(Date.now() - start < 4000, "lean-check.sh waited for child instead of exiting promptly on SIGTERM");
  for (const pid of readFileSync(readyFile, "utf8").trim().split(" ")) assertProcessStopped(Number(pid));
  assert.deepEqual(readdirSync(leanTmp), []);
  assert.equal(code.signalName, "SIGTERM", JSON.stringify(code));
});
