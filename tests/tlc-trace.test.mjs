// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, includes, locales, logs, removeFixtures, root, runPython, scripts } from "./helpers.mjs";

afterEach(removeFixtures);

function reduce(log) {
  return spawnSync("python3", [join(scripts, "tlc_trace.py"), join(logs, log)], { encoding: "utf8" });
}

test("the trace reducer shows only changed variables for an invariant violation", () => {
  const result = reduce("tlc-invariant.log");
  assert.equal(result.status, 0);
  assert.equal(result.stdout, [
    "--- state 1: Initial predicate",
    "    x = 0",
    "    y = 0",
    "--- state 2: Step",
    "    x = 1",
    "--- state 3: Step",
    "    x = 2",
    "    y = 1",
    "--- state 4: Step",
    "    x = 3",
    "",
  ].join("\n"));
});

test("the trace reducer keeps the lasso of a liveness counter-example", () => {
  const result = reduce("tlc-liveness.log");
  assert.equal(result.status, 0);
  includes(result.stdout, "--- state 3: Step\n    x = 2\n    y = 1\n--- Back to state 1");
});

test("the trace reducer prints a stuttering step as a state with no changes", () => {
  const result = reduce("tlc-stuttering.log");
  assert.equal(result.status, 0);
  assert.equal(result.stdout, [
    "--- state 1: Initial predicate",
    "    x = 0",
    '    y = "idle"',
    "--- state 2: Next",
    "    x = 1",
    '    y = "ready"',
    "--- state 3: Stuttering",
    "",
  ].join("\n"));
});

test("the trace reducer reads a one-variable spec and its multi-line values", () => {
  const result = reduce("tlc-one-variable.log");
  assert.equal(result.status, 0);
  includes(result.stdout, "--- state 1: Initial predicate\n    x = <<>>\n--- state 2: Next\n    x = << [ id |-> 0,");
  includes(result.stdout, "   [ id |-> 1,");
});

test("the trace reducer fails on a log without an error trace", () => {
  const result = reduce("lake-sorry.log");
  assert.equal(result.status, 1);
  assert.equal(result.stdout, "");
});

test("the trace reducer names a log it cannot read, with another status than a log without a trace", () => {
  const result = reduce("no-such.log");
  assert.equal(result.stdout, `FAIL cannot read ${join(logs, "no-such.log")}: No such file or directory\n`);
  assert.equal(result.stderr, "");
  assert.equal(result.status, 2);
});

test("the trace reducer replaces bytes that are not UTF-8 and prints UTF-8 whatever the locale", () => {
  const log = Buffer.concat([
    Buffer.from('Error: The behavior up to this point is:\nState 1: <Initial predicate>\nname = "n ≤ 4, caf'), Buffer.from([0xe9]), Buffer.from('"\n\n'),
  ]);
  const path = join(fixture(), "tlc.log");
  writeFileSync(path, log);
  // Python reads stdin strictly when PYTHONIOENCODING names an encoding, as it does in most UTF-8 locales before 3.15.
  for (const env of [...locales, { PYTHONIOENCODING: "utf-8" }]) {
    for (const [args, input] of [[[path], ""], [[], log]]) {
      const result = spawnSync("python3", [join(scripts, "tlc_trace.py"), ...args], { input, env: { ...process.env, ...env } });
      assert.equal(result.status, 0, result.stderr.toString());
      assert.deepEqual(result.stdout, Buffer.from('--- state 1: Initial predicate\n    name = "n ≤ 4, caf\ufffd"\n'));
    }
  }
});

function parseTraceFile(path) {
  const script = [
    "import dataclasses, json, sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import tlc_trace",
    `with open(${JSON.stringify(path)}, encoding="utf-8", newline="") as f:`,
    "    trace = tlc_trace.parse(f)",
    "print(json.dumps(None if trace is None else dataclasses.asdict(trace)))",
  ].join("\n");
  const result = runPython(script);
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout);
}

function parseTraceText(text) {
  const script = [
    "import dataclasses, json, re, sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import tlc_trace",
    `trace = tlc_trace.parse(re.split(r"\\r\\n|\\r|\\n", ${JSON.stringify(text)}))`,
    "print(json.dumps(None if trace is None else dataclasses.asdict(trace)))",
  ].join("\n");
  const result = runPython(script);
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout);
}

