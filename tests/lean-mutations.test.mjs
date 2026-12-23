// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { assertProcessStopped, command, elanListsPin, excludes, fixture, includes, leanPin, logs, removeFixtures, run, scripts, writeLeanProject } from "./helpers.mjs";
import { invalidRecords } from "./lean-fixture.mjs";

afterEach(removeFixtures);

function freezeRecord(path, theorems) {
  const names = [["Step.step", "definition"], ...theorems.map((name) => [name, "theorem"])];
  const audit = names.map(([name, kind]) => ({
    module: "Model.Step", name, kind, type: "Prop", typeExpr: "Prop", valueExpr: null,
  }));
  const typeHash = createHash("sha256").update("Prop").digest("hex");
  const declarations = audit.map(({ name, kind, type }) => ({ name, kind, type, typeHash, valueHash: null }));
  writeFileSync(path, JSON.stringify({ format: 1, module: "Model.Step", toolchain: leanPin, declarations }));
  return audit.map((entry) => "STATEMENT " + JSON.stringify(entry)).join("\n");
}

function leanProject() {
  const dir = fixture();
  const project = join(dir, "lean");
  writeLeanProject(project);
  mkdirSync(join(project, "Model"));
  return { dir, project };
}

const leanNote = "NOTE Lean detections mean existing proofs fail, not that theorem statements are false or hypotheses satisfiable.\n";

const leanDecl = (name, line, { private: hidden = false, theorem = true, type = "Prop" } = {}) =>
  ({ name, private: hidden, theorem, type, start: [line, 0], end: [line + 1, 0] });

const leanCommand = (property, line, statement = "Prop") =>
  ({ property, statement, start: [line, 0], end: [line + 1, 0] });

const leanError = (line, extra = {}) => ({ pos: { line, column: 2 }, data: "unsolved goals", ...extra });

const leanAnalysis = (declarations, errors = [], commands = []) => ({ declarations, errors, commands });

function leanMutations(model, frozen, baseline, mutations, outcomes, env = {}, launch = run) {
  const { dir, project } = leanProject();
  writeFileSync(join(project, "Model/Step.lean"), model);
  const audit = freezeRecord(join(project, "Model/Step.statements"), frozen);
  writeFileSync(join(project, "Model/Step.mutations"), mutations);
  command(dir, "lean", "exit 0");
  const config = join(dir, "analysis.json");
  writeFileSync(config, JSON.stringify({ baseline, mutations: outcomes }));
  writeFileSync(join(dir, "calls"), "");
  command(dir, "elan", [
    elanListsPin,
    '[ "$4" = "--version" ] && { echo version >> "$TASK_TRACE"; exit 0; }',
    '[ "$6" = query ] && { sleep "${TASK_LEAN_BUILD_DELAY:-0}"; echo "$TASK_PROJECT/.lake/build/lib/lean/Model/Step.olean"; exit 0; }',
    '[[ "$9" == */lean-analysis.lean && "${10}" == audit ]] && { echo "$TASK_AUDIT"; echo "AUDITED 1 declarations"; exit 0; }',
    '[[ "$8" == */lean-replay.lean ]] && { sed "s/^/replaying /" "$AFV_REPLAY_MODULES"; exit 0; }',
    `[ "$4" = --print-prefix ] && { echo "${dir}"; exit 0; }`,
    '[ "$6" = env ] && [ "$7" != lean ] && { shift 6; exec "$@"; }',
    'echo analyse >> "$TASK_TRACE"',
    '[[ "$9" == */lean-analysis.lean && "${10}" == analyze ]] || { echo "unexpected elan call: $*" >&2; exit 9; }',
    '[ -z "${TASK_LEAN_DELAY-}" ] || sleep "$TASK_LEAN_DELAY"',
    '[ -z "${TASK_LEAN_NOTE-}" ] || echo "$TASK_LEAN_NOTE"',
    '[ -z "${TASK_LEAN_FAIL-}" ] || exit 1',
    '[ -z "${TASK_LEAN_KILL-}" ] || [[ "$(< "${11}")" != *"$TASK_LEAN_KILL"* ]] || kill -KILL $$',
    'python3 "$TASK_LEAN_DRIVER" "$TASK_LEAN_CONFIG" "${11}" || exit "$?"',
    'kind=mutant',
    '[ "${11}" -ef "$TASK_PROJECT/Model/Step.lean" ] && kind=original',
    'if [ "${TASK_LEAN_HANG-}" = "$kind" ]; then',
    '  sleep 8 &',
    '  printf "%s\\n" "$$" "$!" "${11}" > "$TASK_TRACE.hang"',
    '  wait',
    'fi',
  ].join("\n"));
  const result = launch(dir, "mutate.py", [join(project, "Model/Step.mutations")], {
    TASK_PROJECT: project, TASK_AUDIT: audit, LEAN_PATH: join(project, ".lake/build/lib/lean"),
    TASK_LEAN_DRIVER: join(logs, "lean-analysis.py"), TASK_LEAN_CONFIG: config, ...env,
  });
  assert.equal(readFileSync(join(project, "Model/Step.lean"), "utf8"), model);
  return {
    ...result,
    modelPath: realpathSync(join(project, "Model/Step.lean")),
    calls: readFileSync(join(dir, "calls"), "utf8").trim().split("\n").filter(Boolean),
  };
}

