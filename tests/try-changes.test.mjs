// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { basename, join } from "node:path";
import { afterEach, test } from "node:test";
import { excludes, explored, fakeEverystate, fixture, includes, logs, removeFixtures, run, scripts, statePredicate, tlcSuccess } from "./helpers.mjs";

afterEach(removeFixtures);

const module = (...lines) => ["---- MODULE One ----", "VARIABLE x", ...lines, "====", ""].join("\n");
// The one change to Step leaves out ~x, so the report on Step is the verdict on that change.
const spec = module("Set == x' = TRUE", "Step == ~x /\\ Set", "Spec == x = FALSE /\\ [][Step]_x", "Good == x \\in BOOLEAN", "Full == x");
const matrix = "spec One.tla\ncheck INVARIANT Good\nreach Full | only\nrun only |\n";
const mutations = "mutation set x to a number\ndetects Good\n- Set == x' = TRUE\n+ Set == x' = 2\n";

const succeeds = `${tlcSuccess()}; exit 0`;
const violates = (name) => `echo "Error: ${name} is violated."; exit 12`;
const fails = (status, ...lines) => `${lines.map((line) => `echo "${line}"`).join("; ")}; exit ${status}`;
const outOfMemory = fails(153, "Error: Java ran out of memory.");
const unreadable = fails(150, "Error: Parsing or semantic analysis failed.");
const notStarted = fails(1, "Error: Could not find or load main class tlc2.TLC");
const step = (fired) => explored([["Step", 4]], fired);

// A model with an engine that gives every check of the original the result that passes, and the same on a changed copy
// unless changed says what it gives there for run, reach, actions or mutation. original is what it does first in each
// check of the original. compare is what it gives when it looks in */Added* for behaviours that only the changed copy
// has, and in */Lost* for those that only the original has. By default it finds one.
function project(changed = {}, files = {}) {
  const dir = fixture();
  const at = (name) => join(dir, name);
  for (const [name, text] of Object.entries({ "One.tla": spec, "One.matrix": matrix, "One.mutations": mutations, ...files })) {
    if (text !== null) writeFileSync(at(name), text.replace("$DIR", basename(dir)));
  }
  const look = 'for last; do :; done\nfolder=$(dirname "$last")\nchanged=$(grep -c "TRUE /" "$folder/One.tla")';
  const there = (check) => `[ "$changed" = 0 ] || { ${changed[check] ?? ":"}; }`;
  const body = [
    look,
    `[ "$changed" != 0 ] || { ${changed.original ?? ":"}; }`,
    `if [[ $last == */Added* || $last == */Lost* ]]; then ${changed.compare ?? violates("Action property Allowed")}; fi`,
    'reach=$(sed -n "s/^INVARIANT \\(Reach.*\\)/\\1/p" "$cfg")',
    `if [ -n "$reach" ]; then ${there("reach")}; sed "s/ReachNegated/$reach/g" "${join(logs, "tlc-reach.log")}"; exit 12; fi`,
    `if grep -q "x' = 2" "$folder/One.tla"; then ${there("mutation")}; ${violates("Invariant Good")}; fi`,
    there("run"),
    succeeds,
  ].join("\n");
  const explore = `${look}\nif [ "$changed" = 0 ]; then\n${step(["Step"])}\nelse\n${changed.actions ?? step(["Step"])}\nfi`;
  mkdirSync(at("tmp"));
  const env = { TLC_ENGINE: "everystate", EVERYSTATE: fakeEverystate(dir, body, "0.4.6", explore), TMPDIR: at("tmp") };
  return { dir, at, tryChanges: (args = [], extra = {}) => run(dir, "try-changes.py", [at("One.tla"), ...args], { ...env, ...extra }), env };
}

