// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fakeTlc, fixture, includes, logs, removeFixtures, root, scripts, tlcSuccess, untimed } from "./helpers.mjs";

afterEach(removeFixtures);

function runTlcRunner(dir, javaBody, matrixLines, extraEnv = {}, keepResults = true) {
  writeFileSync(join(dir, "checks.matrix"), matrixLines.join("\n") + "\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, javaBody);
  const script = [
    "import dataclasses, json, sys, tempfile",
    "from pathlib import Path",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import storage, tlc, tlc_engines, tlc_matrix, tlc_results, tlc_trace",
    "keep = sys.argv[1] == 'keep'",
    "if not keep:",
    "    def parse(lines):",
    "        raise AssertionError('tlc_trace.parse ran without a report')",
    "    tlc_trace.parse = parse",
    "checker = tlc_engines.Tlc()",
    "rendered = []",
    "with tempfile.TemporaryDirectory(dir=storage.ensure_temp_root()) as work:",
    "    r = tlc.Runner(checker, '', lambda res: rendered.extend(res.render()), Path(work), keep_results=keep)",
    `    for task in tlc_matrix.MatrixPlan(${JSON.stringify(join(dir, "checks.matrix"))}):`,
    "        r.check(task)",
    "        if keep:",
    "            assert r.results[-1].task is task",
    "def encode(obj):",
    "    if isinstance(obj, tlc_results.Outcome):",
    "        return obj.value",
    "    if isinstance(obj, Path):",
    "        return str(obj)",
    "    raise TypeError(type(obj))",
    "def observed(res):",
    "    return dict(dataclasses.asdict(res), constants=res.task.run.constants, checks=[c.line for c in res.task.checks])",
    "results = None if r.results is None else [observed(res) for res in r.results]",
    "payload = {'failed': r.failed, 'rendered': rendered, 'results': results, 'report_loaded': 'tlc_report' in sys.modules}",
    "print(json.dumps(payload, default=encode))",
  ].join("\n");
  const result = spawnSync("python3", ["-B", "-c", script, keepResults ? "keep" : "drop"], {
    cwd: root,
    encoding: "utf8",
    env: { ...process.env, JAVA: java, TLC_JAR: join(dir, "tools.jar"), ...extraEnv },
  });
  assert.equal(result.status, 0, result.stderr + result.stdout);
  return JSON.parse(result.stdout);
}

// A fake TLC whose reach checks find a witness and whose other runs violate an invariant.
const witnessOrViolation = [
  'for last; do :; done',
  'cfg="$(dirname "$last")/MC.cfg"',
  'if grep -q "^INVARIANT Reach" "$cfg"; then',
  '  name=$(sed -n "s/^INVARIANT //p" "$cfg")',
  `  sed "s/ReachNegated/$name/g" ${JSON.stringify(join(logs, "tlc-reach.log"))}`,
  'else',
  `  cat ${JSON.stringify(join(logs, "tlc-invariant.log"))}`,
  'fi',
  'exit 12',
].join("\n");

test("tlc.Runner without keep_results keeps no results, parses no trace and does not load the report module", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  const matrix = ["spec One.tla", "check INVARIANTS Small", "reach Full | bad", "run bad | N=2"];
  const kept = runTlcRunner(dir, witnessOrViolation, matrix);
  const dropped = runTlcRunner(dir, witnessOrViolation, matrix, {}, false);
  assert.equal(dropped.results, null);
  assert.equal(dropped.report_loaded, false);
  assert.equal(dropped.failed, true);
  assert.deepEqual(dropped.rendered, kept.rendered);
  includes(dropped.rendered.join("\n"), "--- state 1: Initial predicate");
  assert.deepEqual(kept.results.map((result) => [result.outcome, result.trace.steps.length]), [["fail", 4], ["witness", 2]]);
});

