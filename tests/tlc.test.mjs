// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { assertProcessStopped, command, disconnectProgress, excludes, fakeEverystate, fakeTlc, fixture, includes, locales, logs, removeFixtures, root, run, runAfterStart, scripts, statePredicate, tlcSuccess, tlcSuccessBanner, untimed } from "./helpers.mjs";

afterEach(removeFixtures);

function matrixFixture(lines, java, log = "tlc-invariant.log") {
  const dir = fixture();
  for (const sub of ["a", "b"]) mkdirSync(join(dir, sub));
  writeFileSync(join(dir, "a/One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "a/Helper.tla"), "---- MODULE Helper ----\n====\n");
  writeFileSync(join(dir, "b/Two.tla"), "---- MODULE Two ----\n====\n");
  writeFileSync(join(dir, "checks.matrix"), lines.join("\n") + "\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const passing = tlcSuccess();
  return {
    dir,
    matrix: (args = [], extra = {}) => run(dir, "tlc-matrix.sh", [join(dir, "checks.matrix"), ...args], {
      JAVA: fakeTlc(dir, java ?? passing),
      TLC_JAR: join(dir, "tools.jar"),
      TLC_LOG: join(logs, log),
      ...extra,
    }),
  };
}

test("the matrix runner reduces the trace of an invariant violation", () => {
  const { matrix } = matrixFixture(["spec a/One.tla", "check INVARIANTS Small", "run n=4 | N=4"], 'cat "$TLC_LOG"; exit 12');
  const result = matrix();
  assert.equal(result.status, 1);
  includes(untimed(result.stdout), "FAIL One n=4 in <t>s: Error: Invariant Small is violated.");
  includes(result.stdout, "--- state 4: Step\n    x = 3\n");
  excludes(result.stdout, "/\\ y = 1");
});

test("the matrix runner reports the final state count, not a progress line's", () => {
  const { matrix } = matrixFixture(["spec a/One.tla", "run n=450 | N=450"], [
    'echo "Progress(294) at 2026-10-01 17:24:40: 12,610,693 states generated (12,610,693 s/min), 4,246,783 distinct states found (4,246,783 ds/min), 43,235 states left on queue."',
    tlcSuccess(274591352, 91733851),
  ].join("\n"));
  assert.equal(untimed(matrix().stdout), "ENGINE TLC 2.19 (custom JAR)\nPASS One n=450 91733851 distinct states found in <t>s\nPASS One actions: every action TLC lists fired in some run\nSUMMARY 1 of 1 runs passed, 91733851 distinct states in total\n");
});

test("a passing run's line ends with its wall time and the SUMMARY line has none", () => {
  const { matrix } = matrixFixture(["spec a/One.tla", "run n=1 | N=1"]);
  assert.match(matrix().stdout, /^ENGINE .*\nPASS One n=1 4 distinct states found in \d+\.\ds\nPASS One actions: every action TLC lists fired in some run\nSUMMARY 1 of 1 runs passed, 4 distinct states in total\n$/);
});

test("a failing run's line gives its wall time before the colon", () => {
  const { matrix } = matrixFixture(["spec a/One.tla", "check INVARIANTS Small", "run n=4 | N=4"], 'cat "$TLC_LOG"; exit 12');
  assert.match(matrix().stdout, /^FAIL One n=4 in \d+\.\ds: Error: Invariant Small is violated\.$/m);
});

test("the matrix runner totals the passing runs and their state counts", () => {
  const { matrix } = matrixFixture(
    ["spec a/One.tla", "run small | N=1", "run large | N=2", "spec a/Gone.tla", "run lost | N=1"],
    tlcSuccess("9,000", "1,204"),
  );
  const result = matrix();
  assert.equal(result.status, 1);
  includes(result.stdout, "SUMMARY 2 of 3 runs passed, 2408 distinct states in total\n");
});

test("the matrix runner gives each run only its own spec directory's modules", () => {
  const { dir, matrix } = matrixFixture(
    ["spec a/One.tla", "run first | N=1", "\t", "spec b/Two.tla", "run second |"],
    'for last; do :; done; ls "$(dirname "$last")" | grep tla$ | tr "\\n" " " >> "$TASK_TRACE"; echo >> "$TASK_TRACE"\n' +
      tlcSuccess(),
  );
  const result = matrix();
  excludes(result.stdout, "unknown directive");
  assert.equal(result.status, 0);
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "Helper.tla One.tla \nTwo.tla \n");
});

test("matrix checks affect only subsequent runs and reset at the next spec", () => {
  const { dir, matrix } = matrixFixture([
    "spec a/One.tla", "check INVARIANTS Early", "run first | N=1",
    "check PROPERTIES Later", "run second | N=2", "spec a/One.tla", "run third | N=3",
  ], [
    "for last; do :; done",
    'grep -E "^(INVARIANTS|PROPERTIES)" "$(dirname "$last")/MC.cfg" >> "$TASK_TRACE"',
    'echo END >> "$TASK_TRACE"',
    tlcSuccess(),
  ].join("\n"));
  assert.equal(matrix().status, 0);
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "INVARIANTS Early\nEND\nINVARIANTS Early\nPROPERTIES Later\nEND\nEND\n");
});

// TLC checks a state predicate under PROPERTIES in the initial states alone, so a run that passes proves nothing about the rest.
test("the matrix runner fails each run that checks a state predicate as a property, without exploring the model", () => {
  for (const line of ["PROPERTY Small", "PROPERTIES Ends Small"]) {
    const { dir, matrix } = matrixFixture(["spec a/One.tla", `check ${line}`, "run n=4 | N=4", "run n=5 |"],
      `echo run >> "$TASK_TRACE"; ${tlcSuccess()}`);
    const result = matrix([], { FAKE_LEVEL: `[ "$name" = Ends ] || { ${statePredicate.tlc}; }` });
    assert.equal(result.status, 1, result.stdout + result.stderr);
    const refused = "in <t>s: TLC checks a state predicate under PROPERTIES in the initial states only; check Small under INVARIANTS";
    assert.equal(untimed(result.stdout), "ENGINE TLC 2.19 (custom JAR)\n"
      + `FAIL One n=4 ${refused}\nFAIL One n=5 ${refused}\nSUMMARY 0 of 2 runs passed, 0 distinct states in total\n`);
    assert.equal(existsSync(join(dir, "calls")), false);
  }
});

test("a property whose level TLC does not give fails a run that passes, and leaves a failing run's own error in place", () => {
  const unknown = { FAKE_LEVEL: 'echo "Error: The invariant $name specified in the configuration file"; exit 151' };
  const checks = ["spec a/One.tla", "check PROPERTIES Ends", "run n=4 | N=4"];
  const passing = matrixFixture(checks).matrix([], unknown);
  assert.equal(passing.status, 1, passing.stdout);
  includes(untimed(passing.stdout), "FAIL One n=4 in <t>s: TLC did not say whether Ends is a state predicate, which it checks under PROPERTIES "
    + "in the initial states only: Error: The invariant Ends specified in the configuration file\n");
  const failing = matrixFixture(checks, 'echo "Error: The property Ends is not defined."; exit 151').matrix([], unknown);
  assert.equal(failing.status, 1, failing.stdout);
  includes(untimed(failing.stdout), "FAIL One n=4 in <t>s: Error: The property Ends is not defined.\n");
});

test("a run that replaces a definition gets a level of its own for each property, whichever run comes first", () => {
  const runs = ["run four | N=4", "run five | N=5", "run replaced | N=4 Gate=FALSE"];
  for (const order of [runs, [...runs].reverse()]) {
    const { dir, matrix } = matrixFixture(["spec a/One.tla", "check PROPERTY Ends", ...order]);
    const { stdout } = matrix([], { FAKE_LEVEL: `echo asked >> "$TASK_TRACE"; if grep -q "Gate = FALSE" "$cfg"; then ${statePredicate.tlc}; fi` });
    includes(stdout, "PASS One four ");
    includes(stdout, "PASS One five ");
    includes(untimed(stdout), "FAIL One replaced in <t>s: TLC checks a state predicate under PROPERTIES in the initial states only; check Ends under INVARIANTS\n");
    assert.equal(readFileSync(join(dir, "calls"), "utf8"), "asked\nasked\n");
  }
});

test("the matrix runner reports a missing spec in one line without starting TLC", () => {
  const { dir, matrix } = matrixFixture(["spec a/Gone.tla", "run only | N=1"], 'echo started >> "$TASK_TRACE"');
  const result = matrix();
  assert.equal(result.status, 1);
  assert.equal(result.stdout, "ENGINE TLC 2.19 (custom JAR)\nFAIL Gone only: spec a/Gone.tla not found\nSUMMARY 0 of 1 runs passed, 0 distinct states in total\n");
  assert.equal(result.stderr, "");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the matrix runner names the matrix when it has no runs and the filter when none match", () => {
  const { dir, matrix } = matrixFixture(["spec a/One.tla"]);
  assert.equal(matrix().stdout, `ENGINE TLC 2.19 (custom JAR)\nFAIL no run in ${join(dir, "checks.matrix")}\n`);
  assert.equal(matrix(["absent"]).stdout, `ENGINE TLC 2.19 (custom JAR)\nFAIL no run matching 'absent' in ${join(dir, "checks.matrix")}\n`);
});

test("the matrix runner fails a check line that no spec would keep", () => {
  const { matrix } = matrixFixture(["check INVARIANTS Small", "spec a/One.tla", "run n=4 | N=4"]);
  const result = matrix();
  assert.equal(result.status, 1);
  includes(result.stdout, "FAIL check 'INVARIANTS Small' before any spec line");
});

test("the matrix runner reads a matrix that holds bytes that are not UTF-8", () => {
  const { dir, matrix } = matrixFixture([]);
  writeFileSync(join(dir, "checks.matrix"), Buffer.concat([Buffer.from("# caf"), Buffer.from([0xe9]), Buffer.from("\nspec a/One.tla\nrun n=1 | N=1\n")]));
  const result = matrix();
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(untimed(result.stdout), "PASS One n=1 4 distinct states found in <t>s\n");
});

test("the matrix runner prints a label that the locale cannot encode, and the same verdict", () => {
  const { matrix } = matrixFixture(["spec a/One.tla", "run max≤2 | N=2"]);
  for (const locale of locales) {
    const result = matrix([], locale);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    includes(untimed(result.stdout), "PASS One max≤2 4 distinct states found in <t>s\n");
  }
});

test("the matrix runner fails a run line without a bar instead of inventing a constant", () => {
  const { dir, matrix } = matrixFixture(["spec a/One.tla", "run n=4"], 'echo started >> "$TASK_TRACE"');
  const result = matrix();
  assert.equal(result.status, 1);
  includes(result.stdout, "FAIL run 'n=4' has no | before its constants");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("malformed constant bindings fail the run and baseline while later valid bindings reach TLC intact", () => {
  const invalid = ["Mode", "Mode=", "=Mode"];
  const { dir, matrix } = matrixFixture([
    "spec a/One.tla",
    ...invalid.map(token => `run bad | N=1 ${token}`),
    'run valid | Mode=Mode   Workers={a,b}  Token="a=b"',
  ], [
    'for last; do :; done',
    'cat "$(dirname "$last")/MC.cfg" >> "$TASK_TRACE"',
    tlcSuccess(),
  ].join("\n"));
  const result = matrix();
  assert.equal(result.status, 1, result.stdout);
  const record = join(dir, "baseline.json");
  const baseline = run(dir, "baseline.py", ["record", record, join(dir, "checks.matrix")]);
  assert.equal(baseline.status, 1, baseline.stdout);
  for (const token of invalid) {
    const diagnostic = `malformed constant '${token}' in run 'bad': expected Name=Value`;
    includes(result.stdout, diagnostic);
    includes(baseline.stdout, diagnostic);
  }
  assert.equal(existsSync(record), false);
  includes(result.stdout, "PASS One valid");
  assert.equal(readFileSync(join(dir, "calls"), "utf8").trimEnd(),
    'CONSTANTS\n  Mode = Mode\n  Workers = {a,b}\n  Token = "a=b"\nSPECIFICATION Spec');
});

test("an existing JAR whose TLC entry point cannot run is unavailable", () => {
  const dir = fixture();
  const jar = join(dir, "bad.jar");
  writeFileSync(jar, "not a jar");
  const matrix = join(dir, "One.matrix");
  writeFileSync(matrix, "spec One.tla\nrun n=1 | N=1\n");
  const java = command(dir, "bad-java", '[ "$1" = "-version" ] && exit 0\necho "Could not find or load main class tlc2.TLC" >&2; exit 1');
  for (const [script, args] of [["setup.sh", ["tla"]], ["tlc-matrix.sh", [matrix]]]) {
    const result = run(dir, script, args, { JAVA: java, TLC_JAR: jar });
    assert.equal(result.status, 3, result.stdout);
    assert.ok(result.stdout.startsWith("UNAVAILABLE "), result.stdout);
    includes(result.stdout, "tlc2.TLC");
    excludes(result.stdout, "READY");
    excludes(result.stdout, "SUMMARY");
  }
});

test("the pinned TLC help command may return 1 after printing its help", () => {
  const dir = fixture();
  const jar = join(dir, "tools.jar");
  writeFileSync(jar, "supplied");
  const java = command(dir, "help-java", `[ "$1" = "-version" ] && exit 0
if [[ "$*" == *" -help" ]]; then echo "TLC - provides model checking and simulation of TLA+ specifications - Version 2.19"; exit 1; fi
${tlcSuccess()}`);
  const result = run(dir, "setup.sh", ["tla"], { JAVA: java, TLC_JAR: jar });
  assert.equal(result.status, 0, result.stdout);
  includes(result.stdout, "READY TLC");
});

const reachJava = [
  'for last; do :; done',
  'dir=$(dirname "$last")',
  'if grep -q "^INVARIANT Reach" "$dir/MC.cfg"; then',
  '  name=$(sed -n "s/^INVARIANT //p" "$dir/MC.cfg")',
  '  sed "s/ReachNegated/$name/g" "$TLC_LOG"',
  '  exit 12',
  'fi',
  tlcSuccess(),
].join("\n");

const reachFixture = (lines, java = reachJava, log = "tlc-reach.log") => matrixFixture(lines, java, log);

test("reach checks report the shortest witness and count separately", () => {
  const { matrix } = reachFixture(["spec a/One.tla", "reach Full | n=1", "run n=1 | N=1"]);
  const result = matrix();
  assert.equal(result.status, 0);
  includes(result.stdout, "PASS One reach Full n=1: shortest trace 2 states (1 transitions)");
  includes(result.stdout, "SUMMARY 1 of 1 runs passed, 1 of 1 reach checks passed, 4 distinct states in total");
});

test("reach checks recognize an initial-state witness", () => {
  const { matrix } = reachFixture(["spec a/One.tla", "reach Full | n=1", "run n=1 | N=1"], reachJava, "tlc-reach-initial.log");
  const result = matrix();
  assert.equal(result.status, 0);
  includes(result.stdout, "shortest trace 1 states (0 transitions)");
});

test("an exhaustive reach search without a witness fails", () => {
  const { matrix } = reachFixture(["spec a/One.tla", "reach Full | n=1", "run n=1 | N=1"], tlcSuccess());
  const result = matrix();
  assert.equal(result.status, 1);
  includes(result.stdout, "FAIL One reach Full n=1: the model never reaches this state");
  includes(result.stdout, "0 of 1 reach checks passed");
});

test("a success banner needs an empty final queue for ordinary and reach checks", () => {
  const progress = 'echo "Progress(3): 3 states generated, 3 distinct states found, 0 states left on queue."';
  for (const [body, reason] of [
    [`${progress}; ${tlcSuccess(4, 4, 1)}`, "1 state left on queue"],
    [`${tlcSuccessBanner}; ${progress}`, "final queue count is missing"],
  ]) {
    const { matrix } = reachFixture(["spec a/One.tla", "reach Full | n=1", "run n=1 | N=1"], body);
    const result = matrix();
    assert.equal(result.status, 1, result.stdout);
    includes(untimed(result.stdout), `FAIL One n=1 in <t>s: TLC did not complete the search: ${reason}`);
    includes(result.stdout, `FAIL One reach Full n=1: TLC did not complete the reach check: ${reason}`);
    includes(result.stdout, "SUMMARY 0 of 1 runs passed, 0 of 1 reach checks passed, 0 distinct states in total");
    excludes(result.stdout, "the model never reaches this state");
  }
});

test("only a contiguous witness of the requested invariant can establish a history match", () => {
  const dir = fixture();
  const adapter = join(dir, "One.tla");
  const jar = join(dir, "tools.jar");
  const log = join(dir, "recorded.log");
  writeFileSync(adapter, "---- MODULE One ----\n====\n");
  writeFileSync(jar, "test fixture");
  const env = { JAVA: fakeTlc(dir, reachJava), TLC_JAR: jar, TLC_LOG: log };
  const trace = readFileSync(join(logs, "tlc-reach.log"), "utf8");
  symlinkSync("missing.tla", join(dir, ".#Notes.tla"));
  const check = (text, count) => {
    writeFileSync(log, text);
    return run(dir, "trace-check.py", [adapter, String(count)], env);
  };
  assert.equal(check(trace.replace("\n\nState 2", "\nState 2"), 1).status, 0);
  for (const suffix of ["", "\nError: The following behavior constitutes a counter-example:\nState 3: <Other>\nx = 99\n"]) {
    const result = check(trace + suffix, 2);
    assert.equal(result.status, 4, result.stdout);
    includes(result.stdout, "Witness for 2 operations has only 1 transition.");
  }
  for (const bad of [trace.replace("State 2:", "State 3:"), trace.replace("The behavior up to this point is:", "Noise"),
    trace.slice(0, trace.indexOf("State 2:")) + "State 2: <Step>\n"]) {
    const result = check(bad, 1);
    assert.equal(result.status, 4, result.stdout);
    includes(result.stdout, "INCONCLUSIVE One operations=1\n");
    excludes(result.stdout, "MATCH");
  }
});

test("the action coverage walk follows real EXTENDS and INSTANCE edges once", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), '---- MODULE One ----\nEXTENDS Two\nText == "EXTENDS Ghost"\n(* INSTANCE Ghost *)\n====\n');
  writeFileSync(join(dir, "Two.tla"), '---- MODULE Two ----\nEXTENDS One\nI == INSTANCE Three\nText == "INSTANCE Ghost"\n====\n');
  const script = "import sys, json, pathlib; sys.path.insert(0, sys.argv[1]); import tla_source; " +
    "print(json.dumps(tla_source.reached(pathlib.Path(sys.argv[2]), 'One')))";
  const result = spawnSync("python3", ["-IB", "-c", script, scripts, dir], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout), ["One", "Two", "Three"]);
});

