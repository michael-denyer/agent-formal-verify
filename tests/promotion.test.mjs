// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { chmodSync, cpSync, linkSync, lstatSync, mkdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, gitEnv, removeFixtures, root } from "./helpers.mjs";
import { jobStep, loadWorkflow } from "./workflow-source.mjs";

afterEach(removeFixtures);

const skill = "skills/formal-verify/";
const lean = skill + "scripts/refute.py";
const search = skill + "scripts/search-lean.py";
const oldTemplate = skill + "examples/lean-template/claim.json";
const approvalPath = (name) => ".github/promotions/" + name + ".json";

function release() {
  const workspace = fixture();
  const cwd = join(workspace, "clean checkout");
  const npm = join(workspace, "bin/npm");
  cpSync(join(root, "tests/fixtures/promotion-npm.py"), npm);
  chmodSync(npm, 0o755);
  const env = { ...gitEnv, PATH: join(workspace, "bin") + ":" + gitEnv.PATH };
  const options = { cwd, encoding: "utf8", env };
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
  const prepare = (afterCopy = () => {}, customize = () => {}) => {
    rmSync(installed, { recursive: true, force: true });
    cpSync(join(cwd, "skills"), installed, { recursive: true });
    afterCopy(installed);
    const paths = git("ls-tree", "-r", "--name-only", "HEAD", "--", "skills",
      "package.json", "README.md", "CHANGES.md", "LICENSE", "opencode.mjs").split("\n");
    const files = paths.map((path) => ({ path, mode: lstatSync(join(cwd, path)).mode & 0o777 }));
    const pack = { files, archive: files.map((file) => ({ ...file })) };
    customize(pack);
    write(".git/pack-fixture.json", JSON.stringify(pack));
  };
  const checker = (arg) => spawnSync("python3", ["-I", join(root, ".github/check-promotion.py"), arg], options);
  const check = (parent = base, afterCopy, customize) => {
    prepare(afterCopy, customize);
    return checker(parent);
  };
  const rehearse = (customize) => {
    prepare(undefined, customize);
    return checker("--rehearse-inventories");
  };
  const stagedTree = () => {
    git("add", ".");
    return execFileSync("git", ["ls-tree", "-rz", git("write-tree")], {
      ...options, encoding: "buffer",
    });
  };
  const digest = () => sha256(stagedTree());
  return { write, version, commit, check, rehearse, prepareInstall: prepare, env, base, digest, git, cwd, stagedTree };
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
  const omitted = repo.check(undefined, undefined, (pack) => {
    pack.files = pack.files.filter((file) => file.path !== skill + "extra.py");
  });
  assert.match(omitted.stderr, /npm.*extra\.py/);
  const unpackaged = repo.check(undefined, undefined, (pack) => {
    pack.files.push({ path: skill + "untracked.py", mode: 0o644 });
  });
  assert.match(unpackaged.stderr, /npm.*untracked\.py/);
});

test("a copied skill must preserve executable bits and cannot alias the source", () => {
  const repo = release();
  const relative = "formal-verify/SKILL.md";
  const wrongMode = repo.check(undefined, (copy) => chmodSync(join(copy, relative), 0o755));
  assert.equal(wrongMode.status, 1, wrongMode.stderr);
  assert.match(wrongMode.stderr, /installed.*(mode|executable).*SKILL\.md/);
  const alias = repo.check(undefined, (copy) => {
    const path = join(copy, relative);
    rmSync(path);
    symlinkSync(join(repo.cwd, "skills", relative), path);
  });
  assert.equal(alias.status, 1, alias.stderr);
  assert.match(alias.stderr, /installed.*(link|regular).*SKILL\.md/);
});

test("an installed hard link cannot pass as an independent copy", () => {
  const repo = release();
  const relative = "formal-verify/SKILL.md";
  const alias = repo.check(undefined, (copy) => {
    const path = join(copy, relative);
    rmSync(path);
    linkSync(join(repo.cwd, "skills", relative), path);
  });
  assert.equal(alias.status, 1, alias.stderr);
  assert.match(alias.stderr, /installed.*hard link.*SKILL\.md/);
});

