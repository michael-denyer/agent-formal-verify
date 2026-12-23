// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { excludes, fixture, includes, leanPin, removeFixtures, scripts } from "./helpers.mjs";
import { invalidRecords, leanFixture, statement, statementAudit } from "./lean-fixture.mjs";

afterEach(removeFixtures);

test("the Lean checker freezes unfinished statements deterministically without claiming a proof pass", () => {
  const audit = statementAudit(statement("later"), statement("earlier", "definition", "Nat", "one"));
  const { project, check } = leanFixture("lake-sorry.log", { audit });
  const first = check(["--freeze", "Model.lean"]);
  assert.equal(first.status, 0, first.stdout);
  includes(first.stdout, "FROZEN ");
  excludes(first.stdout, "PASS ");
  const path = join(project, "Model.statements");
  const frozen = readFileSync(path, "utf8");
  assert.equal(JSON.parse(frozen).toolchain, leanPin);
  assert.deepEqual(JSON.parse(frozen).declarations.map((d) => d.name), ["earlier", "later"]);
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  assert.equal(readFileSync(path, "utf8"), frozen);
  assert.equal(existsSync(join(project, "Model/Sub.statements")), false);
  assert.equal(check(["Model.lean"]).status, 1);
});

test("the Lean checker reads Lean's output as UTF-8 whatever the locale's encoding", () => {
  const type = "∀ (n : Nat), n ≤ n";
  const { project, check } = leanFixture("lake-search.log", { audit: statementAudit(statement("refl", "theorem", type)) });
  const result = check(["--freeze", "Model.lean"], undefined, { PYTHONUTF8: "0", PYTHONCOERCECLOCALE: "0", LC_ALL: "C" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const [record] = JSON.parse(readFileSync(join(project, "Model.statements"), "utf8")).declarations;
  assert.equal(record.type, type);
  assert.equal(record.typeHash, createHash("sha256").update(type, "utf8").digest("hex"));
});

for (const [label, changed] of [
  ["theorem type", statementAudit(statement("property", "theorem", "weaker"), statement("step", "definition", "Nat", "one"))],
  ["definition value", statementAudit(statement("property"), statement("step", "definition", "Nat", "two"))],
  ["deleted declaration", statementAudit(statement("step", "definition", "Nat", "one"))],
]) {
  test(`the Lean checker rejects a frozen ${label} change and allows it after explicit re-freeze`, () => {
    const audit = statementAudit(statement("property"), statement("step", "definition", "Nat", "one"));
    const { check } = leanFixture("lake-search.log", { audit });
    assert.equal(check(["--freeze", "Model.lean"]).status, 0);
    const result = check(["Model.lean"], changed);
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, "FROZEN ");
    includes(result.stdout, "statement changed");
    excludes(result.stdout, "PASS ");
    assert.equal(check(["--freeze", "Model.lean"], changed).status, 0);
    assert.equal(check(["Model.lean"], changed).status, 0);
  });
}

test("the Lean checker compares frozen statements while a proof uses sorry", () => {
  const audit = statementAudit(statement("property"), statement("step", "definition", "Nat", "one"));
  const { project, check } = leanFixture("lake-sorry.log", { audit });
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  const weaker = statementAudit("AXIOMS 'property' depends on axioms: #[sorryAx]", statement("property", "theorem", "weaker"),
    statement("step", "definition", "Nat", "one"));
  const result = check(["Model.lean"], weaker);
  assert.equal(result.status, 1);
  assert.equal(result.stdout, [
    `FAIL ${project} (Model.lean only): 1 unfinished proofs (sorry), 1 declarations on an added axiom, lake exit 0`,
    "warning: Model.lean:69:8: declaration uses `sorry`",
    "AXIOMS 'property' depends on axioms: #[sorryAx]",
    `FAIL ${project} (Model.lean only): frozen statements differ or could not be checked`,
    "FROZEN property: statement changed",
    "  old: type",
    "  new: weaker",
  ].join("\n") + "\n");
});

test("the Lean checker compares frozen statements beside an added axiom, and --freeze records nothing then", () => {
  const audit = statementAudit(statement("property"), statement("step", "definition", "Nat", "one"));
  const { project, check } = leanFixture("lake-search.log", { audit });
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  const path = join(project, "Model.statements");
  const record = readFileSync(path, "utf8");
  const cheat = statementAudit("AXIOMS 'property' depends on axioms: #[cheat]", statement("property", "theorem", "weaker"),
    statement("step", "definition", "Nat", "one"));
  const result = check(["Model.lean"], cheat);
  assert.equal(result.status, 1);
  includes(result.stdout, "AXIOMS 'property' depends on axioms: #[cheat]\n" +
    `FAIL ${project} (Model.lean only): frozen statements differ or could not be checked\nFROZEN property: statement changed\n`);
  const frozen = check(["--freeze", "Model.lean"], cheat);
  assert.equal(frozen.status, 1);
  excludes(frozen.stdout, "FROZEN ");
  assert.equal(readFileSync(path, "utf8"), record);
});

test("the Lean checker compares no frozen statements when the audit fails", () => {
  const { check } = leanFixture("lake-sorry.log", { audit: statementAudit(statement("property")) });
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  const result = check(["Model.lean"], "error: unknown constant");
  assert.equal(result.status, 1);
  includes(result.stdout, "the axiom audit did not run or found no declarations:");
  excludes(result.stdout, "FROZEN ");
});

test("legacy opaque records require review and explicit re-freezing", () => {
  const audit = statementAudit(statement("step", "opaque", "Nat", "one"));
  const { project, check } = leanFixture("lake-search.log", { audit });
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  const path = join(project, "Model.statements");
  const legacy = JSON.parse(readFileSync(path, "utf8"));
  legacy.declarations[0].valueHash = null;
  const contents = JSON.stringify(legacy);
  writeFileSync(path, contents);
  for (const value of ["one", "two"]) {
    const result = check(["Model.lean"], statementAudit(statement("step", "opaque", "Nat", value)));
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, "FROZEN step: opaque body was not recorded; review the definition and run --freeze");
    excludes(result.stdout, "PASS ");
    assert.equal(readFileSync(path, "utf8"), contents);
  }
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  assert.equal(check(["Model.lean"]).status, 0);
});

