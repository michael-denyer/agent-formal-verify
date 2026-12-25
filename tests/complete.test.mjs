// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, mkdirSync, readFileSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { basename, join } from "node:path";
import { afterEach, test } from "node:test";
import { excludes, fakeEverystate, fixture, gitEnv, includes, locales, removeFixtures, run, scripts, statePredicate, tlcSuccess } from "./helpers.mjs";

import { freshProbe, observedWindow, variants } from "./window-fixture.mjs";

afterEach(removeFixtures);

const spec = (name) => `---- MODULE ${name} ----\nStep == x = 1\nSpec == Step\nGood == x <= 1\nFull == x > 0\n====\n`;
const section = (name, reach = "") => `spec ${name}.tla\ncheck INVARIANT Good\n${reach}run n=4 | N=4\n`;
const mutation = (label) => `mutation ${label}\ndetects Good\n- x = 1\n+ x = 2 \\* BUG\n`;
const noContract = ["--no-contract", "checker fixture has no caller contract"];

function queue(python = "python3", pythonArgs = []) {
  const dir = realpathSync(fixture());
  const model = join(dir, "One.tla"), matrix = join(dir, "One.matrix"), mutations = join(dir, "One.mutations");
  writeFileSync(model, spec("One"));
  writeFileSync(matrix, section("One", "reach Full | n=4\n"));
  writeFileSync(mutations, mutation("change value"));
  const everystate = fakeEverystate(dir, [
    'for last; do :; done',
    'inv=$(sed -n "s/^INVARIANT \\(Reach.*\\)/\\1/p" "$cfg")',
    '[ -z "$inv" ] || { echo "Error: Invariant $inv is violated by the initial state:"; exit 12; }',
    'if grep -q BUG "$last"; then echo "Error: Invariant Good is violated."; exit 12; fi',
    tlcSuccess(),
  ].join("\n"));
  const complete = (args, extra = {}) => spawnSync(python, [...pythonArgs, join(scripts, "complete.py"), model, ...args], {
    cwd: dir, encoding: "utf8", env: { ...gitEnv, TLC_ENGINE: "everystate", EVERYSTATE: everystate, ...extra },
  });
  return { dir, model, matrix, mutations, complete };
}

function status(outcome, code, ...evidence) {
  assert.equal(outcome.status, code, outcome.stdout + outcome.stderr);
  for (const line of evidence) includes(outcome.stdout, line);
  if (code !== 0) assert.doesNotMatch(outcome.stdout, /^COMPLETE /m);
}

function report(outcome, code) {
  assert.equal(outcome.status, code, outcome.stdout + outcome.stderr);
  assert.equal(outcome.stdout.trim().split("\n").length, 1);
  const parsed = JSON.parse(outcome.stdout);
  assert.equal(parsed.schema_version, 1);
  return parsed;
}