const noStep = "mutation no step\n- n + 1\n+ n\n";

// The Approximations section that Lean completion requires, after the model so that its lines keep their numbers.
const ledger = "/-!\n## Approximations\n\n- exact `step` step.c:1: the same increment.\n-/\n";

function completeLean(dir, mutations, env, properties, ...args) {
  const witnesses = properties.map((theorem) => "WITNESS " + JSON.stringify({ status: "no-hypotheses", theorem, reason: "" }));
  return run(dir, "complete.py",
    [mutations.replace(/\.mutations$/, ".lean"), "--new", "--no-fixes", "--no-contract", "checker fixture", ...args],
    { ...env, TASK_AUDIT: [env.TASK_AUDIT, ...witnesses].join("\n") });
}

test("a successful strict Lean check serves the original once and leaves both source analyses intact", () => {
  const model = "def step (n : Nat) : Nat := n + 1\n" + ledger;
  const decls = [leanDecl("Step.property", 2)];
  const outcomes = [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(2)]) }];
  for (const args of [[], ["--json"]]) {
    const result = leanMutations(model, ["Step.property"], leanAnalysis(decls), noStep, outcomes, {},
      (dir, _script, [mutations], env) => {
        command(dir, "leanchecker", "exit 0");
        return completeLean(dir, mutations, env, ["Step.property"], ...args);
      });
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.deepEqual(result.calls, ["version", "analyse", "analyse"]);
  }
});

test("Lean preparation rejects a changed source, frozen record, pin or project after verification", () => {
  const { project } = leanProject();
  const path = join(project, "Model/Step.lean");
  writeFileSync(path, "def step := 1\n");
  freezeRecord(join(project, "Model/Step.statements"), ["Step.property"]);
  const program = `
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import lean, lean_mutations
project, model = map(Path, sys.argv[2:])
original = lean.Original.capture(project, model)
assert lean_mutations._checked_record(model, project, original)["module"] == "Model.Step"
for path in (model, model.with_suffix(".statements"), project / "lean-toolchain", project / "lakefile.toml"):
    before = path.read_bytes()
    path.write_bytes(before + b" ")
    try:
        lean_mutations._checked_record(model, project, original)
    except lean_mutations.AnalysisError as exc:
        assert "inputs changed" in str(exc), exc
    else:
        raise AssertionError(path)
    path.write_bytes(before)
`;
  const result = spawnSync("python3", ["-B", "-c", program, scripts, project, path], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});

test("Lean completion requires a kernel replayer even when standalone checking and mutation coverage pass", () => {
  const model = "def step (n : Nat) : Nat := n + 1\n" + ledger;
  const decls = [leanDecl("Step.property", 2)];
  const outcomes = [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(2)]) }];
  const unavailable = `UNAVAILABLE kernel replay: ${leanPin} ships no leanchecker\n`;
  const launch = (dir, _script, [mutations], env) => {
    const standalone = run(dir, "lean-check.sh", [env.TASK_PROJECT, "Model/Step.lean"], env);
    assert.equal(standalone.status, 0, standalone.stdout + standalone.stderr);
    includes(standalone.stdout, unavailable);
    includes(standalone.stdout, "kernel replay unavailable");
    const properties = ["Step.property"];
    const structured = completeLean(dir, mutations, env, properties, "--json");
    assert.equal(structured.status, 3, structured.stdout + structured.stderr);
    const { status, checks } = JSON.parse(structured.stdout);
    assert.equal(status, "unavailable");
    assert.equal(checks.checker.status, "unavailable");
    assert.equal(checks.checker.kernel_replay, "unavailable");
    assert.equal(checks.mutations.status, "pass");
    return completeLean(dir, mutations, env, properties);
  };
  const completion = leanMutations(model, ["Step.property"], leanAnalysis(decls), noStep, outcomes, {}, launch);
  assert.equal(completion.status, 3, completion.stdout + completion.stderr);
  includes(completion.stdout, unavailable);
  includes(completion.stdout, "CHECKER UNAVAILABLE\n");
  includes(completion.stdout, "MUTATIONS PASS\n");
  includes(completion.stdout, "the build, declaration audit and witness checks passed without kernel replay; pin a "
    + "toolchain that ships leanchecker, such as leanprover/lean4:v4.37.1, re-freeze and rerun the completion check\n");
  excludes(completion.stdout, "\nPASS ");
  assert.ok(completion.stdout.endsWith(`INCOMPLETE ${completion.modelPath}\n`), completion.stdout);
});

