// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { excludes, fakeEverystate, fakeTlc, fixture, includes, logs, removeFixtures, run, scripts, statePredicate, tlcSuccess } from "./helpers.mjs";

afterEach(removeFixtures);

test("planning many mutations of one model keeps only their validated edits", () => {
  const program = `
import sys, tracemalloc
sys.path.insert(0, sys.argv[1])
from mutate import LANGUAGES, make_mutation
original = "x" * (256 * 1024) + "old"
tracemalloc.start()
edits = [make_mutation(str(i), [("-", "old"), ("+", str(i))], "Model.lean", original, LANGUAGES[".lean"])
         for i in range(64)]
_, peak = tracemalloc.get_traced_memory()
assert peak < len(original), peak
for i, edit in enumerate(edits):
    assert edit.apply() == original[:-3] + str(i)
`;
  const result = spawnSync("python3", ["-B", "-c", program, scripts], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});

const mutate = (path) => spawnSync("/usr/bin/python3", ["-B", join(scripts, "mutate.py"), path], { encoding: "utf8" });

test("a linked mutation file goes with the model beside the file that it leads to, unless the link's own files differ", () => {
  const [dir, shared] = [fixture(), fixture()].map((path) => realpathSync(path));
  const write = (folder, name, text) => { rmSync(join(folder, name), { force: true }); writeFileSync(join(folder, name), text); };
  write(shared, "One.tla", "---- MODULE One ----\nEXTENDS Helper\n====\n");
  write(shared, "Helper.tla", "---- MODULE Helper ----\n====\n");
  write(shared, "One.mutations", "mutation skip\ndetects Small\n- x\n+ y\n");
  const link = join(dir, "Two.mutations");
  symlinkSync(join(shared, "One.mutations"), link);
  const goesOn = () => {
    const result = mutate(link);
    assert.equal(result.status, 1, result.stderr);
    includes(result.stdout, `${shared}/One.tla`);
  };
  goesOn();
  // The same spec can have another matrix there, and Rust code of the same name.
  write(dir, "Cargo.toml", '[package]\nname = "two"\n');
  write(dir, "Two.rs", "");
  write(shared, "One.matrix", "spec One.tla\n");
  write(dir, "Two.matrix", "spec Two.tla\ncheck INVARIANT Small\n");
  symlinkSync(join(shared, "One.tla"), join(dir, "Two.tla"));
  goesOn();
  for (const [own, used] of [["Helper.tla", "Helper.tla"], ["Two.tla", "One.tla"]]) {
    write(dir, own, "another version");
    const result = mutate(link);
    assert.equal(result.status, 2, result.stdout + result.stderr);
    includes(result.stdout, `${link} is a link to ${shared}/One.mutations, which goes with ${shared}/${used} and not with ${dir}/${own}; `);
  }
});

test("a Lean model is not checked in another Lake project than the one that holds the link to it", () => {
  const [dir, other] = [fixture(), fixture()].map((path) => realpathSync(path));
  for (const folder of [dir, other]) mkdirSync(join(folder, "Model"));
  const model = "Model/One.lean", mutations = "Model/One.mutations";
  writeFileSync(join(other, "lakefile.toml"), "");
  writeFileSync(join(other, model), "import Model.Limit\n");
  writeFileSync(join(other, mutations), "mutation skip\n- Limit\n+ Other\n");
  for (const name of [model, mutations]) symlinkSync(join(other, name), join(dir, name));
  const complete = () => spawnSync("/usr/bin/python3", ["-B", join(scripts, "complete.py"), join(dir, model),
    "--new", "--no-fixes", "--no-contract", "fixture"], { encoding: "utf8" });
  // The folder of the links is no project, so only one can be meant. Its model is not frozen.
  const alone = mutate(join(dir, mutations));
  assert.equal(alone.status, 1, alone.stderr);
  includes(alone.stdout, `${other}/Model/One.statements is missing`);
  excludes(complete().stdout, "is a link to");
  writeFileSync(join(dir, "lakefile.toml"), "");
  for (const [result, status, name] of [[mutate(join(dir, mutations)), 2, mutations], [complete(), 1, model]]) {
    assert.equal(result.status, status, result.stdout + result.stderr);
    includes(result.stdout, `${dir}/${name} is a link to ${other}/${name}, which goes with ${other} and not with ${dir}; `);
  }
});

test("a mutation file linked from another crate does not go with a model that differs, even as a copy", () => {
  const crates = [fixture(), fixture()].map((path) => realpathSync(path));
  for (const crate of crates) {
    mkdirSync(join(crate, "src"));
    writeFileSync(join(crate, "Cargo.toml"), '[package]\nname = "one"\n');
    writeFileSync(join(crate, "src/one.rs"), "fn one() {}\n");
  }
  const [link, linked] = crates.map((crate) => join(crate, "src/one.mutations"));
  writeFileSync(linked, "mutation skip\ndetects one\n- one\n+ two\n");
  symlinkSync(linked, link);
  const result = mutate(link);
  assert.equal(result.status, 2, result.stdout + result.stderr);
  includes(result.stdout, `${link} is a link to ${linked}, which goes with ${crates[1]}/src/one.rs and not with ${crates[0]}/src/one.rs; `);
});

test("a mutation file that is a link to itself does not exist, and neither does a folder", () => {
  const mutations = join(fixture(), "One.mutations");
  symlinkSync("One.mutations", mutations);
  for (const path of [mutations, ".", "/", ""]) {
    const result = mutate(path);
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stdout, /^FAIL \/.* does not exist\n$/);
  }
});