test("the Lean checker allows added declarations and checks only selected frozen modules", () => {
  const audit = statementAudit(statement("property"), statement("other", "theorem", "type", null, "Model.Sub"));
  const { check, project } = leanFixture("lake-search.log", { audit });
  assert.equal(check(["--freeze"]).status, 0);
  assert.ok(existsSync(join(project, "Model/Sub.statements")));
  assert.equal(check(["Model.lean"], statementAudit(statement("property"), statement("newLemma"))).status, 0);
  const result = check([], statementAudit(statement("property"), statement("other", "theorem", "changed", null, "Model.Sub")));
  assert.equal(result.status, 1);
  includes(result.stdout, "FROZEN other: statement changed");
});

test("the Lean checker names every frozen declaration when a model becomes empty", () => {
  const { check } = leanFixture("lake-search.log", { audit: statementAudit(statement("property")) });
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  const result = check(["Model.lean"], "AUDITED 0 declarations");
  assert.equal(result.status, 1);
  includes(result.stdout, "FROZEN property: statement changed");
  includes(result.stdout, "(deleted)");
});

test("a bad later destination leaves the previous freeze intact without a success message", () => {
  const audit = statementAudit(statement("property"), statement("other", "theorem", "type", null, "Model.Sub"));
  const { check, project } = leanFixture("lake-search.log", { audit });
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  const path = join(project, "Model.statements");
  const previous = readFileSync(path);
  mkdirSync(join(project, "Model/Sub.statements"));
  const result = check(["--freeze", "Model.lean", "Model/Sub.lean"],
    statementAudit(statement("property", "theorem", "changed"), statement("other", "theorem", "type", null, "Model.Sub")));
  assert.equal(result.status, 1);
  includes(result.stdout, "invalid or repeated statements destination");
  excludes(result.stdout, "statements recorded");
  assert.deepEqual(readFileSync(path), previous);
  assert.deepEqual(readdirSync(project).filter(name => name.startsWith(".Model.statements.")), []);
});