test("the Lean completion check refuses unfrozen public properties", () => {
  const model = "def step (n : Nat) : Nat := n + 1\n" + ledger;
  const decls = [leanDecl("Step.property", 2), leanDecl("Step.fresh", 3)];
  const outcomes = [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(2)]) }];
  const standalone = leanMutations(model, ["Step.property"], leanAnalysis(decls), noStep, outcomes);
  assert.equal(standalone.status, 0, standalone.stdout);
  for (const replay of [true, false]) {
    const launch = (dir, _script, [mutations], env) => {
      if (replay) command(dir, "leanchecker", "exit 0");
      return completeLean(dir, mutations, env, ["Step.property", "Step.fresh"]);
    };
    const completion = leanMutations(model, ["Step.property"], leanAnalysis(decls), noStep, outcomes, {}, launch);
    assert.equal(completion.status, 1, completion.stdout);
    includes(completion.stdout, replay ? "CHECKER PASS" : "CHECKER UNAVAILABLE");
    includes(completion.stdout, "public properties missing from the frozen statements: Step.fresh");
    includes(completion.stdout, "MUTATIONS INCOMPLETE");
  }
});

test("the Lean mutation runner checks the toolchain once for the whole run", () => {
  const decls = [leanDecl("Step.property", 2)];
  const { calls } = leanMutations("def step (n : Nat) : Nat := n + 1\n", ["Step.property"], leanAnalysis(decls),
    noStep + "\nmutation same step\n- n + 1\n+ 1 + n\n", [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(2)]) }]);
  assert.deepEqual(calls, ["version", "analyse", "analyse", "analyse"]);
});

test("the Lean mutation runner reads Lean's output as UTF-8 whatever the locale's encoding", () => {
  const decls = [leanDecl("Step.property", 2)];
  const mutate = (env) => leanMutations("def step (n : Nat) : Nat := n + 1\n", ["Step.property"], leanAnalysis(decls), noStep,
    [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(2)]) }], { TASK_LEAN_NOTE: "ℹ [info] ∀ n, n ≤ n", ...env });
  const ascii = { PYTHONUTF8: "0", PYTHONCOERCECLOCALE: "0", LC_ALL: "C" };
  for (const [env, expected] of [
    [{}, "DETECTED no step: proof/check fails: theorem Step.property\n" + leanNote + "SUMMARY 1 of 1 mutations detected\n"],
    [{ TASK_LEAN_FAIL: "1" }, "FAIL Lean declaration analysis did not complete (exit 1):\nℹ [info] ∀ n, n ≤ n\n"],
  ]) {
    const utf8 = mutate(env);
    assert.equal(utf8.stdout, expected);
    const result = mutate({ ...env, ...ascii });
    assert.deepEqual([result.status, result.stdout, result.stderr], [utf8.status, utf8.stdout, utf8.stderr]);
  }
});

// Runs a helper as run() does, with the elapsed-time reports due after 0.05 seconds instead of fifteen.
function runWithShortProgress(dir, script, args, extra) {
  const program = [
    "import runpy, sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import processes",
    "processes.PROGRESS_DELAY = 0.05",
    "processes.PROGRESS_INTERVAL = 0.05",
    `sys.argv = ${JSON.stringify([script, ...args])}`,
    `runpy.run_path(${JSON.stringify(join(scripts, script))}, run_name='__main__')`,
  ].join("\n");
  return spawnSync("python3", ["-B", "-c", program], {
    encoding: "utf8",
    env: { ...process.env, PATH: join(dir, "bin") + ":" + process.env.PATH, TASK_TRACE: join(dir, "calls"), ...extra },
  });
}

test("long Lean mutant checks report their elapsed time on stderr without changing stdout", () => {
  const decls = [leanDecl("Step.property", 2)];
  const mutate = (env, launch) => leanMutations("def step (n : Nat) : Nat := n + 1\n", ["Step.property"], leanAnalysis(decls),
    noStep + "\nmutation same step\n- n + 1\n+ 1 + n\n", [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(2)]) }],
    env, launch);
  const quick = mutate();
  // Lean takes a moment over each elaboration, as a large model does.
  const slow = mutate({ TASK_LEAN_DELAY: "0.25" }, runWithShortProgress);
  assert.deepEqual([slow.status, slow.stdout], [quick.status, quick.stdout], slow.stderr);
  for (const label of ["unmutated model", "mutation no step", "mutation same step"]) {
    assert.match(slow.stderr, new RegExp(`^\\[lean\\] ${label}: \\d+s elapsed$`, "m"));
  }
  excludes(quick.stderr, "elapsed");
});