test("copy, npm listing and archive must all preserve each tracked execute bit", () => {
  const repo = release();
  const path = skill + "scripts/ready.sh";
  repo.write(path, "#!/bin/sh\nexit 0\n");
  chmodSync(join(repo.cwd, path), 0o755);
  repo.commit();
  const good = repo.rehearse();
  assert.equal(good.status, 0, good.stderr);

  const copy = repo.check(undefined, (installed) => chmodSync(join(installed, "formal-verify/scripts/ready.sh"), 0o645));
  const listing = repo.rehearse((pack) => { pack.files.find((file) => file.path === path).mode = 0o645; });
  const archive = repo.rehearse((pack) => { pack.archive.find((file) => file.path === path).mode = 0o645; });
  assert.deepEqual([copy.status, listing.status, archive.status], [1, 1, 1]);
  assert.match(copy.stderr, /installed copy executable mode differs.*ready\.sh/);
  assert.match(listing.stderr, /npm executable mode differs.*ready\.sh/);
  assert.match(archive.stderr, /npm archive executable mode differs.*ready\.sh/);
});

test("reject a tracked link to a file that would be missing after installation", () => {
  const repo = release();
  repo.write("tests/host-only.py", "# unavailable to an installed skill\n");
  symlinkSync("../../../tests/host-only.py", join(repo.cwd, skill, "scripts/linked.py"));
  repo.commit();
  const result = repo.check();
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /tracked.*(link|regular).*linked\.py/);
});

test("the real rehearsal protocol compares extracted archive names, modes and bytes", () => {
  const repo = release();
  const path = skill + "SKILL.md";
  const good = repo.rehearse();
  assert.equal(good.status, 0, good.stderr);
  assert.match(good.stdout, /Verified copied and packed inventories/);
  for (const assignment of [{ path, content: "changed" }, { path, mode: 0o755 }, { path, name: "skills/../SKILL.md" }]) {
    const result = repo.rehearse((pack) => Object.assign(pack.archive.find((file) => file.path === path), assignment));
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, /npm archive.*SKILL\.md/);
  }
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

function candidate({ omitChecks = false, advance = false, keepTemplate = false } = {}) {
  const repo = release();
  if (advance) {
    repo.write("README.md", "independent change on main\n");
    repo.commit();
  }
  const current = repo.git("rev-parse", "HEAD");
  repo.version("0.4.34");
  repo.write(lean, "# command\n");
  if (keepTemplate) repo.write(oldTemplate, "{}\n");
  repo.write(skill + "scripts/lean.py", 'result = "candidate_rejected"\n');
  for (const name of ["lean-step-east", "lean-step-west"]) {
    repo.write("evals/" + name + "/case.yaml", "fixture\n");
    if (!omitChecks) repo.write("evals/" + name + "/checks.json", "{}\n");
  }
  const record = {
    base: repo.base, candidate: repo.digest(), added: keepTemplate ? [oldTemplate, lean] : [lean],
    evidence: "a".repeat(64), review: "approved", checks: "passed",
    cases: { "lean-step-east": ["correct", "partial", "correct"], "lean-step-west": ["correct", "correct", "correct"] },
  };
  const issue = (changes = {}) => {
    repo.write(".github/promotions/lean.json", JSON.stringify({ ...record, ...changes }));
    return repo.commit();
  };
  return { ...repo, issue, current, record };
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
  assert.equal(job.steps[1].run, "npm ci --ignore-scripts");
  assert.equal(job.steps[1]["working-directory"], "tests/skills-cli");
  assert.equal(job.steps[2].run, "bash .github/rehearse-release-inventories.sh");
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
  const env = { ...repo.env };
  for (const [name, value] of Object.entries(step.env ?? {})) env[name] = event[value] ?? assert.fail(value);
  const run = (head) => {
    repo.git("switch", "-C", "test-merge", promoted);
    repo.git("merge", "--no-ff", "-m", "Test merge", head);
    repo.prepareInstall();
    return spawnSync("bash", ["-e", "-c", step.run], { cwd: repo.cwd, encoding: "utf8", env });
  };
  const passed = run(unrelated);
  assert.equal(passed.status, 0, passed.stderr);
  assert.match(passed.stdout, new RegExp(`lean\\.json against base ${promoted}`));
  assert.match(run(helper).stderr, /stale approval for skills\/formal-verify\/scripts\/refute\.py/);
});