test("completion JSON on system Python records the named spec's runs and reach, with diagnostics on stderr", () => {
  const { dir, model, matrix, complete } = queue("/usr/bin/python3");
  const args = ["--json", "--new", "--no-fixes", "--reach", "Full", ...noContract];
  const result = complete(args);
  const payload = report(result, 0);
  includes(result.stderr, "CHECKER PASS");
  includes(result.stderr, `COMPLETE ${model}`);
  assert.equal(payload.target, model);
  assert.equal(payload.language, "tla");
  assert.equal(payload.status, "complete");
  const { checker, reach, mutations, replay, baseline, contract } = payload.checks;
  assert.match(checker.engine, /everystate/i);
  assert.deepEqual(checker.runs.map(({ spec, run, status }) => [spec, run, status]), [[model, "n=4", "pass"]]);
  assert.equal(checker.runs[0].search_finished, true);
  assert.deepEqual(checker.reaches.map(({ transitions }) => transitions), [0]);
  assert.equal(checker.reaches[0].search_finished, false);
  assert.deepEqual(reach.required, [{ operator: "Full", status: "witness" }]);
  assert.equal(mutations.results[0].outcome, "detected");
  assert.deepEqual(mutations.results[0].causes, [{ kind: "property_counterexample", check: "Good", run: "n=4",
    spec: model, module_path: model, constants: "N=4", search_finished: false,
    violation: { kind: "Invariant", name: "Good", initial: false } }]);
  assert.deepEqual(mutations.uncovered, []);
  for (const skipped of [replay, baseline, contract]) assert.equal(skipped.status, "not_required");

  writeFileSync(join(dir, "Other.tla"), spec("Other"));
  writeFileSync(matrix, section("One") + section("Other", "reach Full | n=4\n"));
  const other = report(complete(args), 1);
  assert.equal(other.status, "incomplete");
  assert.equal(other.checks.reach.required[0].status, "missing");
  assert.equal(other.checks.checker.reaches[0].spec, join(dir, "Other.tla"));
  assert.equal(other.checks.checker.reaches[0].status, "witness");

  writeFileSync(matrix, section("One", "reach Full | n=4\n"));
  const unavailable = report(complete(args, { TLC_ENGINE: "missing-engine" }), 3);
  assert.equal(unavailable.status, "unavailable");
  assert.equal(unavailable.checks.checker.status, "unavailable");
  assert.match(unavailable.checks.checker.reason, /TLC_ENGINE/);
  assert.deepEqual(unavailable.checks.checker.runs, []);
  assert.equal(unavailable.checks.reach.required[0].status, "unavailable");
  assert.deepEqual(unavailable.checks.mutations.results, []);
  assert.equal(unavailable.checks.mutations.uncovered, undefined);

  rmSync(model);
  const missing = report(complete(args), 1);
  assert.equal(missing.checks.checker.status, "not_checked");
  assert.match(missing.checks.checker.reason, /target .* is missing/);
  assert.equal(missing.checks.mutations.status, "not_checked");
});

test("completion JSON survives a Unicode diagnostic with strict ASCII stderr", () => {
  const strictStderr = [
    "import runpy, sys",
    "from pathlib import Path",
    "sys.stderr.reconfigure(encoding='ascii', errors='strict')",
    "sys.argv.pop(0)",
    "sys.path.insert(0, str(Path(sys.argv[0]).parent))",
    "runpy.run_path(sys.argv[0], run_name='__main__')",
  ].join("\n");
  const reason = "∀ inputs are unconstrained in this fixture";
  const args = ["--new", "--no-fixes", "--reach", "Full", "--no-contract", reason];
  const ascii = queue("python3", ["-B", "-c", strictStderr]).complete(["--json", ...args]);
  assert.equal(report(ascii, 0).checks.contract.reason, reason);
  includes(ascii.stderr, String.raw`CONTRACT NOT REQUIRED \u2200 inputs`);

  const utf8 = queue();
  const json = utf8.complete(["--json", ...args], { PYTHONIOENCODING: "utf-8" });
  assert.equal(report(json, 0).checks.contract.reason, reason);
  includes(json.stderr, "CONTRACT NOT REQUIRED " + reason);
  status(utf8.complete(args), 0, "CONTRACT NOT REQUIRED " + reason);
});

test("completion JSON records unfinished everystate searches as incomplete", () => {
  const { dir, complete } = queue();
  const args = ["--json", "--new", "--no-fixes", "--reach", "Full", ...noContract];
  const payload = report(complete(args, { EVERYSTATE: fakeEverystate(dir, tlcSuccess(4, 4, 1)) }), 1);
  assert.equal(payload.status, "incomplete");
  const { checker, reach } = payload.checks;
  for (const result of [...checker.runs, ...checker.reaches]) {
    assert.equal(result.status, "incomplete");
    assert.equal(result.search_finished, false);
    includes(result.detail, "1 state left on queue");
    assert.equal(result.states, undefined);
  }
  assert.deepEqual(reach.required, [{ operator: "Full", status: "failed" }]);
});