const leanTimeoutDetail = "Lean declaration analysis timed out after 1s; set LEAN_MUTATION_TIMEOUT to change the limit";

for (const kind of ["original", "mutant"]) {
  test(`Lean mutation checking stops a timed-out ${kind} analysis and its child without a verdict`, () => {
    const decls = [leanDecl("Step.property", 2)];
    const launch = (dir, script, args, env) => {
      const result = runWithShortProgress(dir, script, args, env);
      const [parent, child, analyzed] = readFileSync(join(dir, "calls.hang"), "utf8").trim().split("\n");
      assertProcessStopped(Number(parent));
      assertProcessStopped(Number(child));
      assert.equal(existsSync(analyzed), kind === "original");
      return result;
    };
    const result = leanMutations("def step (n : Nat) : Nat := n + 1\n", ["Step.property"], leanAnalysis(decls), noStep,
      [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(2)]) }],
      { LEAN_MUTATION_TIMEOUT: "1", TASK_LEAN_HANG: kind, TASK_LEAN_BUILD_DELAY: kind === "mutant" ? "1.1" : "0" }, launch);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    const label = kind === "original" ? "unmutated model" : "mutation 'no step'";
    assert.equal(result.stdout, `FAIL ${label} did not reach a verdict:\n${leanTimeoutDetail}\n`);
    assert.deepEqual(result.calls, kind === "original" ? ["version", "analyse"] : ["version", "analyse", "analyse"]);
    assert.match(result.stderr, kind === "original"
      ? /^\[lean\] unmutated model: \d+s elapsed$/m
      : /^\[lean\] mutation no step: \d+s elapsed$/m);
  });
}

test("Lean completion records a mutant analysis timeout as an error without coverage", () => {
  const decls = [leanDecl("Step.property", 2)];
  const launch = (dir, _script, [mutations], env) => {
    command(dir, "leanchecker", "exit 0");
    return completeLean(dir, mutations, env, ["Step.property"], "--json");
  };
  const result = leanMutations("def step (n : Nat) : Nat := n + 1\n", ["Step.property"], leanAnalysis(decls), noStep,
    [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(2)]) }],
    { LEAN_MUTATION_TIMEOUT: "1s", TASK_LEAN_HANG: "mutant" }, launch);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  const mutations = JSON.parse(result.stdout).checks.mutations;
  assert.equal(mutations.status, "fail");
  assert.deepEqual(mutations.results, [{ label: "no step", outcome: "error", detail: leanTimeoutDetail }]);
});

test("a killed Lean analysis is its mutation's error, and stops the run for the unmutated model", () => {
  const killed = "Lean declaration analysis did not complete (exit -9)";
  const mutate = (source, launch) => leanMutations("def step (n : Nat) : Nat := n + 1\n" + ledger, ["Step.property"],
    leanAnalysis([leanDecl("Step.property", 2)]), "mutation step twice\n- n + 1\n+ n + 2\n", [], { TASK_LEAN_KILL: source }, launch);
  const mutant = mutate(":= n + 2");
  assert.equal(mutant.status, 1, mutant.stdout + mutant.stderr);
  assert.equal(mutant.stdout, `FAIL mutation 'step twice' did not reach a verdict:\n${killed}\n`);
  const completion = mutate(":= n + 2", (dir, _script, [mutations], env) => {
    command(dir, "leanchecker", "exit 0");
    return completeLean(dir, mutations, env, ["Step.property"], "--json");
  });
  assert.equal(completion.status, 1, completion.stdout + completion.stderr);
  const { mutations } = JSON.parse(completion.stdout).checks;
  assert.equal(mutations.status, "fail");
  assert.deepEqual(mutations.results, [{ label: "step twice", outcome: "error", detail: killed }]);
  const original = mutate(":= n + 1");
  assert.equal(original.status, 1, original.stdout + original.stderr);
  assert.equal(original.stdout, `FAIL ${killed}\n`);
  assert.deepEqual(original.calls, ["version", "analyse"]);
});

test("invalid LEAN_MUTATION_TIMEOUT settings are unavailable before Lean mutation checking starts", () => {
  const decls = [leanDecl("Step.property", 2)];
  for (const value of ["0", "1.5", "bogus", "4294967296"]) {
    const result = leanMutations("def step (n : Nat) : Nat := n + 1\n", ["Step.property"], leanAnalysis(decls), noStep,
      [], { LEAN_MUTATION_TIMEOUT: value });
    assert.equal(result.status, 3, result.stdout + result.stderr);
    assert.ok(result.stdout.startsWith(`UNAVAILABLE LEAN_MUTATION_TIMEOUT='${value}'`), result.stdout);
    assert.deepEqual(result.calls, []);
  }
});

