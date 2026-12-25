// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
// One call of every command in the skill, for tests that repeat all of them under one condition of the host or its tools.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { cpSync, mkdirSync, readdirSync, readFileSync, realpathSync, renameSync, writeFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { baseline, cargoToml, compiles, examples, harness, models } from "./baseline-fixture.mjs";
import { command, elanListsPin, fakeEverystate, fakeTlc, fixture, gitEnv, heldCall, leanPin, logs, run, scripts, tlcSuccess, untimed, writeJson } from "./helpers.mjs";
import { kaniBundle, kaniFixture, runKani, rustMutation } from "./kani-fixture.mjs";
import { completeLean, leanAnalysis, leanDecl, leanError, leanMutations, ledger, noStep } from "./lean-mutation-fixture.mjs";

const succeed = (result) => {
  assert.equal(result.status, 0, result.stdout + result.stderr);
  return result.stdout;
};
const digestIn = (result) => succeed(result).match(/([0-9a-f]{64})\n/)[1];

// A spec whose mutation, or whose module, breaks Good and whose reach check has the witness of tlc-reach.log.
const engine = [
  'for last; do :; done',
  'reach=$(sed -n "s/^INVARIANT \\(Reach.*\\)/\\1/p" "${last%/*}/MC.cfg")',
  `[ -z "$reach" ] || { sed "s/ReachNegated/$reach/g" "${join(logs, "tlc-reach.log")}"; exit 12; }`,
  'if grep -q BUG "${last%/*}"/*.tla; then echo "Error: Invariant Good is violated."; exit 12; fi',
  tlcSuccess(),
].join("\n");
function tlaProject(everystate) {
  const dir = fixture();
  const at = (name) => join(dir, name);
  writeFileSync(at("One.tla"), "---- MODULE One ----\nEXTENDS Helper\nStep == x = 1\nSpec == Step\nGood == x <= 1\nFull == x > 0\n====\n");
  writeFileSync(at("Helper.tla"), "---- MODULE Helper ----\n====\n");
  writeFileSync(at("One.matrix"), "spec One.tla\ncheck INVARIANT Good\nreach Full | n=4\nrun n=4 | N=4\n");
  writeFileSync(at("One.mutations"), "mutation change value\ndetects Good\n- x = 1\n+ x = 2 \\* BUG\n");
  writeFileSync(at("tools.jar"), "fake");
  const env = everystate
    ? { TLC_ENGINE: "everystate", EVERYSTATE: fakeEverystate(dir, engine) }
    : { JAVA: fakeTlc(dir, engine), TLC_JAR: at("tools.jar") };
  return { dir, at, env };
}

function tla(launch, everystate = false) {
  const project = tlaProject(everystate);
  return heldCall(() => launch(project));
}

const git = (dir, ...args) => succeed(spawnSync("git", ["-C", dir, ...args], { encoding: "utf8", env: gitEnv })).trim();
function commit(dir, message) {
  git(dir, "add", "-A");
  git(dir, "commit", "-m", message);
  return git(dir, "rev-parse", "HEAD");
}

function contract(dir) {
  const cases = join(dir, "cases.json");
  writeJson(cases, { sample: { input: 1, expected: 1 } });
  return [cases, digestIn(run(dir, "contract.py", ["record", cases])), "--", command(dir, "probe", "echo reading the cases >&2\ncat")];
}

const free = ["--new", "--no-fixes", "--no-contract", "none"];

function lean(launch) {
  const outcomes = [{ text: ":= n\n", analysis: leanAnalysis([leanDecl("Step.property", 2)], [leanError(2)]) }];
  return heldCall(() => leanMutations("def step (n : Nat) : Nat := n + 1\n" + ledger, ["Step.property"],
    leanAnalysis([leanDecl("Step.property", 2)]), noStep, outcomes, {}, (dir, script, [mutations], env) => {
      command(dir, "leanchecker", "exit 0");
      return launch(dir, mutations, env);
    }));
}

