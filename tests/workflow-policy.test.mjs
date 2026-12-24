// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { cpSync, readdirSync, utimesSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, gitEnv, removeFixtures, root } from "./helpers.mjs";
import { read, workflows, parseYaml, shellCommands, jobStep } from "./workflow-source.mjs";

afterEach(removeFixtures);

// Explicit allowlist of job-scoped write permissions. Any other write grant fails the workflow policy test.
const ALLOWED_JOB_WRITES = new Map([
  ["publish.yml:npm", new Set(["id-token"])],
  ["scorecard.yml:analysis", new Set(["security-events", "id-token"])],
]);

function optionValues(argv, longFlag, shortFlag = null) {
  const found = [];
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === longFlag || (shortFlag && arg === shortFlag)) {
      if (i + 1 < argv.length) found.push(argv[i + 1]);
      i += 1;
    } else if (arg.startsWith(`${longFlag}=`)) {
      found.push(arg.slice(longFlag.length + 1));
    }
  }
  return found;
}

// Short flags that consume the remainder of the cluster or the next argument in curl.
const CURL_SHORT_VALUE_FLAGS = new Set(["o", "H", "X", "d", "u", "w", "A", "e", "b", "c", "F", "T", "K", "m", "r", "x", "E", "D", "z"]);

function curlHasFailFlag(argv) {
  for (let i = 1; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--") break;
    if (arg === "--fail" || arg === "--fail-with-body") return true;
    if (arg.startsWith("--") || !arg.startsWith("-") || arg.length < 2) continue;
    for (let j = 1; j < arg.length; j += 1) {
      const flag = arg[j];
      if (flag === "f") return true;
      if (CURL_SHORT_VALUE_FLAGS.has(flag)) {
        // Remaining characters are the option value, or next argv if at end of cluster.
        if (j === arg.length - 1) i += 1;
        break;
      }
    }
  }
  return false;
}

const DOCKER_VALUE_FLAGS = new Set([
  "-v", "--volume", "-w", "--workdir", "-e", "--env", "--env-file", "--network", "--tmpfs",
  "--cap-drop", "--cap-add", "--security-opt", "-u", "--user", "--name", "--entrypoint",
  "--pids-limit", "-m", "--memory", "--cpus", "--ulimit", "--platform", "--pull", "--mount",
  "-l", "--label", "-p", "--publish", "--hostname", "-h", "--restart", "--log-driver",
]);

function dockerRunImageIndex(argv, runIdx) {
  for (let i = runIdx + 1; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--") return i + 1 < argv.length ? i + 1 : -1;
    if (DOCKER_VALUE_FLAGS.has(arg)) {
      i += 1;
      continue;
    }
    if (arg.startsWith("-")) continue;
    return i;
  }
  return -1;
}

// Find the first non-option subcommand after a binary name, skipping flags (and their values).
function subcommandIndex(argv, start, valueFlags) {
  for (let i = start; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--") return -1;
    if (valueFlags.has(arg)) {
      i += 1;
      continue;
    }
    if (arg.startsWith("-")) continue;
    return i;
  }
  return -1;
}

const NPM_GLOBAL_VALUE_FLAGS = new Set(["--prefix", "-C", "--userconfig", "--cache", "--registry"]);
const PIP_GLOBAL_VALUE_FLAGS = new Set(["--cache-dir", "--proxy", "--retries", "--timeout", "--cert", "--client-cert", "--log", "--python"]);
const DOCKER_GLOBAL_VALUE_FLAGS = new Set(["-H", "--host", "-c", "--context", "--config", "-l", "--log-level"]);

function checkPermissions(context, permissions, allowedWrites) {
  if (typeof permissions === "string") {
    assert.notEqual(permissions, "write-all", `${context}: write-all permissions are forbidden`);
    assert.equal(permissions, "read-all", `${context}: unsupported permission scalar ${permissions}`);
    return;
  }
  assert.ok(permissions && typeof permissions === "object" && !Array.isArray(permissions), `${context}: invalid permissions`);
  for (const [scope, level] of Object.entries(permissions)) {
    assert.ok(["read", "write", "none"].includes(level), `${context}: invalid permission level ${scope}: ${level}`);
    if (level === "write") {
      assert.ok(allowedWrites.has(scope), `${context}: unexpected write permission "${scope}"`);
    }
  }
}