test("Lean mutation coverage preserves fully qualified identities and private exemptions", () => {
  const model = [
    "namespace Outer.Inner",
    "def step (n : Nat) : Nat := n + 1",
    "  @[simp] theorem property (n : Nat) : n < step n := by simp [step]",
    "namespace Other",
    "  theorem property (n : Nat) (h : n < 0) : n < step n := absurd h (Nat.not_lt_zero n)",
    "end Other",
    "private theorem helper : True := trivial",
    "theorem added : True := trivial",
    "end Outer.Inner",
  ].join("\n") + "\n";
  const decls = [leanDecl("Outer.Inner.step", 2, { theorem: false }),
    leanDecl("Outer.Inner.property", 3), leanDecl("Outer.Inner.Other.property", 5),
    leanDecl("Outer.Inner.helper", 7, { private: true }), leanDecl("Outer.Inner.added", 8)];
  const result = leanMutations(model,
    ["Outer.Inner.property", "Outer.Inner.Other.property", "Outer.Inner.helper", "Outer.Inner.step.eq_1"],
    leanAnalysis(decls), noStep, [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(3)]) }]);
  assert.equal(result.stdout, "DETECTED no step: proof/check fails: theorem Outer.Inner.property\n"
    + "UNCOVERED theorem Outer.Inner.Other.property\n" + leanNote
    + "SUMMARY 1 of 1 mutations detected, 1 properties without a mutation\n");
  assert.equal(result.status, 1);
});

test("a failing Lean guard or example cannot cover an unrelated theorem", () => {
  const decls = [leanDecl("Step.vacuous", 2)];
  const commands = [leanCommand("#guard", 3), leanCommand("example", 4)];
  const model = "def step (n : Nat) : Nat := n + 1\n"
    + "theorem vacuous : True := trivial\n#guard step 0 == 1\nexample : step 0 = 1 := rfl\n";
  const result = leanMutations(model, ["Step.vacuous"],
    leanAnalysis(decls, [], commands), noStep,
    [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(3), leanError(4)], commands) }]);
  assert.equal(result.stdout, `DETECTED no step: proof/check fails: #guard at ${result.modelPath}:3; example at ${result.modelPath}:4\n`
    + "UNCOVERED theorem Step.vacuous\n" + leanNote
    + "SUMMARY 1 of 1 mutations detected, 1 properties without a mutation\n");
  assert.equal(result.status, 1);
});

test("Lean completion records proof, guard and example sensitivity as distinct causes", () => {
  const decls = [leanDecl("Step.property", 2)];
  const commands = [leanCommand("#guard", 3), leanCommand("example", 4)];
  const model = "def step (n : Nat) : Nat := n + 1\n"
    + "theorem property : step 0 = 1 := rfl\n#guard step 0 == 1\nexample : step 0 = 1 := rfl\n" + ledger;
  const launch = (dir, _script, [mutations], env) => {
    command(dir, "leanchecker", "exit 0");
    return completeLean(dir, mutations, env, ["Step.property"], "--json");
  };
  const result = leanMutations(model, ["Step.property"], leanAnalysis(decls, [], commands), noStep,
    [{ text: ":= n\n", analysis: leanAnalysis(decls, [2, 3, 4].map((line) => leanError(line)), commands) }], {}, launch);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.deepEqual(JSON.parse(result.stdout).checks.mutations.results[0].causes, [
    { kind: "proof_sensitivity", check: "theorem Step.property" },
    { kind: "guard_failed", check: `#guard at ${result.modelPath}:3` },
    { kind: "example_failed", check: `example at ${result.modelPath}:4` },
  ]);
});

for (const replacement of ["absurd h (Nat.lt_irrefl n)", ""]) {
  test(`a Lean mutation that edits only a theorem's proof reaches no verdict (${replacement ? "replaced" : "deleted"})`, () => {
    const model = "def step (n : Nat) : Nat := n + 1\n"
      + "theorem vacuous (n : Nat) (h : n < 0) : n < step n := absurd h (Nat.not_lt_zero n)\n";
    const decls = [leanDecl("vacuous", 2)];
    const result = leanMutations(model, ["vacuous"], leanAnalysis(decls),
      `mutation edit the proof\n- absurd h (Nat.not_lt_zero n)\n${replacement ? `+ ${replacement}\n` : ""}`,
      [{ text: ":= " + replacement + "\n", analysis: leanAnalysis(decls, [leanError(2)]) }]);
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, "FAIL mutation 'edit the proof' did not reach a verdict:\n"
      + "theorem vacuous: the mutation edits this theorem");
    excludes(result.stdout, "DETECTED");
  });
}