const uncaught = (at, note = "") => [
  "ENGINE everystate 0.4.6",
  `UNCAUGHT ${at("One.tla")}:4 Step: leave out the condition ~x${note}`,
  "- Step == ~x /\\ Set",
  "+ Step == TRUE /\\ Set",
  "SUMMARY 1 of 1 changes uncaught (everystate 0.4.6)",
  "",
].join("\n");
const marked = (at) => uncaught(at, " (may make no difference in any run)");
const summary = (counts) => () => `ENGINE everystate 0.4.6\nSUMMARY 0 of 1 changes uncaught, ${counts} (everystate 0.4.6)\n`;
const late = (at) => summary("1 not judged")(at).replace("SUMMARY",
  `NOTE ${at("One.tla")}:4 Step: leave out the condition ~x: a run reached its time limit before any check failed\nSUMMARY`);
const broken = (why, report) => (at) => report(at).replace("SUMMARY",
  `FAIL ${at("One.tla")}:4 Step: leave out the condition ~x: the engine ended without an answer:\n${why}\nSUMMARY`);

for (const [title, changed, report, extra] of [
  ["that every check lets through is uncaught", {}, uncaught],
  ["that loses a behaviour and adds none is uncaught", { compare: `[[ $last == */Added* ]] || { ${violates("Action property Allowed")}; }; ${succeeds}` }, uncaught],
  ["that adds a behaviour and loses none is uncaught", { compare: `[[ $last == */Lost* ]] || { ${violates("Action property Allowed")}; }; ${succeeds}` }, uncaught],
  ["that violates a property is caught", { run: violates("Invariant Good") }, summary("1 caught")],
  ["that asks for a value that does not exist is caught", { run: fails(75, "Error: Attempted to compare a number with a string.") }, summary("1 caught")],
  ["that asks for the head of an empty sequence is caught", { run: fails(255, "Error: Attempted to apply Head to the empty sequence.") }, summary("1 caught")],
  ["that makes a check always FALSE is caught", { run: fails(151, "Error: The invariant of Good is equal to FALSE") }, summary("1 caught")],
  ["that leaves no state to start in is caught", { run: `${tlcSuccess(0)}; exit 0` }, summary("1 caught")],
  ["that keeps a run from a state it should reach is caught", { reach: succeeds }, summary("1 caught")],
  ["that keeps an action from firing is caught", { actions: step([]) }, summary("1 caught")],
  ["that hides a planted bug is caught", { mutation: succeeds }, summary("1 caught")],
  ["whose run reaches the time limit is not judged", { run: "exec sleep 20" }, late, { TLC_TIMEOUT: "3" }],
  ["whose run ends the engine is not judged, for a reason that is shown", { run: "kill -9 $$" }, broken("FAIL One only: everystate exited -9", summary("1 not judged"))],
  ["whose run needs too much memory is not judged, for a reason that is shown", { run: outOfMemory },
    broken("FAIL One only: Error: Java ran out of memory.\nError: Java ran out of memory.", summary("1 not judged"))],
  ["that needs too much memory in a step is not judged, for a reason that is shown",
    { run: fails(75, "Error: TLC threw an unexpected exception.", ": Java heap space", "Error: The behavior up to this point is:") },
    broken("FAIL One only: Error: TLC threw an unexpected exception.\nError: The behavior up to this point is:\nError: TLC threw an unexpected exception.\n: Java heap space\nError: The behavior up to this point is:", summary("1 not judged"))],
  ["whose run finds the disk full is not judged, for a reason that is shown",
    { run: fails(255, "Error: TLC threw an unexpected exception.", ": java.io.IOException: No space left on device") },
    broken("FAIL One only: Error: TLC threw an unexpected exception.\nError: TLC threw an unexpected exception.\n: java.io.IOException: No space left on device", summary("1 not judged"))],
  ["whose run leaves states to explore is not judged, for a reason that is shown", { run: `${tlcSuccess(4, 4, 2)}; exit 0` },
    broken("FAIL One only: everystate did not complete the search: 2 states left on queue", summary("1 not judged"))],
  ["whose text the engine cannot read is not judged, for a reason that is shown", { run: unreadable },
    broken("FAIL One only: Error: Parsing or semantic analysis failed.\nError: Parsing or semantic analysis failed.", summary("1 not judged"))],
  ["whose actions the engine does not list is not judged, for a reason that is shown", { actions: notStarted },
    broken("FAIL One actions: not collected in run 'only': Error: Could not find or load main class tlc2.TLC\nError: Could not find or load main class tlc2.TLC", summary("1 not judged"))],
  ["whose mutation the engine does not run is not judged, for a reason that is shown", { mutation: notStarted },
    broken("mutation 'set x to a number' did not reach a verdict:\nFAIL One only: Error: Could not find or load main class tlc2.TLC\nError: Could not find or load main class tlc2.TLC", summary("1 not judged"))],
  ["that makes no difference is only counted", { compare: succeeds }, summary("1 without a difference")],
  ["that the engine cannot compare with the original is marked", { compare: fails(255, "Error: TLC cannot handle the temporal formula line 2, col 1 of module One") }, marked],
  ["whose comparison the engine does not start is marked, for a reason that is shown", { compare: notStarted },
    broken("Error: Could not find or load main class tlc2.TLC\nError: Could not find or load main class tlc2.TLC", marked)],
  ["whose comparison ends the engine is marked, for a reason that is shown", { compare: "kill -9 $$" }, broken("everystate exited -9", marked)],
  ["whose comparison needs too much memory is marked, for a reason that is shown", { compare: outOfMemory },
    broken("Error: Java ran out of memory.\nError: Java ran out of memory.", marked)],
]) {
  test(`a change ${title}`, () => {
    const { at, tryChanges } = project(changed);
    const result = tryChanges(["Step"], extra);
    assert.equal(result.stdout, report(at));
    assert.equal(result.status, result.stdout.includes("\nFAIL ") ? 1 : 0, result.stderr);
    assert.equal(readFileSync(at("One.tla"), "utf8"), spec);
    assert.deepEqual(readdirSync(at("tmp")), []);
  });
}