test("an incomplete trace search cannot establish a mismatch", () => {
  const dir = fixture();
  const adapter = join(dir, "One.tla");
  writeFileSync(adapter, "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const result = run(dir, "trace-check.py", [adapter, "4"], {
    JAVA: fakeTlc(dir, tlcSuccess(4, 4, 1)),
    TLC_JAR: join(dir, "tools.jar"),
  });
  assert.equal(result.status, 4, result.stdout + result.stderr);
  includes(result.stdout, "INCONCLUSIVE One operations=4");
  includes(result.stdout, "1 state left on queue");
  excludes(result.stdout, "MISMATCH");
});

test("reach parsing rejects missing spec, operator, separator, or label", () => {
  for (const directive of ["reach Full | n=1", "spec a/One.tla\nreach Full", "spec a/One.tla\nreach Full |", "spec a/One.tla\nreach | n=1"]) {
    const { matrix } = reachFixture([directive, "spec a/One.tla", "run n=1 | N=1"]);
    assert.equal(matrix().status, 1, directive);
  }
});

test("reach reports unmatched labels and resets at the next spec", () => {
  const { matrix } = reachFixture(["spec a/One.tla", "reach Full | absent", "run n=1 | N=1", "spec b/Two.tla", "run absent | N=1"]);
  const result = matrix();
  assert.equal(result.status, 1);
  includes(result.stdout, "reach Full: no run matching 'absent'");
  excludes(result.stdout, "PASS Two reach");
});