const sha256 = (bytes) => createHash("sha256").update(bytes).digest("hex");
const groupLabel = "agent-formal-verify:promotion:v2\0";
const outcomes = (names) => Object.fromEntries(names.map((name) => [name, ["correct", "partial", "correct"]]));

function jointDigest(repo, excluded, group) {
  const lengths = [group.length, ...group.map((path) => Buffer.byteLength(path))];
  const field = (value) => {
    const bytes = Buffer.alloc(8);
    bytes.writeBigUInt64BE(BigInt(value));
    return bytes;
  };
  const hash = createHash("sha256").update(groupLabel).update(field(lengths[0]));
  for (const [index, path] of group.entries()) hash.update(field(lengths[index + 1])).update(path);
  for (const row of repo.stagedTree().toString().split("\0").filter(Boolean)) {
    const path = row.slice(row.indexOf("\t") + 1);
    if (!excluded.includes(path)) hash.update(row + "\0");
  }
  return hash.digest("hex");
}

function seedCases(repo, cases) {
  for (const name of cases) {
    repo.write("evals/" + name + "/case.yaml", "fixture\n");
    repo.write("evals/" + name + "/checks.json", "{}\n");
  }
}

function issueApprovalGroup(repo, parent, added, features, { extraExclusions = [], changes = {} } = {}) {
  const group = Object.keys(features).map(approvalPath).sort();
  const candidate = jointDigest(repo, [...group, ...extraExclusions], group);
  for (const [feature, details] of Object.entries(features)) {
    repo.write(approvalPath(feature), JSON.stringify({
      base: parent, candidate, added, group, feature, version: 2, status: "active",
      evidence: "d".repeat(64), checks: "passed", review: "approved", ...details, ...changes[feature],
    }));
  }
  return repo.commit();
}

test("promote one feature while holding a separate track, including after main advances", () => {
  const repo = release();
  const held = skill + "scripts/extract-lean.py";
  repo.git("switch", "-c", "held", repo.base);
  repo.write(held, "# reserved command\n");
  seedCases(repo, ["extract-ash", "extract-elm"]);
  const heldHead = repo.commit();
  assert.match(repo.check().stderr, /held lean-extraction/);

  repo.git("switch", "main");
  repo.write(search, "# new command\n");
  const pair = ["search-pine", "search-birch"];
  seedCases(repo, pair);
  const approved = issueApprovalGroup(repo, repo.base, [search], {
    "lean-search": { owned: [search], protected: [search], cases: outcomes(pair) },
  });
  const included = repo.check();
  assert.equal(included.status, 0, included.stderr);
  assert.match(included.stdout, /Checking .*lean-search\.json/);

  repo.write("README.md", "Independent main change\n");
  const advanced = repo.commit();
  const unchanged = repo.check(approved);
  assert.equal(unchanged.status, 0, unchanged.stderr);
  assert.match(unchanged.stdout, new RegExp(`lean-search\\.json against base ${approved}`));
  const archive = repo.rehearse();
  assert.equal(archive.status, 0, archive.stderr);
  repo.git("merge", "--no-ff", "-m", "Attempt to include the held track", heldHead);
  assert.match(repo.check(advanced).stderr, /held lean-extraction/);
});