test("completion JSON names an everystate that ends without an error line, with its exit status", () => {
  const { dir, complete } = queue();
  const args = ["--json", "--new", "--no-fixes", "--reach", "Full", ...noContract];
  const payload = report(complete(args, { EVERYSTATE: fakeEverystate(dir, "kill -KILL $$") }), 1);
  assert.equal(payload.status, "incomplete");
  const { runs, reaches } = payload.checks.checker;
  assert.deepEqual([...runs, ...reaches].map(({ status, detail }) => [status, detail]), [
    ["fail", "everystate exited -9"],
    ["incomplete", "everystate did not complete the reach check: everystate exited -9"],
  ]);
});

test("an empty matrix instance blocks completion even when another instance passes", () => {
  const { dir, matrix, mutations, complete } = queue();
  writeFileSync(matrix, section("One", "reach Full | n=4\nreach Full | n=0\n") + "run n=0 | N=0\n");
  writeFileSync(mutations, mutation("change value").replace("detects Good\n", "detects Good\nonly n=4\n"));
  const checker = fakeEverystate(dir, [
    `if grep -q "N = 0" "$cfg"; then ${tlcSuccess(0)}; exit 0; fi`,
    'for last; do :; done',
    'inv=$(sed -n "s/^INVARIANT \\(Reach.*\\)/\\1/p" "$cfg")',
    '[ -z "$inv" ] || { echo "Error: Invariant $inv is violated by the initial state:"; exit 12; }',
    'if grep -q BUG "$last"; then echo "Error: Invariant Good is violated."; exit 12; fi',
    tlcSuccess(),
  ].join("\n"));
  const args = ["--json", "--new", "--no-fixes", "--reach", "Full", ...noContract];
  const payload = report(complete(args, { EVERYSTATE: checker }), 1);
  assert.equal(payload.status, "incomplete");
  const { checker: evidence, reach } = payload.checks;
  assert.deepEqual(evidence.runs.map(({ status, states }) => [status, states]), [["pass", 4], ["incomplete", 0]]);
  assert.deepEqual(evidence.reaches.map(({ status }) => status), ["witness", "incomplete"]);
  assert.deepEqual(evidence.reaches.map(({ transitions }) => transitions), [0, undefined]);
  for (const result of [evidence.runs[1], evidence.reaches[1]]) {
    assert.equal(result.states, 0);
    assert.equal(result.search_finished, true);
    includes(result.detail, "found no initial states");
  }
  assert.deepEqual(reach.required, [{ operator: "Full", status: "failed" }]);
  assert.equal(payload.checks.mutations.status, "pass");
});

test("a target that checks a state predicate as a property stays incomplete when a mutation of Init is detected", () => {
  const { dir, matrix, complete } = queue();
  writeFileSync(matrix, section("One").replace("INVARIANT", "PROPERTY"));
  const engine = fakeEverystate(dir, [
    'for last; do :; done',
    'if grep -q BUG "$last"; then echo "Error: Property Good is violated by the initial state:"; exit 12; fi',
    tlcSuccess(),
  ].join("\n"));
  const args = ["--new", "--no-fixes", "--no-reach", "no blocking state", ...noContract];
  const refused = "everystate checks a state predicate under PROPERTIES in the initial states only; check Good under INVARIANTS";
  status(complete(args, { EVERYSTATE: engine, FAKE_LEVEL: statePredicate["everystate 0.4.6"] }), 1,
    `${refused}\n`, "CHECKER INCOMPLETE", `FAIL unmutated model did not pass Good: FAIL One n=4: ${refused}\n`);
  status(complete(args, { EVERYSTATE: engine }), 0, "CHECKER PASS", "DETECTED change value: Good fails in run 'n=4'", "COMPLETE ");
});