test("reach chooses the first matching run even when declared after it", () => {
  const { dir, matrix } = reachFixture(["spec a/One.tla", "run n=1 first | N=1", "run n=1 second | N=2", "reach Full | n=1"],
    'for last; do :; done\ngrep "N =" "$(dirname "$last")/MC.cfg" >> "$TASK_TRACE"\n' + reachJava);
  assert.equal(matrix().status, 0);
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "  N = 1\n  N = 2\n  N = 1\n");
  const filtered = matrix(["second"]);
  assert.equal(filtered.status, 0);
  excludes(filtered.stdout, "PASS One reach");
});

test("reach uses one worker and disables deadlock only for witness searches", () => {
  const { dir, matrix } = reachFixture(["spec a/One.tla", "reach Full | n=1", "run n=1 | N=1"],
    'printf "%s\\n" "$*" >> "$TASK_TRACE"\n' + reachJava);
  assert.equal(matrix().status, 0);
  const calls = readFileSync(join(dir, "calls"), "utf8").trim().split("\n");
  excludes(calls[0], "-deadlock");
  includes(calls[1], "-workers 1");
  includes(calls[1], "-deadlock");
});

test("each TLC run gets its own existing java.io.tmpdir", () => {
  const { dir, matrix } = matrixFixture(["spec a/One.tla", "run first | N=1", "run second | N=2"], [
    'for arg; do case "$arg" in -Djava.io.tmpdir=*) tmp=${arg#-Djava.io.tmpdir=}; [ -d "$tmp" ] && echo "$tmp" >> "$TASK_TRACE";; esac; done',
    tlcSuccess(),
  ].join("\n"));
  assert.equal(matrix().status, 0);
  const tmpdirs = existsSync(join(dir, "calls")) ? readFileSync(join(dir, "calls"), "utf8").trim().split("\n") : [];
  assert.equal(tmpdirs.length, 2, `java.io.tmpdir per launch: ${JSON.stringify(tmpdirs)}`);
  assert.notEqual(tmpdirs[0], tmpdirs[1]);
});