test("a Lean mutation counts its - text only outside comments, and replaces the match in the code", () => {
  const program = `
import sys
sys.path.insert(0, sys.argv[1])
from mutate import LANGUAGES, make_mutation
lean = LANGUAGES[".lean"]
for name in ("«part--one»", "«part/-two»", '«part"three»'):
    text = f"def {name} : Nat := 1423 -- := 1423"
    change = make_mutation("escaped", [("-", ":= 1423"), ("+", ":= 1422")], "Model.lean", text, lean)
    assert change.apply() == f"def {name} : Nat := 1422 -- := 1423"
model = """/-!
## Approximations

- exact \`claim\` queue.c:16: \`if s.next < s.consumed + w then\` as in the code.
-/
-- \`if s.next < s.consumed + w then\` is the guard.
def label := "if s.next < s.consumed + w then -- not a comment"
def claim (w : Nat) (s : State) : Option State :=
  if s.next < s.consumed + w then some s else none
"""
guard = [("-", "  if s.next < s.consumed + w then some s else none"), ("+", "  if s.next <= s.consumed + w then some s else none")]
edit = make_mutation("guard", guard, "Model.lean", model, lean)
assert edit.apply() == model.replace("  if s.next < s.consumed + w then some", "  if s.next <= s.consumed + w then some"), edit.apply()
# The string literal is code, so a match in it counts and the comment marks inside it do not start a comment.
bare = [("-", "if s.next < s.consumed + w then"), ("+", "if true then")]
try:
    make_mutation("bare", bare, "Model.lean", model, lean)
except ValueError as error:
    assert str(error) == ("mutation 'bare': its - text occurs 2 times in Model.lean, want 1 (lines 7, 9); "
                          "2 more in comments do not count"), error
else:
    raise AssertionError("two matches in the code passed")
only = [("-", "is the guard."), ("+", "is not.")]
try:
    make_mutation("only", only, "Model.lean", model, lean)
except ValueError as error:
    assert str(error) == "mutation 'only': its - text occurs 0 times in Model.lean, want 1; 1 more in comments do not count", error
else:
    raise AssertionError("a match only in a comment passed")
# TLA+ and Rust count every match, as before.
try:
    make_mutation("tla", [("detects", "Safe"), ("-", "x"), ("+", "y")], "One.tla", "(* x *)" + chr(10) + "x", LANGUAGES[".tla"])
except ValueError as error:
    assert "occurs 2 times" in str(error), error
`;
  const result = spawnSync("python3", ["-B", "-c", program, scripts], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});

function tlaMutations(checks, mutations, log = "tlc-invariant.log", specPath = "One.tla", matrix,
  spec = "---- MODULE One ----\nStep == x' = x + 1\nSmall == TRUE\nOther == TRUE\nEnds == TRUE\nSafe == TRUE\n====\n", extra = {}) {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), spec);
  writeFileSync(join(dir, "One.matrix"), (matrix ?? [`spec ${specPath}`, ...checks, "run n=4 | N=4", "run n=5 | N=5"]).join("\n") + "\n");
  writeFileSync(join(dir, "One.mutations"), mutations.join("\n") + "\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  // TLC fails on a spec that holds BUG, and records the checks it was given.
  const java = fakeTlc(dir, [
    'for last; do :; done',
    'grep -v CONSTANTS "$(dirname "$last")/MC.cfg" | grep "^[A-Z]" >> "$TASK_TRACE"',
    'if grep -q BUG "$last"; then cat "$TLC_LOG"; exit 12; fi',
    tlcSuccess(),
  ].join("\n"));
  const result = run(dir, "mutate.py", [join(dir, "One.mutations")], { JAVA: java, TLC_JAR: join(dir, "tools.jar"), TLC_LOG: join(logs, log), ...extra });
  assert.equal(readFileSync(join(dir, "One.tla"), "utf8"), spec);
  return { dir, result };
}

test("the mutation runner checks each TLA+ mutation against its one property and leaves the spec unchanged", () => {
  const { dir, result } = tlaMutations(["check INVARIANTS Small Other", "check PROPERTIES Ends"], [
    "# a comment",
    "mutation skip a step",
    "detects Small",
    "only n=4",
    "- x' = x + 1",
    "+ x' = x + 2 \\* BUG",
  ]);
  assert.equal(result.stdout, [
    "ENGINE TLC 2.19 (custom JAR)",
    "DETECTED skip a step: Small fails in run 'n=4' (Invariant Small is violated)",
    "UNCOVERED Ends",
    "UNCOVERED Other",
    "SUMMARY 1 of 1 mutations detected, 2 properties without a mutation",
    "",
  ].join("\n"));
  assert.equal(result.status, 1);
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "SPECIFICATION Spec\nINVARIANTS Small\n".repeat(2));
});