test("TLA+ completion distinguishes lost reach, action notes and rejected mutation input", () => {
  const { dir, model, matrix, mutations, complete } = queue();
  writeFileSync(matrix, section("One", "reach Full | n=4\n"));
  writeFileSync(mutations, mutation("change value") + mutation("lose reach").replace("detects Good", "detects reach:Full"));
  const engine = (reject = false) => fakeEverystate(dir, [
    'for last; do :; done',
    'inv=$(sed -n "s/^INVARIANT \\(Reach.*\\)/\\1/p" "$cfg")',
    'if grep -q BUG "$(dirname "$last")/One.tla"; then',
    '  [ -z "$inv" ] || { ' + tlcSuccess() + '; exit 0; }',
    reject ? '  echo "Error: Could not parse the mutated specification."; exit 1' : '  echo "Error: Invariant Good is violated."; exit 12',
    'fi',
    '[ -z "$inv" ] || { echo "Error: Invariant $inv is violated by the initial state:"; exit 12; }',
    tlcSuccess(),
  ].join("\n"), "0.4.6", tlcSuccess());
  const args = ["--json", "--new", "--no-fixes", "--reach", "Full", ...noContract];
  const completeResult = complete(args, { EVERYSTATE: engine() });
  const { checker, mutations: { results } } = report(completeResult, 0).checks;
  assert.deepEqual(results[1].causes, [{ kind: "reach_lost", check: "reach:Full", run: "n=4",
    spec: model, module_path: model, constants: "N=4", search_finished: true, states: 4 }]);
  assert.equal(checker.actions[0].status, "note");
  includes(completeResult.stderr, "NOTE One actions: not checked");

  const rejected = report(complete(args, { EVERYSTATE: engine(true) }), 1).checks.mutations;
  assert.deepEqual(rejected.results.map(({ outcome, causes }) => [outcome, causes]), [["error", undefined]]);
});

test("TLA+ checker and mutation causes agree on each run's module context, even for an empty run label", () => {
  const { dir, model, matrix, complete } = queue();
  const context = join(dir, "context"), module = join(context, "One.tla");
  mkdirSync(context);
  symlinkSync(model, module);
  writeFileSync(matrix, [
    "spec One.tla", "check INVARIANT Good", "run named |",
    "spec context/One.tla", "check INVARIANT Good", "run | N=2",
  ].join("\n") + "\n");
  const args = ["--json", "--new", "--no-fixes", "--no-reach", "synthetic", ...noContract];
  const { checker, mutations } = report(complete(args), 0).checks;
  const provenance = ({ spec, module_path, run, constants }) => ({ spec, module_path, run, constants });
  assert.deepEqual(checker.runs.map(provenance), [
    { spec: model, module_path: model, run: "named", constants: "" },
    { spec: model, module_path: module, run: "", constants: "N=2" },
  ]);
  assert.deepEqual(mutations.results[0].causes.map(provenance), checker.runs.map(provenance));
  assert.equal(checker.actions.length, 2);
  for (const action of checker.actions) {
    assert.equal(Object.hasOwn(action, "run"), false);
    assert.equal(Object.hasOwn(action, "constants"), false);
  }
});

test("completion checks the requested spec's reach, with a scoped opt-out", () => {
  const { dir, model, matrix, complete } = queue();
  const args = ["--new", "--no-fixes", ...noContract];
  status(complete([...args, "--reach", "Full"]), 0, "REACH Full CHECKED", "MUTATIONS PASS", `COMPLETE ${model}`);
  status(complete(args), 2);
  writeFileSync(join(dir, "Other.tla"), spec("Other"));
  writeFileSync(matrix, section("One") + section("Other", "reach Full | n=4\n"));
  status(complete([...args, "--reach", "Full"]), 1, "CHECKER PASS", "required reach Full", `INCOMPLETE ${model}`);
  status(complete([...args, "--no-reach", "one stateless operation"]), 0, "REACH NOT REQUIRED", `COMPLETE ${model}`);
});