function checkPipInstall(file, jobId, args) {
  const onlyBin = optionValues(args, "--only-binary");
  assert.ok(onlyBin.length > 0 && onlyBin.every((v) => v === ":all:"), `${file} job ${jobId}: pip install must pass --only-binary=:all: without overriding it`);
  assert.equal(optionValues(args, "--no-binary").length, 0, `${file} job ${jobId}: pip install must not pass --no-binary`);
  assert.ok(args.includes("--require-hashes"), `${file} job ${jobId}: pip install must pass --require-hashes`);
}

function checkWorkflowPolicy(file, text) {
  const doc = parseYaml(text);
  assert.notEqual(doc.permissions, undefined, `${file}: missing top-level permissions`);
  checkPermissions(`${file} top-level`, doc.permissions, new Set());
  assert.ok(doc.concurrency, `${file}: missing concurrency group`);
  assert.ok(doc.jobs && typeof doc.jobs === "object", `${file}: missing jobs`);

  const npmCounts = { ci: 0, publish: 0 };

  for (const [jobId, jobDef] of Object.entries(doc.jobs)) {
    assert.ok(typeof jobDef["timeout-minutes"] === "number" && jobDef["timeout-minutes"] > 0, `${file} job ${jobId}: missing timeout-minutes`);
    if (jobDef.permissions !== undefined) {
      checkPermissions(`${file} job ${jobId}`, jobDef.permissions, ALLOWED_JOB_WRITES.get(`${file}:${jobId}`) || new Set());
    }
    if (jobDef.container !== undefined) {
      const image = typeof jobDef.container === "string" ? jobDef.container : jobDef.container?.image;
      assert.match(String(image || ""), /@sha256:[0-9a-f]{64}$/, `${file} job ${jobId}: unpinned container image ${image}`);
    }
    assert.ok(Array.isArray(jobDef.steps) && jobDef.steps.length > 0, `${file} job ${jobId}: missing steps list`);
    for (const step of jobDef.steps) {
      if (step.uses !== undefined) {
        assert.match(String(step.uses), /^[\w./-]+@[0-9a-f]{40}$/, `${file} job ${jobId}: unpinned action ${step.uses}`);
        if (String(step.uses).startsWith("actions/checkout@")) {
          assert.equal(step.with?.["persist-credentials"], false, `${file} job ${jobId}: actions/checkout must set persist-credentials: false`);
        }
      }
      if (typeof step.run !== "string") continue;
      for (const argv of shellCommands(step.run)) {
        const bin = argv[0];
        if (bin === "npm") {
          const subIdx = subcommandIndex(argv, 1, NPM_GLOBAL_VALUE_FLAGS);
          const sub = subIdx !== -1 ? argv[subIdx] : "";
          if (["ci", "clean-install", "install", "i", "publish"].includes(sub)) {
            if (sub === "ci" || sub === "clean-install") npmCounts.ci += 1;
            else if (sub === "publish") npmCounts.publish += 1;
            assert.ok(argv.includes("--ignore-scripts"), `${file} job ${jobId}: npm ${sub} must pass --ignore-scripts`);
            assert.ok(!argv.some((arg) => /^--(?:no-ignore-scripts|ignore-scripts=)/.test(arg)), `${file} job ${jobId}: conflicting ignore-scripts flag in ${argv.join(" ")}`);
          }
        } else if (/(?:^|\/)pip(?:\d+(?:\.\d+)*)?$/.test(bin)) {
          const subIdx = subcommandIndex(argv, 1, PIP_GLOBAL_VALUE_FLAGS);
          if (subIdx !== -1 && argv[subIdx] === "install") {
            checkPipInstall(file, jobId, argv.slice(subIdx + 1));
          }
        } else if (/(?:^|\/)python(?:\d+(?:\.\d+)*)?$/.test(bin)) {
          const mIdx = argv.indexOf("-m");
          if (mIdx !== -1 && argv[mIdx + 1] === "pip") {
            const subIdx = subcommandIndex(argv, mIdx + 2, PIP_GLOBAL_VALUE_FLAGS);
            if (subIdx !== -1 && argv[subIdx] === "install") {
              checkPipInstall(file, jobId, argv.slice(subIdx + 1));
            }
          }
        } else if (bin === "curl") {
          assert.ok(curlHasFailFlag(argv), `${file} job ${jobId}: curl must fail on HTTP errors`);
          assert.ok(optionValues(argv, "--proto").includes("=https"), `${file} job ${jobId}: curl must pass --proto '=https'`);
          assert.ok(argv.includes("--tlsv1.2"), `${file} job ${jobId}: curl must enforce --tlsv1.2`);
          const connectTimeouts = optionValues(argv, "--connect-timeout");
          assert.ok(connectTimeouts.some((v) => /^\d+$/.test(v) && Number(v) > 0), `${file} job ${jobId}: curl must set --connect-timeout`);
          const maxTimes = optionValues(argv, "--max-time", "-m");
          assert.ok(maxTimes.some((v) => /^\d+$/.test(v) && Number(v) > 0), `${file} job ${jobId}: curl must set --max-time`);
        } else if (bin === "docker") {
          let subIdx = subcommandIndex(argv, 1, DOCKER_GLOBAL_VALUE_FLAGS);
          if (subIdx !== -1 && argv[subIdx] === "container") {
            subIdx = subcommandIndex(argv, subIdx + 1, new Set());
          }
          if (subIdx !== -1 && argv[subIdx] === "run") {
            const imageIdx = dockerRunImageIndex(argv, subIdx);
            assert.notEqual(imageIdx, -1, `${file} job ${jobId}: docker run has no image`);
            const image = argv[imageIdx];
            const dockerArgs = argv.slice(subIdx + 1, imageIdx);
            assert.match(String(image || ""), /@sha256:[0-9a-f]{64}$/, `${file} job ${jobId}: docker run image must be digest-pinned`);
            assert.ok(!dockerArgs.includes("--privileged"), `${file} job ${jobId}: docker run must not pass --privileged`);
            assert.equal(optionValues(dockerArgs, "--cap-add").length, 0, `${file} job ${jobId}: docker run must not pass --cap-add`);
            assert.ok(dockerArgs.includes("--read-only"), `${file} job ${jobId}: docker run must pass --read-only`);
            assert.ok(optionValues(dockerArgs, "--cap-drop").includes("ALL"), `${file} job ${jobId}: docker run must pass --cap-drop ALL`);
            assert.ok(optionValues(dockerArgs, "--security-opt").some((v) => /^no-new-privileges(?::true)?$/.test(v)),
              `${file} job ${jobId}: docker run must pass --security-opt no-new-privileges`);
            const mounts = optionValues(dockerArgs, "--volume", "-v");
            assert.ok(mounts.length > 0 && mounts.every((m) => m.endsWith(":ro")), `${file} job ${jobId}: every docker run bind mount must be read-only (:ro)`);
            assert.ok(mounts.some((m) => /^\$(?:GITHUB_WORKSPACE|\{GITHUB_WORKSPACE\}):/.test(m)),
              `${file} job ${jobId}: docker run must mount $GITHUB_WORKSPACE read-only`);
            if (file === "ci.yml" && jobId === "links") {
              assert.ok(optionValues(dockerArgs, "--network").includes("none"), `${file} job ${jobId}: lychee must run with --network none`);
            }
            if (file === "security.yml" && jobId === "osv-scan") {
              const tmpfs = optionValues(dockerArgs, "--tmpfs");
              assert.ok(tmpfs.some((spec) => spec.startsWith("/tmp:") && spec.includes("noexec") && spec.includes("nosuid") && spec.includes("nodev")),
                `${file} job ${jobId}: osv-scanner /tmp tmpfs must include noexec,nosuid,nodev`);
            }
          }
        }
      }
    }
  }
  return npmCounts;
}