test("TLA+ detector changes are rejected before checker setup", () => {
  const model = String.raw`---- MODULE One ----
(* (=) Small == FALSE \* misleading text (* nested *) *)
Step == x + 1
LOCAL Helper == LET Small == 2 IN Small
  Small
    == LET Bound == 3 IN
         /\ x <= Bound
         /\ "text (*) Other == FALSE" # ""
Ends == <> (x = 5)
Full == x = 9
====
`;
  const cases = [
    ["check INVARIANT Small", "Small", ["- <= Bound", "+ < Bound"]],
    ["check INVARIANT Small", "Small", ["-   Small", "-     == LET Bound == 3 IN", "+   Small == FALSE"]],
    ["check INVARIANT Small", "Small", ["- LOCAL Helper == LET Small == 2 IN Small", "-   Small", "-     == LET Bound == 3 IN",
      "+ LOCAL Helper == 4", "+   Small", "+     == LET Bound == 9 IN"]],
    ["check PROPERTY Ends", "Ends", ["- <> (x = 5)", "+ <> (x = 0)"]],
    ["reach Full | n=4", "reach:Full", ["- x = 9", "+ x = 0"]],
  ];
  for (const [check, detector, edit] of cases) {
    const { dir, result } = tlaMutations([check], ["mutation poison", `detects ${detector}`, ...edit],
      undefined, undefined, undefined, model);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, `mutation 'poison' changes TLA+ detector '${detector}'`);
    excludes(result.stdout, "ENGINE");
    assert.equal(existsSync(join(dir, "calls")), false);
  }

  // A same-file helper's LET-local operator with the same name is not the detector.
  const { result } = tlaMutations(["check INVARIANT Small"], [
    "mutation change helper", "detects Small", "- Small == 2 IN Small", "+ Small == 4 IN Small \\* BUG",
  ], undefined, undefined, undefined, model);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "DETECTED change helper");
});

test("TLA+ refuses an ambiguous detector in the edited file", () => {
  const model = "---- MODULE One ----\nSmall == TRUE\nStep == 1\nSmall == FALSE\n====\n";
  const { dir, result } = tlaMutations(["check INVARIANT Small"], [
    "mutation ambiguous", "detects Small", "- Step == 1", "+ Step == 2",
  ], undefined, undefined, undefined, model);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "cannot locate TLA+ detector 'Small' unambiguously");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("TLA+ rejects an edit to the Unicode definition sign itself", () => {
  const model = 'Prose with an unmatched " and (* before the module\n---- MODULE One ----\nStep == 1\nSmall ≜ TRUE\n====\n';
  const { dir, result } = tlaMutations(["check INVARIANT Small"], [
    "mutation change the definition sign", "detects Small", "- ≜", "+ ==",
  ], undefined, undefined, undefined, model);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "changes TLA+ detector 'Small'");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("TLA+ requires a named detector to have a readable declaration", () => {
  const model = "---- MODULE One ----\nEXTENDS Naturals\nStep == 1\nSmall ≔ TRUE\n====\n";
  const { dir, result } = tlaMutations(["check INVARIANT Small"], [
    "mutation change a helper", "detects Small", "- Step == 1", "+ Step == 2",
  ], undefined, undefined, undefined, model);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "cannot locate TLA+ detector 'Small'");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the mutation runner finds its spec's matrix section however the spec line writes the path", () => {
  const { result } = tlaMutations(["check INVARIANTS Small"], ["mutation skip", "detects Small", "only n=4", "- x' = x + 1", "+ x' = x + 2 \\* BUG"], undefined, "./One.tla");
  assert.equal(result.stdout, "ENGINE TLC 2.19 (custom JAR)\nDETECTED skip: Small fails in run 'n=4' (Invariant Small is violated)\nSUMMARY 1 of 1 mutations detected\n");
  assert.equal(result.status, 0);
});

test("the mutation runner fails a mutation that every run still passes", () => {
  const { result } = tlaMutations(["check INVARIANTS Small"], ["mutation harmless", "detects Small", "- x + 1", "+ 1 + x"]);
  assert.equal(result.stdout, "ENGINE TLC 2.19 (custom JAR)\nMISSED harmless\nSUMMARY 0 of 1 mutations detected\n");
  assert.equal(result.status, 1);
});

test("an independent TLC deadlock never counts as detection by a property or invariant", () => {
  for (const kind of ["PROPERTIES", "INVARIANTS"]) {
    const { dir, result } = tlaMutations([`check ${kind} Ends`], [
      "mutation never step", "detects Ends", "- x + 1", "+ x \\* BUG",
    ], "tlc-deadlock.log");
    assert.equal(result.status, 1);
    includes(result.stdout, "FAIL mutation 'never step' did not reach a verdict:\nFAIL One n=4: Error: Deadlock reached.");
    excludes(result.stdout, "DETECTED");
    const config = readFileSync(join(dir, "calls"), "utf8");
    if (kind === "PROPERTIES") includes(config, "CHECK_DEADLOCK FALSE");
    else excludes(config, "CHECK_DEADLOCK");
  }
});

test("temporal mutation detection requires TLC to report a property violation", () => {
  const { result } = tlaMutations(["check PROPERTY Ends"], [
    "mutation never step", "detects Ends", "- x + 1", "+ x \\* BUG",
  ], "tlc-liveness.log");
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "DETECTED never step: Ends fails in run 'n=4' (Temporal properties were violated)");
});

for (const [log, reason] of [["tlc-invariant.log", "Invariant Small is violated"],
  ["tlc-reach-initial.log", "Invariant ReachNegated is violated by the initial state:"]]) {
  test(`a box property detects a mutation when TLC names its inner invariant (${log})`, () => {
    const { result } = tlaMutations(["check PROPERTIES Safe"], [
      "mutation skip", "detects Safe", "- x + 1", "+ x \\* BUG",
    ], log);
    assert.equal(result.status, 0, result.stdout);
    includes(result.stdout, `DETECTED skip: Safe fails in run 'n=4' (${reason})`);
  });
}