for (const replacement of ["", "private theorem helper (n : Nat) : n <= step n := Nat.le_succ n"]) {
  test(`a Lean mutation that ${replacement ? "weakens" : "deletes"} a helper lemma reaches no verdict when another proof fails`, () => {
    const helper = "private theorem helper (n : Nat) : step n = n + 1 := rfl";
    const model = `def step (n : Nat) : Nat := n + 1\n${helper}\ntheorem property : step 3 = 4 := helper 3\n`;
    const original = [leanDecl("helper", 2, { private: true }), leanDecl("property", 3)];
    const mutant = [...(replacement ? [leanDecl("helper", 2, { private: true, type: "weaker" })] : []), leanDecl("property", 3)];
    const result = leanMutations(model, ["property"], leanAnalysis(original),
      `mutation edit the helper\n- ${helper}\n${replacement ? `+ ${replacement}\n` : ""}`,
      [{ text: replacement ? "Nat.le_succ n" : "n + 1\n\ntheorem", analysis: leanAnalysis(mutant, [leanError(3)]) }]);
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, "FAIL mutation 'edit the helper' did not reach a verdict:\n"
      + "theorem property: the mutation edits theorem helper");
    excludes(result.stdout, "DETECTED");
  });
}

test("Lean proof sensitivity reports its limit even when every recorded proof breaks", () => {
  const model = "def step (n : Nat) : Nat := n + 1\n"
    + "theorem vacuous (n : Nat) (_h : n < 0) : n < step n := by simp [step]\n";
  const decls = [leanDecl("vacuous", 2)];
  const result = leanMutations(model, ["vacuous"], leanAnalysis(decls), noStep,
    [{ text: ":= n\n", analysis: leanAnalysis(decls, [leanError(2)]) }]);
  assert.equal(result.stdout, "DETECTED no step: proof/check fails: theorem vacuous\n"
    + leanNote + "SUMMARY 1 of 1 mutations detected\n");
  assert.equal(result.status, 0);
});

test("Lean mutations use the mutated declaration ranges after a multiline replacement", () => {
  const model = "def step (n : Nat) : Nat := n + 1\ntheorem grows (n : Nat) : n < step n := by simp [step]\n";
  const result = leanMutations(model, ["grows"], leanAnalysis([leanDecl("grows", 2)]),
    "mutation split line\n- n + 1\n+ n\n+ -- extra line\n",
    [{ text: "-- extra line", analysis: leanAnalysis([leanDecl("grows", 3)], [leanError(3)]) }]);
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "proof/check fails: theorem grows");
});

test("Lean command locations refer to the original model after lines are inserted or removed", () => {
  for (const [original, replacement, mutatedLine] of [["n + 1", "n\n-- extra line", 3],
    ["n + 1\n-- separator", "n", 2]]) {
    const model = `def step (n : Nat) : Nat := ${original}\n#guard step 0 == 1\n`;
    const originalLine = model.split("\n").findIndex((line) => line.startsWith("#guard")) + 1;
    const edits = original.split("\n").map((line) => "- " + line)
      .concat(replacement.split("\n").map((line) => "+ " + line)).join("\n");
    const result = leanMutations(model, [], leanAnalysis([], [], [leanCommand("#guard", originalLine)]),
      `mutation change lines\n${edits}\n`,
      [{ text: ":= n\n", analysis: leanAnalysis([], [leanError(mutatedLine)], [leanCommand("#guard", mutatedLine)]) }]);
    assert.equal(result.status, 0, result.stdout);
    includes(result.stdout, `#guard at ${result.modelPath}:${originalLine}\n`);
  }
});

test("a guard restated inside the edit must identify a single original occurrence", () => {
  const guard = "#guard step 0 == 1";
  const commandAt = line => ({ ...leanCommand("#guard", line), end: [line, guard.length] });
  const source = "def step (n : Nat) : Nat := n + 1\n" + guard + "\n";
  const edit = `mutation restate guard\n- n + 1\n- ${guard}\n+ n\n+ ${guard}\n`;
  for (const duplicate of [false, true]) {
    const commands = duplicate ? [commandAt(2), commandAt(3)] : [commandAt(2)];
    const result = leanMutations(source, [], leanAnalysis([], [], [commandAt(2)]), edit + (duplicate ? `+ ${guard}\n` : ""),
      [{ text: ":= n\n", analysis: leanAnalysis([], [leanError(2)], commands) }]);
    if (duplicate) {
      assert.equal(result.status, 1, result.stdout);
      includes(result.stdout, "cannot match this #guard to a single original check");
    } else {
      assert.equal(result.status, 0, result.stdout);
      includes(result.stdout, `#guard at ${result.modelPath}:1 (mutation replacement)\n`);
    }
  }
});

