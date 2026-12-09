// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { command, fixture, gitEnv, removeFixtures, root } from "./helpers.mjs";

afterEach(removeFixtures);

const mirror = "https://ftpmirror.gnu.org/bash/bash-3.2.57.tar.gz";
const origin = "https://ftp.gnu.org/gnu/bash/bash-3.2.57.tar.gz";
const urls = (calls) => calls.map((call) => call.split(" ").at(-1));

const sha256 = "a".repeat(64);
const read = (path) => readFileSync(join(root, path), "utf8");
const workflows = () => readdirSync(join(root, ".github/workflows")).filter((name) => /\.ya?ml$/.test(name)).sort();

// Explicit allowlist of job-scoped write permissions. Any other write grant fails the workflow policy test.
const ALLOWED_JOB_WRITES = new Map([
  ["publish.yml:npm", new Set(["id-token"])],
  ["scorecard.yml:analysis", new Set(["security-events", "id-token"])],
]);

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
    assert.match(call, /^-fL --proto =https --tlsv1\.2 --no-progress-meter --connect-timeout 30 --max-time 60 --retry 3 /);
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
  assert.notEqual(neither.status, 0);
  assert.deepEqual(urls(neither.calls), [mirror, origin]);
  assert.equal(neither.tarballPresent, false);
  assert.equal(neither.tempPresent, false);
  const allCorrupt = fetch([], [mirror, origin], "junk");
  assert.notEqual(allCorrupt.status, 0);
  assert.equal(allCorrupt.tarballPresent, false);
  assert.equal(allCorrupt.tempPresent, false);
});

// Split a workflow's jobs: section into individual job blocks.
function jobsFromText(file, text) {
  const section = text.split(/(?:^|\n)jobs:\n/)[1];
  assert.ok(section, `${file} has no jobs section`);
  return section.split(/\n(?= {2}[a-z][\w-]*:\n)/).filter((chunk) => /^ {2}[a-z][\w-]*:\n/.test(chunk));
}

function job(id, file = "ci.yml") {
  const text = jobsFromText(file, read(join(".github/workflows", file))).find((chunk) => chunk.startsWith(`  ${id}:\n`));
  assert.ok(text, `${file} has no ${id} job`);
  return text;
}

// Extract the shell body of a named multi-line `run: |` step strictly from that step's own block.
function stepScript(file, stepName, text = read(join(".github/workflows", file))) {
  const blocks = [];
  for (const chunk of jobsFromText(file, text)) {
    const stepsPart = chunk.split(/\n {4}steps:\n/)[1];
    if (!stepsPart) continue;
    for (const block of stepsPart.split(/\n(?= {6}- )/)) {
      const trimmed = block.replace(/^ {6}- /, "");
      if (trimmed.startsWith(`name: ${stepName}\n`)) blocks.push(trimmed);
    }
  }
  assert.equal(blocks.length, 1, `${file}: expected 1 step named "${stepName}", found ${blocks.length}`);
  const runMatch = blocks[0].match(/(?:^|\n) {8}run: \|\n/);
  assert.ok(runMatch, `${file} step "${stepName}" has no multi-line run block`);
  const body = blocks[0].slice(runMatch.index + runMatch[0].length);
  const lines = [];
  for (const line of body.split("\n")) {
    if (line === "" || line.startsWith("          ")) lines.push(line.slice(10));
    else break;
  }
  return lines.join("\n");
}