test("ordinary TLC failures keep the same violation and trace for LF and CRLF logs", () => {
  const matrix = ["spec One.tla", "check INVARIANT Small", "run bad | N=2"];
  const cases = [
    ["cat " + JSON.stringify(join(logs, "tlc-invariant.log")), "Invariant"],
    ["cat " + JSON.stringify(join(logs, "tlc-liveness.log")), "Temporal"],
    ['printf "%s\n" "Error: cannot evaluate the initial predicate" "The log has no trace."', null],
  ];
  for (const [output, kind] of cases) {
    const results = ["", String.raw` | awk '{printf "%s\r\n", $0}'`].map((lineEnds) => {
      const dir = fixture();
      writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
      const { results: [{ outcome, detail, lines, violation, trace }] } = runTlcRunner(dir, [
        output + lineEnds, "exit 12",
      ].join("\n"), matrix);
      return { outcome, detail, lines, violation, trace };
    });
    const [lf, crlf] = results;
    assert.deepEqual(crlf, lf);
    assert.equal(crlf.outcome, "fail");
    assert.equal(crlf.violation?.kind ?? null, kind);
    assert.equal(crlf.trace !== null, kind !== null);
    if (kind === null) assert.equal(crlf.detail, "Error: cannot evaluate the initial predicate");
  }
});

test("tlc.main without TLC_HTML_REPORT parses no trace and does not load the report module", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nreach Full | bad\nrun bad | N=2\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, witnessOrViolation);
  const script = [
    "import sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import tlc, tlc_trace",
    "def parse(lines):",
    "    raise AssertionError('tlc_trace.parse ran without a report')",
    "tlc_trace.parse = parse",
    "sys.argv = ['tlc.py', sys.argv[1]]",
    "status = tlc.main()",
    "print('STATUS', status, 'tlc_report' in sys.modules)",
  ].join("\n");
  const result = spawnSync("python3", ["-B", "-c", script, join(dir, "One.matrix")], {
    cwd: root,
    encoding: "utf8",
    env: { ...process.env, JAVA: java, TLC_JAR: join(dir, "tools.jar") },
  });
  assert.equal(result.status, 0, result.stderr);
  includes(untimed(result.stdout), "FAIL One bad in <t>s: Error: Invariant");
  includes(result.stdout, "PASS One reach Full bad: shortest trace 2 states (1 transitions)");
  includes(result.stdout, "--- state 1: Initial predicate");
  assert.match(result.stdout, /\nSTATUS 1 False\n$/);
});

test("tlc.Runner captures constants, checks, duration_s, and traces across PASS, FAIL (invariant and liveness), and MISSING", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  const java = [
    'for last; do :; done',
    'cfg="$(dirname "$last")/MC.cfg"',
    'if grep -q "N = 1" "$cfg"; then',
    tlcSuccess(),
    'elif grep -q "N = 2" "$cfg"; then',
    `  cat ${JSON.stringify(join(logs, "tlc-invariant.log"))}`,
    '  exit 12',
    'else',
    `  cat ${JSON.stringify(join(logs, "tlc-liveness.log"))}`,
    '  exit 12',
    'fi',
  ].join("\n");
  const out = runTlcRunner(dir, java, [
    "spec One.tla",
    "check INVARIANTS Small",
    "run ok |   N=1  ",
    "check PROPERTIES Live",
    "run inv | N=2",
    "run live | N=3",
    "spec Gone.tla",
    "check INVARIANTS MissingCheck",
    "run gone | N=4",
  ]);
  assert.equal(out.failed, true);
  assert.equal(out.results.length, 4);

  const [passRes, invRes, liveRes, missingRes] = out.results;
  assert.equal(passRes.outcome, "pass");
  assert.equal(passRes.constants, "N=1");
  assert.deepEqual(passRes.checks, ["INVARIANTS Small"]);
  assert.ok(passRes.duration_s >= 0);
  assert.equal(passRes.trace, null);

  assert.equal(invRes.outcome, "fail");
  assert.equal(invRes.constants, "N=2");
  assert.deepEqual(invRes.checks, ["INVARIANTS Small", "PROPERTIES Live"]);
  assert.ok(invRes.duration_s >= 0);
  assert.equal(invRes.trace.steps.length, 4);
  assert.equal(invRes.trace.lasso, null);

  assert.equal(liveRes.outcome, "fail");
  assert.equal(liveRes.constants, "N=3");
  assert.deepEqual(liveRes.checks, ["INVARIANTS Small", "PROPERTIES Live"]);
  assert.ok(liveRes.duration_s >= 0);
  assert.equal(liveRes.trace.steps.length, 3);
  assert.deepEqual(liveRes.trace.lasso, { target: 1, action: "Wrap" });

  assert.equal(missingRes.outcome, "missing");
  assert.equal(missingRes.constants, "N=4");
  assert.deepEqual(missingRes.checks, ["INVARIANTS MissingCheck"]);
  assert.equal(missingRes.duration_s, 0);
  assert.equal(missingRes.trace, null);

  assert.ok(out.rendered.includes("PASS One ok 4 distinct states found"));
  assert.ok(out.rendered.includes("FAIL One inv: Error: Invariant Small is violated."));
  assert.ok(out.rendered.includes("FAIL One live: Error: Temporal properties were violated."));
  assert.ok(out.rendered.includes("FAIL Gone gone: spec Gone.tla not found"));
});