function qualifiedSearch() {
  const repo = candidate({ keepTemplate: true });
  const legacy = repo.issue();
  const shared = skill + "scripts/lean.py";
  const comparison = skill + "scripts/compare-steps.py";
  // A legacy approval that is neither renewed nor excluded from the joint hash.
  repo.write(comparison, "# command\n");
  const comparisonCases = ["queue-window-cedar", "queue-window-elm"];
  seedCases(repo, comparisonCases);
  repo.write(approvalPath("comparison"), JSON.stringify({
    ...repo.record, base: legacy, added: [comparison], cases: outcomes(comparisonCases), candidate: repo.digest(),
  }));
  const base = repo.commit();

  const searchCases = ["search-pine", "search-birch"];
  const prepare = () => {
    seedCases(repo, searchCases);
    repo.write(search, "# Invoke refute.py on a candidate\n");
  };
  const renewal = { owned: [oldTemplate, lean], protected: [oldTemplate, shared, lean], cases: repo.record.cases };
  const addition = { owned: [search], protected: [lean, search], cases: outcomes(searchCases) };

  const issueGroup = (...args) => issueApprovalGroup(repo, ...args);
  const promote = (options, parent = base) => {
    prepare();
    return issueGroup(parent, [search], { lean: renewal, "lean-search": addition }, options);
  };
  const remove = (file) => rmSync(join(repo.cwd, file), { recursive: true });
  const rollback = (promoted, { survivors = ["lean"], orphan, changes } = {}) => {
    remove(search);
    for (const name of searchCases) remove("evals/" + name);
    const removed = [...searchCases.flatMap((name) => [
      "evals/" + name + "/case.yaml", "evals/" + name + "/checks.json",
    ]), search].sort();
    const previous = sha256(repo.git("show", promoted + ":" + approvalPath("lean-search")));
    const retired = {
      status: "retired", owned: [], protected: [],
      rollback: { previous, reason: "Withdraw the bounded search.", removed, survivors },
    };
    orphan?.({ ...repo, remove });
    return issueGroup(promoted, [], {
      ...(survivors.length ? { lean: renewal } : {}), "lean-search": retired,
    }, { changes });
  };
  return {
    ...repo, base, prepare, shared, renewal, addition, issueGroup, promote, rollback, remove,
  };
}

function tagPreflight(repo, revision, main = revision, { tag = "v0.4.34", afterCopy, customize } = {}) {
  const names = [
    "Check the tag points at a commit on main",
    "Check the tag matches the package version",
    "Check release eligibility",
    "Pack tarball",
  ];
  repo.git("update-ref", "refs/remotes/origin/main", main);
  repo.git("checkout", "-q", "--detach", revision);
  repo.write(".git/info/exclude", "/.github/check-promotion.py\n/tests/skills-cli/node_modules/\n");
  repo.write(".github/check-promotion.py", readFileSync(join(root, ".github/check-promotion.py")));
  const installer = "tests/skills-cli/node_modules/.bin/skills";
  repo.write(installer, "#!/bin/bash\ntest -d .agents/skills\n");
  chmodSync(join(repo.cwd, installer), 0o755);
  repo.prepareInstall(afterCopy, customize);
  const dir = fixture();
  const output = join(dir, "github-output");
  writeFileSync(output, "");
  const env = { ...repo.env, TAG: tag, GITHUB_SHA: revision, RUNNER_TEMP: dir, GITHUB_OUTPUT: output };
  let stdout = "";
  for (const name of names) {
    const step = jobStep("publish.yml", "verify", name);
    const result = spawnSync("bash", ["-euo", "pipefail", "-c", step.run], { cwd: repo.cwd, env, encoding: "utf8" });
    stdout += result.stdout;
    if (result.status !== 0) return { ...result, step: name, stdout, outputs: readFileSync(output, "utf8") };
  }
  return { status: 0, stdout, outputs: readFileSync(output, "utf8") };
}