test("a state predicate checked as a property stops the mutation runner, whose changed Init it would detect", () => {
  const { dir, result } = tlaMutations(["check PROPERTY Small"], [
    "mutation start higher", "detects Small", "- x + 1", "+ x \\* BUG",
  ], undefined, undefined, undefined, undefined, { FAKE_LEVEL: statePredicate.tlc });
  assert.equal(result.status, 1, result.stdout);
  assert.equal(result.stdout, "ENGINE TLC 2.19 (custom JAR)\nFAIL unmutated model did not pass Small: FAIL One n=4: "
    + "TLC checks a state predicate under PROPERTIES in the initial states only; check Small under INVARIANTS\n");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("an unrelated invariant failure cannot detect a named mutation", () => {
  const { result } = tlaMutations(["check INVARIANT Other"], [
    "mutation skip", "detects Other", "- x + 1", "+ x \\* BUG",
  ]);
  assert.equal(result.status, 1);
  includes(result.stdout, "did not reach a verdict");
  excludes(result.stdout, "DETECTED");
});

test("TLA mutation plans keep check order and reset checks at repeated spec sections", () => {
  for (const matrix of [
    ["spec One.tla", "run early | N=4", "check INVARIANT Small", "run later | N=5"],
    ["spec One.tla", "check INVARIANT Small", "run first | N=4", "spec ./One.tla", "run unchecked | N=5"],
  ]) {
    const { dir, result } = tlaMutations([], ["mutation harmless", "detects Small", "- x + 1", "+ 1 + x"], undefined, undefined, matrix);
    assert.equal(result.stdout, "ENGINE TLC 2.19 (custom JAR)\nMISSED harmless\nSUMMARY 0 of 1 mutations detected\n");
    assert.equal(readFileSync(join(dir, "calls"), "utf8"), "SPECIFICATION Spec\nINVARIANT Small\n".repeat(2));
  }
});

test("a TLA+ mutation runs with its section's symmetry, and a property mutation with a section's refused symmetry stops before TLC", () => {
  const { dir, result } = tlaMutations([], [
    "mutation skip", "detects Small", "- x + 1", "+ x + 2 \\* BUG",
    "mutation stall", "detects Ends", "- x + 1", "+ x \\* BUG",
  ], undefined, undefined, [
    "spec One.tla", "symmetry Perms", "check INVARIANTS Small", "run n=4 | N=4",
    "spec One.tla", "check PROPERTIES Ends", "run n=5 | N=5",
  ]);
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "\nDETECTED skip: Small fails in run 'n=4' under symmetry Perms (Invariant Small is violated)\n");
  includes(result.stdout, "\nDETECTED stall: Ends fails in run 'n=5' (Invariant Small is violated)\n");
  includes(result.stdout, "SUMMARY 2 of 2 mutations detected");
  assert.equal(readFileSync(join(dir, "calls"), "utf8"),
    "SPECIFICATION Spec\nSYMMETRY Perms\nINVARIANTS Small\nSPECIFICATION Spec\nCHECK_DEADLOCK FALSE\nPROPERTIES Ends\n".repeat(2));
  const refused = tlaMutations(["symmetry Perms", "check PROPERTIES Ends"], ["mutation stall", "detects Ends", "- x + 1", "+ x \\* BUG"]);
  assert.equal(refused.result.status, 1, refused.result.stdout);
  includes(refused.result.stdout, "FAIL ");
  includes(refused.result.stdout, "symmetry Perms in the One.tla section, which checks PROPERTIES Ends: TLC can miss a liveness violation under symmetry");
  excludes(refused.result.stdout, "ENGINE");
  assert.equal(existsSync(join(refused.dir, "calls")), false);
});

test("a TLA+ reach mutation runs with its section's symmetry", () => {
  const result = reachMutation([
    'grep -q "^SYMMETRY Perms$" "$(dirname "$last")/MC.cfg" || { echo "Error: no symmetry"; exit 1; }',
    tlcSuccess(),
  ].join("\n"), "spec One.tla\nsymmetry Perms\nreach Full | n=4\nrun n=4 | N=4\n");
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "DETECTED never full: reach:Full fails in run 'n=4' under symmetry Perms (the model never reaches this state)");
});

test("a missed TLA+ mutation names each selected run that passed under symmetry", () => {
  const { result } = tlaMutations([], ["mutation harmless", "detects Small", "- x + 1", "+ 1 + x"], undefined, undefined, [
    "spec One.tla", "symmetry Perms", "check INVARIANT Small", "run n=4 | N=4",
    "spec One.tla", "check INVARIANT Small", "run n=5 | N=5",
  ]);
  assert.equal(result.status, 1, result.stdout);
  assert.equal(result.stdout, "ENGINE TLC 2.19 (custom JAR)\nMISSED harmless: run 'n=4' passes under symmetry Perms\nSUMMARY 0 of 1 mutations detected\n");
});