function rust(launch) {
  const { dir, name } = kaniFixture("failure");
  const mutations = rustMutation(dir, name);
  return heldCall(() => launch(dir, mutations));
}

// The shipped Lean template with a Lean that refuses to analyze it, so that no command reaches a verdict.
function refused(script, claim, args = () => []) {
  const dir = fixture();
  cpSync(join(examples, "lean-template"), dir, { recursive: true });
  writeFileSync(join(dir, "lean-toolchain"), leanPin + "\n");
  writeJson(join(dir, "claim.json"), { version: 1, mutation: "one edit", theorem: "BoundedQueue.push_bounded", ...claim });
  for (const name of ["lean", "lake", "leanchecker"]) command(dir, name, "exit 0");
  command(dir, "elan", [
    elanListsPin,
    `[ "$4" = --print-prefix ] && { echo "${dir}"; exit 0; }`,
    '[ "$4" != --run ] || { echo "uncaught exception: expected café ≤ 4" >&2; exit 1; }',
  ].join("\n"));
  return heldCall(() => run(dir, script, [join(dir, "Model/BoundedQueue.mutations"), join(dir, "claim.json"), ...args(dir)]));
}

// Each command by name: how to build its fixture and call it, its exit status when that is not 0, inPlace when it needs
// no temporary folder, and ownFolders when it refuses a file whose folder is a link out of the project.
export const commands = {
  "setup.sh tla with TLC": { call: () => tla(({ dir, env }) => run(dir, "setup.sh", ["tla"], env)) },
  "setup.sh tla with everystate": { call: () => tla(({ dir, env }) => run(dir, "setup.sh", ["tla"], env), true) },
  "setup.sh lean": { call: () => lean((dir, _mutations, env) => run(dir, "setup.sh", ["lean", join(dir, "lean")], env)) },
  "setup.sh rust": { call: () => heldCall(() => runKani(kaniBundle(), "setup.sh", ["rust"])) },
  "setup.sh storage": { call: () => heldCall(() => run(fixture(), "setup.sh", ["storage"])) },
  "tlc-matrix.sh with TLC": { call: () => tla(({ dir, at, env }) => run(dir, "tlc-matrix.sh", [at("One.matrix")], env)) },
  "tlc-matrix.sh with everystate": { call: () => tla(({ dir, at, env }) => run(dir, "tlc-matrix.sh", [at("One.matrix")], env), true) },
  "mutate.py for TLA+": { call: () => tla(({ dir, at, env }) => run(dir, "mutate.py", [at("One.mutations")], env)) },
  "mutate.py for Lean": { call: () => lean((dir, mutations, env) => run(dir, "mutate.py", [mutations], env)) },
  "mutate.py for Rust": { call: () => rust((dir, mutations) => runKani(dir, "mutate.py", [mutations])) },
  "complete.py for TLA+": { call: completeTla },
  "complete.py --json for TLA+": { call: () => completeTla("--json") },
  "complete.py for Lean": { call: () => lean((dir, mutations, env) => completeLean(dir, mutations, env, ["Step.property"])) },
  "complete.py for Rust": { call: () => rust((dir) => runKani(dir, "complete.py", [join(dir, "src/lib.rs"), ...free])) },
  "lean-check.sh": { call: () => lean((dir, _mutations, env) => run(dir, "lean-check.sh", [join(dir, "lean")], env)) },
  "lean-check.sh --freeze": { call: () => lean((dir, _mutations, env) => run(dir, "lean-check.sh", [join(dir, "lean"), "--freeze", "Model/Step.lean"], env)) },
  "kani-check.sh": { call: () => rust((dir) => runKani(dir, "kani-check.sh", [dir])) },
  "baseline.py record": { call: recordAgain },
  "baseline.py compare": { call: compare },
  "baseline.py move": { inPlace: true, ownFolders: true, call: move },
  "contract.py record": { inPlace: true, call: recordContract },
  "contract.py check": { inPlace: true, call: checkContract },
  "sync.py": { inPlace: true, ownFolders: true, call: sync },
  "compare-steps.py": { call: compareSteps },
  "trace-check.py": { call: () => tla(({ dir, at, env }) => run(dir, "trace-check.py", [at("One.tla"), "1"], env)) },
  "tlc_trace.py": { inPlace: true, call: reduceTrace },
  "try-changes.py": { call: () => tla(({ dir, at, env }) => run(dir, "try-changes.py", [at("One.tla")], env)) },
  "refute.py": { status: 4, ownFolders: true, call: () => refused("refute.py", { inputs: [1] }) },
  "search-lean.py": { status: 4, ownFolders: true, call: () => refused("search-lean.py", { inputs: [[0, 1]] }, (dir) => ["--out", join(dir, "found.json")]) },
};