test("a failed second rename restores old records and removes newly created records", () => {
  const dir = fixture();
  const result = spawnSync("python3", ["-B", "-c", [
    "import os, sys, lean_records",
    "from pathlib import Path",
    "from unittest.mock import patch",
    "root = Path(sys.argv[1])",
    "a, b = (root / name for name in ['A.statements', 'B.statements'])",
    "replace = os.replace",
    "def fail_second(src, dst):",
    "    if dst == b: raise OSError('second rename')",
    "    replace(src, dst)",
    "for old in (False, True):",
    "    if old: a.write_text('prior')",
    "    with patch.object(os, 'replace', fail_second):",
    "        try: lean_records.publish([(a, 'new a'), (b, 'new b')])",
    "        except OSError as exc: assert str(exc) == 'second rename'",
    "        else: raise AssertionError('missing failure')",
    "    assert (a.read_text() == 'prior' if old else not a.exists())",
    "    assert not b.exists() and not list(root.glob('.*.statements.*'))",
    "for _ in range(2): lean_records.publish([(a, 'new a'), (b, 'new b')])",
    "assert a.read_text() == 'new a' and b.read_text() == 'new b'",
  ].join("\n"), realpathSync(dir)], { cwd: scripts, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});

test("a file system without hard links still replaces and restores old records", () => {
  const dir = fixture();
  const result = spawnSync("python3", ["-B", "-c", [
    "import errno, os, shutil, sys, lean_records",
    "from pathlib import Path",
    "from unittest.mock import patch",
    "root = Path(sys.argv[1])",
    "a, b = (root / name for name in ['A.statements', 'B.statements'])",
    "a.write_text('prior a')",
    "b.write_text('prior b')",
    "def no_links(src, dst): raise OSError(errno.ENOTSUP, 'Operation not supported')",
    "replace = os.replace",
    "def fail_second(src, dst):",
    "    if dst == b: raise OSError('second rename')",
    "    replace(src, dst)",
    "with patch.object(os, 'link', no_links), patch.object(os, 'replace', fail_second):",
    "    try: lean_records.publish([(a, 'new a'), (b, 'new b')])",
    "    except OSError as exc: assert str(exc) == 'second rename', exc",
    "    else: raise AssertionError('missing failure')",
    "assert a.read_text() == 'prior a' and b.read_text() == 'prior b'",
    "def partial_copy(src, dst):",
    "    Path(dst).write_text('pri')",
    "    raise OSError(errno.ENOSPC, 'No space left on device')",
    "with patch.object(os, 'link', no_links), patch.object(shutil, 'copy2', partial_copy):",
    "    try: lean_records.publish([(a, 'new a'), (b, 'new b')])",
    "    except OSError as exc: assert exc.errno == errno.ENOSPC, exc",
    "    else: raise AssertionError('missing failure')",
    "assert a.read_text() == 'prior a' and not list(root.glob('.*.statements.*'))",
    "with patch.object(os, 'link', no_links):",
    "    lean_records.publish([(a, 'new a'), (b, 'new b')])",
    "assert a.read_text() == 'new a' and b.read_text() == 'new b'",
    "assert not list(root.glob('.*.statements.*'))",
  ].join("\n"), realpathSync(dir)], { cwd: scripts, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});

test("freezing rejects ambiguous private identities without replacing any source's record", () => {
  const audit = statementAudit(statement("property"), statement("other", "theorem", "type", null, "Model.Sub"));
  const { check, project } = leanFixture("lake-search.log", { audit });
  assert.equal(check(["--freeze"]).status, 0);
  const path = join(project, "Model.statements");
  const original = readFileSync(path, "utf8");
  const ambiguous = statementAudit(statement("property", "theorem", "changed"), statement("other", "theorem", "type", null, "Model.Sub"), statement("other", "theorem", "duplicate", null, "Model.Sub"));
  const result = check(["--freeze"], ambiguous);
  assert.equal(result.status, 1);
  includes(result.stdout, "ambiguous declaration identity other in Model.Sub");
  assert.equal(readFileSync(path, "utf8"), original);
});

test("the Lean checker detects a deleted frozen source in project scope but leaves named scope independent", () => {
  const audit = statementAudit(statement("property"), statement("other", "theorem", "type", null, "Model.Sub"));
  const { check, project } = leanFixture("lake-search.log", { audit });
  assert.equal(check(["--freeze"]).status, 0);
  rmSync(join(project, "Model/Sub.lean"));
  const result = check();
  assert.equal(result.status, 1);
  includes(result.stdout, "FROZEN other: statement changed (source deleted)");
  assert.equal(check(["Model.lean"]).status, 0);
  rmSync(join(project, "Model.lean"));
  includes(check().stdout, "FROZEN property: statement changed (source deleted)");
});

test("whole-project scope checks orphan records under a nested .lake and skips the root build cache", () => {
  const { check, project } = leanFixture("lake-search.log", { audit: statementAudit(statement("property")) });
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  const frozen = readFileSync(join(project, "Model.statements"));
  writeFileSync(join(project, ".lake/Cached.statements"), frozen);
  assert.equal(check().status, 0);
  const nested = join(project, "Model/.lake");
  mkdirSync(nested);
  writeFileSync(join(nested, "Lost.statements"), frozen);
  const result = check();
  assert.equal(result.status, 1);
  includes(result.stdout, `FROZEN ${join(nested, "Lost.statements")}: source file is missing`);
});

test("the Lean checker rejects malformed records and a changed toolchain", () => {
  const audit = statementAudit(statement("property"));
  const { project, check } = leanFixture("lake-search.log", { audit });
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  const path = join(project, "Model.statements");
  const frozen = JSON.parse(readFileSync(path, "utf8"));
  frozen.toolchain = "leanprover/lean4:v4.20.0";
  writeFileSync(path, JSON.stringify(frozen));
  const bump = check(["Model.lean"]);
  assert.equal(bump.status, 1);
  includes(bump.stdout, "toolchain changed");
  includes(bump.stdout, "--freeze");
  writeFileSync(path, "{}");
  assert.equal(check(["Model.lean"]).status, 1);
});

test("the Lean checker loads legacy and current records and refuses unreadable JSON, a non-integer format or a repeated field or declaration", () => {
  const { project, check } = leanFixture("lake-search.log", { audit: statementAudit(statement("property")) });
  assert.equal(check(["--freeze", "Model.lean"]).status, 0);
  const path = join(project, "Model.statements");
  const current = readFileSync(path, "utf8");
  assert.equal(check(["Model.lean"]).status, 0);
  writeFileSync(path, current.replace('"format": 2', '"format": 1'));
  assert.equal(check(["Model.lean"]).status, 0);
  const orphan = join(project, "Lost.statements");
  for (const [label, text, reason] of invalidRecords(current)) {
    writeFileSync(path, text);
    const checked = check(["Model.lean"]);
    assert.equal(checked.status, 1, label);
    includes(checked.stdout, `FAIL statements: ${path}: ${reason}`);
    writeFileSync(path, current);
    writeFileSync(orphan, text);
    const scanned = check();
    assert.equal(scanned.status, 1, label);
    includes(scanned.stdout, `FAIL statements: ${orphan}: ${reason}`);
    rmSync(orphan);
  }
});