for (const method of ["merge", "squash"]) {
  test(`publish verifies the exact ${method} release after main advances and after rollback`, () => {
    const repo = qualifiedSearch();
    const promoted = repo.promote();
    repo.git("switch", "-qc", "unrelated");
    repo.write("README.md", "An unrelated edit to the package readme.\n");
    repo.commit();
    repo.git("switch", "-q", "main");
    repo.git("merge", "--no-ff", "-qm", "Merge unrelated", "unrelated");
    const advanced = repo.git("rev-parse", "HEAD");
    const active = tagPreflight(repo, promoted, advanced);
    assert.equal(active.status, 0, active.stdout + (active.stderr ?? ""));
    assert.match(active.stdout, new RegExp(`lean-search\\.json against base ${repo.base}`));

    repo.git("switch", "-q", "main");
    const retired = repo.rollback(advanced);
    assert.equal(repo.git("show", `${retired}:${lean}`), repo.git("show", `${promoted}:${lean}`));
    repo.git("switch", "-qc", "release");
    repo.version("0.4.35");
    repo.commit();
    repo.git("switch", "-q", "main");
    if (method === "merge") repo.git("merge", "--no-ff", "-qm", "Merge release", "release");
    else {
      repo.git("merge", "--squash", "release");
      repo.git("commit", "-qm", "Squash release");
    }
    const released = repo.git("rev-parse", "HEAD");
    repo.write("docs/later.md", "A later unrelated edit.\n");
    const later = repo.commit();
    const clean = tagPreflight(repo, released, later, { tag: "v0.4.35" });
    assert.equal(clean.status, 0, clean.stdout + (clean.stderr ?? ""));
    assert.match(clean.stdout, new RegExp(`lean\\.json against base ${retired}`));
    assert.match(clean.outputs, /filename=fixture-release\.tgz\nsha256=[a-f0-9]{64}/);

    if (method === "merge") {
      const stray = tagPreflight(repo, promoted, later, { customize: (pack) => {
        pack.archive.push({ path: "stray.py", mode: 0o644, content: "extra package file\n" });
      } });
      assert.equal(stray.step, "Pack tarball");
      assert.match(stray.stderr, /npm archive inventory differs.*stray\.py/);
      assert.doesNotMatch(stray.outputs, /filename=|sha256=/);
      const damage = ["truncated trailer", "invalid CRC", "truncated stream",
        "reserved gzip flag", "invalid header CRC", "extra gzip member", "invalid tar terminator"];
      const damaged = damage.map((mode) =>
        tagPreflight(repo, promoted, later, { customize: (pack) => { pack.archive_damage = mode; } }));
      assert.deepEqual(damaged.map((result) => result.step), damage.map(() => "Pack tarball"));
      for (const result of damaged) {
        assert.equal(result.status, 1, result.stderr);
        assert.match(result.stderr, /could not verify npm archive/);
        assert.doesNotMatch(result.stderr, /Traceback/);
        assert.doesNotMatch(result.outputs, /filename=|sha256=/);
      }
      repo.git("switch", "-q", "main");
      repo.write(lean, "# changed without renewal\n");
      const stale = repo.commit();
      const rejected = tagPreflight(repo, stale, stale, { tag: "v0.4.35" });
      assert.equal(rejected.step, "Check release eligibility");
      assert.match(rejected.stderr, /stale approval.*refute\.py/);
    }
  });
}

test("joint promotion renews the older approval and survives a later unrelated merge", () => {
  const repo = qualifiedSearch();
  const head = repo.promote();
  let result = repo.check(repo.base);
  assert.equal(result.status, 0, result.stderr);

  repo.git("switch", "-qc", "unrelated");
  repo.write("README.md", "independent follow-up\n");
  repo.commit();
  repo.git("switch", "-q", "main");
  repo.git("merge", "--no-ff", "-qm", "Unrelated merge", "unrelated");
  result = repo.check(head);
  assert.equal(result.status, 0, result.stderr);
});

test("a group renews both approvals for a shared guide after rebasing", () => {
  const repo = qualifiedSearch();
  repo.promote();
  repo.git("reset", "--hard", repo.base);
  repo.write("README.md", "independent main change\n");
  const advanced = repo.commit();
  const promoted = repo.promote({}, advanced);
  assert.equal(repo.check(advanced).status, 0);
  repo.write("docs/replay.md", "Run search-lean.py and refute.py.\n");
  repo.commit();
  assert.match(repo.check(promoted).stderr, /stale approval.*docs\/replay\.md/);
  repo.git("reset", "--hard", promoted);
  repo.write("docs/replay.md", "Run search-lean.py and refute.py.\n");
  const renewed = repo.issueGroup(promoted, [], { lean: repo.renewal, "lean-search": repo.addition });
  const result = repo.check(promoted);
  assert.equal(result.status, 0, result.stderr);
  repo.write(repo.shared, "# edited shared file without markers\n");
  repo.commit();
  assert.match(repo.check(renewed).stderr, /stale approval.*scripts\/lean\.py/);
});

test("a newly versioned single approval still binds the exact added paths", () => {
  const repo = qualifiedSearch();
  repo.write(lean, "# reviewed explicit candidate\n");
  repo.issueGroup(repo.base, [], { lean: repo.renewal });
  const result = repo.check(repo.base);
  assert.equal(result.status, 0, result.stderr);
});