test("reach does not confuse a runtime error with an unreachable state", () => {
  const { matrix } = reachFixture(["spec a/One.tla", "reach Full | n=1", "run n=1 | N=1"], 'echo "Error: undefined operator Full"; exit 1');
  const result = matrix();
  assert.equal(result.status, 1);
  excludes(result.stdout, "the model never reaches this state");
  includes(result.stdout, "FAIL One reach Full n=1: TLC did not complete the reach check: Error: undefined operator Full\n");
});

// A TLC that the system kills, as when memory runs out, prints no line that starts with "Error:".
test("a TLC that ends without an error line is named with its exit status in a run and in a reach check", () => {
  for (const [body, status] of [["kill -KILL $$", -9], ['echo "Progress(9): 3 states left on queue."; exit 137', 137]]) {
    const { matrix } = reachFixture(["spec a/One.tla", "reach Full | n=1", "run n=1 | N=1"], body);
    const result = matrix();
    assert.equal(result.status, 1, result.stdout);
    includes(untimed(result.stdout), `FAIL One n=1 in <t>s: TLC exited ${status}\n`);
    includes(result.stdout, `FAIL One reach Full n=1: TLC did not complete the reach check: TLC exited ${status}\n`);
  }
});

test("a TLC that is killed after it reached the state is named with its exit status", () => {
  for (const log of ["tlc-reach.log", "tlc-reach-initial.log"]) {
    const { matrix } = reachFixture(["spec a/One.tla", "reach Full | n=1", "run n=1 | N=1"], reachJava.replace("exit 12", () => "kill -KILL $$"), log);
    const result = matrix();
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, "FAIL One reach Full n=1: TLC did not complete the reach check: TLC exited -9\n");
  }
});

test("reach searches do not inherit ordinary checks", () => {
  const { dir, matrix } = reachFixture(["spec a/One.tla", "check INVARIANTS Small", "check PROPERTIES Ends", "reach Full | n=1", "run n=1 | N=1"],
    'for last; do :; done\ngrep -E "^(INVARIANT|PROPERT)" "$(dirname "$last")/MC.cfg" >> "$TASK_TRACE"\n' + reachJava);
  assert.equal(matrix().status, 0);
  const checks = readFileSync(join(dir, "calls"), "utf8").trim().split("\n");
  assert.equal(checks.length, 3);
  assert.equal(checks[0], "INVARIANTS Small");
  assert.equal(checks[1], "PROPERTIES Ends");
  assert.match(checks[2], /^INVARIANT Reach[a-f0-9]+Negated$/);
});

test("a different invariant violation cannot pass a reach check", () => {
  const { matrix } = reachFixture(["spec a/One.tla", "reach Full | n=1", "run n=1 | N=1"], 'echo "Error: Invariant Other is violated."; echo "State 1: <Init>"; exit 12');
  const result = matrix();
  assert.equal(result.status, 1);
  excludes(result.stdout, "PASS One reach");
  excludes(result.stdout, "the model never reaches this state");
});

test("the matrix runner rejects empty or unsupported checks", () => {
  for (const check of ["check", "check INVARIANTS", "check UNKNOWN Small"]) {
    const { matrix } = matrixFixture(["spec a/One.tla", check, "run n=1 | N=1"]);
    const result = matrix();
    assert.equal(result.status, 1);
    includes(result.stdout, "malformed check");
  }
});

// Record each launch's SYMMETRY line, or none, and its check lines, then answer as reachJava does.
const symmetryJava = [
  'for last; do :; done',
  'cfg="$(dirname "$last")/MC.cfg"',
  '{ grep "^SYMMETRY" "$cfg" || echo none; grep -E "^(INVARIANT|PROPERT)" "$cfg"; echo END; } >> "$TASK_TRACE"',
  reachJava,
].join("\n");

test("a symmetry line adds SYMMETRY to each run and reach check of its section, wherever it stands", () => {
  const { dir, matrix } = reachFixture([
    "spec a/One.tla", "run first | N=1", "reach Full | first", "symmetry Perms", "check INVARIANTS Small", "run second | N=2",
    "spec b/Two.tla", "run third | N=3",
  ], symmetryJava);
  const result = matrix();
  assert.equal(result.status, 0, result.stdout);
  const calls = readFileSync(join(dir, "calls"), "utf8").split("END\n");
  assert.deepEqual(calls.slice(0, 2), ["SYMMETRY Perms\n", "SYMMETRY Perms\nINVARIANTS Small\n"]);
  assert.match(calls[2], /^SYMMETRY Perms\nINVARIANT Reach[a-f0-9]+Negated\n$/);
  assert.deepEqual(calls.slice(3), ["none\n", ""]);
  assert.match(result.stdout, /^PASS One first 4 distinct states found under symmetry Perms in \d+\.\ds$/m);
  assert.equal(untimed(result.stdout), [
    "ENGINE TLC 2.19 (custom JAR)",
    "PASS One first 4 distinct states found under symmetry Perms in <t>s",
    "PASS One second 4 distinct states found under symmetry Perms in <t>s",
    "PASS One reach Full first under symmetry Perms: shortest trace 2 states (1 transitions)",
    "PASS Two third 4 distinct states found in <t>s",
    "PASS One actions: every action TLC lists fired in some run",
    "PASS Two actions: every action TLC lists fired in some run",
    "SUMMARY 3 of 3 runs passed, 1 of 1 reach checks passed, 12 distinct states in total",
    "",
  ].join("\n"));
});

test("a failing run or reach check under symmetry names the operator before the colon", () => {
  const { matrix } = reachFixture(["spec a/One.tla", "symmetry Perms", "check INVARIANTS Small", "reach Full | n=4", "run n=4 | N=4"], [
    'for last; do :; done',
    `grep -q "^INVARIANT Reach" "$(dirname "$last")/MC.cfg" && { ${tlcSuccess()}; exit 0; }`,
    'cat "$TLC_LOG"; exit 12',
  ].join("\n"), "tlc-invariant.log");
  const result = matrix();
  assert.equal(result.status, 1, result.stdout);
  assert.match(result.stdout, /\nFAIL One n=4 under symmetry Perms in \d+\.\ds: Error: Invariant Small is violated\.\n/);
  includes(result.stdout, "\nFAIL One reach Full n=4 under symmetry Perms: the model never reaches this state\n");
});