function checkWorkflowPolicy(file, text) {
  const header = text.split(/\njobs:\n/)[0];
  assert.match(header, /^permissions:/m, `${file}: missing top-level permissions`);
  assert.doesNotMatch(header, /:\s*write\b/, `${file}: top-level permissions must not grant write`);
  assert.match(header, /^concurrency:\n/m, `${file}: missing concurrency group`);

  for (const chunk of jobsFromText(file, text)) {
    const id = chunk.match(/^ {2}([a-z][\w-]*):/)[1];
    assert.match(chunk, /\n {4}timeout-minutes: \d+\n/, `${file} job ${id}: missing timeout-minutes`);
    const allowed = ALLOWED_JOB_WRITES.get(`${file}:${id}`) || new Set();
    const permMatch = chunk.match(/\n {4}permissions:\n((?: {6}[^\n]*\n?)*)/);
    if (permMatch) {
      for (const [, scope] of permMatch[1].matchAll(/^ {6}([\w-]+):\s*write\b/gm)) {
        assert.ok(allowed.has(scope), `${file} job ${id}: unexpected write permission "${scope}"`);
      }
    }
  }

  for (const [, target] of text.matchAll(/^\s*-?\s*uses:\s*(.+)$/gm)) {
    assert.match(target, /^[\w./-]+@[0-9a-f]{40}\s+#\s+v\d/, `${file}: unpinned action ${target}`);
  }

  const checkouts = [...text.matchAll(/uses:\s*actions\/checkout@[0-9a-f]{40}[^\n]*\n([\s\S]*?)(?=\n {6}- |\n {2}[a-z][\w-]*:|$)/g)];
  for (const [, block] of checkouts) {
    assert.match(block, /persist-credentials:\s*false/, `${file}: actions/checkout must set persist-credentials: false`);
  }

  for (const [, image] of text.matchAll(/^\s*container:\s*(\S+)/gm)) {
    assert.match(image, /@sha256:[0-9a-f]{64}$/, `${file}: unpinned container image ${image}`);
  }

  for (const [cmd] of text.matchAll(/docker run\b(?:[^\n\\]|\\\n)+/g)) {
    const flat = cmd.replace(/\\\n\s*/g, " ");
    assert.match(flat, /@sha256:[0-9a-f]{64}\b/, `${file}: docker run image must be digest-pinned`);
    assert.match(flat, /:ro\b/, `${file}: docker run must mount repository read-only`);
    assert.match(flat, /--read-only\b/, `${file}: docker run must pass --read-only`);
    assert.match(flat, /--cap-drop ALL\b/, `${file}: docker run must drop all capabilities`);
    assert.match(flat, /--security-opt no-new-privileges\b/, `${file}: docker run must set no-new-privileges`);
  }

  for (const [cmd] of text.matchAll(/pip"?\s+install\b[^\n]*/g)) {
    assert.match(cmd, /--only-binary=:all:/, `${file}: pip install must require binary wheels`);
    assert.match(cmd, /--require-hashes\b/, `${file}: pip install must require package hashes`);
  }

  const npmCounts = { ci: 0, publish: 0 };
  for (const [cmd, sub] of text.matchAll(/\bnpm (ci|publish)\b[^\n]*/g)) {
    npmCounts[sub] += 1;
    assert.match(cmd, /--ignore-scripts\b/, `${file}: ${cmd} must pass --ignore-scripts`);
  }

  for (const [cmd] of text.matchAll(/\bcurl\b(?:[^\n\\]|\\\n)+/g)) {
    const flat = cmd.replace(/\\\n\s*/g, " ");
    assert.match(flat, /(?:^|\s)(?:-[A-Za-z]*f[A-Za-z]*|--fail)(?=\s|$)/, `${file}: curl must fail on HTTP errors`);
    assert.match(flat, /--proto '=https'/, `${file}: curl must restrict protocol to https`);
    assert.match(flat, /--tlsv1\.2\b/, `${file}: curl must enforce TLS 1.2+`);
    assert.match(flat, /--connect-timeout \d+/, `${file}: curl must set --connect-timeout`);
  }

  return npmCounts;
}

// Parse pip requirements files with backslash line continuations so multi-hash Dependabot updates are accepted.
function checkRequirementsFile(label, text) {
  const logical = text.replace(/\\\r?\n/g, " ").split(/\r?\n/)
    .map((line) => line.replace(/#.*$/, "").trim())
    .filter(Boolean);
  assert.ok(logical.length > 0, `${label} has no requirements`);
  for (const entry of logical) {
    assert.match(entry, /^[\w.-]+==[^\s]+(?:\s+--hash=sha256:[0-9a-f]{64})+$/, `${label}: requirement must be exact-pinned with one or more sha256 hashes: ${entry}`);
  }
}

test("the required Example models check passes only when both halves of models.sh have passed", () => {
  const gate = job("models");
  assert.match(gate, /\n {4}name: Example models\n/);
  assert.match(gate, /\n {4}needs: \[examples, lean-mutations\]\n/);
  // A skipped required check counts as passed, so the gate runs whatever the halves ended with.
  assert.match(gate, /\n {4}if: always\(\)\n/);
  assert.match(gate, /RESULTS: \$\{\{ needs\.examples\.result \}\} \$\{\{ needs\.lean-mutations\.result \}\}\n/);
  const script = stepScript("ci.yml", "Require both halves to pass");
  for (const [results, status] of [["success success", 0], ["success failure", 1], ["failure success", 1],
    ["success skipped", 1], ["cancelled success", 1], ["success ", 1]]) {
    const run = spawnSync("bash", ["-c", script], { encoding: "utf8", env: { ...process.env, RESULTS: results } });
    assert.equal(run.status, status, `${results}: ${run.stdout}${run.stderr}`);
  }
  assert.match(job("examples"), /run: bash tests\/models\.sh --without-lean-mutations\n/);
  assert.match(job("lean-mutations"), /run: bash tests\/lean-mutations\.sh\n/);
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

test("every GitHub Actions workflow pins actions and images, scopes permissions, hardens containers and downloads, and limits job runtimes", () => {
  const files = workflows();
  assert.ok(files.length >= 6);
  const npmTotals = { ci: 0, publish: 0 };
  for (const file of files) {
    const counts = checkWorkflowPolicy(file, read(join(".github/workflows", file)));
    npmTotals.ci += counts.ci;
    npmTotals.publish += counts.publish;
  }
  assert.ok(npmTotals.ci >= 1, "expected at least one npm ci command in workflows");
  assert.ok(npmTotals.publish >= 1, "expected at least one npm publish command in workflows");

  for (const req of readdirSync(join(root, ".github")).filter((name) => /^requirements.*\.txt$/.test(name))) {
    checkRequirementsFile(`.github/${req}`, read(join(".github", req)));
  }

  // Negative self-checks: policy checks must reject bare npm ci, unexpected job write grants, and unhashed requirements,
  // while accepting multi-line Dependabot hash expansions.
  const ciText = read(".github/workflows/ci.yml");
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "npm ci")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("contents: read", "contents: write")), /unexpected write permission/);
  checkRequirementsFile("dependabot-multi-hash", `prek==0.5.13 \\\n    --hash=sha256:${"a".repeat(64)} \\\n    --hash=sha256:${"b".repeat(64)}\n`);
  assert.throws(() => checkRequirementsFile("unhashed", "prek==0.5.13\n"), /sha256 hashes/);
  const synthetic = "jobs:\n  j:\n    steps:\n      - name: Direct\n        run: |\n          echo ok\n      - name: UsesOnly\n        uses: actions/checkout@0000000000000000000000000000000000000000\n      - name: Later\n        run: |\n          echo wrong\n";
  assert.equal(stepScript("synthetic.yml", "Direct", synthetic), "echo ok");
  assert.throws(() => stepScript("synthetic.yml", "UsesOnly", synthetic), /no multi-line run block/);
});

test("pre-commit hooks, Dependabot cooldowns, and tool version pins stay aligned across CI and scripts", () => {
  const preCommit = read(".pre-commit-config.yaml");
  for (const [, rev] of preCommit.matchAll(/^\s*rev:\s*(.+)$/gm)) {
    assert.match(rev, /^[0-9a-f]{40}\b/, `unpinned pre-commit rev: ${rev}`);
  }

  const dependabot = read(".github/dependabot.yml");
  const ecosystems = dependabot.split(/\n(?= {2}- package-ecosystem:)/).slice(1);
  assert.ok(ecosystems.length >= 4);
  for (const block of ecosystems) {
    const days = block.match(/default-days:\s*(\d+)/);
    assert.ok(days && Number(days[1]) >= 7, `Dependabot block must set cooldown default-days >= 7:\n${block}`);
  }

  const preCommitGitleaks = preCommit.match(/gitleaks\/gitleaks[\s\S]*?rev:\s*[0-9a-f]{40}\s*#\s*v(\d+\.\d+\.\d+)/);
  const workflowGitleaks = read(".github/workflows/gitleaks.yml").match(/releases\/download\/v(\d+\.\d+\.\d+)\/gitleaks_(\d+\.\d+\.\d+)_linux_x64\.tar\.gz/);
  assert.ok(preCommitGitleaks && workflowGitleaks);
  assert.equal(workflowGitleaks[1], preCommitGitleaks[1], "gitleaks.yml version drifted from .pre-commit-config.yaml");
  assert.equal(workflowGitleaks[2], preCommitGitleaks[1]);

  const ci = read(".github/workflows/ci.yml");
  const kaniScriptVersion = read("skills/formal-verify/scripts/kani.py").match(/^\s*version = "(\d+\.\d+\.\d+)"$/m);
  const kaniCiVersion = ci.match(/cargo install --locked kani-verifier --version (\d+\.\d+\.\d+)/);
  assert.ok(kaniScriptVersion && kaniCiVersion);
  assert.equal(kaniCiVersion[1], kaniScriptVersion[1], "CI Kani version drifted from kani.py");

  const everystateMin = read("skills/formal-verify/scripts/tlc.py").match(/min_version = \((\d+),\s*(\d+),\s*(\d+)\)/);
  const everystateCi = ci.match(/EVERYSTATE_VERSION:\s*v(\d+)\.(\d+)\.(\d+)/);
  assert.ok(everystateMin && everystateCi);
  const minTuple = everystateMin.slice(1).map(Number);
  const ciTuple = everystateCi.slice(1).map(Number);
  const ok = ciTuple[0] > minTuple[0]
    || (ciTuple[0] === minTuple[0] && ciTuple[1] > minTuple[1])
    || (ciTuple[0] === minTuple[0] && ciTuple[1] === minTuple[1] && ciTuple[2] >= minTuple[2]);
  assert.ok(ok, `CI everystate ${ciTuple.join(".")} is older than tlc.py min_version ${minTuple.join(".")}`);
});

test("gitleaks workflow scans only new commits when BASE_SHA is present, falls back to full history otherwise, and propagates failures", () => {
  const dir = fixture();
  const repo = join(dir, "repo");
  mkdirSync(repo);
  const git = (...args) => execFileSync("git", args, { cwd: repo, encoding: "utf8", env: gitEnv }).trim();
  git("init", "-q");
  writeFileSync(join(repo, "a.txt"), "one\n");
  git("add", "a.txt");
  git("commit", "-q", "-m", "first");
  const base = git("rev-parse", "HEAD");
  writeFileSync(join(repo, "a.txt"), "two\n");
  git("add", "a.txt");
  git("commit", "-q", "-m", "second");

  command(dir, "gitleaks", `printf '%s\\n' "$*" > "${dir}/gitleaks.log"
exit "\${STUB_EXIT:-0}"`);
  const script = stepScript("gitleaks.yml", "Scan new commits");
  const runScan = (baseSha, stubExit = 0) => {
    const result = spawnSync("bash", ["-euo", "pipefail", "-c", script], {
      cwd: repo, encoding: "utf8",
      env: { ...gitEnv, BASE_SHA: baseSha, STUB_EXIT: String(stubExit), PATH: `${join(dir, "bin")}:${gitEnv.PATH}` },
    });
    return { status: result.status, args: readFileSync(join(dir, "gitleaks.log"), "utf8").trim() };
  };

  const range = runScan(base);
  assert.equal(range.status, 0);
  assert.equal(range.args, `git --redact --no-banner --verbose --log-opts=${base}..HEAD`);

  const zero = runScan("0".repeat(40));
  assert.equal(zero.status, 0);
  assert.equal(zero.args, "git --redact --no-banner --verbose");

  const empty = runScan("");
  assert.equal(empty.status, 0);
  assert.equal(empty.args, "git --redact --no-banner --verbose");

  const leak = runScan(base, 1);
  assert.equal(leak.status, 1);
});

test("publish workflow validates that the release tag matches package.json and skips an already-published version", () => {
  const pkgVersion = JSON.parse(read("package.json")).version;
  const checkScript = stepScript("publish.yml", "Check the tag matches the package version");
  const dir = fixture();
  const outFile = join(dir, "github-output");
  writeFileSync(outFile, "");

  const matched = spawnSync("bash", ["-euo", "pipefail", "-c", checkScript], {
    cwd: root, encoding: "utf8",
    env: { ...process.env, TAG: `v${pkgVersion}`, GITHUB_OUTPUT: outFile },
  });
  assert.equal(matched.status, 0, matched.stderr);
  assert.equal(readFileSync(outFile, "utf8").trim(), `version=${pkgVersion}`);

  const mismatched = spawnSync("bash", ["-euo", "pipefail", "-c", checkScript], {
    cwd: root, encoding: "utf8",
    env: { ...process.env, TAG: "v0.0.0", GITHUB_OUTPUT: outFile },
  });
  assert.equal(mismatched.status, 1);
  assert.match(mismatched.stdout, /::error::Tag v0\.0\.0 does not match package\.json version/);

  const skipScript = stepScript("publish.yml", "Skip a version that is already published");
  command(dir, "npm", `if [ "\${STUB_PUBLISHED:-}" = "1" ]; then printf '%s\\n' "${pkgVersion}"; else exit 1; fi`);
  const runSkip = (published) => {
    writeFileSync(outFile, "");
    const result = spawnSync("bash", ["-euo", "pipefail", "-c", skipScript], {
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

  const already = runSkip(true);
  assert.equal(already.status, 0);
  assert.equal(already.output, "skip=true");
  assert.match(already.stdout, /::notice::agent-formal-verify@/);

  const fresh = runSkip(false);
  assert.equal(fresh.status, 0);
  assert.equal(fresh.output, "");
});

test("the TLC trace and matrix fuzzers pass their deterministic smoke suites", () => {
  for (const script of ["tests/fuzz_tlc_trace.py", "tests/fuzz_tlc_matrix.py"]) {
    const run = spawnSync("python3", [join(root, script), "--smoke"], { encoding: "utf8" });
    assert.equal(run.status, 0, `${script}: ${run.stdout}${run.stderr}`);
  }
});