const invalidGroup = [
  ["missing renewal", (repo) => {
    repo.prepare();
    repo.issueGroup(repo.base, [search], { "lean-search": repo.addition });
  }, /stale approval.*search-lean\.py/],
  ["wrong group declaration", (repo) => repo.promote({
    changes: { "lean-search": { group: [approvalPath("lean-search")] } },
  }), /group/],
  ["invalid evidence", (repo) => repo.promote({
    changes: { "lean-search": { evidence: 42 } },
  }), /SHA-256.*evidence/],
  ["missing ownership", (repo) => repo.promote({
    changes: { "lean-search": { owned: [] } },
  }), /ownership|owned/],
  ["another feature claiming the required command", (repo) => repo.promote({
    changes: {
      lean: { owned: [...repo.renewal.owned, search], protected: [...repo.renewal.protected, search] },
      "lean-search": { owned: [], protected: [search] },
    },
  }), /required.*owned/],
  ["omitted dependency", (repo) => repo.promote({
    changes: { "lean-search": { protected: [search] } },
  }), /missing protected dependency.*refute\.py/],
  ["lost legacy protection", (repo) => repo.promote({
    changes: { lean: { owned: [lean], protected: [lean] } },
  }), /prior protected.*claim\.json/],
  ["untouched record excluded", (repo) => repo.promote({
    extraExclusions: [approvalPath("comparison")],
  }), /stale promotion/],
  ["moving base", (repo) => repo.promote({}, repo.current), /stale promotion.*base/],
  ["mixed legacy and versioned records", (repo) => {
    repo.promote();
    repo.write(approvalPath("lean"), JSON.stringify({ ...repo.record, evidence: "b".repeat(64) }));
    repo.git("add", ".");
    repo.git("commit", "--amend", "--no-edit", "-q");
  }, /mixed.*legacy/],
  ["unregistered record", (repo) => {
    repo.prepare();
    repo.issueGroup(repo.base, [search], { unknown: repo.addition });
  }, /unknown promotion.*unknown\.json/],
];

for (const [name, prepare, expected] of invalidGroup) {
  test("joint approval rejects " + name, () => {
    const repo = qualifiedSearch();
    prepare(repo);
    const result = repo.check(repo.base);
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, expected);
  });
}

test("rollback retires only search, renews Lean, and keeps retirement enforceable", () => {
  const repo = qualifiedSearch();
  const promoted = repo.promote();
  const retired = repo.rollback(promoted);
  const result = repo.check(promoted);
  assert.equal(result.status, 0, result.stderr);
  repo.version("0.4.35");
  repo.commit();
  assert.equal(repo.check(retired).status, 0);
  repo.write("GLOSSARY.md", "[Search](skills/formal-verify/scripts/search-lean.py)\n");
  const reintroduced = repo.commit();
  const denied = tagPreflight(repo, reintroduced, reintroduced, { tag: "v0.4.35" });
  assert.equal(denied.step, "Check release eligibility");
  assert.match(denied.stderr, /retired.*GLOSSARY\.md/);
});

const partialRollback = [
  ["missing survivor renewal", { survivors: [] }, /survivor/],
  ["orphaned case", { orphan: (repo) => repo.write("evals/search-pine/case.yaml", "fixture\n") }, /retired.*search-pine/],
  ["orphaned guide", { orphan: (repo) => repo.write("docs/search.md", "Run search-lean.py.\n") }, /retired.*docs\/search\.md/],
  ["host alias", { orphan: (repo) => repo.write(".codex-plugin/plugin.json", '{"command":"search-lean.py"}') }, /retired.*plugin\.json/],
  ["Codex marketplace alias", {
    orphan: (repo) => repo.write(".agents/plugins/marketplace.json", '{"interface":{"displayName":"Use search-lean.py"}}'),
  }, /retired.*marketplace\.json/],
  ["missing dependency", { orphan: (repo) => repo.remove(lean) }, /missing.*refute\.py/],
  ["wrong previous approval", {
    changes: { "lean-search": { rollback: {
      previous: "c".repeat(64), reason: "Withdraw.", removed: [], survivors: ["lean"],
    } } },
  }, /prior approval/],
];

for (const [name, options, expected] of partialRollback) {
  test("rollback rejects " + name, () => {
    const repo = qualifiedSearch();
    const promoted = repo.promote();
    const retired = repo.rollback(promoted, options);
    const result = tagPreflight(repo, retired);
    assert.equal(result.status, 1, result.stderr);
    assert.equal(result.step, "Check release eligibility");
    assert.match(result.stderr, expected);
  });
}