test("a mutation filter cannot move a target check onto an earlier run", () => {
  const { dir, result } = tlaMutations([], ["mutation skip", "detects Small", "only early", "- x + 1", "+ x \\* BUG"], undefined, undefined,
    ["spec One.tla", "run early | N=4", "check INVARIANT Small", "run later | N=5"]);
  assert.equal(result.status, 1);
  includes(result.stdout, "FAIL mutation 'skip': no run matches 'early' for 'Small'");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the mutation runner checks the unmutated TLA+ spec on every selected run before the first mutation", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x' = x + 1\nSmall == TRUE\nBroken == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nrun n=4 | N=4\ncheck INVARIANTS Broken\nrun n=5 | N=5\n");
  writeFileSync(join(dir, "One.mutations"), [
    "mutation skip", "detects Small", "- x + 1", "+ x \\* BUG",
    "mutation stall", "detects Broken", "- x + 1", "+ x \\* BUG",
  ].join("\n") + "\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  // Each checker records whether a run holds a mutation and fails Broken on the unmutated spec too.
  // Small applies to both runs, so the unmutated spec runs three times before Broken fails.
  const check = [
    'for last; do :; done',
    'if grep -q BUG "$last"; then echo mutated; else echo unmutated; fi >> "$TASK_TRACE"',
    'if grep -q Broken "$(dirname "$last")/MC.cfg"; then echo "Error: Invariant Broken is violated."; exit 12; fi',
    tlcSuccess(),
  ].join("\n");
  for (const [engine, env] of [
    ["TLC 2.19 (custom JAR)", { JAVA: fakeTlc(dir, check), TLC_JAR: join(dir, "tools.jar") }],
    ["everystate 0.4.6", { TLC_ENGINE: "everystate", EVERYSTATE: fakeEverystate(dir, check) }],
  ]) {
    const calls = join(dir, engine + ".calls");
    const result = run(dir, "mutate.py", [join(dir, "One.mutations")], { ...env, TASK_TRACE: calls });
    assert.equal(result.status, 1, result.stdout + result.stderr);
    assert.ok(result.stdout.startsWith(`ENGINE ${engine}\nFAIL unmutated model did not pass Broken: FAIL One n=5: Error: Invariant Broken is violated.`), result.stdout);
    excludes(result.stdout, "skip");
    excludes(result.stdout, "SUMMARY");
    assert.equal(readFileSync(calls, "utf8"), "unmutated\n".repeat(3));
  }
});