// The scripts that no caller starts by name, each with the command that reaches it.
export const within = {
  "comparison_driver.py": "compare-steps.py",
  "kani.py": "kani-check.sh",
  "lean.py": "lean-check.sh",
  "storage.py": "setup.sh storage",
  "tlc.py": "tlc-matrix.sh with TLC",
};

// A completion with a compared baseline, a replayed fix and a caller contract.
function completeTla(...options) {
  const { dir, at, env } = tlaProject();
  git(dir, "init");
  const fix = commit(dir, "Fix the guard");
  writeFileSync(at("One.mutations"), readFileSync(at("One.mutations"), "utf8").replace("change value", `change value (${fix})`));
  const saved = [at("record.json"), digestIn(run(dir, "baseline.py", ["record", at("record.json"), at("One.matrix")]))];
  const args = [at("One.tla"), ...options, "--baseline", ...saved, "--fix", fix, "--reach", "Full", "--contract", ...contract(dir)];
  return heldCall(() => run(dir, "complete.py", args, env));
}

function recorded() {
  const files = models(), rust = join(files.dir, "src/lib.rs");
  mkdirSync(join(files.dir, "src"));
  writeFileSync(join(files.dir, "Cargo.toml"), cargoToml);
  writeFileSync(rust, harness);
  compiles(files.dir, rust, ["a"]);
  succeed(baseline(files.dir, "record", files.record, files.matrix, files.statements, rust));
  return { ...files, rust };
}

function recordAgain() {
  const { dir, record, matrix, statements, rust } = recorded();
  return heldCall(() => baseline(dir, "record", record + ".new", matrix, statements, rust));
}

function compare() {
  const { dir, record } = recorded();
  return heldCall(() => baseline(dir, "compare", record));
}

function move() {
  const { dir, record, statements } = recorded();
  const moved = join(dir, "lean/Moved.statements");
  renameSync(statements, moved);
  return heldCall(() => baseline(dir, "move", record, statements, moved));
}

function recordContract() {
  const dir = fixture();
  const [cases] = contract(dir);
  return heldCall(() => run(dir, "contract.py", ["record", cases]));
}

function checkContract() {
  const dir = fixture();
  const args = contract(dir);
  return heldCall(() => run(dir, "contract.py", ["check", ...args]));
}

function reduceTrace() {
  const dir = fixture();
  cpSync(join(logs, "tlc-reach.log"), join(dir, "tlc.log"));
  return heldCall(() => run(dir, "tlc_trace.py", [join(dir, "tlc.log")]));
}

function sync() {
  const dir = fixture();
  git(dir, "init");
  mkdirSync(join(dir, "src"));
  writeFileSync(join(dir, "src/queue.c"), "int step(int n) { return n; }\n");
  const start = commit(dir, "Add the source");
  writeFileSync(join(dir, "One.tla"), `Source read at ${start}\n`);
  commit(dir, "Add the model");
  writeFileSync(join(dir, "src/queue.c"), "int step(int n) { return n + 1; }\n");
  commit(dir, "Change the step");
  return heldCall(() => run(dir, "sync.py", [join(dir, "One.tla"), "--source", join(dir, "src/queue.c"), "--name", "step"]));
}