test("retirement rejects copying a leftover script and deleting the record", () => {
  const repo = qualifiedSearch();
  const promoted = repo.promote();
  const retired = repo.rollback(promoted);
  const leftover = tagPreflight(repo, retired, retired, {
    afterCopy: (copy) => writeFileSync(join(copy, "formal-verify/scripts/search-lean.py"), ""),
  });
  assert.equal(leftover.step, "Check release eligibility");
  assert.match(leftover.stderr, /installed.*search-lean\.py/);
  repo.remove(approvalPath("lean-search"));
  repo.commit();
  assert.match(repo.check(retired).stderr, /removed promotion.*lean-search\.json/);
});

test("rollback cannot bless a historically invalid joint approval", () => {
  const repo = qualifiedSearch();
  const broken = repo.promote({ changes: { "lean-search": { evidence: "invalid" } } });
  repo.rollback(broken);
  assert.match(repo.check(broken).stderr, /SHA-256.*evidence/);
});

test("changing a helper renews the feature that calls it", () => {
  const repo = qualifiedSearch();
  const promoted = repo.promote();
  repo.write(lean, "# changed existing helper\n");
  repo.issueGroup(promoted, [], { lean: repo.renewal });
  const result = repo.check(promoted);
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /stale approval.*refute\.py/);
});

test("rollback checks links to owned inventory even without an entry-point marker", () => {
  const repo = qualifiedSearch();
  const guide = skill + "examples/lean-template/README.md";
  repo.write(guide, "[Example](../lean-template/./claim.json)\n");
  const beforeRetirement = repo.commit();
  const cases = ["lean-step-east", "lean-step-west"];
  const removeLean = () => {
    repo.remove(oldTemplate);
    repo.remove(lean);
    repo.write(repo.shared, "# shared code\n");
    for (const name of cases) repo.remove("evals/" + name);
  };
  const removed = [...cases.flatMap((name) => [
    "evals/" + name + "/case.yaml", "evals/" + name + "/checks.json",
  ]), oldTemplate, lean].sort();
  const prior = repo.git("show", repo.base + ":" + approvalPath("lean"));
  const retirement = {
    status: "retired", owned: [], protected: [],
    rollback: { previous: sha256(prior), reason: "Withdraw the explicit refutation helper.", removed, survivors: [] },
  };
  removeLean();
  repo.issueGroup(beforeRetirement, [], { lean: retirement });
  assert.match(repo.check(beforeRetirement).stderr, /retired.*README\.md/);

  repo.git("reset", "--hard", beforeRetirement);
  removeLean();
  repo.write(guide, "The example was withdrawn.\n");
  const retired = repo.issueGroup(beforeRetirement, [], { lean: retirement });
  const clean = repo.check(beforeRetirement);
  assert.equal(clean.status, 0, clean.stderr);
  repo.write("docs/example.md", `[Example](../${oldTemplate.replace("claim", "%63laim")})\n`);
  repo.commit();
  assert.match(repo.check(retired).stderr, /retired.*docs\/example\.md/);
});

const deferred = {
  "lean-search": [["scripts/search-lean.py"], ["search-pine", "search-birch"]],
  "lean-extraction": [["scripts/extract-lean.py"], ["extract-ash", "extract-elm"]],
  "caller-inventory": [["scripts/caller-inventory.py"], ["sites-maple", "sites-willow"]],
  "multi-call": [["examples/kani-reservations/Cargo.toml"], ["reserve-coral", "reserve-pearl"]],
  "driver-generation": [["scripts/generate-drivers.py"], ["binding-lake", "binding-pond"]],
  "protocol-induction": [["examples/lean-fifo/lean-toolchain"], ["fifo-dawn", "fifo-dusk"]],
  "history-order": [["scripts/check-history.py"], ["order-river", "order-brook"]],
  "crash-recovery": [["examples/durable-register/check.py"], ["durable-hill", "durable-valley"]],
  "rc11-publication": [["scripts/check-rc11.py"], ["publish-sand", "publish-stone"]],
};

function stageDeferred(repo, feature) {
  const [files, cases] = deferred[feature];
  const paths = files.map((file) => skill + file);
  for (const path of paths) repo.write(path, "# independent fixture\n");
  seedCases(repo, cases);
  return { owned: paths, protected: paths, cases: outcomes(cases) };
}