test("a TLA+ module that is not UTF-8 gets the verdict of a clean one, and the mutated copy keeps its bytes", () => {
  const dir = fixture();
  const spec = '---- MODULE One ----\nEXTENDS Base\nName == "caf\xe9"\nStep == x + 1\n====\n';
  writeFileSync(join(dir, "One.tla"), spec, "latin1");
  // The property is in an imported module, which the runner reads to find it.
  writeFileSync(join(dir, "Base.tla"), "---- MODULE Base ----\n\\* caf\xe9\nSmall == TRUE\n====\n", "latin1");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nrun n=4 | N=4\n");
  writeFileSync(join(dir, "One.mutations"), "mutation skip\ndetects Small\n- x + 1\n+ x \\* BUG\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  // TLC keeps the mutated module it was given.
  const java = fakeTlc(dir, [
    'for last; do :; done',
    'if grep -q BUG "$last"; then cp "$last" "$TASK_TRACE"; cat "$TLC_LOG"; exit 12; fi',
    tlcSuccess(),
  ].join("\n"));
  const result = run(dir, "mutate.py", [join(dir, "One.mutations")], { JAVA: java, TLC_JAR: join(dir, "tools.jar"), TLC_LOG: join(logs, "tlc-invariant.log") });
  assert.equal(result.stdout, "ENGINE TLC 2.19 (custom JAR)\nDETECTED skip: Small fails in run 'n=4' (Invariant Small is violated)\nSUMMARY 1 of 1 mutations detected\n", result.stderr);
  assert.equal(result.status, 0);
  assert.equal(readFileSync(join(dir, "calls"), "latin1"), spec.replace("x + 1", "x \\* BUG"));
});

test("the mutation runner names a mutations file, a Lean model or a Rust model that is not UTF-8", () => {
  const dir = realpathSync(fixture());
  for (const [model, damaged] of [["One.tla", "One.mutations"], ["Two.lean", "Two.lean"], ["three.rs", "three.rs"]]) {
    const mutations = model.replace(/\w+$/, "mutations");
    for (const name of [model, mutations]) writeFileSync(join(dir, name), name === damaged ? "# caf\xe9\n" : "", "latin1");
    const result = run(dir, "mutate.py", [join(dir, mutations)]);
    assert.ok(result.stdout.startsWith(`FAIL ${join(dir, damaged)} is not UTF-8: `), result.stdout + result.stderr);
    assert.equal(result.stderr, "");
    assert.equal(result.status, 1);
  }
});

test("the mutation runner rejects text that is absent or repeated, and a property the matrix does not check", () => {
  const cases = [
    [["mutation gone", "detects Small", "- y + 1", "+ y"], "its - text occurs 0 times"],
    [["mutation twice", "detects Small", "- x", "+ y"], "its - text occurs 2 times"],
    // The two matches of === in ==== overlap, so the edit could land at either.
    [["mutation overlapping", "detects Small", "- ===", "+ =="], "its - text occurs 2 times"],
    [["mutation unchecked", "detects Large", "- x + 1", "+ x"], "detects 'Large', which"],
    [["detects Small"], "'detects Small' before any mutation line"],
  ];
  for (const [mutations, message] of cases) {
    const { dir, result } = tlaMutations(["check INVARIANTS Small"], mutations);
    assert.equal(result.status, 1);
    includes(result.stdout, message);
    assert.equal(existsSync(join(dir, "calls")), false);
  }
});

test("the mutation runner checks every mutation's lines before it runs any model", () => {
  const valid = ["mutation valid", "detects Small", "- x + 1", "+ x + 2 \\* BUG"];
  const cases = [
    [["mutation stale", "detects Small", "- y + 1", "+ y"], "mutation 'stale': its - text occurs 0 times"],
    [["mutation silent", "- x + 1", "+ x"], "mutation 'silent' has no detects line"],
    [["mutation twice", "detects Small", "detects Small", "- x + 1", "+ x"], "mutation 'twice' has two detects lines"],
  ];
  for (const [mutation, message] of cases) {
    const { dir, result } = tlaMutations(["check INVARIANTS Small"], [...valid, ...mutation]);
    assert.equal(result.status, 1);
    includes(result.stdout, message);
    excludes(result.stdout, "DETECTED");
    assert.equal(existsSync(join(dir, "calls")), false);
  }
});

test("the mutation runner reports every malformed mutation, with the lines where repeated - text occurs", () => {
  const { dir, result } = tlaMutations(["check INVARIANTS Small"], [
    "mutation gone", "detects Small", "- y + 1", "+ y",
    "mutation valid", "detects Small", "- x + 1", "+ x + 2 \\* BUG",
    "mutation repeated", "detects Small", "- ==", "+ =",
    "mutation silent", "- x + 1", "+ x",
  ]);
  assert.equal(result.status, 1);
  const model = realpathSync(join(dir, "One.tla"));
  assert.equal(result.stdout, [
    `FAIL mutation 'gone': its - text occurs 0 times in ${model}, want 1`,
    `FAIL mutation 'repeated': its - text occurs 8 times in ${model}, want 1 (lines 2, 3, 4, 5, 6, 7)`,
    "FAIL mutation 'silent' has no detects line",
    "",
  ].join("\n"));
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("TLA+ preserves unavailable status without reporting a missed mutation", () => {
  const dir = fixture();
  const path = join(dir, "One.mutations");
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x + 1\nSmall == TRUE\n====\n");
  writeFileSync(path, "mutation skip\ndetects Small\n- x + 1\n+ x\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nrun n=1 | N=1\n");
  const result = run(dir, "mutate.py", [path], { TLC_JAR: join(dir, "absent.jar") });
  assert.equal(result.status, 3, result.stdout);
  assert.ok(result.stdout.startsWith("UNAVAILABLE "), result.stdout);
  excludes(result.stdout, "MISSED");
  excludes(result.stdout, "SUMMARY");
});

test("mutation detector validation precedes all tool runs", () => {
  const { dir, result } = tlaMutations(["check INVARIANTS Small"], ["mutation valid", "detects Small", "- x + 1", "+ 1 + x", "mutation invalid", "detects reach:Missing", "- x + 1", "+ x"]);
  assert.equal(result.status, 1);
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("property mutations ignore reach declarations and reach checks add no property coverage", () => {
  const { result } = tlaMutations(["check INVARIANTS Small", "reach Full | n=4"], ["mutation skip", "detects Small", "- x + 1", "+ x + 2 \\* BUG"]);
  assert.equal(result.status, 0);
  includes(result.stdout, "SUMMARY 1 of 1 mutations detected");
  excludes(result.stdout, "UNCOVERED reach");
});

function reachMutation(java, matrix = "spec One.tla\nreach Full | n=4\nrun n=4 | N=4\n", only = "") {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x + 1\nSmall == TRUE\nFull == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), matrix);
  writeFileSync(join(dir, "One.mutations"), `mutation never full\ndetects reach:Full\n${only ? `only ${only}\n` : ""}- x + 1\n+ x \\* BUG\n`);
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  return run(dir, "mutate.py", [join(dir, "One.mutations")], {
    JAVA: fakeTlc(dir, [
      'for last; do :; done',
      'if ! grep -q BUG "$(dirname "$last")/One.tla"; then',
      '  invariant=$(sed -n "s/^INVARIANT //p" "$(dirname "$last")/MC.cfg")',
      '  echo "Error: Invariant $invariant is violated by the initial state:"; exit 12',
      'fi', java,
    ].join("\n")),
    TLC_JAR: join(dir, "tools.jar"),
  });
}

test("reach mutations are detected by exhausted reach searches, including models that can deadlock", () => {
  const result = reachMutation([
    'for last; do :; done',
    'if grep -q "^INVARIANT Reach" "$(dirname "$last")/MC.cfg"; then',
    `  ${tlcSuccess()}; exit 0`,
    'fi',
    'echo "Error: Deadlock reached."; exit 11',
  ].join("\n"));
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "DETECTED never full: reach:Full fails in run 'n=4' (the model never reaches this state)");
});

test("an unfinished or empty reach search does not detect a mutation", () => {
  for (const [body, detail] of [[tlcSuccess(4, 4, 1), "1 state left on queue"], [tlcSuccess(0), "found no initial states"]]) {
    const result = reachMutation(body);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "did not reach a verdict");
    includes(result.stdout, detail);
    excludes(result.stdout, "DETECTED never full");
  }
});

test("a deadlock alone does not detect a reach mutation", () => {
  const result = reachMutation('echo "Error: Deadlock reached."; exit 11');
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "did not reach a verdict");
  excludes(result.stdout, "DETECTED never full");
});

test("reach mutation filters retain the matrix's first selected run", () => {
  const result = reachMutation(tlcSuccess(),
    "spec One.tla\nreach Full | n=\nrun n=4 | N=4\nrun n=5 | N=5\n", "n=5");
  assert.equal(result.status, 1);
  includes(result.stdout, "FAIL mutation 'never full': no run matches 'n=5' for 'reach:Full'");
  excludes(result.stdout, "DETECTED");
});

test("reach mutation targets and run selection stay within repeated spec sections", () => {
  const result = reachMutation([
    'for last; do :; done',
    'if grep -q "N = 5" "$(dirname "$last")/MC.cfg"; then',
    '  echo "Error: unexpected run"; exit 1',
    'fi',
    tlcSuccess(),
  ].join("\n"), "spec One.tla\nreach Full | chosen\nrun chosen | N=4\nspec ./One.tla\nreach Other | chosen\nrun chosen | N=5\n");
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "DETECTED never full: reach:Full fails in run 'chosen'");
});

