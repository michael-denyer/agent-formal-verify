// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { command, fixture, gitEnv, removeFixtures, root } from "./helpers.mjs";
import { read, shellCommands, loadWorkflow, jobStep } from "./workflow-source.mjs";

afterEach(removeFixtures);

test("CI's examples job resolves the pinned TLC version and cache path before downloading", () => {
  const dir = fixture();
  const cache = join(dir, "cache with spaces");
  const step = jobStep("ci.yml", "examples", "Fetch the pinned TLC release");
  // Stop at the download boundary and inspect each original argument.
  command(dir, "curl", 'printf "%s\\n" "$@"\nexit 42');
  const result = spawnSync("bash", ["-eo", "pipefail", "-c", step.run], {
    cwd: root, encoding: "utf8",
    env: { ...process.env, PATH: join(dir, "bin") + ":" + process.env.PATH, TLC_CACHE: cache },
  });
  assert.equal(result.status, 42, result.stderr);
  const args = result.stdout.trimEnd().split("\n");
  const url = /^https:\/\/github\.com\/tlaplus\/tlaplus\/releases\/download\/(v\d+\.\d+\.\d+)\/tla2tools\.jar$/.exec(args.at(-1));
  assert.ok(url, result.stdout);
  assert.ok(args.includes("-o"));
  assert.equal(args[args.indexOf("-o") + 1], join(cache, "tla2tools-" + url[1] + ".jar"));
});

const mirror = "https://ftpmirror.gnu.org/bash/bash-3.2.57.tar.gz";
const origin = "https://ftp.gnu.org/gnu/bash/bash-3.2.57.tar.gz";
const urls = (calls) => calls.map((call) => call.split(" ").at(-1));

const sha256 = "a".repeat(64);

// Run the download with a curl that times out for each unreachable URL and serves other bytes for each junk URL,
// and a sha256sum that accepts only the bytes curl serves for the other URLs. A cached string is the tarball the cache restored.
function fetch(unreachable, junk = [], cached) {
  const dir = fixture();
  const cache = join(dir, "cache");
  if (cached !== undefined) {
    mkdirSync(cache);
    writeFileSync(join(cache, "bash-3.2.57.tar.gz"), cached);
  }
  command(dir, "curl", `printf '%s\\n' "$*" >> "${dir}/curl.log"
prev=
for arg; do [ "$prev" = -o ] && out=$arg; prev=$arg; done
case " ${unreachable.join(" ")} " in *" $arg "*) exit 28;; esac
case " ${junk.join(" ")} " in *" $arg "*) printf junk > "$out"; exit 0;; esac
printf tarball > "$out"`);
  command(dir, "sha256sum", `read -r line
printf '%s\\n' "$line" >> "${dir}/sha256sum.log"
[ "$(cat "\${line##* }")" = tarball ]`);
  const result = spawnSync("bash", [join(root, ".github/fetch-bash.sh")], {
    cwd: dir, encoding: "utf8",
    env: { ...process.env, BASH_TARBALL_DIR: cache, BASH_TARBALL_SHA256: sha256, PATH: `${join(dir, "bin")}:${process.env.PATH}` },
  });
  const log = (name) => {
    try {
      return readFileSync(join(dir, name), "utf8").split("\n").filter(Boolean);
    } catch {
      return [];
    }
  };
  return {
    status: result.status,
    stderr: result.stderr,
    calls: log("curl.log"),
    checked: log("sha256sum.log"),
    tarballPresent: existsSync(join(cache, "bash-3.2.57.tar.gz")),
    tempPresent: existsSync(join(cache, "bash-3.2.57.tar.gz.tmp")),
  };
}