test("a section that checks a property refuses symmetry in either line order and runs without it", () => {
  for (const lines of [
    ["spec a/One.tla", "symmetry Perms", "check INVARIANTS Small", "check PROPERTIES Ends Live", "run n=1 | N=1"],
    ["spec a/One.tla", "check INVARIANTS Small", "check PROPERTY Ends", "check PROPERTY Live", "run n=1 | N=1", "symmetry Perms"],
  ]) {
    const { dir, matrix } = matrixFixture(lines, symmetryJava);
    const result = matrix();
    assert.equal(result.status, 1, result.stdout);
    const liveness = lines.filter(line => line.startsWith("check PROPERT")).map(line => line.slice(6)).join("; ");
    assert.ok(result.stdout.startsWith(`ENGINE TLC 2.19 (custom JAR)\nFAIL symmetry Perms in the a/One.tla section, which checks ${liveness}: `
      + "TLC can miss a liveness violation under symmetry, so the section runs without it; check the properties in a section without symmetry\n"
      + "PASS One n=1"), result.stdout);
    excludes(readFileSync(join(dir, "calls"), "utf8"), "SYMMETRY");
    const record = join(dir, "baseline.json");
    const baseline = run(dir, "baseline.py", ["record", record, join(dir, "checks.matrix")]);
    assert.equal(baseline.status, 1, baseline.stdout);
    includes(baseline.stdout, "FAIL symmetry Perms in the a/One.tla section");
    assert.equal(existsSync(record), false);
  }
});

test("the matrix runner fails a malformed, misplaced or repeated symmetry line and applies none", () => {
  for (const [lines, diagnostic] of [
    [["symmetry Perms", "spec a/One.tla"], "FAIL symmetry 'Perms' before any spec line\n"],
    [["spec a/One.tla", "symmetry"], "FAIL malformed symmetry '': expected symmetry <Operator>\n"],
    [["spec a/One.tla", "symmetry Perms", "symmetry Other"],
      "FAIL symmetry lines Perms, Other in one a/One.tla section, which runs without symmetry; give it one symmetry line\n"],
  ]) {
    const { dir, matrix } = matrixFixture([...lines, "run n=1 | N=1"], symmetryJava);
    const result = matrix();
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, diagnostic);
    assert.equal(readFileSync(join(dir, "calls"), "utf8"), "none\nEND\n");
  }
});

// The fake engine records each run and passes it, so a line that reaches the cfg unchecked exits 0.
const recordingPass = `echo started >> "$TASK_TRACE"; ${tlcSuccess()}`;

test("setup and the matrix runner refuse a TLC_WORKERS that is neither auto nor a worker count, with either engine", () => {
  const { dir } = matrixFixture(["spec a/One.tla", "run n=1 | N=1"]);
  for (const workers of ["two", "0", "-1", "2147483648"]) {
    const setup = run(dir, "setup.sh", ["tla"], { TLC_JAR: join(dir, "tools.jar"), TLC_WORKERS: workers });
    assert.equal(setup.status, 3, `${workers}: ${setup.stdout}${setup.stderr}`);
    assert.ok(setup.stdout.startsWith(`UNAVAILABLE TLC_WORKERS='${workers}'`), setup.stdout);
    for (const engineName of ["tlc", "everystate"]) {
      const result = run(dir, "tlc-matrix.sh", [join(dir, "checks.matrix")], { ...engineEnv(dir, engineName), TLC_WORKERS: workers });
      assert.equal(result.status, 3, `${engineName} ${workers}: ${result.stdout}${result.stderr}`);
      assert.ok(result.stdout.startsWith(`UNAVAILABLE TLC_WORKERS='${workers}'`), result.stdout);
      assert.equal(existsSync(join(dir, "calls")), false, `${engineName} ${workers}`);
    }
  }
});

function engineEnv(dir, engineName) {
  return engineName === "everystate"
    ? { TLC_ENGINE: "everystate", EVERYSTATE: fakeEverystate(dir, recordingPass), JAVA: join(dir, "no-such-java") }
    : { JAVA: fakeTlc(dir, recordingPass), TLC_JAR: join(dir, "tools.jar") };
}

const backslashProblem = "holds a backslash inside a string, which TLC and everystate read differently";
const backtickProblem = "holds a backtick inside a string, which TLC's cfg lexer reads as a delimiter";
const nonAsciiStringProblem = "holds a non-ASCII character inside a string, which TLC and everystate read differently";
const intRangeProblem = "holds an integer outside TLC's 32-bit range (0..2147483647)";
const singleValueProblem = "is not a single cfg constant value (integer, string, model value, or set of them)";