test("tlc.Runner captures traces and metadata for multi-state and initial-state reach witnesses", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  const java = [
    'for last; do :; done',
    'cfg="$(dirname "$last")/MC.cfg"',
    'if grep -q "^INVARIANT Reach" "$cfg"; then',
    '  name=$(sed -n "s/^INVARIANT //p" "$cfg")',
    '  if grep -q "N = 1" "$cfg"; then',
    `    sed "s/ReachNegated/$name/g" ${JSON.stringify(join(logs, "tlc-reach.log"))}`,
    '  else',
    `    sed "s/ReachNegated/$name/g" ${JSON.stringify(join(logs, "tlc-reach-initial.log"))}`,
    '  fi',
    '  exit 12',
    'fi',
    tlcSuccess(),
  ].join("\n");
  const out = runTlcRunner(dir, java, [
    "spec One.tla",
    "reach Multi | multi",
    "reach Init | init",
    "run multi | N=1",
    "run init | N=2",
  ]);
  assert.equal(out.failed, false);
  assert.equal(out.results.length, 4);
  const multiWitness = out.results[2];
  const initWitness = out.results[3];
  assert.equal(multiWitness.outcome, "witness");
  assert.equal(multiWitness.task.reach.operator, "Multi");
  assert.equal(multiWitness.task.run.label, "multi");
  assert.equal(multiWitness.constants, "N=1");
  assert.deepEqual(multiWitness.checks, []);
  assert.ok(multiWitness.duration_s >= 0);
  assert.equal(multiWitness.trace.steps.length, 2);
  assert.equal(multiWitness.transitions, 1);
  assert.equal(multiWitness.trace.steps[1].action, "Claim");

  assert.equal(initWitness.outcome, "witness");
  assert.equal(initWitness.constants, "N=2");
  assert.deepEqual(initWitness.checks, []);
  assert.ok(initWitness.duration_s >= 0);
  assert.equal(initWitness.trace.steps.length, 1);
  assert.equal(initWitness.transitions, 0);
  assert.equal(initWitness.trace.steps[0].action, "Initial predicate");
  assert.deepEqual(initWitness.trace.steps[0].values, [["consumed", "0"], ["next", "0"]]);

  assert.ok(out.rendered.includes("PASS One reach Multi multi: shortest trace 2 states (1 transitions)"));
  assert.ok(out.rendered.includes("PASS One reach Init init: shortest trace 1 states (0 transitions)"));
});