test("a detected reach mutation cannot hide an incomplete run in another spec section", () => {
  const result = reachMutation([
    'for last; do :; done',
    'if grep -q "N = 5" "$(dirname "$last")/MC.cfg"; then',
    '  echo "Error: evaluation failed"; exit 1',
    'fi',
    tlcSuccess(),
  ].join("\n"), "spec One.tla\nreach Full | chosen\nrun chosen | N=4\nspec ./One.tla\nreach Full | chosen\nrun chosen | N=5\n");
  assert.equal(result.status, 1);
  includes(result.stdout, "Error: evaluation failed");
  excludes(result.stdout, "DETECTED");
});

test("a reach planning error belongs to its spec even when two specs share a filename", () => {
  const result = reachMutation(tlcSuccess(),
    "spec nested/One.tla\nreach Full | missing\nspec ./One.tla\nreach Full | chosen\nrun chosen | N=4\n");
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "DETECTED never full: reach:Full fails in run 'chosen'");
});

test("malformed mutation matrix checks fail before running a model", () => {
  for (const check of ["check", "check INVARIANTS", "check UNKNOWN Small"]) {
    const { dir, result } = tlaMutations([check], ["mutation one", "detects Small", "- x + 1", "+ x"]);
    assert.equal(result.status, 1);
    includes(result.stdout, "malformed check");
    excludes(result.stderr, "Traceback");
    assert.equal(existsSync(join(dir, "calls")), false);
  }
});

// Gives the unmutated model's checks an hour. TLC_TIMEOUT bounds every TLC run, so on a loaded machine a limit of one
// second can stop the quick unmutated run before the mutant's run it is meant for.
function runWithPatientOriginals(dir, args, extra) {
  const program = [
    "import sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import mutate, runner",
    "check_originals = mutate.check_originals",
    "def patient(plan, checker, *rest):",
    "    limit, checker.timeout_seconds = checker.timeout_seconds, 3600",
    "    try:",
    "        check_originals(plan, checker, *rest)",
    "    finally:",
    "        checker.timeout_seconds = limit",
    "mutate.check_originals = patient",
    `sys.argv = ${JSON.stringify(["mutate.py", ...args])}`,
    "runner.run(mutate.main)",
  ].join("\n");
  return spawnSync("python3", ["-B", "-c", program], {
    encoding: "utf8",
    env: { ...process.env, PATH: join(dir, "bin") + ":" + process.env.PATH, TASK_TRACE: join(dir, "calls"), ...extra },
  });
}

test("timed-out reach and ordinary mutations never count as detected, and timed-out baselines stop", () => {
  const reachResult = (() => {
    const dir = fixture();
    writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x + 1\nSmall == TRUE\nFull == TRUE\n====\n");
    writeFileSync(join(dir, "One.matrix"), "spec One.tla\nreach Full | n=4\nrun n=4 | N=4\n");
    writeFileSync(join(dir, "One.mutations"), "mutation hang\ndetects reach:Full\n- x + 1\n+ x \\* BUG\n");
    writeFileSync(join(dir, "tools.jar"), "user supplied");
    return runWithPatientOriginals(dir, [join(dir, "One.mutations")], {
      JAVA: fakeTlc(dir, [
        'for last; do :; done',
        'if ! grep -q BUG "$(dirname "$last")/One.tla"; then',
        '  invariant=$(sed -n "s/^INVARIANT //p" "$(dirname "$last")/MC.cfg")',
        '  echo "Error: Invariant $invariant is violated by the initial state:"; exit 12',
        'fi',
        'sleep 60',
        tlcSuccess(),
      ].join("\n")),
      TLC_JAR: join(dir, "tools.jar"),
      TLC_TIMEOUT: "1s",
    });
  })();
  assert.equal(reachResult.status, 1);
  includes(reachResult.stdout, "did not reach a verdict");
  includes(reachResult.stdout, "TLC timed out after 1s");
  excludes(reachResult.stdout, "DETECTED hang");

  for (const [hangOriginal, limit] of [[false, "1s"], [true, "3s"]]) {
    const dir = fixture();
    writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x + 1\nSmall == TRUE\nFull == TRUE\n====\n");
    writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nrun n=4 | N=4\n");
    writeFileSync(join(dir, "One.mutations"), "mutation hang\ndetects Small\n- x + 1\n+ x \\* BUG\n");
    writeFileSync(join(dir, "tools.jar"), "user supplied");
    const args = [join(dir, "One.mutations")];
    const extra = {
      JAVA: fakeTlc(dir, hangOriginal ? [
        'sleep 60',
        tlcSuccess(),
      ].join("\n") : [
        'for last; do :; done',
        'if ! grep -q BUG "$(dirname "$last")/One.tla"; then',
        `  ${tlcSuccess()}; exit 0`,
        'fi',
        'sleep 60',
        'cat "$TLC_LOG"; exit 12',
      ].join("\n")),
      TLC_JAR: join(dir, "tools.jar"),
      TLC_LOG: join(logs, "tlc-invariant.log"),
      TLC_TIMEOUT: limit,
    };
    const result = hangOriginal ? run(dir, "mutate.py", args, extra) : runWithPatientOriginals(dir, args, extra);
    assert.equal(result.status, 1);
    includes(result.stdout, hangOriginal ? "FAIL unmutated model did not pass Small" : "did not reach a verdict");
    includes(result.stdout, `TLC timed out after ${limit}`);
    excludes(result.stdout, "DETECTED hang");
  }
});