// Each line can add a statement to the cfg that TLC or everystate reads, hide the statements after it,
// or give TLC and everystate different models.
const cfgInjections = [
  ["check INVARIANTS Small PROPERTIES Bogus", "check name 'PROPERTIES' is a cfg keyword"],
  ["check INVARIANTS TYPE", "check name 'TYPE' is a cfg keyword"],
  ["check PROPERTIES TYPE_CONSTRAINT", "check name 'TYPE_CONSTRAINT' is a cfg keyword"],
  ["check INVARIANTS _POSSIBLE", "check name '_POSSIBLE' is a cfg keyword"],
  ["check INVARIANTS ENABLED", "check name 'ENABLED' is a TLA+ reserved word"],
  ["check INVARIANTS Small(**)", "check name 'Small(**)' is not a TLA+ identifier"],
  ["check INVARIANTS WF_vars", "check name 'WF_vars' is not a TLA+ identifier"],
  ["reach CONSTANTS | n=1", "reach operator 'CONSTANTS' is a TLA+ reserved word"],
  ["reach Full() | n=1", "reach operator 'Full()' is not a TLA+ identifier"],
  ["symmetry PROPERTIES", "symmetry operator 'PROPERTIES' is a cfg keyword"],
  ["symmetry LET", "symmetry operator 'LET' is a TLA+ reserved word"],
  ["symmetry Perms()", "symmetry operator 'Perms()' is not a TLA+ identifier"],
  ["symmetry Perms PROPERTIES Live", "symmetry operator 'Perms PROPERTIES Live' is not a TLA+ identifier"],
  ["run bad | N=1 FailAt={}PROPERTIES(**)Bogus",
    "constant 'FailAt={}PROPERTIES(**)Bogus' in run 'bad' holds the cfg keyword PROPERTIES outside a whole value or set element"],
  // TLC 1.7.4 and everystate 0.4.6 both pass this run, reading CONSTANT as the start of a second CONSTANTS statement.
  ["run bad | N=1 FailAt={}CONSTANT", "constant 'FailAt={}CONSTANT' in run 'bad' holds the cfg keyword CONSTANT outside a whole value or set element"],
  ["run bad | N=1 Mode=x,INIT", "constant 'Mode=x,INIT' in run 'bad' holds the cfg keyword INIT outside a whole value or set element"],
  ["run bad | N=1 Mode=INIT}", "constant 'Mode=INIT}' in run 'bad' holds the cfg keyword INIT outside a whole value or set element"],
  ["run bad | N=1 Mode={INIT", "constant 'Mode={INIT' in run 'bad' holds the cfg keyword INIT outside a whole value or set element"],
  ['run bad | N=1 Tag="x"CONSTANT', `constant 'Tag="x"CONSTANT' in run 'bad' holds the cfg keyword CONSTANT outside a whole value or set element`],
  ['run bad | N=1 Mode={"a"INIT}', `constant 'Mode={"a"INIT}' in run 'bad' holds the cfg keyword INIT outside a whole value or set element`],
  ["run bad | N=1 FailAt={}\\*", "constant 'FailAt={}\\*' in run 'bad' holds the comment opener \\*"],
  ["run bad | N=1 FailAt=(*", "constant 'FailAt=(*' in run 'bad' holds the comment opener (*"],
  ['run bad | N=1 Tag="a', `constant 'Tag="a' in run 'bad' opens a string that it does not close`],
  ['run bad | N=1 Tag="#1"', `constant 'Tag="' in run 'bad' opens a string that it does not close`],
  // TLC 1.7.4 reads "a\"b" as 4 characters and everystate 0.4.6 as 3, and TLC stops on "a\qb", which everystate reads as "aqb".
  ['run bad | N=1 Tag="a\\"b"', `constant 'Tag="a\\"b"' in run 'bad' ${backslashProblem}`],
  ['run bad | N=1 Tag={"a\\qb",Other}', `constant 'Tag={"a\\qb",Other}' in run 'bad' ${backslashProblem}`],
  ['run bad | N=1 Note="a\\"PROPERTIES"', `constant 'Note="a\\"PROPERTIES"' in run 'bad' ${backslashProblem}`],
  // Multi-token CONSTANTS assignments/replacements can override invariants in both TLC 1.7.4 and everystate 0.4.6
  // without naming any cfg keyword, and negative integers or non-identifier atoms diverge between engines.
  ["run bad | N={1}B<-Alt", `constant 'N={1}B<-Alt' in run 'bad' ${singleValueProblem}`],
  ["run bad | N={1}B=TRUE", `constant 'N={1}B=TRUE' in run 'bad' ${singleValueProblem}`],
  ['run bad | N="x"B<-Alt', `constant 'N="x"B<-Alt' in run 'bad' ${singleValueProblem}`],
  ["run bad | N=+B<-Alt", `constant 'N=+B<-Alt' in run 'bad' ${singleValueProblem}`],
  ["run bad | N=-1", `constant 'N=-1' in run 'bad' ${singleValueProblem}`],
  ["run bad | N=_1", `constant 'N=_1' in run 'bad' ${singleValueProblem}`],
  ["run bad | N=WF_x", `constant 'N=WF_x' in run 'bad' ${singleValueProblem}`],
  ["run bad | N=12abc", `constant 'N=12abc' in run 'bad' ${singleValueProblem}`],
  ["run bad | N=2147483648", `constant 'N=2147483648' in run 'bad' ${intRangeProblem}`],
  // Python 3.11+ refuses int() on a string of more than 4300 digits, which crashed the runner instead of rejecting it.
  [`run bad | N=${"9".repeat(4301)}`, `constant 'N=${"9".repeat(4301)}' in run 'bad' ${intRangeProblem}`],
  [`run bad | N={1,${"9".repeat(5000)}}`, `constant 'N={1,${"9".repeat(5000)}}' in run 'bad' ${intRangeProblem}`],
  ['run bad | N="a`b" Tag="c\'d"', `constant 'N="a\`b"' in run 'bad' ${backtickProblem}`],
  ['run bad | N="Ā"', `constant 'N="Ā"' in run 'bad' ${nonAsciiStringProblem}`],
  ['run bad | N="😀"', `constant 'N="😀"' in run 'bad' ${nonAsciiStringProblem}`],
  ['run bad | N="a""b"', `constant 'N="a""b"' in run 'bad' ${singleValueProblem}`],
  ["run bad | N={1,}", `constant 'N={1,}' in run 'bad' ${singleValueProblem}`],
  ["run bad | N={1", `constant 'N={1' in run 'bad' ${singleValueProblem}`],
  // Control and non-ASCII whitespace can cause TLC 1.7.4's cfg lexer to stop at EOF and drop later checks.
  ["check INVARIANTS Small\u00a0Other", "line holds control or non-ASCII whitespace U+00A0"],
  ["check INVARIANTS Small\rOther", "line holds control or non-ASCII whitespace U+000D"],
  ["check INVARIANTS Small\x0bOther", "line holds control or non-ASCII whitespace U+000B"],
  ["check INVARIANTS Small\x0cOther", "line holds control or non-ASCII whitespace U+000C"],
  ["check INVARIANTS Small\u2028Other", "line holds control or non-ASCII whitespace U+2028"],
  ["run bad | N=1 PROPERTIES(**)Bogus(**)CONSTANT(**)FailAt={}",
    "constant name 'PROPERTIES(**)Bogus(**)CONSTANT(**)FailAt' in run 'bad' is not a TLA+ identifier"],
  ["run bad | PROPERTIES=1", "constant name 'PROPERTIES' in run 'bad' is a cfg keyword"],
  // TLC 1.7.4 and everystate 0.4.6 both keep the last value, so N=5 N=1 ran as N=1.
  ["run bad | N=5 N=1", "constant name 'N' in run 'bad' is set more than once"],
];

test("the matrix runner exits 2 before any run on a name or constant that could change the cfg, with either engine", () => {
  for (const [line, problem] of cfgInjections) {
    const { dir } = matrixFixture(["spec a/One.tla", line, "run n=1 | N=1"]);
    const matrix = join(dir, "checks.matrix");
    for (const engineName of ["tlc", "everystate"]) {
      const result = run(dir, "tlc-matrix.sh", [matrix], engineEnv(dir, engineName));
      assert.equal(result.status, 2, `${engineName}: ${line}\n${result.stdout}${result.stderr}`);
      assert.equal(result.stdout, `FAIL ${matrix}:2: ${problem}\n`);
      assert.equal(existsSync(join(dir, "calls")), false, `${engineName}: ${line}`);
    }
  }
});

test("a linked matrix runs the specs beside the file that it leads to, unless the link's own specs or modules differ", () => {
  const { dir } = matrixFixture(["spec a/One.tla", "run n=1 | N=1"]);
  const module = (folder, name, body) => writeFileSync(join(folder, `a/${name}.tla`), `---- MODULE ${name} ----\n${body}\n====\n`);
  module(dir, "One", "EXTENDS Helper");
  module(dir, "Helper", "INSTANCE Deep");
  module(dir, "Deep", "Value == 1");
  const own = fixture(), link = join(own, "shared.matrix"), real = realpathSync(join(dir, "checks.matrix"));
  symlinkSync(join(dir, "checks.matrix"), link);
  const matrix = (status) => {
    const result = run(dir, "tlc-matrix.sh", [link], engineEnv(dir, "tlc"));
    assert.equal(result.status, status, result.stdout + result.stderr);
    return result.stdout;
  };
  matrix(0);
  // Neither a copy misleads nor a module that the spec does not import.
  cpSync(join(dir, "a"), join(own, "a"), { recursive: true });
  module(own, "Unread", "Value == 1");
  module(dir, "Unread", "Value == 2");
  matrix(0);
  for (const name of ["Deep", "One"]) {
    module(own, name, "Other == TRUE");
    assert.equal(matrix(2), `FAIL ${link} is a link to ${real}, which goes with ${join(real, `../a/${name}.tla`)} and not with ${join(own, `a/${name}.tla`)}; `
      + `name ${real} to use the first, or replace the link with a copy to use the second\n`);
  }
});