// Match pip._internal.req.req_file.join_lines: comment lines do NOT continue on `\`, non-comment lines join without
// added whitespace, and inline comments require leading whitespace before `#`.
function checkRequirementsFile(label, text) {
  const rawLines = text.split(/\r?\n/);
  const logical = [];
  let acc = "";
  for (const line of rawLines) {
    if (!acc && /^\s*#/.test(line)) continue;
    if (line.endsWith("\\")) {
      acc += line.slice(0, -1);
      continue;
    }
    const joined = (acc + line).replace(/(?:^|\s+)#.*$/, "").trim();
    acc = "";
    if (joined) logical.push(joined);
  }
  if (acc.trim()) logical.push(acc.replace(/(?:^|\s+)#.*$/, "").trim());
  assert.ok(logical.length > 0, `${label} has no requirements`);
  for (const entry of logical) {
    assert.match(entry, /^[\w.-]+==[A-Za-z0-9._+-]+(?:\s+--hash=sha256:[0-9a-f]{64})+$/,
      `${label}: requirement must be exact-pinned with one or more sha256 hashes: ${entry}`);
  }
}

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

  // Self-checks proving policy checks reject bypasses and accept valid hardened YAML/shell forms.
  const ciText = read(".github/workflows/ci.yml");
  const secText = read(".github/workflows/security.yml");
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "npm ci")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "npm ci --ignore-scripts=false")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "npm ci # --ignore-scripts")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "(cd . && npm ci)")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "if true; then npm install; fi")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "npm --prefix . ci")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("run: npm ci --ignore-scripts", "run: |\n          # comment \\\n          npm ci")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("run: npm ci --ignore-scripts", "run: >\n          echo hi\n\n          npm ci")), /--ignore-scripts/);
  checkWorkflowPolicy("ci.yml", ciText.replace("run: npm ci --ignore-scripts", "run: |\n          npm ci \\\n            --ignore-scripts"));

  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace('"$RUNNER_TEMP/prek/bin/pip" install --only-binary=:all: --require-hashes -r .github/requirements.txt',
    "python3 -m pip install prek")), /--only-binary=:all:/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("--only-binary=:all:", "--only-binary=:all: --no-binary=:all:")), /--no-binary/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("curl -fL ", "curl -ofoo -L ")), /fail on HTTP errors/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("permissions:\n      contents: read", "permissions: write-all")), /write-all/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("permissions:\n      contents: read", "permissions: { contents: write }")), /unexpected write permission/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("contents: read", 'contents: "write"')), /unexpected write permission/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("  check:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 10", "  UpperJob:\n    runs-on: ubuntu-24.04")), /missing timeout-minutes/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("persist-credentials: false", "# persist-credentials: false\n          fetch-depth: 1")), /persist-credentials: false/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("--network none ", "")), /--network none/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("--read-only ", "--read-only -v /tmp:/rw ")), /read-only/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("--read-only ", "--read-only --privileged ")), /--privileged/);
  assert.throws(() => checkWorkflowPolicy("security.yml", secText.replace("rw,noexec,nosuid,nodev", "rw,nosuid,nodev")), /noexec,nosuid,nodev/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("run: npm ci --ignore-scripts", "run: ver=$(curl http://evil.example)")), /fail on HTTP errors/);

  // Indentless sequences, anchors, and valid YAML 1.2 forms.
  const indentlessBad = `---
name: Sample
permissions: {}
concurrency:
  group: sample
jobs:
  Check:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
    - uses: actions/checkout@v4
...
`;
  assert.throws(() => checkWorkflowPolicy("sample.yaml", indentlessBad), /unpinned action/);
  assert.throws(() => checkWorkflowPolicy("sample.yaml", indentlessBad.replace("steps:", "steps: &s")), /anchor/);

  const validQuotedAndObj = `---
name: Sample
permissions: {}
concurrency:
  group: sample
jobs:
  Check:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    container:
      image: node:24@sha256:${"a".repeat(64)}
    steps:
    - name: Container's checkout # trailing comment
      uses: "actions/checkout@${"b".repeat(40)}"
      with:
        persist-credentials: false
    -  name: Strip
       run: |2-
         curl -fsSL4 --proto '=https' --tlsv1.2 --connect-timeout 10 --max-time 30 https://example.com
         docker container run --rm --pids-limit 64 --read-only --cap-drop ALL --security-opt no-new-privileges:true -v "\${GITHUB_WORKSPACE}:/src:ro" ghcr.io/example/tool@sha256:${"c".repeat(64)} --flag
...
`;
  checkWorkflowPolicy("sample.yaml", validQuotedAndObj);
  const parsedSample = parseYaml(validQuotedAndObj);
  assert.equal(jobStep("sample.yaml", "Check", "Container's checkout", parsedSample).with["persist-credentials"], false);
  assert.match(jobStep("sample.yaml", "Check", "Strip", parsedSample).run, /^curl -fsSL4/);

  checkRequirementsFile("dependabot-multi-hash", `prek==0.5.13 \\\n    --hash=sha256:${"a".repeat(64)} \\\n    --hash=sha256:${"b".repeat(64)}\n`);
  assert.throws(() => checkRequirementsFile("unhashed", "prek==0.5.13\n"), /sha256 hashes/);
  assert.throws(() => checkRequirementsFile("wildcard", `prek==0.5.* --hash=sha256:${"a".repeat(64)}\n`), /exact-pinned/);
  assert.throws(() => checkRequirementsFile("bad-continuation", `prek==0.5.13\\\n--hash=sha256:${"a".repeat(64)}\n`), /exact-pinned/);
  assert.throws(() => checkRequirementsFile("comment-continuation", `# comment \\\n--extra-index-url https://evil.example/simple\nprek==0.5.13 --hash=sha256:${"a".repeat(64)}\n`), /exact-pinned/);
  assert.throws(() => checkRequirementsFile("inline-junk", `prek==0.5.13 --hash=sha256:${"a".repeat(64)}#junk\n`), /exact-pinned/);
});

