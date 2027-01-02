// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { chmodSync, cpSync, linkSync, lstatSync, mkdirSync, readdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, gitEnv, removeFixtures, root } from "./helpers.mjs";
import { jobStep, loadWorkflow } from "./workflow-source.mjs";

afterEach(removeFixtures);

const skill = "skills/formal-verify/";
const checkerPath = ".github/check-promotion.py";
const rehearsalPath = ".github/rehearse-release-inventories.sh";
const sha256 = (bytes) => createHash("sha256").update(bytes).digest("hex");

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
  commit();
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
  const rehearse = ({ afterCopy, customize } = {}) => {
    prepare(afterCopy, customize);
    return spawnSync("python3", ["-I", "-B", join(root, checkerPath), "--rehearse-inventories"], options);
  };
  return { write, version, commit, rehearse, prepareInstall: prepare, env, git, cwd };
}

test("compare each inventory with the tracked release, including files only one installer sees", () => {
  const repo = release();
  const clean = repo.rehearse();
  assert.equal(clean.status, 0, clean.stderr);
  const extra = repo.rehearse({ afterCopy: (copy) => writeFileSync(join(copy, "extra.py"), "") });
  assert.match(extra.stderr, /installed.*extra\.py/);
  const drift = repo.rehearse({ afterCopy: (copy) => writeFileSync(join(copy, "formal-verify/SKILL.md"), "refute.py") });
  assert.match(drift.stderr, /installed.*SKILL\.md/);
  repo.write("skills/formal-verify/.npmignore", "extra.py\n");
  repo.write(skill + "extra.py", "");
  repo.commit();
  const omitted = repo.rehearse({ customize: (pack) => {
    pack.files = pack.files.filter((file) => file.path !== skill + "extra.py");
  } });
  assert.match(omitted.stderr, /npm.*extra\.py/);
  const unpackaged = repo.rehearse({ customize: (pack) => {
    pack.files.push({ path: skill + "untracked.py", mode: 0o644 });
  } });
  assert.match(unpackaged.stderr, /npm.*untracked\.py/);
});

test("a copied skill must preserve executable bits and cannot alias the source", () => {
  const repo = release();
  const relative = "formal-verify/SKILL.md";
  const wrongMode = repo.rehearse({ afterCopy: (copy) => chmodSync(join(copy, relative), 0o755) });
  assert.equal(wrongMode.status, 1, wrongMode.stderr);
  assert.match(wrongMode.stderr, /installed.*(mode|executable).*SKILL\.md/);
  const alias = repo.rehearse({ afterCopy: (copy) => {
    const path = join(copy, relative);
    rmSync(path);
    symlinkSync(join(repo.cwd, "skills", relative), path);
  } });
  assert.equal(alias.status, 1, alias.stderr);
  assert.match(alias.stderr, /installed.*(link|regular).*SKILL\.md/);
});

test("an installed hard link cannot pass as an independent copy", () => {
  const repo = release();
  const relative = "formal-verify/SKILL.md";
  const alias = repo.rehearse({ afterCopy: (copy) => {
    const path = join(copy, relative);
    rmSync(path);
    linkSync(join(repo.cwd, "skills", relative), path);
  } });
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

  const copy = repo.rehearse({ afterCopy: (installed) => chmodSync(join(installed, "formal-verify/scripts/ready.sh"), 0o645) });
  const listing = repo.rehearse({ customize: (pack) => { pack.files.find((file) => file.path === path).mode = 0o645; } });
  const archive = repo.rehearse({ customize: (pack) => { pack.archive.find((file) => file.path === path).mode = 0o645; } });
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
  const result = repo.rehearse();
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
    const result = repo.rehearse({ customize: (pack) => Object.assign(pack.archive.find((file) => file.path === path), assignment) });
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, /npm archive.*SKILL\.md/);
  }
});

test("the required installation job rehearses the release inventories", () => {
  const { steps } = loadWorkflow("ci.yml").jobs["skills-only"];
  assert.equal(steps[0].with.ref, undefined);
  assert.equal(steps[1].run, "npm ci --ignore-scripts");
  assert.equal(steps[1]["working-directory"], "tests/skills-cli");
  assert.equal(steps.at(-1).run, `bash ${rehearsalPath}`);
});

test("the approval records keep the bytes that the v0.5.1 checker verifies", () => {
  const directory = join(root, ".github/promotions");
  const digests = Object.fromEntries(readdirSync(directory).sort().map((name) => [name, sha256(readFileSync(join(directory, name)))]));
  assert.deepEqual(digests, {
    "callers.json": "761013feb26bcbdf4ea967118cd507a2c666cc7cd444ceb19c910342e92a9236",
    "comparison.json": "b6e79573e676ad924e61947364cf64f51b6063b0d8b2cbc6afb5335b3863be86",
    "lean-search.json": "acda27ef817b79a99d2f356bce78415011cf08c55e851d17c18374f8bb020802",
    "lean.json": "bbab23608f5897354bfb9214fe41ee70f761eda856cf318c8e3dd096497c99fe",
  });
});