function compareSteps() {
  const dir = fixture();
  const side = (name) => {
    writeFileSync(join(dir, `${name}.py`), `def run(data, side):
    return {"settings": data["settings"], "tools": {}, "results": [
        {"input": case, "outcome": "accepted", "value": 1, "post": case["pre"]} for case in data["cases"]]}
`);
    return { root: dir, files: [`${name}.py`] };
  };
  writeJson(join(dir, "cases.json"), {
    version: 1, widths: { input: 16, output: 32 }, constants: {}, sources: { code: side("code"), model: side("model") },
    settings: { code: {}, model: {} }, cases: [{ id: "first", operation: "step", pre: [0], arguments: [2] }],
  });
  return heldCall(() => run(dir, "compare-steps.py",
    [join(dir, "cases.json"), "--code", join(dir, "code.py"), "--model", join(dir, "model.py"), "--json"]));
}

export const skill = dirname(scripts);

// Call make with TMPDIR set to a folder, so that the fixtures it builds are named through that folder.
function below(folder, make) {
  const before = process.env.TMPDIR;
  if (folder) process.env.TMPDIR = folder;
  try {
    return make();
  } finally {
    if (before === undefined) delete process.env.TMPDIR;
    else process.env.TMPDIR = before;
  }
}

// What a run printed, without the paths of its fixtures, commit names, digests and times, and without what it says about
// free space.
function stable(text, paths) {
  text = text.replace(/^(WARN low free space|EXTERNAL_VOLUME ).*\n/gm, "");
  for (const [label, path] of Object.entries(paths)) {
    for (const spelling of [realpathSync(path), path].flatMap((name) => [`'${name}'`, name, name.replaceAll("é", "\\u00e9")])) {
      text = text.replaceAll(spelling, label);
    }
  }
  text = text.replace(/\/\S*\/formal-tools-\w+/g, "<dir>");
  return untimed(text).replace(/\b[0-9a-f]{40}([0-9a-f]{24})?\b/g, "<hash>").replace(/[\d.]+ GiB/g, "<n> GiB");
}

// Run a command of the table under a setting and return what it did. change edits the fixture before the run and may
// return variables for it.
export async function outcome(name, { before = "", streams = "", env = {}, folder, cwd, change, installed = skill } = {}) {
  const place = folder?.();
  const { dir, argv: [program, script, ...args], env: own } = below(place, commands[name].call);
  const more = change?.(dir);
  const temporary = join(below(place, fixture), "tmp");
  mkdirSync(temporary);
  const copy = join(installed, relative(skill, script));
  const child = spawn("bash", ["-c", `${before} exec "$@" ${streams}`, "bash", program, cwd ? relative(cwd, copy) : copy, ...args], {
    cwd,
    env: { ...gitEnv, ...Object.fromEntries(Object.entries(own).filter(([variable]) => !variable.startsWith("GIT_"))), TMPDIR: temporary, ...env, ...more },
  });
  const printed = { stdout: "", stderr: "" };
  for (const stream of ["stdout", "stderr"]) child[stream].setEncoding("utf8").on("data", (text) => { printed[stream] += text; });
  const status = await new Promise((resolve) => child.on("close", (code, signal) => resolve(code ?? signal)));
  return { status, stdout: stable(printed.stdout, { "<dir>": dir, "<tmp>": temporary }), stderr: printed.stderr, left: readdirSync(temporary) };
}

// Do work for each item, four at a time.
export async function eachOf(items, work) {
  const waiting = [...items];
  await Promise.all(Array.from({ length: 4 }, async () => { while (waiting.length) await work(waiting.shift()); }));
}