test("the commit hook refuses files and symlinks that gitleaks skips", () => {
  const hook = parseYaml(read(".pre-commit-config.yaml")).repos.flatMap((entry) => entry.hooks)
    .find(({ id }) => id === "names-gitleaks-skips");
  assert.equal(hook.language, "fail");
  // Without types, a hook leaves symlinks out.
  assert.deepEqual(hook.types, []);
  const refused = ["odd\\", "a folder/odd\\\\", "in\nside\\", "in\\side", "odd\\\n", "folder\\/a.txt", "a.txt"]
    .filter((name) => new RegExp(hook.files).test(name));
  assert.deepEqual(refused, ["odd\\", "a folder/odd\\\\", "in\nside\\"]);
});

test("the commit hook shows gitleaks the text of staged files that git diff hides", () => {
  const { env } = parseYaml(read(".pre-commit-config.yaml")).repos.flatMap((entry) => entry.hooks)
    .find(({ id }) => id === "gitleaks");
  const dir = fixture();
  const git = (args, extra) => execFileSync("git", args, { cwd: dir, encoding: "utf8", env: { ...gitEnv, ...extra }, stdio: "pipe" });
  git(["init"]);
  // gitleaks skips some names, such as *.svg, so it may never have read the text under the old name.
  writeFileSync(join(dir, "image.svg"), "text of renamed.env\n");
  git(["add", "."]);
  git(["commit", "-m", "image"]);
  git(["mv", "image.svg", "renamed.env"]);
  cpSync(join(root, ".github/gitleaks.gitattributes"), join(dir, ".github/gitleaks.gitattributes"));
  writeFileSync(join(dir, "binary.env"), "\0\ntext of binary.env\n");
  writeFileSync(join(dir, "marked.env"), "text of marked.env\n");
  writeFileSync(join(dir, "wide.env"), Buffer.from("text of wide.env\n", "utf16le"));
  // Git reads the working file in place of the staged text only when the file is older than the index.
  utimesSync(join(dir, "wide.env"), 1, 1);
  writeFileSync(join(dir, ".gitattributes"), "marked.env -diff\nwide.env working-tree-encoding=UTF-16LE\n");
  git(["add", "."]);
  // gitleaks git --pre-commit --staged runs this command.
  const shown = git(["diff", "-U0", "--no-ext-diff", "--staged", "."], env);
  const hidden = ["binary.env", "marked.env", "renamed.env", "wide.env"].filter((name) => !shown.includes(`\n+text of ${name}\n`));
  // Git before 2.41 has no GIT_ATTR_SOURCE, so there .gitattributes can still hide a file.
  const sourced = spawnSync("git", ["--attr-source=HEAD", "version"], { env: gitEnv }).status === 0;
  assert.deepEqual(hidden, sourced ? [] : ["marked.env"]);
});