test("reach mutations keep one worker for the baseline witness and allow TLC_WORKERS for the mutant", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x + 1\nSmall == TRUE\nFull == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nreach Full | n=4\nrun n=4 | N=4\n");
  writeFileSync(join(dir, "One.mutations"), "mutation never full\ndetects reach:Full\n- x + 1\n+ x \\* BUG\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const result = run(dir, "mutate.py", [join(dir, "One.mutations")], {
    JAVA: fakeTlc(dir, [
      'printf "%s\\n" "$*" >> "$TASK_TRACE"',
      'for last; do :; done',
      'if ! grep -q BUG "$(dirname "$last")/One.tla"; then',
      '  invariant=$(sed -n "s/^INVARIANT //p" "$(dirname "$last")/MC.cfg")',
      '  echo "Error: Invariant $invariant is violated by the initial state:"; exit 12',
      'fi',
      tlcSuccess(),
    ].join("\n")),
    TLC_JAR: join(dir, "tools.jar"),
    TLC_WORKERS: "4",
  });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const calls = readFileSync(join(dir, "calls"), "utf8").trim().split("\n");
  assert.equal(calls.length, 2);
  includes(calls[0], "-workers 1");
  includes(calls[1], "-workers 4");
});

test("mutate.py flushes each verdict immediately on non-TTY pipes", async () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\na == x + 1\nb == x + 2\nSmall == TRUE\nEnds == TRUE\nFull == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nrun n=4 | N=4\n");
  writeFileSync(join(dir, "One.mutations"), [
    "mutation first", "detects Small", "- x + 1", "+ x \\* BUG1",
    "mutation second", "detects Small", "- x + 2", "+ x \\* BUG2",
  ].join("\n") + "\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, [
    'for last; do :; done',
    'if grep -q BUG2 "$last"; then sleep 0.6; fi',
    'if grep -q BUG "$last"; then cat "$TLC_LOG"; exit 12; fi',
    tlcSuccess(),
  ].join("\n"));
  const times = [];
  await new Promise((resolve, reject) => {
    const child = spawn("python3", [join(scripts, "mutate.py"), join(dir, "One.mutations")], {
      env: { ...process.env, JAVA: java, TLC_JAR: join(dir, "tools.jar"), TLC_LOG: join(logs, "tlc-invariant.log") },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let out = "";
    child.stdout.on("data", (chunk) => {
      out += chunk.toString("utf8");
      if (out.includes("DETECTED first:") && times.length === 0) times.push(Date.now());
      if (out.includes("SUMMARY 2 of 2") && times.length === 1) times.push(Date.now());
    });
    child.on("close", (code) => (code === 0 ? resolve() : reject(new Error(`exit ${code}: ${out}`))));
  });
  assert.equal(times.length, 2);
  assert.ok(times[1] - times[0] >= 350, `expected streamed first verdict before delayed second verdict (${times[1] - times[0]}ms)`);
});

test("mutate.py supports TLC_ENGINE=everystate without Java, passes -lncheck final, accepts named temporal violations, and tags SUMMARY", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\na == x + 1\nb == x + 2\nSmall == TRUE\nEnds == TRUE\nFull == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), [
    "spec One.tla",
    "check PROPERTIES Ends",
    "reach Full | n=4",
    "run n=4 | N=4",
  ].join("\n") + "\n");
  writeFileSync(join(dir, "One.mutations"), [
    "mutation stall", "detects Ends", "- x + 1", "+ x \\* LIVEBUG",
    "mutation unreached", "detects reach:Full", "- x + 2", "+ x \\* REACHBUG",
  ].join("\n") + "\n");
  const es = fakeEverystate(dir, [
    'printf "%s\\n" "$*" >> "$TASK_TRACE"',
    'for last; do :; done',
    'run_dir=$(dirname "$last")',
    'if grep -q "^INVARIANT Reach" "$run_dir/MC.cfg"; then',
    '  if ! grep -q REACHBUG "$run_dir/One.tla"; then',
    '    inv=$(sed -n "s/^INVARIANT //p" "$run_dir/MC.cfg")',
    '    echo "Error: Invariant $inv is violated by the initial state:"; exit 12',
    '  fi',
    `  ${tlcSuccess()}; exit 0`,
    'fi',
    'if grep -q LIVEBUG "$last"; then',
    '  echo "Error: Temporal property Ends was violated."; exit 13',
    'fi',
    tlcSuccess(),
  ].join("\n"));
  const res = run(dir, "mutate.py", [join(dir, "One.mutations")], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: es,
    JAVA: join(dir, "no-such-java"),
    TLC_CACHE: join(dir, "empty-cache"),
    TLC_WORKERS: "4",
  });
  assert.equal(res.status, 0, res.stdout + res.stderr);
  assert.equal(res.stdout, [
    "ENGINE everystate 0.4.6",
    "DETECTED stall: Ends fails in run 'n=4' (Temporal property Ends was violated)",
    "DETECTED unreached: reach:Full fails in run 'n=4' (the model never reaches this state)",
    "SUMMARY 2 of 2 mutations detected (everystate 0.4.6)",
    "",
  ].join("\n"));
  const calls = readFileSync(join(dir, "calls"), "utf8").trim().split("\n");
  assert.equal(calls.length, 4);
  for (const call of calls) includes(call, "-lncheck final");
  // Baseline reach uses 1 worker; reach mutation allows TLC_WORKERS.
  includes(calls[1], "-workers 1");
  includes(calls[3], "-workers 4");
});