test("completion of a linked spec uses the matrix and mutations beside the link when it has its own", () => {
  const { dir, model, matrix, mutations, complete } = queue();
  const shared = join(dir, "shared"), args = ["--new", "--no-fixes", "--reach", "Full", ...noContract];
  mkdirSync(shared);
  renameSync(model, join(shared, "One.tla"));
  symlinkSync("shared/One.tla", model);
  status(complete(args), 0, "REACH Full CHECKED", "MUTATIONS PASS", `COMPLETE ${model}`);
  cpSync(matrix, join(shared, "One.matrix"));
  cpSync(mutations, join(shared, "One.mutations"));
  writeFileSync(matrix, section("One"));
  status(complete(args), 1, "required reach Full", `INCOMPLETE ${model}`);
  rmSync(matrix);
  status(complete(args), 0, `COMPLETE ${join(shared, "One.tla")}`);
  symlinkSync("shared/One.matrix", matrix);
  status(complete(args), 0, `COMPLETE ${join(shared, "One.tla")}`);
});

test("completion refuses a linked spec that has a different module beside it than the file that it leads to", () => {
  const { dir, model, matrix, mutations, complete } = queue();
  const shared = join(dir, "shared"), args = ["--new", "--no-fixes", "--reach", "Full", ...noContract];
  const helper = (folder, value) => writeFileSync(join(folder, "Helper.tla"), `---- MODULE Helper ----\nValue == ${value}\n====\n`);
  mkdirSync(shared);
  writeFileSync(model, spec("One").replace("MODULE One ----\n", "$&EXTENDS Helper\n"));
  for (const path of [model, matrix, mutations]) {
    renameSync(path, join(shared, basename(path)));
    symlinkSync(`shared/${basename(path)}`, path);
  }
  helper(shared, 1);
  helper(dir, 1);
  status(complete(args), 0, `COMPLETE ${join(shared, "One.tla")}`);
  helper(dir, 2);
  status(complete(args), 1, `${model} is a link to ${join(shared, "One.tla")}, which goes with ${join(shared, "Helper.tla")} `
    + `and not with ${join(dir, "Helper.tla")}; `, `INCOMPLETE ${join(shared, "One.tla")}`);
});

test("completion refuses a matrix link that would run a different spec", () => {
  const { dir, model, matrix, complete } = queue();
  const foreign = join(dir, "elsewhere"), foreignMatrix = join(foreign, "One.matrix");
  mkdirSync(foreign);
  writeFileSync(join(foreign, "One.tla"), spec("One"));
  writeFileSync(foreignMatrix, section("One", "reach Full | n=4\n"));
  rmSync(matrix);
  symlinkSync(foreignMatrix, matrix);
  const record = join(dir, "foreign.json");
  const recorded = run(dir, "baseline.py", ["record", record, foreignMatrix]);
  assert.equal(recorded.status, 0, recorded.stdout + recorded.stderr);
  const digest = recorded.stdout.match(/ ([0-9a-f]{64})\n/)[1];
  status(complete(["--new", "--no-fixes", "--reach", "Full", ...noContract]), 1, "resolves outside the target's directory");
  status(complete(["--baseline", record, digest, "--no-fixes", "--no-reach", "stateless", ...noContract]), 1,
    "resolves outside the target's directory", `INCOMPLETE ${model}`);
});

test("completion requires current mutation coverage", () => {
  const { matrix, mutations, complete } = queue();
  const args = ["--new", "--no-fixes", "--reach", "Full", ...noContract];
  writeFileSync(matrix, section("One", "check INVARIANT Other\nreach Full | n=4\n"));
  status(complete(args), 1, "CHECKER PASS", "UNCOVERED Other", "MUTATIONS INCOMPLETE");
  rmSync(mutations);
  status(complete(args), 1, "MUTATIONS INCOMPLETE", `${mutations} does not exist`);
});