test("a change that only a spec which extends the model could notice is caught there, or marked", () => {
  const files = { "One.matrix": `${matrix}spec Two.tla\ncheck INVARIANT Good\nrun two |\n`, "Two.tla": "---- MODULE Two ----\nEXTENDS One\n====\n" };
  const { at, tryChanges } = project({ run: `if [[ $last == */Two.tla ]]; then ${violates("Invariant Good")}; fi` }, files);
  assert.equal(tryChanges(["Step"]).stdout, summary("1 caught")(at));
  const quiet = project({ compare: succeeds }, files);
  assert.equal(quiet.tryChanges(["Step"]).stdout, marked(quiet.at));
});

test("an action that never fires is caught, even where the engine cannot say whether a quantifier's set is empty", () => {
  const files = { "One.tla": spec.replace("Step == ", "CONSTANT N\nStep ==\n\\E n \\in {1} :\n"), "One.matrix": `${matrix}run two | N=2\n` };
  // Only one of the two runs lists the step at the quantifier, so the check of the actions asks about its set.
  const actions = `if grep -q "N = 2" "$cfg"; then\n${explored([["Step", 7]], [])}\nelse\n${explored([["Step", 6]], [])}\nfi`;
  const { dir, at, tryChanges } = project({ actions, run: `[[ $last != */Bound* ]] || { touch "$ASKED"; ${unreadable}; }` }, files);
  assert.equal(tryChanges(["Step"], { ASKED: join(dir, "asked") }).stdout, summary("1 caught")(at));
  assert.ok(existsSync(join(dir, "asked")));
});

test("a change is compared with the original without the symmetry of the runs", () => {
  const compare = `! grep -q SYMMETRY "$cfg" || { ${violates("Action property Allowed")}; }; ${succeeds}`;
  const { at, tryChanges } = project({ compare }, { "One.matrix": matrix.replace("reach", "symmetry Swap\nreach") });
  assert.equal(tryChanges(["Step"]).stdout, summary("1 without a difference")(at));
});