test("a dangling .tla link beside the spec, such as an Emacs lock file, does not stop the run", () => {
  const { dir } = matrixFixture(["spec a/One.tla", "run n=1 | N=1"]);
  symlinkSync("user@host.123:1700000000", join(dir, "a/.#One.tla"));
  for (const engineName of ["tlc", "everystate"]) {
    const result = run(dir, "tlc-matrix.sh", [join(dir, "checks.matrix")], engineEnv(dir, engineName));
    assert.equal(result.status, 0, `${engineName}: ${result.stdout}${result.stderr}`);
    assert.match(result.stdout, /^PASS One n=1 4 distinct states found/m);
  }
});

test("mutate.py exits 2 and baseline.py fails on the issue's check line and run constant before TLC runs", () => {
  const dir = realpathSync(fixture());
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x' = x + 1\nSmall == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small PROPERTIES Bogus\nrun n=1 | N=1 FailAt={}PROPERTIES(**)Bogus\n");
  writeFileSync(join(dir, "One.mutations"), "mutation skip\ndetects Small\n- x + 1\n+ x + 2\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const matrix = join(dir, "One.matrix");
  const problems = [
    `${matrix}:2: check name 'PROPERTIES' is a cfg keyword`,
    `${matrix}:3: constant 'FailAt={}PROPERTIES(**)Bogus' in run 'n=1' holds the cfg keyword PROPERTIES outside a whole value or set element`,
  ];
  for (const engineName of ["tlc", "everystate"]) {
    const result = run(dir, "mutate.py", [join(dir, "One.mutations")], engineEnv(dir, engineName));
    assert.equal(result.status, 2, `${engineName}\n${result.stdout}${result.stderr}`);
    assert.equal(result.stdout, problems.map(problem => `FAIL ${problem}\n`).join(""));
  }
  const record = join(dir, "baseline.json");
  const baseline = run(dir, "baseline.py", ["record", record, matrix]);
  assert.equal(baseline.status, 1, baseline.stdout + baseline.stderr);
  assert.equal(baseline.stdout, `FAIL baseline: ${problems.join("\n")}\n`);
  assert.equal(existsSync(record), false);
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("mutate.py exits 2 and baseline.py fails on a backslash in a string constant before TLC runs", () => {
  const dir = realpathSync(fixture());
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x' = x + 1\nSmall == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), 'spec One.tla\ncheck INVARIANTS Small\nrun n=1 | N=1 Tag="a\\"b"\n');
  writeFileSync(join(dir, "One.mutations"), "mutation skip\ndetects Small\n- x + 1\n+ x + 2\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const matrix = join(dir, "One.matrix");
  const problem = `${matrix}:3: constant 'Tag="a\\"b"' in run 'n=1' ${backslashProblem}`;
  for (const engineName of ["tlc", "everystate"]) {
    const result = run(dir, "mutate.py", [join(dir, "One.mutations")], engineEnv(dir, engineName));
    assert.equal(result.status, 2, `${engineName}\n${result.stdout}${result.stderr}`);
    assert.equal(result.stdout, `FAIL ${problem}\n`);
  }
  const record = join(dir, "baseline.json");
  const baseline = run(dir, "baseline.py", ["record", record, matrix]);
  assert.equal(baseline.status, 1, baseline.stdout + baseline.stderr);
  assert.equal(baseline.stdout, `FAIL baseline: ${problem}\n`);
  assert.equal(existsSync(record), false);
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("names and constants that only contain a cfg keyword or a quote reach the cfg intact", () => {
  const { dir, matrix } = matrixFixture([
    "spec a/One.tla",
    "check INVARIANTS TypeOK INITIAL NextReturns Inv_TYPE 1Inv",
    "run n=1 | N=1 Flag=TRUE Ids={NEXT_ID,Initial} Tag=\"a'b\" Note=\"x(y)*z\" Mode=Mode",
  ], [
    'for last; do :; done',
    'cat "$(dirname "$last")/MC.cfg" >> "$TASK_TRACE"',
    tlcSuccess(),
  ].join("\n"));
  const result = matrix();
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.equal(readFileSync(join(dir, "calls"), "utf8").trimEnd(),
    'CONSTANTS\n  N = 1\n  Flag = TRUE\n  Ids = {NEXT_ID,Initial}\n  Tag = "a\'b"\n  Note = "x(y)*z"\n  Mode = Mode\n'
    + "SPECIFICATION Spec\nINVARIANTS TypeOK INITIAL NextReturns Inv_TYPE 1Inv");
});

test("a cfg keyword as a whole value, a whole set element or in a string, and a reach operator named like one, reach the engine", () => {
  const { dir, matrix } = reachFixture([
    "spec a/One.tla",
    "reach INIT | n=1",
    'run n=1 | N=1 Mode=INIT Kinds={TYPE,{VIEW},CONSTANTS} Tag="INVARIANT" Note="a,PROPERTIES"',
  ], 'for last; do :; done\ncat "$(dirname "$last")/MC.cfg" "$last" >> "$TASK_TRACE"\n' + reachJava);
  const result = matrix();
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(untimed(result.stdout), "PASS One n=1 4 distinct states found in <t>s\n");
  includes(result.stdout, "PASS One reach INIT n=1: shortest trace 2 states (1 transitions)\n");
  const calls = readFileSync(join(dir, "calls"), "utf8");
  includes(calls, 'CONSTANTS\n  N = 1\n  Mode = INIT\n  Kinds = {TYPE,{VIEW},CONSTANTS}\n  Tag = "INVARIANT"\n  Note = "a,PROPERTIES"\nSPECIFICATION Spec\n');
  assert.match(calls, /^Reach[a-f0-9]+Negated == ~INIT$/m);
});

test("CRLF matrix files pass and tab-separated check names normalize to single spaces in MC.cfg", () => {
  const dir = realpathSync(fixture());
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(
    join(dir, "One.matrix"),
    "spec One.tla\r\ncheck\tINVARIANTS\tSmall\tOther # comment\r\nrun n=1 | N=0002147483647 Word=LET Single=1a\r\n",
  );
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const result = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    JAVA: fakeTlc(dir, `for last; do :; done\ncat "$(dirname "$last")/MC.cfg" >> "$TASK_TRACE"\n${tlcSuccess()}`),
    TLC_JAR: join(dir, "tools.jar"),
  });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.equal(readFileSync(join(dir, "calls"), "utf8").trimEnd(),
    "CONSTANTS\n  N = 0002147483647\n  Word = LET\n  Single = 1a\nSPECIFICATION Spec\nINVARIANTS Small Other");
});

test("deeply nested set constants parse iteratively without RecursionError across tlc, mutate, and baseline", () => {
  const dir = realpathSync(fixture());
  const deep = "{".repeat(1000) + "1" + "}".repeat(1000);
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nSmall == TRUE\nStep == x' = x + 1\nSpec == x = 0 /\\ [][Step]_x\n====\n");
  writeFileSync(join(dir, "One.matrix"), `spec One.tla\ncheck INVARIANTS Small\nrun deep | N=${deep}\n`);
  writeFileSync(join(dir, "One.mutations"), "mutation skip\ndetects Small\n- x + 1\n+ x + 2\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const matrix = join(dir, "One.matrix");
  const tlcRes = run(dir, "tlc-matrix.sh", [matrix], engineEnv(dir, "tlc"));
  assert.equal(tlcRes.status, 0, tlcRes.stdout + tlcRes.stderr);
  const record = join(dir, "baseline.json");
  const baseRes = run(dir, "baseline.py", ["record", record, matrix]);
  assert.equal(baseRes.status, 0, baseRes.stdout + baseRes.stderr);
});

test("mutate.py exits 2 and baseline.py fails on backtick strings, 32-bit overflow, multi-token constants, and NBSP before TLC runs", () => {
  const dir = realpathSync(fixture());
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x' = x + 1\nSmall == TRUE\n====\n");
  writeFileSync(
    join(dir, "One.matrix"),
    'spec One.tla\ncheck INVARIANTS Small\u00a0Other\nrun n=1 | A={1}B<-Alt C="a`b" D=2147483648\n',
  );
  writeFileSync(join(dir, "One.mutations"), "mutation skip\ndetects Small\n- x + 1\n+ x + 2\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const matrix = join(dir, "One.matrix");
  const problems = [
    `${matrix}:2: line holds control or non-ASCII whitespace U+00A0`,
    `${matrix}:3: constant 'A={1}B<-Alt' in run 'n=1' ${singleValueProblem}`,
    `${matrix}:3: constant 'C="a\`b"' in run 'n=1' ${backtickProblem}`,
    `${matrix}:3: constant 'D=2147483648' in run 'n=1' ${intRangeProblem}`,
  ];
  for (const engineName of ["tlc", "everystate"]) {
    const result = run(dir, "mutate.py", [join(dir, "One.mutations")], engineEnv(dir, engineName));
    assert.equal(result.status, 2, `${engineName}\n${result.stdout}${result.stderr}`);
    assert.equal(result.stdout, problems.map((p) => `FAIL ${p}\n`).join(""));
  }
  const record = join(dir, "baseline.json");
  const baseline = run(dir, "baseline.py", ["record", record, matrix]);
  assert.equal(baseline.status, 1, baseline.stdout + baseline.stderr);
  assert.equal(baseline.stdout, `FAIL baseline: ${problems.join("\n")}\n`);
  assert.equal(existsSync(record), false);
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the matrix runner strips trailing spaces and tabs before | in run labels", () => {
  const { matrix } = matrixFixture([
    "run before-spec   \t | N=1",
    "spec a/One.tla",
    "run small-case     | N=1",
    "run multi  word\t  | N=2",
  ]);
  const result = matrix();
  assert.equal(result.status, 1);
  includes(result.stdout, "FAIL run 'before-spec' before any spec line\n");
  includes(untimed(result.stdout), "PASS One small-case 4 distinct states found in <t>s\n");
  includes(untimed(result.stdout), "PASS One multi  word 4 distinct states found in <t>s\n");
  const filtered = matrix(["small-case"]);
  assert.equal(untimed(filtered.stdout), "ENGINE TLC 2.19 (custom JAR)\nFAIL run 'before-spec' before any spec line\nPASS One small-case 4 distinct states found in <t>s\nSUMMARY 1 of 1 runs passed, 4 distinct states in total\n");
});

test("invalid TLC_TIMEOUT settings are reported as unavailable without starting TLC", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  for (const value of ["0", "-5", "abc", "4294967296"]) {
    const result = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
      JAVA: fakeTlc(dir, 'echo started >> "$TASK_TRACE"'),
      TLC_JAR: join(dir, "tools.jar"),
      TLC_TIMEOUT: value,
    });
    assert.equal(result.status, 3, value);
    assert.ok(result.stdout.startsWith("UNAVAILABLE "), result.stdout);
    includes(result.stdout, "TLC_TIMEOUT");
  }
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("the matrix runner deletes each run directory as soon as the run finishes", () => {
  const dir = fixture();
  const customTmp = join(dir, "work-tmp");
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun first | N=1\nrun second | N=2\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, [
    'for last; do :; done',
    'run_dir=$(dirname "$last")',
    'work_dir=$(dirname "$run_dir")',
    'mkdir -p "$run_dir/states"',
    'echo state-data > "$run_dir/states/mock.fp"',
    'ls -1 "$work_dir" | wc -l | tr -d " " >> "$TASK_TRACE"',
    tlcSuccess(),
  ].join("\n"));
  const result = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TMPDIR: customTmp,
    FORMAL_MIN_FREE_GIB: "0",
  });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  // Each run sees only its own single run.* dir because the prior run.* was deleted.
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "1\n1\n");
  assert.deepEqual(readdirSync(customTmp), []);
});

test("timed-out TLC runs terminate their child process and report ordinary failure or incomplete reach", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nreach Full | n=1\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const pidFile = join(dir, "child.pid");
  const java = fakeTlc(dir, [
    'echo "Progress(1) at 2026-11-18 00:00:01: 100 states generated"',
    'echo "$$" > "$TASK_PID_FILE"',
    'exec sleep 30',
  ].join("\n"));
  const result = runAfterStart(dir, "tlc.py", [join(dir, "One.matrix")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_TIMEOUT: "1s",
    TASK_PID_FILE: pidFile,
  });
  assert.equal(result.status, 1);
  assert.match(result.stdout, /^FAIL One n=1 in \d+\.\ds: TLC timed out after 1s; set TLC_TIMEOUT to change the limit$/m);
  includes(result.stdout, "Progress(1)");
  includes(result.stdout, "FAIL One reach Full n=1: TLC did not complete the reach check: TLC timed out after 1s; set TLC_TIMEOUT to change the limit\n");
  excludes(result.stdout, "the model never reaches this state");
  const pid = Number(readFileSync(pidFile, "utf8").trim());
  assertProcessStopped(pid);
});