test("tlc_trace.parse parses an invariant violation trace with changed diffs", () => {
  const trace = parseTraceFile(join(logs, "tlc-invariant.log"));
  assert.deepEqual(trace, {
    lasso: null,
    steps: [
      {
        number: 1,
        action: "Initial predicate",
        values: [["x", "0"], ["y", "0"]],
        changed: [
          { name: "x", old: null, new: "0" },
          { name: "y", old: null, new: "0" },
        ],
      },
      {
        number: 2,
        action: "Step",
        values: [["x", "1"], ["y", "0"]],
        changed: [{ name: "x", old: "0", new: "1" }],
      },
      {
        number: 3,
        action: "Step",
        values: [["x", "2"], ["y", "1"]],
        changed: [
          { name: "x", old: "1", new: "2" },
          { name: "y", old: "0", new: "1" },
        ],
      },
      {
        number: 4,
        action: "Step",
        values: [["x", "3"], ["y", "1"]],
        changed: [{ name: "x", old: "2", new: "3" }],
      },
    ],
  });
});

test("tlc_trace.parse parses liveness lasso with action and location stripped", () => {
  const trace = parseTraceFile(join(logs, "tlc-liveness.log"));
  assert.equal(trace.steps.length, 3);
  assert.deepEqual(trace.lasso, { target: 1, action: "Wrap" });
});

test("tlc_trace.parse parses Back to state without action label", () => {
  const trace = parseTraceText([
    "Error: Temporal properties were violated.",
    "Error: The following behavior constitutes a counter-example:",
    "State 1: <Init>",
    "/\\ x = 0",
    "State 2: <Step>",
    "/\\ x = 1",
    "Back to state 2",
  ].join("\n"));
  assert.equal(trace.steps.length, 2);
  assert.deepEqual(trace.lasso, { target: 2, action: "" });
});

test("tlc_trace.parse parses one-variable multi-line values, deadlock, reach, and returns None when absent", () => {
  const oneVar = parseTraceFile(join(logs, "tlc-one-variable.log"));
  assert.equal(oneVar.steps.length, 3);
  assert.deepEqual(oneVar.steps[0].values, [["x", "<<>>"]]);
  assert.ok(oneVar.steps[1].values[0][1].startsWith("<< [ id |-> 0,\n     payload |->"));
  assert.equal(oneVar.steps[1].changed[0].old, "<<>>");

  const deadlock = parseTraceFile(join(logs, "tlc-deadlock.log"));
  assert.deepEqual(deadlock, {
    lasso: null,
    steps: [{
      number: 1,
      action: "Initial predicate",
      values: [["x", "0"]],
      changed: [{ name: "x", old: null, new: "0" }],
    }],
  });

  const reach = parseTraceFile(join(logs, "tlc-reach.log"));
  assert.equal(reach.steps.length, 2);
  assert.equal(reach.steps[1].action, "Claim");
  assert.deepEqual(reach.steps[1].changed, [{ name: "next", old: "0", new: "1" }]);

  assert.equal(parseTraceFile(join(logs, "lake-sorry.log")), null);
});

test("tlc_trace.parse parses initial-state violations into a 1-step trace", () => {
  const trace = parseTraceFile(join(logs, "tlc-reach-initial.log"));
  assert.deepEqual(trace, {
    lasso: null,
    steps: [{
      number: 1,
      action: "Initial predicate",
      values: [["consumed", "0"], ["next", "0"]],
      changed: [
        { name: "consumed", old: null, new: "0" },
        { name: "next", old: null, new: "0" },
      ],
    }],
  });
});

test("tlc_trace.parse parses single-variable initial-state violation with CRLF endings", () => {
  const trace = parseTraceText([
    "Error: Invariant Inv is violated by the initial state:",
    "x = << 1,",
    "       2 >>",
    "",
    "Finished in 00s",
  ].join("\r\n"));
  assert.deepEqual(trace, {
    lasso: null,
    steps: [{
      number: 1,
      action: "Initial predicate",
      values: [["x", "<< 1,\n       2 >>"]],
      changed: [{ name: "x", old: null, new: "<< 1,\n       2 >>" }],
    }],
  });
});