test("a run on a changed copy stops after ten times what it took on the original", () => {
  const { at, env } = project({ run: `sleep 60; ${violates("Invariant Good")}` });
  const judge = "import importlib, sys\nsys.path.insert(0, sys.argv.pop(1))\njudge = importlib.import_module('try-changes')\njudge.SHORTEST_LIMIT = 1\njudge.runner.run(judge.main)";
  const result = spawnSync("python3", ["-c", judge, scripts, at("One.tla"), "Step"], { encoding: "utf8", env: { ...process.env, ...env } });
  assert.equal(result.stdout, late(at), result.stderr);
});

const runs = (count) => ({
  "One.tla": spec.replace("Step ==", "CONSTANT N\nStep =="),
  "One.matrix": matrix + Array.from({ length: count - 1 }, (_, i) => `run N=${i} | N=${i}\n`).join(""),
});

for (const [title, noAnswer, starts] of [["never ends", '{ sleep 8; touch "$WAITED"; exec sleep 20; }', 4], ["ends the engine", "kill -9 $$", 3]]) {
  test(`a change that one run catches is caught, although the run before it ${title}`, () => {
    const { at, tryChanges } = project({ run: `mkdir "$FIRST" 2>/dev/null && ${noAnswer}; ${violates("Invariant Good")}` }, runs(2));
    const result = tryChanges(["Step"], { FIRST: at("first"), WAITED: at("waited"), TLC_TIMEOUT: "9" });
    assert.equal(result.stdout, summary("1 caught")(at));
    assert.equal(result.status, 0, result.stderr);
    assert.ok(!existsSync(at("waited")), "the run without an answer had its full limit before the other run");
  });

  test(`a change is not judged when each run of it ${title}, and at most one has its full limit`, () => {
    const { at, tryChanges } = project({ run: `echo >> "$STARTED"; ${noAnswer}` }, runs(3));
    const result = tryChanges(["Step"], { STARTED: at("started"), TLC_TIMEOUT: "3" });
    includes(result.stdout, "\nSUMMARY 0 of 1 changes uncaught, 1 not judged (everystate 0.4.6)\n");
    assert.ok(readFileSync(at("started"), "utf8").length <= starts);
  });
}

test("a run that had its full limit on its first turn does not start again, and a mutation stops at such a run", () => {
  const noAnswer = (name) => `echo ${name} >> "$STARTED"; exec sleep 20`;
  // A first turn has about twice the time that the check took on the original, which here is the whole limit.
  const { at, tryChanges } = project({ original: "sleep 1", run: noAnswer("run"), mutation: noAnswer("mutation") }, runs(2));
  const result = tryChanges(["Step"], { STARTED: at("started"), TLC_TIMEOUT: "3" });
  includes(result.stdout, "\nSUMMARY 0 of 1 changes uncaught, 1 not judged (everystate 0.4.6)\n");
  // The mutation has two runs as well.
  assert.equal(readFileSync(at("started"), "utf8"), "run\nrun\nmutation\n");
});

test("a run that had its full limit on its first turn leaves another its second", () => {
  const { at, tryChanges } = project({
    original: '[ -n "$(grep "N = 0" "$cfg")" ] || sleep 1',
    run: `[ -n "$(grep "N = 0" "$cfg")" ] || exec sleep 20; sleep 1.5; ${violates("Invariant Good")}`,
  }, runs(2));
  assert.equal(tryChanges(["Step"], { TLC_TIMEOUT: "3" }).stdout, summary("1 caught")(at));
});

for (const [title, noAnswer, report] of [
  ["never ends", "exec sleep 20", late],
  ["ends the engine", "kill -9 $$", broken("FAIL One only: everystate exited -9", summary("1 not judged"))],
]) {
  test(`a change whose run ${title} is caught by a mutation, and not by the check of the actions`, () => {
    const caught = project({ run: noAnswer, mutation: succeeds });
    const result = caught.tryChanges(["Step"], { TLC_TIMEOUT: "3" });
    assert.equal(result.stdout, summary("1 caught")(caught.at));
    assert.equal(result.status, 0, result.stderr);
    // The run without an answer may be the one in which the action fires.
    const { at, tryChanges } = project({ run: `[ -n "$(grep "N = 0" "$cfg")" ] || { ${noAnswer}; }`, actions: step([]) }, runs(2));
    assert.equal(tryChanges(["Step"], { TLC_TIMEOUT: "3" }).stdout, report(at).replace(":4 Step", ":5 Step"));
  });
}

