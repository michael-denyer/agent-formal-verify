// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, removeFixtures, run, scripts } from "./helpers.mjs";

afterEach(removeFixtures);

function model(imported) {
  const dir = fixture();
  const base = join(dir, "Sample.tla");
  const matrix = join(dir, "Sample.matrix");
  const record = join(dir, "record.json");
  const limits = join(dir, "Limits.tla");
  const write = (bound) => {
    const body = 'Unused == "==" (* gap *) Limit == ' + bound;
    if (imported) writeFileSync(limits, "---- MODULE Limits ----\n" + body + "\n====\n");
    writeFileSync(base, "---- MODULE Sample ----\n" + (imported ? "EXTENDS Limits" : body)
      + "\nSpec == TRUE\nGood == Limit = 1\n====\n");
  };
  write(1);
  writeFileSync(matrix, "spec Sample.tla\ncheck INVARIANT Good\nrun small |\n");
  const saved = run(dir, "baseline.py", ["record", record, matrix]);
  assert.equal(saved.status, 0, saved.stdout + saved.stderr);
  return { dir, record, write };
}

for (const imported of [false, true]) {
  test("baseline tracks an adjacent dependency in " + (imported ? "a sibling module" : "the root module"), () => {
    const { dir, record, write } = model(imported);
    const compare = () => run(dir, "baseline.py", ["compare", record]);
    assert.equal(compare().status, 0);
    write(2);
    const changed = compare();
    assert.equal(changed.status, 1);
    assert.match(changed.stdout, /changed definition (Sample|Limits)\.tla Limit/);
  });
}

test("a valid old record that omitted an adjacent definition needs trusted re-recording", () => {
  const { dir, record, write } = model(false);
  const older = spawnSync("python3", ["-B", "-c", [
    "import baseline, json, sys",
    "from pathlib import Path",
    "path = Path(sys.argv[1])",
    "doc = json.loads(path.read_text())",
    "entry, = doc['models'].values()",
    "entry['surface']['TLA+ layout version'] = 1",
    "del entry['surface']['definition Sample.tla Limit']",
    "entry['digest'] = baseline.entry_digest(entry)",
    "path.write_text(json.dumps(doc))",
  ].join("\n"), record], { cwd: scripts, encoding: "utf8" });
  assert.equal(older.status, 0, older.stderr);
  write(2);
  const result = run(dir, "baseline.py", ["compare", record]);
  assert.equal(result.status, 1);
  assert.match(result.stdout, /changed TLA\+ layout version/);
});