test("completion needs a fresh detection for the specific historical fix", () => {
  const { dir, model, mutations, complete } = queue();
  const git = (...args) => {
    const result = spawnSync("git", args, { cwd: dir, env: gitEnv, encoding: "utf8" });
    assert.equal(result.status, 0, result.stderr);
    return result.stdout.trim();
  };
  git("init", "-q");
  git("commit", "--allow-empty", "-qm", "Fix the guard");
  const hash = git("rev-parse", "HEAD");
  const args = ["--new", "--reach", "Full", "--fix", hash, ...noContract];
  status(complete(args), 1, "MUTATIONS PASS", `replay ${hash}: no detected mutation`);
  writeFileSync(mutations, mutation(`change value (${hash.slice(0, 8)})`));
  status(complete(args), 0, `REPLAY ${hash} DETECTED`, `COMPLETE ${model}`);
  const replay = report(complete([...args, "--json"]), 0).checks.replay;
  assert.deepEqual(replay.fixes, [{ commit: hash, status: "detected", mutations: [`change value (${hash.slice(0, 8)})`] }]);
  status(complete(args, { TLC_ENGINE: "missing-engine" }), 3, "CHECKER UNAVAILABLE", `REPLAY ${hash} NOT CHECKED`);
  writeFileSync(mutations, mutation(`change value (${hash})`).replace("x = 2 \\* BUG", "x = 3"));
  const missed = complete(args);
  status(missed, 1, "MISSED change value", `replay ${hash}: no detected mutation`);
  excludes(missed.stdout, `REPLAY ${hash} DETECTED`);

  writeFileSync(mutations, `mutation change detector (${hash})\ndetects Good\n- x <= 1\n+ x <= 0 \\* BUG\n`);
  const selfEdit = complete(args);
  status(selfEdit, 1, "changes TLA+ detector 'Good'", "MUTATIONS INCOMPLETE", `replay ${hash}: no detected mutation`);
  assert.doesNotMatch(selfEdit.stdout, /^DETECTED /m);
  excludes(selfEdit.stdout, `REPLAY ${hash} DETECTED`);

  git("commit", "--allow-empty", "-qm", "Fix another guard");
  const second = git("rev-parse", "HEAD");
  writeFileSync(mutations, mutation(`change value (${hash} and ${second})`));
  status(complete([...args, "--fix", second]), 1, "names multiple required fixes", "REPLAY INCOMPLETE");
});

test("completion gives git's own reason when git cannot look up a required fix", () => {
  const { dir, complete } = queue();
  const git = (args, extra = {}) => spawnSync("git", args, { cwd: dir, env: { ...gitEnv, ...extra }, encoding: "utf8" });
  const commit = (message) => {
    assert.equal(git(["commit", "--allow-empty", "-m", message]).status, 0);
    return git(["rev-parse", "HEAD"]).stdout.trim();
  };
  assert.equal(git(["init"]).status, 0);
  const fix = commit("Fix the guard"), between = commit("Edit");
  commit("Edit again");
  const reason = (name, extra) => {
    const [replayed] = report(complete(["--new", "--reach", "Full", "--fix", name, ...noContract, "--json"], extra), 1).checks.replay.fixes;
    assert.equal(replayed.status, "invalid");
    return replayed.reason;
  };
  const absent = git(["rev-parse", "--verify", "0123456^{commit}"]).stderr.trim();
  assert.equal(reason("0123456"), `cannot resolve fix commit 0123456 in the target repository: git rev-parse exited 128: ${absent}`);
  // With this variable, git's own tests treat every checkout as another user's, as one mounted in a container can be.
  const other = { GIT_TEST_ASSUME_DIFFERENT_OWNER: "1" };
  const refused = git(["rev-parse", "HEAD"], other).stderr.trim();
  includes(refused, "git config --global --add safe.directory");
  assert.equal(reason(fix, other), `cannot resolve fix commit ${fix} in the target repository: git rev-parse exited 128: ${refused}`);
  // git's message holds a path, which the locale's encoding may not hold.
  const missingRepository = { GIT_DIR: join(dir, "café"), ...locales[0] };
  const lost = git(["rev-parse", "HEAD"], missingRepository).stderr.trim();
  includes(lost, missingRepository.GIT_DIR);
  assert.equal(reason(fix, missingRepository), `cannot resolve fix commit ${fix} in the target repository: git rev-parse exited 128: ${lost}`);
  // The history of a shallow clone ends early, so git can lack the fix, or its link to HEAD.
  const boundary = join(dir, ".git/shallow");
  writeFileSync(boundary, git(["rev-parse", "HEAD"]).stdout);
  const advice = "; the clone is shallow, and git fetch --unshallow gets the full history";
  assert.equal(reason("0123456"), `cannot resolve fix commit 0123456 in the target repository: git rev-parse exited 128: ${absent}${advice}`);
  assert.equal(reason(fix), `cannot find fix commit ${fix} in the target repository's HEAD history${advice}`);
  rmSync(boundary);
  // git finds the fix but cannot read the history from it to HEAD.
  rmSync(join(dir, ".git/objects", between.slice(0, 2), between.slice(2)));
  const unreadable = git(["merge-base", "--is-ancestor", fix, "HEAD"]);
  includes(unreadable.stderr, between);
  // git 2.39 exits 1 here, as it does for a commit that is not in HEAD's history.
  assert.equal(reason(fix), `cannot search HEAD's history for fix commit ${fix}: git merge-base exited ${unreadable.status}: ${unreadable.stderr.trim()}`);
});