test("pre-commit hooks, Dependabot cooldowns, and tool version pins stay aligned across CI and scripts", () => {
  const preCommitText = read(".pre-commit-config.yaml");
  const preCommit = parseYaml(preCommitText);
  assert.ok(Array.isArray(preCommit.repos) && preCommit.repos.length > 0);
  for (const entry of preCommit.repos) {
    if (entry.repo === "local" || entry.repo === "meta") continue;
    assert.match(String(entry.rev || ""), /^[0-9a-f]{40}$/, `unpinned pre-commit rev for ${entry.repo}: ${entry.rev}`);
  }

  const dependabot = parseYaml(read(".github/dependabot.yml"));
  assert.ok(Array.isArray(dependabot.updates) && dependabot.updates.length >= 4);
  for (const entry of dependabot.updates) {
    const days = entry.cooldown?.["default-days"];
    assert.ok(typeof days === "number" && days >= 7, `Dependabot ${entry["package-ecosystem"]} must set cooldown default-days >= 7`);
  }

  const preCommitGitleaks = preCommitText.match(/gitleaks\/gitleaks[\s\S]*?rev:\s*[0-9a-f]{40}\s*#\s*(?:frozen:\s*)?v(\d+\.\d+\.\d+)/);
  const workflowGitleaks = read(".github/workflows/gitleaks.yml").match(/releases\/download\/v(\d+\.\d+\.\d+)\/gitleaks_(\d+\.\d+\.\d+)_linux_x64\.tar\.gz/);
  assert.ok(preCommitGitleaks && workflowGitleaks);
  assert.equal(workflowGitleaks[1], preCommitGitleaks[1], "gitleaks.yml version drifted from .pre-commit-config.yaml");
  assert.equal(workflowGitleaks[2], preCommitGitleaks[1]);

  const ci = read(".github/workflows/ci.yml");
  const kaniScriptVersion = read("skills/formal-verify/scripts/kani.py").match(/^\s*version = "(\d+\.\d+\.\d+)"$/m);
  const kaniCiVersion = ci.match(/cargo install --locked kani-verifier --version (\d+\.\d+\.\d+)/);
  assert.ok(kaniScriptVersion && kaniCiVersion);
  assert.equal(kaniCiVersion[1], kaniScriptVersion[1], "CI Kani version drifted from kani.py");

  const everystateMin = read("skills/formal-verify/scripts/tlc_engines.py").match(/min_version = \((\d+),\s*(\d+),\s*(\d+)\)/);
  const everystateCi = ci.match(/EVERYSTATE_VERSION:\s*v(\d+)\.(\d+)\.(\d+)/);
  assert.ok(everystateMin && everystateCi);
  const minTuple = everystateMin.slice(1).map(Number);
  const ciTuple = everystateCi.slice(1).map(Number);
  const ok = ciTuple[0] > minTuple[0]
    || (ciTuple[0] === minTuple[0] && ciTuple[1] > minTuple[1])
    || (ciTuple[0] === minTuple[0] && ciTuple[1] === minTuple[1] && ciTuple[2] >= minTuple[2]);
  assert.ok(ok, `CI everystate ${ciTuple.join(".")} is older than tlc_engines.py min_version ${minTuple.join(".")}`);
});