test("an inserted Lean example cannot borrow another example's statement inside the same edit", () => {
  const original = "def one := 1\nexample : True := trivial";
  const mutation = ["mutation duplicate", "- def one := 1", "- example : True := trivial",
    "+ def one := 1", "+ example : True := by exact 0", "+ example : True := trivial", ""].join("\n");
  const result = leanMutations(original + "\n", [], leanAnalysis([], [], [leanCommand("example", 2)]),
    mutation,
    [{ text: "by exact 0", analysis: leanAnalysis([], [leanError(2)], [leanCommand("example", 2), leanCommand("example", 3)]) }]);
  assert.equal(result.status, 1, result.stdout);
  includes(result.stdout, "cannot match this example to a single original check");
  excludes(result.stdout, "DETECTED");
});

test("a Lean mutation with no error remains missed and its theorem remains uncovered", () => {
  const result = leanMutations("def step (n : Nat) : Nat := n + 1\n", ["Step.property"],
    leanAnalysis([leanDecl("Step.property", 2)]), noStep,
    [{ text: ":= n\n", analysis: leanAnalysis([leanDecl("Step.property", 2)]) }]);
  assert.equal(result.stdout, "MISSED no step\nUNCOVERED theorem Step.property\n" + leanNote
    + "SUMMARY 0 of 1 mutations detected, 1 properties without a mutation\n");
  assert.equal(result.status, 1);
});

test("Lean mutations reject definition, unattributed and external-file errors", () => {
  const decls = [leanDecl("Step.step", 1, { theorem: false }), leanDecl("Step.property", 2)];
  for (const error of [leanError(1), leanError(9), leanError(2, { fileName: "/elsewhere/Dep.lean" })]) {
    const result = leanMutations("def step (n : Nat) : Nat := n + 1\n", ["Step.property"],
      leanAnalysis(decls), noStep, [{ text: ":= n\n", analysis: leanAnalysis(decls, [error]) }]);
    assert.equal(result.status, 1);
    includes(result.stdout, "FAIL mutation 'no step' did not reach a verdict:");
    excludes(result.stdout, "DETECTED");
  }
});

test("a Lean theorem whose statement the mutation changes or adds cannot count as a failing proof", () => {
  const baseline = leanAnalysis([leanDecl("Step.property", 2)]);
  for (const decl of [leanDecl("Step.property", 2, { type: "sorry" }), leanDecl("Step.added", 2)]) {
    const result = leanMutations("def step (n : Nat) : Nat := n + 1\n", ["Step.property"], baseline, noStep,
      [{ text: ":= n\n", analysis: leanAnalysis([decl], [leanError(2)]) }]);
    assert.equal(result.status, 1);
    includes(result.stdout, `FAIL mutation 'no step' did not reach a verdict:\ntheorem ${decl.name}: the mutation changes its statement`);
    excludes(result.stdout, "DETECTED");
  }
});

test("a Lean example or guard whose statement the mutation changes, adds or hides cannot count as a failing check", () => {
  const model = "def step (n : Nat) : Nat := n + 1\nexample : step 0 = 1 := rfl\n";
  for (const [unmutated, mutated, reason] of [
    [[leanCommand("example", 2)], leanCommand("example", 2, "sorry"), "the mutation changes its statement"],
    [[], leanCommand("#guard", 2), "cannot match this #guard to a single original check"],
    [[leanCommand("example", 2, null)], leanCommand("example", 2, null), "the mutation changes its statement"],
  ]) {
    const result = leanMutations(model, [], leanAnalysis([], [], unmutated), noStep,
      [{ text: ":= n\n", analysis: leanAnalysis([], [leanError(2)], [mutated]) }]);
    assert.equal(result.status, 1);
    includes(result.stdout, `FAIL mutation 'no step' did not reach a verdict:\n${mutated.property} at ${result.modelPath}:2: ${reason}`);
    excludes(result.stdout, "DETECTED");
  }
});

test("the Lean mutation runner refuses a broken unmutated model", () => {
  const result = leanMutations("def step (n : Nat) : Nat := n + 1\n", [],
    leanAnalysis([], [leanError(1)]), noStep, []);
  assert.equal(result.status, 1);
  includes(result.stdout, "FAIL unmutated Lean model does not elaborate: unsolved goals");
  excludes(result.stdout, "DETECTED");
});