function tagPreflight(repo, revision, main, { tag = "v0.4.34", afterCopy, customize } = {}) {
  const names = [
    "Check the tag points at a commit on main",
    "Check the tag matches the package version",
    "Rehearse release inventories",
    "Pack tarball",
  ];
  repo.git("update-ref", "refs/remotes/origin/main", main);
  repo.git("checkout", "-q", "--detach", revision);
  repo.write(".git/info/exclude", `/${checkerPath}\n/${rehearsalPath}\n/tests/skills-cli/node_modules/\n`);
  for (const path of [checkerPath, rehearsalPath]) repo.write(path, readFileSync(join(root, path)));
  const installer = "tests/skills-cli/node_modules/.bin/skills";
  repo.write(installer, "#!/bin/bash\ntest -d .agents/skills\n");
  chmodSync(join(repo.cwd, installer), 0o755);
  repo.prepareInstall(afterCopy);
  const dir = fixture();
  const output = join(dir, "github-output");
  writeFileSync(output, "");
  const env = { ...repo.env, TAG: tag, GITHUB_SHA: revision, RUNNER_TEMP: dir, GITHUB_OUTPUT: output };
  let result;
  for (const name of names) {
    // The rehearsal packs its own archive, so change only the one the release would publish.
    if (name === "Pack tarball") repo.prepareInstall(afterCopy, customize);
    const step = jobStep("publish.yml", "verify", name);
    result = spawnSync("bash", ["-euo", "pipefail", "-c", step.run], { cwd: repo.cwd, env, encoding: "utf8" });
    if (result.status !== 0) return { ...result, step: name, outputs: readFileSync(output, "utf8") };
  }
  return { ...result, outputs: readFileSync(output, "utf8") };
}

for (const method of ["merge", "squash"]) {
  test(`publish verifies the exact ${method} release after main advances`, () => {
    const repo = release();
    repo.git("switch", "-qc", "release");
    repo.version("0.4.34");
    const branch = repo.commit();
    repo.git("switch", "-q", "main");
    if (method === "merge") repo.git("merge", "--no-ff", "-qm", "Merge release", "release");
    else {
      repo.git("merge", "--squash", "release");
      repo.git("commit", "-qm", "Squash release");
    }
    const released = repo.git("rev-parse", "HEAD");
    repo.write("docs/later.md", "A later unrelated edit.\n");
    const later = repo.commit();
    const clean = tagPreflight(repo, released, later);
    assert.equal(clean.status, 0, clean.stdout + clean.stderr);
    assert.match(clean.outputs, /filename=fixture-release\.tgz\nsha256=[a-f0-9]{64}/);

    const unmerged = tagPreflight(repo, branch, later);
    assert.equal(unmerged.step, "Check the tag points at a commit on main");
    const mistagged = tagPreflight(repo, released, later, { tag: "v0.4.35" });
    assert.equal(mistagged.step, "Check the tag matches the package version");
  });
}

test("publish rejects a changed installation and a stray or damaged archive", () => {
  const repo = release();
  repo.version("0.4.34");
  const released = repo.commit();
  const drift = tagPreflight(repo, released, released, {
    afterCopy: (copy) => writeFileSync(join(copy, "extra.py"), ""),
  });
  assert.equal(drift.step, "Rehearse release inventories");
  assert.match(drift.stderr, /installed skill inventory differs.*extra\.py/);
  const stray = tagPreflight(repo, released, released, { customize: (pack) => {
    pack.archive.push({ path: "stray.py", mode: 0o644, content: "extra package file\n" });
  } });
  assert.equal(stray.step, "Pack tarball");
  assert.match(stray.stderr, /npm archive inventory differs.*stray\.py/);
  assert.doesNotMatch(stray.outputs, /filename=|sha256=/);
  const damage = ["truncated trailer", "invalid CRC", "truncated stream",
    "reserved gzip flag", "invalid header CRC", "extra gzip member", "invalid tar terminator"];
  const damaged = damage.map((mode) =>
    tagPreflight(repo, released, released, { customize: (pack) => { pack.archive_damage = mode; } }));
  assert.deepEqual(damaged.map((result) => result.step), damage.map(() => "Pack tarball"));
  for (const result of damaged) {
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, /could not verify npm archive/);
    assert.doesNotMatch(result.stderr, /Traceback/);
    assert.doesNotMatch(result.outputs, /filename=|sha256=/);
  }
});