test("completion compares the target against the saved baseline digest", () => {
  const { dir, model, matrix, complete } = queue();
  const record = join(dir, "before.json"), wrong = join(dir, "wrong.json");
  const capture = (path, surface) => {
    const result = run(dir, "baseline.py", ["record", path, surface]);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    return result.stdout.match(/ ([0-9a-f]{64})\n/)[1];
  };
  const digest = capture(record, matrix);
  const args = ["--no-fixes", "--reach", "Full", ...noContract, "--baseline", record, digest];
  status(complete(args), 0, `UNCHANGED ${matrix}`, `COMPLETE ${model}`);
  const other = join(dir, "Other.matrix");
  writeFileSync(join(dir, "Other.tla"), spec("Other"));
  writeFileSync(other, section("Other"));
  status(complete([...args.slice(0, -2), wrong, capture(wrong, other)]), 1, `no entry for ${matrix}`);
  writeFileSync(matrix, section("One", "reach Full | n=4\n").replace("N=4", "N=5"));
  status(complete(args), 1, `CHANGED ${matrix}`);
  const baseline = report(complete([...args.slice(0, -2), "before.json", digest, "--json"]), 1).checks.baseline;
  assert.equal(baseline.record, record);
  assert.equal(baseline.status, "fail");
  assert.equal(baseline.outcome, "changed");
  const updated = capture(record, matrix);
  status(complete(args), 1, "differs from the target inventory");
  writeFileSync(matrix, section("One") + "unknown directive\n");
  const invalid = complete([...args.slice(0, -1), updated, "--json"]);
  const comparison = report(invalid, 1).checks.baseline;
  assert.equal(comparison.status, "fail");
  assert.equal(comparison.outcome, "error");
  assert.match(comparison.issues[0], /unknown directive/);
  includes(invalid.stderr, `CHANGED ${matrix}`);
});

test("completion reports malformed cross-kind baseline evidence in JSON", () => {
  const { dir, matrix, complete } = queue();
  const record = join(dir, "baseline.json");
  const recorded = run(dir, "baseline.py", ["record", record, matrix]);
  assert.equal(recorded.status, 0, recorded.stdout + recorded.stderr);
  const data = JSON.parse(readFileSync(record, "utf8"));
  const entry = data.models[matrix];
  entry.copies = null;
  writeFileSync(record, JSON.stringify(data));

  const result = complete(["--json", "--no-fixes", "--reach", "Full", ...noContract, "--baseline", record, entry.digest]);
  const payload = report(result, 1);
  assert.equal(payload.status, "incomplete");
  assert.equal(payload.checks.checker.status, "pass");
  assert.equal(payload.checks.baseline.status, "fail");
  assert.equal(payload.checks.baseline.reason, `${record}: malformed entry for ${matrix}`);
  assert.doesNotMatch(result.stderr, /Traceback/);
});