test("the mutation runner rejects a Lean detects line, which would cover a theorem that never fails, before running Lean", () => {
  const { dir, project } = leanProject();
  writeFileSync(join(project, "Model/Step.lean"), "def step (n : Nat) : Nat := n + 1\ntheorem vacuous (n : Nat) (h : n < 0) : n < step n := absurd h (Nat.not_lt_zero n)\n");
  freezeRecord(join(project, "Model/Step.statements"), ["vacuous"]);
  writeFileSync(join(project, "Model/Step.mutations"), "mutation no step\ndetects theorem vacuous\n- n + 1\n+ n\n");
  command(dir, "elan", 'echo elan >> "$TASK_TRACE"; exit 0');
  const result = run(dir, "mutate.py", [join(project, "Model/Step.mutations")]);
  assert.equal(result.stdout, "FAIL mutation 'no step': Lean mutations take no detects line; the runner names the theorems that fail\n");
  assert.equal(result.status, 1);
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the mutation runner rejects a Lean only line, which limits TLA+ runs alone, before running Lean", () => {
  const { dir, project } = leanProject();
  writeFileSync(join(project, "Model/Step.lean"), "def step (n : Nat) : Nat := n + 1\n");
  freezeRecord(join(project, "Model/Step.statements"), []);
  writeFileSync(join(project, "Model/Step.mutations"), "mutation no step\nonly n=1\n- n + 1\n+ n\n");
  command(dir, "elan", 'echo elan >> "$TASK_TRACE"; exit 0');
  const result = run(dir, "mutate.py", [join(project, "Model/Step.mutations")]);
  assert.equal(result.stdout, "FAIL mutation 'no step': Lean mutations do not support 'only'\n");
  assert.equal(result.status, 1);
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the mutation runner rejects a Lean model without a statements record before running Lean", () => {
  const { dir, project } = leanProject();
  writeFileSync(join(project, "Model/Step.lean"), "def step (n : Nat) : Nat := n + 1\n");
  writeFileSync(join(project, "Model/Step.mutations"), "mutation no step\n- n + 1\n+ n\n");
  command(dir, "elan", 'echo elan >> "$TASK_TRACE"; exit 0');
  const result = run(dir, "mutate.py", [join(project, "Model/Step.mutations")]);
  assert.equal(result.stdout, `FAIL ${join(realpathSync(project), "Model/Step.statements")} is missing; `
    + "freeze the model with lean-check.sh --freeze before checking its mutations\n");
  assert.equal(result.status, 1);
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the mutation runner refuses a statements record with unreadable JSON, a non-integer format or a repeated field or declaration before running Lean", () => {
  const { dir, project } = leanProject();
  const path = join(project, "Model/Step.statements");
  writeFileSync(join(project, "Model/Step.lean"), "def step (n : Nat) : Nat := n + 1\n");
  writeFileSync(join(project, "Model/Step.mutations"), "mutation no step\n- n + 1\n+ n\n");
  command(dir, "elan", 'echo elan >> "$TASK_TRACE"; exit 0');
  freezeRecord(path, ["Step.property"]);
  for (const [label, text, reason] of invalidRecords(readFileSync(path, "utf8"))) {
    writeFileSync(path, text);
    const result = run(dir, "mutate.py", [join(project, "Model/Step.mutations")]);
    assert.equal(result.status, 1, label);
    includes(result.stdout, `FAIL invalid statements record ${realpathSync(path)}: ${reason}`);
    assert.equal(existsSync(join(dir, "calls")), false, label);
  }
});

test("a statements record whose read fails after it opens is named", () => {
  const program = `import errno, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import lean_records
with patch.object(Path, "read_text", side_effect=OSError(errno.EIO, "Input/output error")):
    try:
        lean_records.read_record(Path("Model.statements"))
    except OSError as error:
        print(error)`;
  const result = spawnSync("python3", ["-B", "-c", program, scripts], { encoding: "utf8" });
  assert.equal(result.stdout, "[Errno 5] Input/output error: 'Model.statements'\n", result.stderr);
});

test("Lean preserves unavailable status without reporting a missed mutation", () => {
  const dir = fixture();
  const path = join(dir, "One.mutations");
  writeFileSync(join(dir, "One.lean"), "Step = x + 1\n");
  writeFileSync(path, "mutation skip\n- x + 1\n+ x\n");
  writeLeanProject(dir);
  freezeRecord(join(dir, "One.statements"), []);
  command(dir, "elan", "exit 1");
  const result = run(dir, "mutate.py", [path]);
  assert.equal(result.status, 3, result.stdout);
  assert.ok(result.stdout.startsWith("UNAVAILABLE "), result.stdout);
  excludes(result.stdout, "MISSED");
  excludes(result.stdout, "SUMMARY");
});