test("the Bash 3.2 job falls back to ftp.gnu.org over HTTPS when ftpmirror.gnu.org is unreachable or serves other bytes, and leaves no corrupt file behind", () => {
  const checksum = /^[0-9a-f]{64} {2}bash-3\.2\.57\.tar\.gz(?:\.tmp)?$/;
  const fallback = fetch([mirror]);
  assert.equal(fallback.status, 0, fallback.stderr);
  assert.deepEqual(urls(fallback.calls), [mirror, origin]);
  for (const call of fallback.calls) {
    assert.match(call, /^-fL --proto =https --tlsv1\.2 --no-progress-meter --connect-timeout 30 --max-time 45 --retry 2 --retry-max-time 90 /);
  }
  assert.match(fallback.checked[0], checksum);
  assert.equal(fallback.tarballPresent, true);
  assert.equal(fallback.tempPresent, false);
  const corrupt = fetch([], [mirror]);
  assert.equal(corrupt.status, 0, corrupt.stderr);
  assert.deepEqual(urls(corrupt.calls), [mirror, origin]);
  assert.equal(corrupt.checked.length, 2);
  assert.equal(corrupt.tarballPresent, true);
  assert.equal(corrupt.tempPresent, false);
  const direct = fetch([]);
  assert.equal(direct.status, 0, direct.stderr);
  assert.deepEqual(urls(direct.calls), [mirror]);
  assert.match(direct.checked[0], checksum);
  const neither = fetch([mirror, origin]);
  assert.equal(neither.status, 28);
  assert.deepEqual(urls(neither.calls), [mirror, origin]);
  assert.equal(neither.tarballPresent, false);
  assert.equal(neither.tempPresent, false);
  const allCorrupt = fetch([], [mirror, origin], "junk");
  assert.equal(allCorrupt.status, 1);
  assert.equal(allCorrupt.tarballPresent, false);
  assert.equal(allCorrupt.tempPresent, false);
});

test("the check job fails when the tests leave Python caches in the source folders", () => {
  const step = jobStep("ci.yml", "check", "Check that the tests left no Python caches in the source folders");
  const dir = fixture();
  const caches = join(dir, "evals/lib/__pycache__");
  mkdirSync(join(dir, "skills"));
  mkdirSync(join(dir, "evals/lib"), { recursive: true });
  const check = () => spawnSync("bash", ["-e", "-c", step.run], { cwd: dir, encoding: "utf8" });
  assert.deepEqual([check().status, check().stdout], [0, ""]);
  mkdirSync(caches);
  writeFileSync(join(caches, "grade.cpython-315.pyc"), "");
  const failed = check();
  assert.equal(failed.status, 1);
  assert.match(failed.stdout, /grade\.cpython-315\.pyc[^]*Start Python with -B/);
});

test("the required Example models check passes only when all model suites have passed", () => {
  const ci = loadWorkflow("ci.yml");
  const gateJob = ci.jobs.models;
  assert.equal(gateJob.name, "Example models");
  assert.deepEqual(gateJob.needs, ["examples", "lean-mutations", "lean-search", "lean-search-eval"]);
  // A skipped required check counts as passed, so the gate always runs.
  assert.equal(gateJob.if, "always()");
  assert.equal(gateJob.permissions, undefined);
  assert.ok(!gateJob["continue-on-error"]);
  const gateStep = jobStep("ci.yml", "models", "Require every model suite to pass", ci);
  assert.equal(gateStep.env?.RESULTS,
    "${{ needs.examples.result }} ${{ needs.lean-mutations.result }} ${{ needs.lean-search.result }} ${{ needs.lean-search-eval.result }}");
  assert.equal(gateStep.if, undefined);
  assert.ok(!gateStep["continue-on-error"]);
  const successful = ["success", "success", "success", "success"];
  const failures = successful.flatMap((_, index) => ["failure", "skipped", "cancelled", ""].map((result) =>
    successful.map((status, job) => job === index ? result : status).join(" ")));
  for (const [results, status] of [[successful.join(" "), 0], ...failures.map((result) => [result, 1])]) {
    const run = spawnSync("bash", ["-eo", "pipefail", "-c", gateStep.run], { encoding: "utf8", env: { ...process.env, RESULTS: results } });
    assert.equal(run.status, status, `${results}: ${run.stdout}${run.stderr}`);
  }
  assert.ok(ci.jobs.examples.steps.some((step) => step.run === "bash tests/models.sh --without-lean-mutations"));
  assert.ok(ci.jobs["lean-mutations"].steps.some((step) => step.run === "bash tests/lean-mutations.sh"));
  const searchStep = jobStep("ci.yml", "lean-search", "Check finite search certificates and oldest pin diagnostics", ci);
  assert.deepEqual(searchStep.run.trim().split("\n"), [
    "bash tests/lean-search.sh", "bash tests/lean-search.sh leanprover/lean4:v4.20.0",
  ]);
  const evalStep = jobStep("ci.yml", "lean-search-eval", "Check the installed pair and independent replays", ci);
  assert.equal(evalStep.run, "python3 -I tests/lean-search-pair.py");
  assert.equal(evalStep.if, undefined);
  assert.ok(!evalStep["continue-on-error"]);
});