test("output a spec prints while TLC rebuilds its trace leaves every state of that trace readable", () => {
  const result = reduce("tlc-print.log");
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout, [
    "--- state 1: Initial predicate", "    x = 0",
    "--- state 2: Next", "    x = 1",
    "--- state 3: Next", "    x = 2",
    "--- state 4: Next", "    x = 3",
    "",
  ].join("\n"));
  assert.equal(parseTraceFile(join(logs, "tlc-print.log")).steps.length, 4);
  const script = [
    "import sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import tlc_trace",
    `with open(${JSON.stringify(join(logs, "tlc-print.log"))}, encoding="utf-8") as f:`,
    "    print(tlc_trace.reach_witness(f.read().splitlines(), 'Inv', keep=False)[0])",
  ].join("\n");
  const witness = runPython(script);
  assert.equal(witness.stdout, "3\n", witness.stderr);
  const restarted = parseTraceText([
    "Error: Invariant Inv is violated.",
    "Error: The behavior up to this point is:",
    "State 1: <Init>",
    "/\\ x = 0",
    "",
    '<<"step", 0>>',
    "State 1: <Init>",
    "/\\ x = 5",
  ].join("\n"));
  assert.equal(restarted.steps.length, 1);
  // A liveness counter-example prints the rebuilt behavior's output before its first state.
  const liveness = reduce("tlc-print-liveness.log");
  assert.equal(liveness.status, 0, liveness.stderr);
  assert.equal(liveness.stdout, [
    "--- state 1: Initial predicate", "    x = 0",
    "--- state 2: Next", "    x = 1",
    "--- state 3: Next", "    x = 2",
    "--- state 4: Stuttering",
    "",
  ].join("\n"));
  const late = parseTraceText([
    "Error: The following behavior constitutes a counter-example:",
    "",
    '"init"',
    "State 2: <Next>",
    "/\\ x = 1",
  ].join("\n"));
  assert.equal(late, null);
});

test("tlc_trace.parse stops at post-trace text without appending trailing states or lassos", () => {
  const afterBlank = parseTraceText([
    "Error: Invariant Inv is violated.",
    "Error: The behavior up to this point is:",
    "State 1: <Init>",
    "/\\ x = 0",
    "",
    "State 2: <Step>",
    "/\\ x = 1",
    "",
    "2 states generated, 2 distinct states found, 0 states left on queue.",
    "Error: The following behavior constitutes a counter-example:",
    "State 3: <Bogus>",
    "/\\ x = 99",
    "Back to state 1: <BogusLoop>",
  ].join("\n"));
  assert.equal(afterBlank.steps.length, 2);
  assert.equal(afterBlank.lasso, null);

  const direct = parseTraceText([
    "Error: Invariant Inv is violated.",
    "Error: The behavior up to this point is:",
    "State 1: <Init>",
    "/\\ x = 0",
    "2 states generated, 1 distinct states found.",
    "State 2: <Bogus>",
    "/\\ x = 99",
  ].join("\n"));
  assert.equal(direct.steps.length, 1);
  assert.equal(direct.lasso, null);
});

test("tlc_trace.parse preserves previous variable values across an empty state", () => {
  const withBlank = parseTraceText([
    "Error: Temporal properties were violated.",
    "Error: The following behavior constitutes a counter-example:",
    "State 1: <Init>",
    "/\\ x = 0",
    "/\\ y = 1",
    "",
    "State 2: <Stuttering>",
    "",
    "State 3: <Step>",
    "/\\ x = 2",
    "/\\ y = 1",
  ].join("\n"));
  assert.equal(withBlank.steps.length, 3);
  assert.deepEqual(withBlank.steps[1].values, [["x", "0"], ["y", "1"]]);
  assert.deepEqual(withBlank.steps[1].changed, []);
  assert.deepEqual(withBlank.steps[2].changed, [{ name: "x", old: "0", new: "2" }]);

  const adjacent = parseTraceText([
    "Error: Temporal properties were violated.",
    "Error: The following behavior constitutes a counter-example:",
    "State 1: <Init>",
    "/\\ x = 0",
    "/\\ y = 1",
    "State 2: <Stuttering>",
    "State 3: <Step>",
    "/\\ x = 2",
    "/\\ y = 1",
  ].join("\n"));
  assert.equal(adjacent.steps.length, 3);
  assert.deepEqual(adjacent.steps[2].changed, [{ name: "x", old: "0", new: "2" }]);
});

