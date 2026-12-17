// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { cpSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, gitEnv, removeFixtures, root } from "./helpers.mjs";
import { jobStep, loadWorkflow } from "./workflow-source.mjs";

afterEach(removeFixtures);

const skill = "skills/formal-verify/";
const lean = skill + "scripts/refute.py";

function release() {
  const cwd = join(fixture(), "clean checkout");
  const options = { cwd, encoding: "utf8", env: gitEnv };
  const git = (...args) => execFileSync("git", args, options).trim();
  const write = (path, contents) => {
    mkdirSync(dirname(join(cwd, path)), { recursive: true });
    writeFileSync(join(cwd, path), contents);
  };
  const version = (v) => write("package.json", JSON.stringify({
    name: "test-release", version: v, files: ["skills/", "opencode.mjs", "CHANGES.md"],
  }));
  const commit = () => {
    git("add", ".");
    git("commit", "-qm", "candidate");
    return git("rev-parse", "HEAD");
  };
  mkdirSync(cwd);
  git("init", "-q", "-b", "main");
  write(".gitignore", ".agents/skills/\n");
  write(skill + "scripts/lean.py", "# shared code\n");
  for (const path of ["opencode.mjs", "CHANGES.md", "README.md", "LICENSE", skill + "SKILL.md"]) write(path, "initial\n");
  version("0.4.33");
  const base = commit();
  const installed = join(cwd, ".agents/skills");
  const check = (parent = base, afterCopy = () => {}) => {
    rmSync(installed, { recursive: true, force: true });
    cpSync(join(cwd, "skills"), installed, { recursive: true });
    afterCopy(installed);
    return spawnSync("python3", ["-I", join(root, ".github/check-promotion.py"), parent], options);
  };
  const digest = () => {
    git("add", ".");
    return createHash("sha256").update(execFileSync("git", ["ls-tree", "-rz", git("write-tree")], {
      ...options, encoding: "buffer",
    })).digest("hex");
  };
  return { write, version, commit, check, base, digest, git, cwd };
}

test("a version bump cannot ship a deferred helper already present on the base", () => {
  const repo = release();
  repo.write(lean, "# public command\n");
  const contaminated = repo.commit();
  repo.version("0.4.34");
  repo.write("CHANGES.md", "Only caller checks.\n");
  repo.commit();
  const result = repo.check(contaminated);
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /held.*refute\.py/);
});

test("compare each inventory with the tracked release, including files only one installer sees", () => {
  const repo = release();
  repo.version("0.4.34");
  repo.commit();
  const clean = repo.check();
  assert.equal(clean.status, 0, clean.stderr);
  const extra = repo.check(undefined, (copy) => writeFileSync(join(copy, "extra.py"), ""));
  assert.match(extra.stderr, /installed.*extra\.py/);
  const drift = repo.check(undefined, (copy) => writeFileSync(join(copy, "formal-verify/SKILL.md"), "refute.py"));
  assert.match(drift.stderr, /installed.*SKILL\.md/);
  repo.write("skills/formal-verify/.npmignore", "extra.py\n");
  repo.write(skill + "extra.py", "");
  repo.commit();
  const omitted = repo.check();
  assert.match(omitted.stderr, /npm.*extra\.py/);
});

test("a guide alone can still route users to a deferred command", () => {
  const repo = release();
  for (const command of ["compare-steps.py", "observed-probe.py", "refute.py", "examples/kani-caller", "examples/queue-comparison"]) {
    repo.write(skill + "SKILL.md", "Use " + command);
    repo.commit();
    const result = repo.check();
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, /held.*SKILL\.md/);
  }
});

function candidate({ omitChecks = false, advance = false } = {}) {
  const repo = release();
  if (advance) {
    repo.write("README.md", "independent change on main\n");
    repo.commit();
  }
  const current = repo.git("rev-parse", "HEAD");
  repo.version("0.4.34");
  repo.write(lean, "# command\n");
  repo.write(skill + "scripts/lean.py", 'result = "candidate_rejected"\n');
  for (const name of ["lean-step-east", "lean-step-west"]) {
    repo.write("evals/" + name + "/case.yaml", "fixture\n");
    if (!omitChecks) repo.write("evals/" + name + "/checks.json", "{}\n");
  }
  const record = {
    base: repo.base, candidate: repo.digest(), added: [lean],
    evidence: "a".repeat(64), review: "approved", checks: "passed",
    cases: { "lean-step-east": ["correct", "partial", "correct"], "lean-step-west": ["correct", "correct", "correct"] },
  };
  const issue = (changes = {}) => {
    repo.write(".github/promotions/lean.json", JSON.stringify({ ...record, ...changes }));
    return repo.commit();
  };
  return { ...repo, issue, current };
}

test("a reviewed candidate can ship alone, but cannot bring along another feature", () => {
  const repo = candidate();
  const previous = repo.issue();
  const result = repo.check();
  assert.equal(result.status, 0, result.stderr);
  repo.write("README.md", "independent follow-up\n");
  repo.commit();
  assert.match(repo.check().stderr, /stale/);
  assert.equal(repo.check(previous).status, 0);
  repo.write(skill + "scripts/compare-steps.py", "");
  repo.commit();
  assert.match(repo.check(previous).stderr, /held comparison/);
});