test("completion reruns a caller contract with the reviewed argument vector", () => {
  const { dir, model, complete } = queue();
  const relativeCases = "cases with spaces.json";
  const cases = join(dir, relativeCases);
  const value = "argument with spaces; $(exit 91)";
  writeFileSync(cases, JSON.stringify({ sample: { input: value, expected: value } }));
  const recorded = run(dir, "contract.py", ["record", cases]);
  assert.equal(recorded.status, 0, recorded.stdout + recorded.stderr);
  const digest = recorded.stdout.match(/^RECORDED ([0-9a-f]{64})\n$/)[1];
  const plain = ["--new", "--no-fixes", "--reach", "Full"];
  const contract = [...plain, "--contract", relativeCases, digest];
  const probe = "import json,sys; assert json.load(sys.stdin)['sample'] == sys.argv[2]; print(json.dumps({'sample':sys.argv[2]}))";
  status(complete([...contract, "--", "python3", "-c", probe, "--", value]), 0,
    "PASS 1/1 recorded cases matched", "CONTRACT PASS", `COMPLETE ${model}`);
  const matched = report(complete([...contract, "--json", "--", "python3", "-c", probe, "--", value]), 0).checks.contract;
  assert.equal(matched.record, cases);
  assert.equal(matched.matched, 1);
  assert.equal(matched.outcome, "matched");
  const unavailable = report(complete([...contract, "--json", "--", join(dir, "no-probe")]), 1).checks.contract;
  assert.equal(unavailable.status, "unavailable");
  assert.equal(unavailable.completion_status, "fail");
  assert.equal(unavailable.outcome, "inconclusive");
  const mixed = report(complete([...contract, "--json", "--", join(dir, "no-probe")], { TLC_ENGINE: "missing-engine" }), 1);
  assert.equal(mixed.status, "incomplete");
  assert.equal(mixed.checks.checker.status, "unavailable");
  status(complete([...plain, ...noContract]), 0, "CONTRACT NOT REQUIRED");
  const omitted = complete(plain);
  status(omitted, 2);
  includes(omitted.stderr, "one of the arguments --contract --no-contract is required");
  status(complete([...plain, "--no-contract", " "]), 2);
  status(complete(contract), 2);
  status(complete([...contract, "--"]), 2);
  status(complete([...contract, "--contract", cases, digest, "--", "python3", "-c", probe]), 2);
  status(complete([...contract, "--", join(dir, "no-probe")]), 1, "INCONCLUSIVE could not run probe", "CONTRACT INCOMPLETE");
  status(complete([...contract, "--", "python3", "-c", "print('not JSON')"]), 1, "INVALID probe output", "CONTRACT INCOMPLETE");
  status(complete([...contract, "--", "python3", "-c", "print('{}')"]), 1, "MISSING observations", "CONTRACT INCOMPLETE");
  status(complete([...contract, "--", "python3", "-c", 'print(\'{"sample": 0}\')']), 1, "CONTRADICTION", "CONTRACT INCOMPLETE");
  writeFileSync(cases, "{");
  status(complete([...contract, "--", "python3", "-c", probe]), 1, "INVALID contract cases", "CONTRACT INCOMPLETE");
  rmSync(cases);
  status(complete([...contract, "--", "python3", "-c", probe]), 1, "MISSING contract file", "CONTRACT INCOMPLETE");
});


test("completion preserves its schema with the combined caller contract", () => {
  for (const variant of Object.keys(variants)) {
    const { dir, complete } = queue();
    observedWindow(dir, variant);
    const recorded = run(dir, "contract.py", ["record", join(dir, "cases.json")]);
    assert.equal(recorded.status, 0, recorded.stderr);
    const digest = recorded.stdout.trim().split(" ")[1];
    const args = ["--json", "--new", "--no-fixes", "--reach", "Full", "--contract", "cases.json", digest];
    const payload = report(complete([...args, "--", ...freshProbe(dir)]), variant === "full" ? 0 : 1);
    assert.equal(payload.checks.contract.outcome, variant === "full" ? "matched" : "contradiction");
    assert.equal(payload.status, variant === "full" ? "complete" : "incomplete");
    const missing = report(complete([...args, "--", "python3", "-c", "print('{}')"]), 1);
    assert.equal(missing.checks.contract.outcome, "missing");
  }
});