for (const feature of Object.keys(deferred)) {
  test(`registration holds and qualifies ${feature} independently`, () => {
    const repo = release();
    const details = stageDeferred(repo, feature);
    repo.commit();
    const held = repo.check();
    assert.equal(held.status, 1, held.stderr);
    assert.match(held.stderr, new RegExp("held " + feature + " feature"));

    repo.git("reset", "--soft", repo.base);
    issueApprovalGroup(repo, repo.base, details.owned, { [feature]: details });
    const approved = repo.check();
    assert.equal(approved.status, 0, approved.stderr);
  });
}

const indirectExposure = [
  ["nested import", "lean-search", skill + "scripts/core/dispatch.py", "import search_lean\n"],
  ["template alias", "driver-generation", skill + "templates/driver.txt", "generate_drivers\n"],
  ["shared launcher", "history-order", "opencode.mjs", 'export const command = "check-history";\n'],
  ["host marketplace", "rc11-publication", ".agents/plugins/marketplace.json", '{"name":"check_rc11"}\n'],
  ["host manifest", "multi-call", ".codex-plugin/plugin.json", '{"command":"multi-call"}\n'],
  ["glossary link", "protocol-induction", "GLOSSARY.md", "[Example](skills/formal-verify/examples/lean-fifo/)\n"],
  ["registry entry", "lean-extraction", "evals/registry.json", '["extract-elm"]\n'],
];

for (const [route, feature, path, contents] of indirectExposure) {
  test(`registration holds ${feature} exposed through a ${route}`, () => {
    const repo = release();
    repo.write(path, contents);
    repo.commit();
    const result = repo.check();
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, new RegExp("held " + feature + " feature"));
    assert.ok(result.stderr.includes(path), result.stderr);
  });
}

test("registration holds a paired case with no command or explicit registry entry", () => {
  const repo = release();
  repo.write("evals/durable-valley/fixtures/form.json", "{}\n");
  repo.commit();
  assert.match(repo.check().stderr, /held crash-recovery case durable-valley/);
});

test("an unrelated version bump cannot carry a previously exposed deferred route", () => {
  const repo = release();
  repo.write("docs/callers.md", "[Example](../skills/formal-verify/examples/kani-reservations/)\n");
  const exposed = repo.commit();
  repo.version("0.4.34");
  repo.commit();
  assert.match(repo.check(exposed).stderr, /held multi-call feature in docs\/callers\.md/);
});

test("a version bump rejects a registered approval deleted by an earlier merge", () => {
  const repo = release();
  const feature = "driver-generation";
  const details = stageDeferred(repo, feature);
  issueApprovalGroup(repo, repo.base, details.owned, { [feature]: details });
  repo.git("switch", "-qc", "delete-record");
  repo.git("rm", approvalPath(feature));
  repo.commit();
  repo.git("switch", "-q", "main");
  repo.git("merge", "--no-ff", "-qm", "Merge a deleted record", "delete-record");
  const deleted = repo.git("rev-parse", "HEAD");
  repo.version("0.4.34");
  repo.commit();
  assert.match(repo.check(deleted).stderr, /removed promotion record.*driver-generation\.json/);
});

test("a new registration rejects a wrong candidate digest", () => {
  const repo = release();
  const feature = "caller-inventory";
  const details = stageDeferred(repo, feature);
  issueApprovalGroup(repo, repo.base, details.owned, { [feature]: details }, {
    changes: { [feature]: { candidate: "b".repeat(64) } },
  });
  assert.match(repo.check().stderr, /stale promotion.*candidate/);
});

test("a new registration binds approval to the actual test merge's first parent", () => {
  const repo = release();
  repo.git("switch", "-qc", "feature");
  const feature = "lean-extraction";
  const details = stageDeferred(repo, feature);
  issueApprovalGroup(repo, repo.base, details.owned, { [feature]: details });
  const assembled = repo.check();
  assert.equal(assembled.status, 0, assembled.stderr);

  repo.git("switch", "-q", "main");
  repo.write("README.md", "independent work on main\n");
  const advanced = repo.commit();
  repo.git("merge", "--no-ff", "-qm", "GitHub test merge", "feature");
  assert.equal(repo.git("rev-parse", "HEAD^1"), advanced);
  assert.match(repo.check(advanced).stderr, /stale promotion.*base/);
});