test("the decision must cover the tested base, new files and both scored cases", () => {
  const repo = candidate();
  repo.issue({ base: "b".repeat(40) });
  assert.match(repo.check().stderr, /stale/);
  repo.issue({ added: [] });
  assert.match(repo.check().stderr, /added/);
  repo.issue({ checks: "deferred" });
  assert.match(repo.check().stderr, /checks/);
  repo.issue({ cases: { "lean-step-east": ["correct", "correct", "correct"] } });
  assert.match(repo.check().stderr, /cases/);
  repo.issue({ cases: { "lean-step-east": ["correct", "correct", "skipped"], "lean-step-west": ["correct", "correct", "correct"] } });
  assert.match(repo.check().stderr, /lean-step-east/);
});

test("a past approval covers the original helper, even if its replacement already reached main", () => {
  const repo = candidate();
  const approved = repo.issue();
  repo.write("README.md", "unrelated work\n");
  const advanced = repo.commit();
  assert.equal(repo.check(approved).status, 0);
  repo.write(lean, "# deferred replacement\n");
  const contaminated = repo.commit();
  assert.match(repo.check(advanced).stderr, /stale.*refute\.py/);
  repo.version("0.4.35");
  repo.commit();
  assert.match(repo.check(contaminated).stderr, /stale.*refute\.py/);
  repo.write(lean, "# command\n");
  repo.commit();
  assert.equal(repo.check(contaminated).status, 0);
});

test("a shared helper can change independently until a registered verdict changes", () => {
  const repo = candidate();
  const approved = repo.issue();
  const shared = skill + "scripts/lean.py";
  repo.write(shared, 'result = "candidate_rejected"\n# unrelated edit\n');
  const advanced = repo.commit();
  assert.equal(repo.check(approved).status, 0);
  repo.write(shared, 'result = "counterexample_checked"\n# unrelated edit\n');
  const contaminated = repo.commit();
  assert.match(repo.check(advanced).stderr, /stale.*lean\.py/);
  repo.version("0.4.35");
  repo.commit();
  assert.match(repo.check(contaminated).stderr, /stale.*lean\.py/);
});

test("a release cannot inherit an invalid decision from the base", () => {
  const repo = candidate({ omitChecks: true });
  const contaminated = repo.issue();
  assert.match(repo.check().stderr, /missing lean-step-east\/checks\.json/);
  repo.version("0.4.35");
  repo.commit();
  assert.match(repo.check(contaminated).stderr, /missing lean-step-east\/checks\.json/);
});

for (const merge of ["merge", "squash"]) {
  test(`a ${merge} cannot revive an approval based on an older main commit`, () => {
    const repo = candidate({ advance: true });
    if (merge === "merge") repo.git("checkout", "-qb", "feature");
    repo.issue();
    if (merge === "merge") {
      repo.git("checkout", "-q", "main");
      repo.git("merge", "--no-ff", "-qm", "promotion", "feature");
    }
    const landed = repo.git("rev-parse", "HEAD");
    assert.equal(repo.git("rev-parse", "HEAD^1"), repo.current);
    assert.match(repo.check(repo.current).stderr, /stale promotion/);
    repo.version("0.4.35");
    repo.commit();
    assert.match(repo.check(landed).stderr, /stale.*base/);
  });
}

test("the required installation job checks the proposed merge with full history", () => {
  const job = loadWorkflow("ci.yml").jobs["skills-only"];
  const step = jobStep("ci.yml", "skills-only", "Check release eligibility");
  assert.equal(job.steps[0].with["fetch-depth"], 0);
  assert.equal(job.steps[0].with.ref, undefined);
  assert.ok(job.steps.some((item) => item.run === "diff -qr skills .agents/skills"));
  assert.equal(job.steps.at(-1).name, step.name);
  assert.equal(step.if, "github.event_name == 'pull_request' && github.base_ref == 'main'");
});

test("the release step checks a test merge against the main it was built on, not the event's earlier base", () => {
  const repo = candidate();
  const promoted = repo.issue();
  repo.git("switch", "-c", "unrelated", repo.base);
  repo.write("README.md", "unrelated pull request\n");
  const unrelated = repo.commit();
  repo.git("switch", "-c", "helper", promoted);
  repo.write(lean, "# edited after approval\n");
  const helper = repo.commit();
  cpSync(join(root, ".github/check-promotion.py"), join(repo.cwd, ".github/check-promotion.py"));
  // GitHub's base.sha stays at an earlier main, here from before the promotion, until the branch merges main.
  const event = { "${{ github.event.pull_request.base.sha }}": repo.base };
  const step = jobStep("ci.yml", "skills-only", "Check release eligibility");
  const env = { ...gitEnv };
  for (const [name, value] of Object.entries(step.env ?? {})) env[name] = event[value] ?? assert.fail(value);
  const run = (head) => {
    repo.git("switch", "-C", "test-merge", promoted);
    repo.git("merge", "--no-ff", "-m", "Test merge", head);
    rmSync(join(repo.cwd, ".agents/skills"), { recursive: true, force: true });
    cpSync(join(repo.cwd, "skills"), join(repo.cwd, ".agents/skills"), { recursive: true });
    return spawnSync("bash", ["-e", "-c", step.run], { cwd: repo.cwd, encoding: "utf8", env });
  };
  const passed = run(unrelated);
  assert.equal(passed.status, 0, passed.stderr);
  assert.match(passed.stdout, new RegExp(`lean\\.json against base ${promoted}`));
  assert.match(run(helper).stderr, /stale approval for skills\/formal-verify\/scripts\/refute\.py/);
});