test("AGENTS.md and CONTRIBUTING.md name the jobs the Example models check needs and count them", () => {
  const { jobs } = loadWorkflow("ci.yml");
  const needs = jobs.models.needs;
  const counts = ["one", "two", "three", "four", "five", "six", "seven", "eight"];
  // The guides name jobs as the checks list shows them, because the directory scanner reads one of the job IDs in documentation.
  const expected = needs.map((id) => jobs[id].name).sort();
  for (const file of ["AGENTS.md", "CONTRIBUTING.md"]) {
    const text = read(file);
    const parallel = /\bCI runs\b[^.]*? in parallel/.exec(text);
    assert.ok(parallel, `${file} does not say which jobs CI runs in parallel`);
    const named = [...parallel[0].matchAll(/`([^`]+)`/g)].map((match) => match[1]);
    assert.deepEqual(named.sort(), expected, `${file} lists other jobs than the models job needs`);
    assert.equal(/requires all (\w+)\b/.exec(text)?.[1], counts[needs.length - 1],
      `${file} counts the required jobs wrongly`);
  }
  // Both guides say models.sh leaves out the fourth job's check.
  assert.ok(!read("tests/models.sh").includes("lean-search-pair"), "models.sh now runs the fixtures; update the guides");
});

test("models.sh rejects an argument other than --without-lean-mutations before it runs a check", () => {
  const usage = spawnSync("bash", [join(root, "tests/models.sh"), "--without-lean-mutation"], { encoding: "utf8" });
  assert.equal(usage.status, 2);
  assert.match(usage.stderr, /^Usage: models\.sh \[--without-lean-mutations\]$/m);
});

test("the Bash 3.2 job uses a checked tarball the cache restored without reaching gnu.org, and downloads one when the cached bytes differ", () => {
  const restored = fetch([mirror, origin], [], "tarball");
  assert.equal(restored.status, 0, restored.stderr);
  assert.deepEqual(restored.calls, []);
  assert.deepEqual(restored.checked, [`${sha256}  bash-3.2.57.tar.gz`]);
  const stale = fetch([], [], "junk");
  assert.equal(stale.status, 0, stale.stderr);
  assert.deepEqual(urls(stale.calls), [mirror]);
  assert.equal(stale.checked.length, 2);
});

// The workflow commands that GitHub's runner acts on. It ends a line at \n, \r or \r\n, and reads ::name:: at the start of a
// line or ##[name] anywhere in it, except between stop-commands and its token.
const workflowCommands = (output) => {
  const commands = [];
  let resumeToken;
  for (const line of output.split(/\r\n|\r|\n/)) {
    const [, name, data] = /^\s*::(\S+?)(?: .*?)?::(.*)$/.exec(line) ?? /##\[([^\s\]]+)[^\]]*\](.*)$/.exec(line) ?? [];
    if (resumeToken) {
      if (name === resumeToken) resumeToken = undefined;
    } else if (name === "stop-commands") resumeToken = data;
    else if (name) commands.push([name, data]);
  }
  return commands;
};

test("gitleaks workflow scans only new commits when BASE_SHA is present, falls back to full history otherwise, and propagates failures", () => {
  const dir = fixture();
  const repo = join(dir, "repo");
  mkdirSync(repo);
  const git = (...args) => execFileSync("git", args, { cwd: repo, encoding: "utf8", env: gitEnv, stdio: "pipe" }).trim();
  git("init", "-q");
  writeFileSync(join(repo, "a.txt"), "one\n");
  git("add", "a.txt");
  git("commit", "-q", "-m", "first");
  const base = git("rev-parse", "HEAD");
  writeFileSync(join(repo, "a.txt"), "two\n");
  git("add", "a.txt");
  git("commit", "-q", "-m", "second");

  const logFile = join(dir, "gitleaks.log");
  // Like gitleaks, the stub prints text from the commits.
  command(dir, "gitleaks", `printf '%s\\n' "$*" > "${logFile}"
[ ! -e .gitleaksignore ] || echo "and reads .gitleaksignore" >> "${logFile}"
printf '##[error]text\\r::error::text\\n' >&2
exit "\${STUB_EXIT:-0}"`);
  command(dir, "git", `PATH="\${PATH#*:}"
if [ "$1" = log ] && [ -n "\${STUB_GIT_LOG_EXIT:-}" ]; then
  printf '%s' "$STUB_GIT_LOG_STDERR" >&2
  exit "$STUB_GIT_LOG_EXIT"
fi
case "$*" in "log "*" --name-status "*) [ -z "\${STUB_GIT_NAMES_EXIT:-}" ] || exit "$STUB_GIT_NAMES_EXIT" ;; esac
exec git "$@"`);
  const scanStep = jobStep("gitleaks.yml", "gitleaks", "Scan new commits");
  assert.equal(scanStep.if, undefined);
  assert.ok(!scanStep["continue-on-error"]);
  const runScan = (baseSha, stubExit = 0, gitLog = {}) => {
    rmSync(logFile, { force: true });
    const result = spawnSync("bash", ["-euo", "pipefail", "-c", scanStep.run], {
      cwd: repo, encoding: "utf8",
      env: {
        ...gitEnv, BASE_SHA: baseSha, RUNNER_TEMP: dir, STUB_EXIT: String(stubExit), PATH: `${join(dir, "bin")}:${gitEnv.PATH}`,
        STUB_GIT_LOG_EXIT: String(gitLog.exit ?? ""), STUB_GIT_LOG_STDERR: gitLog.stderr ?? "",
        STUB_GIT_NAMES_EXIT: String(gitLog.namesExit ?? ""),
      },
    });
    const args = existsSync(logFile) ? readFileSync(logFile, "utf8").trim() : undefined;
    assert.equal(result.stderr, "", "the runner can read stderr before the command that pauses the others");
    return { status: result.status, args, output: result.stdout, commands: workflowCommands(result.stdout) };
  };

  const options = `git --config=${join(dir, "gitleaks.toml")} --ignore-gitleaks-allow --redact --no-banner --verbose`;
  const range = runScan(base);
  assert.equal(range.status, 0);
  assert.equal(range.args, `${options} --log-opts=--text --no-renames --diff-merges=first-parent ${base}..HEAD`);

  const zero = runScan("0".repeat(40));
  assert.equal(zero.status, 0);
  assert.equal(zero.args, `${options} --log-opts=--text --no-renames --diff-merges=first-parent --full-history --all`);

  const empty = runScan("");
  assert.equal(empty.status, 0);
  assert.equal(empty.args, `${options} --log-opts=--text --no-renames --diff-merges=first-parent --full-history --all`);

  const leak = runScan(base, 1);
  assert.equal(leak.status, 1);
  assert.equal(leak.args, range.args);
  for (const scan of [range, zero, empty, leak]) {
    assert.match(scan.output, /##\[error\]text\r::error::text/);
    assert.deepEqual(scan.commands, []);
  }

  // gitleaks keeps scanning after these warnings, so they must not fail the job unless git log itself fails.
  const stderr = `warning: exhaustive rename detection was skipped due to too many files.
warning: inexact rename detection was skipped due to too many files.
warning: you may want to set your diff.renameLimit variable to at least 9000 and retry the command.
Auto packing the repository in background for optimum performance.
See "git help gc" for manual housekeeping.
`;
  const tolerated = runScan(base, 0, { exit: 0, stderr });
  assert.equal(tolerated.status, 0, tolerated.output);
  assert.equal(tolerated.args, range.args);
  for (const failed of [runScan(base, 0, { exit: 3 }), runScan(base, 0, { exit: 3, stderr })]) {
    assert.equal(failed.status, 1);
    assert.equal(failed.args, undefined, "gitleaks ran after git log failed");
    assert.deepEqual(failed.commands, [["error", "git log exited 3 or wrote stderr that stops gitleaks scanning"]]);
  }
  const unnamed = runScan(base, 0, { namesExit: 3 });
  assert.equal(unnamed.status, 1);
  assert.equal(unnamed.args, undefined, "gitleaks ran without a check of the file names");
  assert.deepEqual(unnamed.commands, [["error", "git log could not list the names of the changed files"]]);

  // The options leave out a commit's own .gitleaks.toml and gitleaks:allow comments, and the step removes its ignore file.
  assert.equal(readFileSync(join(dir, "gitleaks.toml"), "utf8"), "[extend]\nuseDefault = true\n");
  writeFileSync(join(repo, ".gitleaksignore"), "fingerprint\n");
  assert.equal(runScan(base).args, range.args);

  // gitleaks reports no leaks in a file whose name ends in a backslash.
  const scanChange = (change) => {
    const parent = git("rev-parse", "HEAD");
    change();
    git("add", "-A");
    git("commit", "-m", "change");
    return runScan(parent);
  };
  const [odd, inside] = [join(repo, "odd\\"), join(repo, "in\\\nside")];
  const added = scanChange(() => writeFileSync(odd, "odd\n"));
  const edited = scanChange(() => writeFileSync(odd, "edited\n"));
  assert.equal(scanChange(() => renameSync(odd, inside)).status, 0, "the file cannot be renamed to an ordinary name");
  const renamed = scanChange(() => renameSync(inside, odd));
  const retyped = scanChange(() => {
    rmSync(odd);
    symlinkSync("elsewhere", odd);
  });
  for (const unscanned of [added, edited, renamed, retyped]) {
    assert.equal(unscanned.status, 1);
    assert.equal(unscanned.args, undefined, "gitleaks ran on a file that it skips");
    assert.deepEqual(unscanned.commands, [["error",
      "gitleaks cannot scan a file whose name ends in a backslash"]]);
  }
  assert.equal(scanChange(() => writeFileSync(inside, "a backslash elsewhere in the name\n")).status, 0);
  assert.equal(scanChange(() => rmSync(odd)).status, 0, "the file cannot be removed");

  // gitleaks skips some names, such as *.svg, so it may never have read the content under the old name.
  const [image, settings] = [join(repo, "image.svg"), join(repo, "config.env")];
  scanChange(() => writeFileSync(image, "content to scan\n"));
  const moved = scanChange(() => renameSync(image, settings));
  const shown = git("log", "-p", "-U0", ...moved.args.split("--log-opts=")[1].split(" "));
  assert.match(shown, /^\+content to scan$/m, "gitleaks sees only the edits to a renamed file");

  // gitleaks reports no leaks when its own git log prints errors like these. Their text comes from the commit, so it must
  // not reach the log as a workflow command.
  const hidden = join(repo, "x\r::error::text");
  mkdirSync(hidden);
  writeFileSync(join(hidden, "b.txt"), "b\n");
  writeFileSync(join(hidden, ".gitattributes"), "* -\n");
  writeFileSync(join(repo, ".gitattributes"), "* ##[error]text\n");
  git("add", ".");
  git("commit", "-q", "-m", "third");
  for (const unread of [runScan(base), runScan("")]) {
    assert.equal(unread.status, 1);
    assert.equal(unread.args, undefined, "gitleaks ran on commits that git log cannot print cleanly");
    assert.match(unread.output, /^##\[error\]text is not a valid attribute name/m);
    assert.match(unread.output, /\r::error::text/);
    assert.deepEqual(unread.commands, [["error", "git log exited 0 or wrote stderr that stops gitleaks scanning"]]);
  }
});

test("publish workflow validates main ancestry, tag version, skips published versions, and verifies tarball SHA-256 before publishing", () => {
  const pkgVersion = JSON.parse(read("package.json")).version;
  const pubDoc = loadWorkflow("publish.yml");
  const checkoutStep = pubDoc.jobs.verify.steps.find((step) => String(step.uses || "").startsWith("actions/checkout@"));
  assert.equal(checkoutStep?.with?.["fetch-depth"], 0);
  const ancestryStep = jobStep("publish.yml", "verify", "Check the tag points at a commit on main", pubDoc);
  const checkStep = jobStep("publish.yml", "verify", "Check the tag matches the package version", pubDoc);
  const skipStep = jobStep("publish.yml", "verify", "Skip a version that is already published", pubDoc);
  const packStep = jobStep("publish.yml", "verify", "Pack tarball", pubDoc);
  const uploadStep = jobStep("publish.yml", "verify", "Upload verified tarball", pubDoc);
  const npmSkipStep = jobStep("publish.yml", "npm", "Skip if version was already published", pubDoc);
  const downloadStep = jobStep("publish.yml", "npm", "Download verified tarball", pubDoc);
  const publishStep = jobStep("publish.yml", "npm", "Publish with provenance", pubDoc);
  assert.equal(checkStep.id, "version");
  assert.equal(skipStep.id, "published");
  assert.equal(skipStep.env?.VERSION, "${{ steps.version.outputs.version }}");
  assert.equal(pubDoc.jobs.verify.outputs?.version, "${{ steps.version.outputs.version }}");
  assert.equal(packStep.id, "pack");
  assert.equal(packStep.if, "steps.published.outputs.skip != 'true'");
  assert.equal(uploadStep.with?.["retention-days"], 30);
  assert.equal(pubDoc.jobs.npm.needs, "verify");
  assert.equal(pubDoc.jobs.npm.if, "needs.verify.outputs.skip != 'true'");
  assert.equal(npmSkipStep.id, "published");
  assert.equal(npmSkipStep.env?.VERSION, "${{ needs.verify.outputs.version }}");
  assert.equal(downloadStep.if, "steps.published.outputs.skip != 'true'");
  assert.equal(publishStep.if, "steps.published.outputs.skip != 'true'");
  assert.equal(publishStep.env?.TARBALL_NAME, "${{ needs.verify.outputs.tarball }}");
  assert.equal(publishStep.env?.TARBALL_SHA256, "${{ needs.verify.outputs.sha256 }}");
  assert.ok(!publishStep["continue-on-error"]);

  const dir = fixture();
  const repo = join(dir, "repo");
  mkdirSync(repo);
  const git = (...args) => execFileSync("git", args, { cwd: repo, encoding: "utf8", env: gitEnv }).trim();
  git("init", "-q", "-b", "main");
  writeFileSync(join(repo, "a.txt"), "main\n");
  git("add", "a.txt");
  git("commit", "-q", "-m", "main commit");
  const mainSha = git("rev-parse", "HEAD");
  git("update-ref", "refs/remotes/origin/main", mainSha);
  git("checkout", "-q", "-b", "side");
  writeFileSync(join(repo, "b.txt"), "side\n");
  git("add", "b.txt");
  git("commit", "-q", "-m", "side commit");
  const sideSha = git("rev-parse", "HEAD");
  // A tag named origin/main shadows the remote-tracking branch if looked up ambiguously.
  git("tag", "origin/main", sideSha);

  git("checkout", "-q", "--detach", mainSha);
  const onMain = spawnSync("bash", ["-euo", "pipefail", "-c", ancestryStep.run], {
    cwd: repo, encoding: "utf8",
    env: { ...gitEnv, GITHUB_SHA: mainSha },
  });
  assert.equal(onMain.status, 0, onMain.stderr);

  git("checkout", "-q", "--detach", sideSha);
  const offMain = spawnSync("bash", ["-euo", "pipefail", "-c", ancestryStep.run], {
    cwd: repo, encoding: "utf8",
    env: { ...gitEnv, GITHUB_SHA: sideSha },
  });
  assert.equal(offMain.status, 1);
  assert.match(offMain.stdout, /::error::.*is not on main/);

  git("switch", "-q", "main");
  git("merge", "--no-ff", "-qm", "Merge side", "side");
  const merge = git("rev-parse", "HEAD");
  git("update-ref", "refs/remotes/origin/main", merge);
  assert.equal(git("merge-base", "--is-ancestor", sideSha, merge), "");
  const runAncestry = (sha) => spawnSync("bash", ["-euo", "pipefail", "-c", ancestryStep.run], {
    cwd: repo, encoding: "utf8", env: { ...gitEnv, GITHUB_SHA: sha },
  });
  assert.equal(runAncestry(merge).status, 0);
  git("checkout", "-q", "--detach", sideSha);
  const reachableSide = runAncestry(sideSha);
  assert.equal(reachableSide.status, 1, reachableSide.stderr);
  assert.match(reachableSide.stdout, /first-parent/);
  assert.match(runAncestry(merge).stdout, /checkout.*tagged commit/);

  git("update-ref", "-d", "refs/remotes/origin/main");
  const missingOriginMain = spawnSync("bash", ["-euo", "pipefail", "-c", ancestryStep.run], {
    cwd: repo, encoding: "utf8",
    env: { ...gitEnv, GITHUB_SHA: mainSha },
  });
  assert.equal(missingOriginMain.status, 1);
  assert.match(missingOriginMain.stdout, /::error::refs\/remotes\/origin\/main is missing/);

  const outFile = join(dir, "github-output");
  writeFileSync(outFile, "");

  const matched = spawnSync("bash", ["-euo", "pipefail", "-c", checkStep.run], {
    cwd: root, encoding: "utf8",
    env: { ...process.env, TAG: `v${pkgVersion}`, GITHUB_OUTPUT: outFile },
  });
  assert.equal(matched.status, 0, matched.stderr);
  assert.equal(readFileSync(outFile, "utf8").trim(), `version=${pkgVersion}`);

  const mismatched = spawnSync("bash", ["-euo", "pipefail", "-c", checkStep.run], {
    cwd: root, encoding: "utf8",
    env: { ...process.env, TAG: "v0.0.0", GITHUB_OUTPUT: outFile },
  });
  assert.equal(mismatched.status, 1);
  assert.match(mismatched.stdout, /::error::Tag v0\.0\.0 does not match package\.json version/);

  const pubLog = join(dir, "npm-publish.log");
  command(dir, "npm", `if [ "$1" = "publish" ]; then
  printf '%s\\n' "$*" > "${pubLog}"
  exit 0
fi
if [ "\${STUB_PUBLISHED:-}" = "1" ]; then printf '%s\\n' "${pkgVersion}"; else exit 1; fi`);
  const runSkip = (step, published) => {
    writeFileSync(outFile, "");
    const result = spawnSync("bash", ["-euo", "pipefail", "-c", step.run], {
      cwd: root, encoding: "utf8",
      env: {
        ...process.env,
        VERSION: pkgVersion,
        GITHUB_OUTPUT: outFile,
        STUB_PUBLISHED: published ? "1" : "0",
        PATH: `${join(dir, "bin")}:${process.env.PATH}`,
      },
    });
    return { status: result.status, output: readFileSync(outFile, "utf8").trim(), stdout: result.stdout };
  };

  for (const step of [skipStep, npmSkipStep]) {
    const already = runSkip(step, true);
    assert.equal(already.status, 0);
    assert.equal(already.output, "skip=true");
    assert.match(already.stdout, /::notice::agent-formal-verify@/);

    const fresh = runSkip(step, false);
    assert.equal(fresh.status, 0);
    assert.equal(fresh.output, "");
  }

  const distDir = join(dir, "dist");
  mkdirSync(distDir);
  const tarballName = `agent-formal-verify-${pkgVersion}.tgz`;
  const tarballPath = join(distDir, tarballName);
  writeFileSync(tarballPath, "fake tarball bytes\n");
  const goodSum = createHash("sha256").update(readFileSync(tarballPath)).digest("hex");

  const badHash = spawnSync("bash", ["-euo", "pipefail", "-c", publishStep.run], {
    cwd: dir, encoding: "utf8",
    env: {
      ...process.env,
      RUNNER_TEMP: dir,
      TARBALL_NAME: tarballName,
      TARBALL_SHA256: "0".repeat(64),
      PATH: `${join(dir, "bin")}:${process.env.PATH}`,
    },
  });
  assert.equal(badHash.status, 1, badHash.stderr);
  assert.match(badHash.stderr, /^SHA-256 mismatch: expected 0{64}, got /);
  assert.equal(existsSync(pubLog), false);

  const goodHash = spawnSync("bash", ["-euo", "pipefail", "-c", publishStep.run], {
    cwd: dir, encoding: "utf8",
    env: {
      ...process.env,
      RUNNER_TEMP: dir,
      TARBALL_NAME: tarballName,
      TARBALL_SHA256: goodSum,
      PATH: `${join(dir, "bin")}:${process.env.PATH}`,
    },
  });
  assert.equal(goodHash.status, 0, goodHash.stderr);
  assert.equal(readFileSync(pubLog, "utf8").trim(), `publish ${tarballPath} --provenance --ignore-scripts`);
});

test("the installation rehearsal and archive verification run before the job with publication credentials", () => {
  const jobs = loadWorkflow("publish.yml").jobs;
  assert.deepEqual(jobs.verify.permissions, { contents: "read" });
  assert.equal(jobs.npm.needs, "verify");
  const steps = jobs.verify.steps;
  const install = steps.findIndex((step) => step.run === "npm ci --ignore-scripts");
  const rehearsal = steps.findIndex((step) => step.name === "Rehearse release inventories");
  const pack = steps.findIndex((step) => step.id === "pack");
  const upload = steps.findIndex((step) => String(step.uses || "").startsWith("actions/upload-artifact@"));
  assert.ok(install >= 0 && install < rehearsal && rehearsal < pack && pack < upload);
  assert.equal(steps[install]["working-directory"], "tests/skills-cli");
  assert.equal(steps[rehearsal].run, "bash .github/rehearse-release-inventories.sh");
  assert.match(steps[pack].run, /check-promotion\.py --verify-archive "\$tarball"/);
});

test("security workflow runs both TLC fuzzers and both pass smoke and stubbed Atheris entrypoints", () => {
  const sec = loadWorkflow("security.yml");
  for (const [jobId, script] of [["fuzz-tlc-trace", "tests/fuzz_tlc_trace.py"], ["fuzz-tlc-matrix", "tests/fuzz_tlc_matrix.py"]]) {
    const jobDef = sec.jobs?.[jobId];
    assert.ok(jobDef, `security.yml has no ${jobId} job`);
    const invokes = jobDef.steps.flatMap((step) => (typeof step.run === "string" ? shellCommands(step.run) : []))
      .filter((argv) => argv.includes(script));
    assert.equal(invokes.length, 1, `security.yml ${jobId} must invoke ${script}`);
    assert.ok(invokes[0].some((arg) => /^-runs=\d+$/.test(arg)), `${jobId} must pass -runs=N`);
    assert.ok(invokes[0].some((arg) => /^-max_len=\d+$/.test(arg)), `${jobId} must pass -max_len=N`);

    const smoke = spawnSync("python3", [join(root, script), "--smoke"], { encoding: "utf8" });
    assert.equal(smoke.status, 0, `${script} --smoke: ${smoke.stdout}${smoke.stderr}`);
  }

  // Exercise the non-`--smoke` Atheris entrypoint locally using a minimal stub atheris module.
  const dir = fixture();
  writeFileSync(join(dir, "atheris.py"), [
    "from contextlib import nullcontext",
    "_cb = None",
    "def instrument_imports(): return nullcontext()",
    "def Setup(argv, cb):",
    "    global _cb",
    "    _cb = cb",
    "def Fuzz():",
    "    assert _cb is not None",
    '    for sample in (b"", b"\\x00\\x01\\x02", b"\\x04\\x10\\x30\\x41"):',
    "        _cb(sample)",
  ].join("\n") + "\n");
  for (const script of ["tests/fuzz_tlc_trace.py", "tests/fuzz_tlc_matrix.py"]) {
    const stubRun = spawnSync("python3", [join(root, script), "-runs=3"], {
      encoding: "utf8",
      env: { ...process.env, PYTHONPATH: dir },
    });
    assert.equal(stubRun.status, 0, `${script} (stub atheris): ${stubRun.stdout}${stubRun.stderr}`);
  }
});