test("long TLC runs forward elapsed time and Progress updates to stderr without changing stdout parsing", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, [
    'echo "Progress(42) at 2026-11-18 00:00:01: 1,000 states generated, 500 distinct states found, 100 states left on queue."',
    'sleep 0.25',
    tlcSuccess(500),
  ].join("\n"));
  const script = [
    "import sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import tlc, tlc_engines",
    "tlc_engines.PROGRESS_DELAY = 0.05",
    "tlc_engines.PROGRESS_INTERVAL = 0.05",
    `sys.argv = ['tlc.py', ${JSON.stringify(join(dir, "One.matrix"))}]`,
    "sys.exit(tlc.main())",
  ].join("; ");
  const options = {
    cwd: root,
    encoding: "utf8",
    env: { ...process.env, JAVA: java, TLC_JAR: join(dir, "tools.jar") },
  };
  const result = spawnSync("python3", ["-B", "-c", script], options);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(untimed(result.stdout), "ENGINE TLC 2.19 (custom JAR)\nPASS One n=1 500 distinct states found in <t>s\nPASS One actions: every action TLC lists fired in some run\nSUMMARY 1 of 1 runs passed, 500 distinct states in total\n");
  assert.match(result.stderr, /\[tlc\] One n=1: \d+s elapsed: Progress\(42\)/);
  const silent = spawnSync("sh", ["-c", 'exec python3 -B -c "$1" 2>&-', "sh", script], options);
  assert.equal(silent.status, 0, silent.stdout);
  assert.equal(untimed(silent.stdout), untimed(result.stdout));

  const disconnected = disconnectProgress(script, options);
  assert.match(disconnected.stderr, /\[tlc\] One n=1: \d+s elapsed/);
  assert.equal(disconnected.status, 0, disconnected.stdout);
  assert.equal(untimed(disconnected.stdout), untimed(result.stdout));
});