test("tlc_trace.parse gives the stuttering step of a TLC liveness counter-example the state it repeats", () => {
  const trace = parseTraceFile(join(logs, "tlc-stuttering.log"));
  assert.equal(trace.lasso, null);
  assert.deepEqual(trace.steps.map((step) => step.number), [1, 2, 3]);
  assert.deepEqual(trace.steps[2], {
    number: 3,
    action: "Stuttering",
    values: [["x", "1"], ["y", '"ready"']],
    changed: [],
  });
});

// Run Python with tests/tlc_trace_agreement.py importable and return what it prints as JSON.
function traceAgreement(code, ...args) {
  const script = [
    "import json, sys",
    `sys.path.insert(0, ${JSON.stringify(join(root, "tests"))})`,
    "import tlc_trace_agreement",
    code,
  ].join("\n");
  const result = runPython(script, ...args);
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout);
}

test("tlc_trace.parse and reduce read the same trace from every TLC log fixture, apart from the named differences", () => {
  const names = readdirSync(logs).filter((name) => /^tlc-.*\.log$/.test(name)).sort();
  const found = traceAgreement([
    "found = {}",
    "for path in sys.argv[1:]:",
    "    with open(path, encoding='utf-8') as f:",
    "        found[path.rsplit('/', 1)[-1]] = tlc_trace_agreement.differences(f.read().split('\\n'))",
    "print(json.dumps(found))",
  ].join("\n"), ...names.map((name) => join(logs, name)));
  assert.deepEqual(found, {
    "tlc-deadlock.log": [[], []],
    "tlc-invariant.log": [[], []],
    "tlc-liveness.log": [["lasso location"], []],
    "tlc-one-variable.log": [[], []],
    "tlc-print-liveness.log": [["stuttering values"], []],
    "tlc-print.log": [[], []],
    "tlc-reach-initial.log": [["initial state"], []],
    "tlc-reach.log": [[], []],
    "tlc-stuttering.log": [["stuttering values"], []],
  });
});

test("tlc_trace.parse and reduce read the same trace from the fuzzer's generated logs", () => {
  const checked = traceAgreement([
    "import contextlib, random, types",
    // Only the fuzzing engine needs atheris; check_trace runs without it.
    "sys.modules['atheris'] = types.SimpleNamespace(instrument_imports=contextlib.nullcontext)",
    "import fuzz_tlc_trace",
    "rng = random.Random(294)",
    "for _ in range(2000):",
    "    fuzz_tlc_trace.check_trace(bytes(rng.randrange(256) for _ in range(rng.randrange(64))))",
    "print(2000)",
  ].join("\n"));
  assert.equal(checked, 2000);
});

test("the text and HTML traces agree when TLC output separates two states", () => {
  const log = [
    "Error: Invariant Inv is violated.",
    "Error: The behavior up to this point is:",
    "State 1: <Init>",
    "/\\ x = 0",
    "",
    "Progress(2) at 2026-11-27 04:01:23: 2 states generated",
    "State 2: <Next>",
    "/\\ x = 1",
  ].join("\n");
  const [named, other] = traceAgreement("print(json.dumps(tlc_trace_agreement.differences(sys.argv[1].split('\\n'))))", log);
  assert.deepEqual(named, []);
  assert.deepEqual(other, []);
});

test("adjacent lasso lines and CRLF preserve order and agree with the rendered trace", () => {
  const trace = [
    "Error: The following behavior constitutes a counter-example:",
    "State 1: <Initial predicate>",
    "/\\ x = 0",
    "",
    "State 2: <Next line 1, col 1 to line 1, col 9 of module M>",
    "/\\ x = 1",
  ];
  const compare = (lasso) => traceAgreement(
    "print(json.dumps(tlc_trace_agreement.differences(sys.argv[1].split('\\n'))))",
    [...trace, lasso].join("\n"),
  );
  assert.deepEqual(compare("Back to state 1: <Next line 1, col 1 to line 1, col 9 of module M>"), [["lasso location"], []]);
  assert.deepEqual(compare("\nBack to state 1\r"), [[], []]);
  assert.deepEqual(compare("\nBack to state 1"), [[], []]);
});