test("runs that need longer on a changed copy get it, and the check of the actions still counts", () => {
  const { at, tryChanges } = project({ run: "sleep 1.5", actions: step([]) }, runs(3));
  assert.equal(tryChanges(["Step"], { TLC_TIMEOUT: "3" }).stdout, summary("1 caught")(at));
});

test("the lines of a change are a mutation of the model, even where the changed line occurs twice", () => {
  const twice = module("Set == x' = TRUE", "Step ==", "  /\\ ~x", "  /\\ Set", "Again ==", "  /\\ ~x", "  /\\ Set", "Spec == x = FALSE /\\ [][Step \\/ Again]_x", "Good == x \\in BOOLEAN", "Full == x");
  const { dir, at, tryChanges, env } = project({}, { "One.tla": twice });
  const result = tryChanges(["Step", "Again"]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const [first, second] = result.stdout.split("UNCAUGHT ").slice(1).map((change) => change.split("\n").filter((line) => /^[-+] /.test(line)));
  assert.deepEqual(first, ["- Step ==", "-   /\\ ~x", "+ Step ==", "+   /\\ TRUE"]);
  assert.deepEqual(second, ["- Again ==", "-   /\\ ~x", "+ Again ==", "+   /\\ TRUE"]);
  writeFileSync(at("One.mutations"), [first, second].map((lines, i) => ["mutation change " + i, "detects Good", ...lines, ""].join("\n")).join(""));
  includes(run(dir, "mutate.py", [at("One.mutations")], env).stdout, "MISSED change 0\nMISSED change 1\n");
});

test("a checked property is changed only when a mutation can show the difference", () => {
  const files = { "One.tla": spec.replace("x \\in BOOLEAN", "x \\in BOOLEAN /\\ ~(x /\\ Full)") };
  const { at, tryChanges } = project({ compare: succeeds }, files);
  assert.match(tryChanges(["Good"]).stdout, /One\.tla:6 Good: leave out the condition ~\(x \/\\ Full\)\n- .*\n\+ .*\nUNCAUGHT .*:6 Good: leave out the condition x\n[^]*\nSUMMARY 3 of 3 changes uncaught /);
  const hidden = project({ mutation: succeeds }, files).tryChanges(["Good"]).stdout;
  excludes(hidden, "leave out the condition x\n");
  includes(hidden, "\nSUMMARY 2 of 3 changes uncaught, 1 caught ");
  rmSync(at("One.mutations"));
  const without = tryChanges(["Step", "Good"]);
  assert.equal(without.stdout, `NOTE ${at("One.mutations")} does not exist, so the checked properties are left alone\n${summary("1 without a difference")()}`);
  assert.equal(without.status, 0, without.stderr);
  const refused = tryChanges(["Good"]);
  includes(refused.stdout, "FAIL no change to try in Good\n");
  assert.equal(refused.status, 1);
});

test("a property that a change leaves without its temporal part is judged by the mutations", () => {
  const files = { "One.tla": spec.replace("x \\in BOOLEAN", "Full /\\ <>x"), "One.matrix": matrix.replace("INVARIANT", "PROPERTY") };
  // The engine says that Good is a state predicate once <>x is gone.
  const level = `grep -q "<>x" "$(dirname "$cfg")/One.tla" || { ${statePredicate.tlc}; }`;
  const { at, tryChanges } = project({}, files);
  includes(tryChanges(["Good"], { FAKE_LEVEL: level }).stdout, `\nUNCAUGHT ${at("One.tla")}:6 Good: leave out the condition <>x\n`);
});

test("the search stops at its time limit and counts what is left", () => {
  const files = { "One.tla": spec.replace("~x /\\ Set", "~x /\\ x = FALSE /\\ ~Full /\\ Set") };
  const { at, tryChanges } = project({ run: "sleep 3.2" }, files);
  const result = tryChanges(["Step"], { TRY_CHANGES_TIMEOUT: "3s" });
  includes(result.stdout, `UNCAUGHT ${at("One.tla")}:4 Step: leave out the condition ~x\n`);
  includes(result.stdout, "\nSUMMARY 1 of 1 changes uncaught; 2 more not tried within 3s (everystate 0.4.6)\n");
  assert.equal(result.status, 0, result.stderr);
});

for (const [title, files, args, status, message, extra] of [
  ["without a model", { "One.tla": null }, [], 1, /^FAIL .*One\.tla does not exist\n$/],
  ["without a matrix", { "One.matrix": null }, [], 1, /^FAIL .*One\.matrix does not exist\n$/],
  ["whose matrix has no run of it", { "One.matrix": "spec Two.tla\nrun only |\n", "Two.tla": spec.replace("One", "Two") }, [], 1, /^FAIL no run of .*One\.tla in .*One\.matrix\n$/],
  ["whose matrix names it with its folder", { "One.matrix": matrix.replace("One.tla", "../$DIR/One.tla") }, [], 1, /^FAIL .*One\.matrix has to name One\.tla without a folder\n$/],
  ["whose matrix names one that extends it with its folder", { "One.matrix": `${matrix}spec ../$DIR/Two.tla\nrun only |\n`, "Two.tla": "---- MODULE Two ----\nEXTENDS One\n====\n" }, [], 1, /^FAIL .*One\.matrix has to name Two\.tla without a folder\n$/],
  ["whose matrix has a line that could change the cfg", { "One.matrix": "spec One.tla\nrun only | N=1 N=2\n" }, [], 2, /^FAIL .*One\.matrix:2: constant name 'N' in run 'only' is set more than once\n$/],
  ["with a malformed matrix line", { "One.matrix": `${matrix}run bare\n` }, [], 1, /^FAIL .*run 'bare' has no \| before its constants\n$/],
  ["that does not define Spec", { "One.tla": spec.replace("Spec ==", "Other ==") }, [], 1, /^FAIL .*One\.tla does not define Spec\n$/],
  ["without the named definition", {}, ["Step", "Wrong", "Full"], 2, /^FAIL neither Spec nor a check of .*One\.matrix uses Wrong, Full\n$/],
  ["with a mutation that does not fit it", { "One.mutations": mutations.replace("- Set", "- Get") }, [], 1, /\nFAIL mutation 'set x to a number': its - text occurs 0 times in .*One\.tla, want 1\n$/],
  ["whose mutations miss already", { "One.mutations": mutations.replaceAll("Set == x'", "Good == x").replace("= 2", "= 3").replace("x = TRUE", "x \\in BOOLEAN") }, [], 1, /\nFAIL the original does not pass its own checks:\nMISSED set x to a number\n$/],
  ["with an unusable time limit", {}, [], 3, /^UNAVAILABLE TRY_CHANGES_TIMEOUT='soon' is not a time limit; .* unset it for five minutes\n$/, { TRY_CHANGES_TIMEOUT: "soon" }],
  ["without an engine", {}, [], 3, /^UNAVAILABLE /, { EVERYSTATE: "/nonexistent/everystate" }],
]) {
  test(`a model ${title} is refused`, () => {
    const result = project({}, files).tryChanges(args, extra);
    assert.match(result.stdout, message);
    assert.equal(result.status, status, result.stderr);
  });
}

test("usage errors exit 2", () => {
  const { dir, at, env } = project();
  for (const args of [[], [at("One.matrix")]]) {
    const result = run(dir, "try-changes.py", args, env);
    assert.equal(result.stdout, "usage: try-changes.py <Name>.tla [definition ...]\n");
    assert.equal(result.status, 2);
  }
});
