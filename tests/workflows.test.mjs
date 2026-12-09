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

// --- Minimal zero-dependency YAML parser covering GitHub Actions workflow syntax ---

function stripYamlComment(text) {
  let quote = null;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote === "'") {
      if (ch === "'" && text[i + 1] === "'") i += 1;
      else if (ch === "'") quote = null;
    } else if (quote === '"') {
      if (ch === "\\") i += 1;
      else if (ch === '"') quote = null;
    } else if (ch === "'" || ch === '"') {
      quote = ch;
    } else if (ch === "#" && (i === 0 || /\s/.test(text[i - 1]))) {
      return text.slice(0, i).trimEnd();
    }
  }
  return text.trimEnd();
}

function splitFlow(text) {
  const parts = [];
  let start = 0;
  let depth = 0;
  let quote = null;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote === "'") {
      if (ch === "'" && text[i + 1] === "'") i += 1;
      else if (ch === "'") quote = null;
    } else if (quote === '"') {
      if (ch === "\\") i += 1;
      else if (ch === '"') quote = null;
    } else if (ch === "'" || ch === '"') {
      quote = ch;
    } else if (ch === "{" || ch === "[") {
      depth += 1;
    } else if (ch === "}" || ch === "]") {
      depth -= 1;
    } else if (ch === "," && depth === 0) {
      parts.push(text.slice(start, i).trim());
      start = i + 1;
    }
  }
  const tail = text.slice(start).trim();
  if (tail) parts.push(tail);
  return parts;
}

function findMappingColon(text) {
  let quote = null;
  let depth = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote === "'") {
      if (ch === "'" && text[i + 1] === "'") i += 1;
      else if (ch === "'") quote = null;
    } else if (quote === '"') {
      if (ch === "\\") i += 1;
      else if (ch === '"') quote = null;
    } else if (ch === "'" || ch === '"') {
      quote = ch;
    } else if (ch === "{" || ch === "[") {
      depth += 1;
    } else if (ch === "}" || ch === "]") {
      depth -= 1;
    } else if (ch === ":" && depth === 0 && (i + 1 === text.length || /\s/.test(text[i + 1]))) {
      return i;
    }
  }
  return -1;
}

function parseScalar(raw) {
  const value = stripYamlComment(raw).trim();
  if (value === "" || value === "null" || value === "~") return null;
  if (value === "true") return true;
  if (value === "false") return false;
  if (/^-?\d+$/.test(value)) return Number(value);
  if (value.startsWith('"') && value.endsWith('"') && value.length >= 2) return JSON.parse(value);
  if (value.startsWith("'") && value.endsWith("'") && value.length >= 2) return value.slice(1, -1).replaceAll("''", "'");
  if (value.startsWith("[") && value.endsWith("]")) {
    const inner = value.slice(1, -1).trim();
    return inner ? splitFlow(inner).map(parseScalar) : [];
  }
  if (value.startsWith("{") && value.endsWith("}")) {
    const inner = value.slice(1, -1).trim();
    const obj = {};
    if (!inner) return obj;
    for (const pair of splitFlow(inner)) {
      const colon = findMappingColon(pair);
      assert.notEqual(colon, -1, `invalid flow mapping entry: ${pair}`);
      const prop = String(parseScalar(pair.slice(0, colon)));
      obj[prop] = parseScalar(pair.slice(colon + 1));
    }
    return obj;
  }
  return value;
}

function parseYaml(text) {
  const lines = text.replaceAll("\r\n", "\n").split("\n");
  let pos = 0;

  const peek = () => {
    while (pos < lines.length) {
      const line = lines[pos];
      if (!line.trim() || line.trimStart().startsWith("#")) pos += 1;
      else break;
    }
    if (pos >= lines.length) return null;
    const line = lines[pos];
    return { indent: line.length - line.trimStart().length, content: line.trimStart(), raw: line };
  };

  function readBlockScalar(parentIndent, header) {
    const match = header.match(/^([|>])([+-]?)(\d?)$/);
    assert.ok(match, `unsupported block scalar header: ${header}`);
    const [, style, chomp, explicit] = match;
    const rawLines = [];
    let blockIndent = explicit ? parentIndent + Number(explicit) : null;
    while (pos < lines.length) {
      const line = lines[pos];
      if (!line.trim()) {
        rawLines.push("");
        pos += 1;
        continue;
      }
      const ind = line.length - line.trimStart().length;
      if (ind <= parentIndent) break;
      if (blockIndent === null) blockIndent = ind;
      rawLines.push(line.slice(Math.min(blockIndent, line.length)));
      pos += 1;
    }
    let trailing = 0;
    while (rawLines.length > 0 && rawLines.at(-1) === "") {
      rawLines.pop();
      trailing += 1;
    }
    const joined = style === ">" ? rawLines.join(" ") : rawLines.join("\n");
    if (chomp === "-") return joined;
    if (chomp === "+") return joined + "\n".repeat(trailing + 1);
    return joined + "\n";
  }

  function parseValue(parentIndent, rest) {
    const cleaned = stripYamlComment(rest).trim();
    if (/^[|>][+-]?\d?$/.test(cleaned)) return readBlockScalar(parentIndent, cleaned);
    if (cleaned !== "") return parseScalar(cleaned);
    const next = peek();
    if (!next || next.indent <= parentIndent) return null;
    return parseNode(next.indent);
  }

  function parseSequence(indent) {
    const arr = [];
    while (true) {
      const next = peek();
      if (!next || next.indent < indent) break;
      if (next.indent !== indent || (!next.content.startsWith("- ") && next.content !== "-")) break;
      pos += 1;
      const afterDash = next.content === "-" ? "" : next.content.slice(2);
      const itemIndent = indent + 2;
      const colon = findMappingColon(afterDash);
      if (colon !== -1 && !afterDash.startsWith("{") && !afterDash.startsWith("[")) {
        const obj = {};
        const prop = String(parseScalar(afterDash.slice(0, colon)));
        obj[prop] = parseValue(itemIndent, afterDash.slice(colon + 1));
        while (true) {
          const cont = peek();
          if (!cont || cont.indent < itemIndent) break;
          if (cont.indent !== itemIndent) break;
          const contColon = findMappingColon(cont.content);
          if (contColon === -1) break;
          pos += 1;
          const contProp = String(parseScalar(cont.content.slice(0, contColon)));
          obj[contProp] = parseValue(itemIndent, cont.content.slice(contColon + 1));
        }
        arr.push(obj);
      } else {
        arr.push(parseValue(indent, afterDash));
      }
    }
    return arr;
  }

  function parseMapping(indent) {
    const obj = {};
    while (true) {
      const next = peek();
      if (!next || next.indent < indent) break;
      if (next.indent !== indent) break;
      const colon = findMappingColon(next.content);
      assert.notEqual(colon, -1, `expected YAML mapping entry at line ${pos + 1}: ${next.raw}`);
      pos += 1;
      const prop = String(parseScalar(next.content.slice(0, colon)));
      obj[prop] = parseValue(indent, next.content.slice(colon + 1));
    }
    return obj;
  }

  function parseNode(indent) {
    const next = peek();
    if (!next) return null;
    if (next.content.startsWith("- ") || next.content === "-") return parseSequence(indent);
    return parseMapping(indent);
  }

  const first = peek();
  return first ? parseNode(first.indent) : {};
}

// --- Shell command tokenizer (handles continuations, quotes, comments, pipelines and env prefixes) ---

function shellCommands(script) {
  const normalized = script.replace(/\\\r?\n/g, "");
  const commands = [];
  let current = [];
  let token = "";
  let inToken = false;
  let quote = null;

  const pushToken = () => {
    if (inToken) {
      current.push(token);
      token = "";
      inToken = false;
    }
  };
  const pushCommand = () => {
    pushToken();
    while (current.length > 0 && current[0] === "{") current.shift();
    while (current.length > 0 && current.at(-1) === "}") current.pop();
    while (current.length > 0 && /^[A-Za-z_][A-Za-z0-9_]*=/.test(current[0])) current.shift();
    if (current.length > 0) commands.push(current);
    current = [];
  };

  for (let i = 0; i < normalized.length; i += 1) {
    const ch = normalized[i];
    if (quote === "'") {
      if (ch === "'") quote = null;
      else token += ch;
    } else if (quote === '"') {
      if (ch === "\\" && i + 1 < normalized.length && '"\\$`'.includes(normalized[i + 1])) {
        i += 1;
        token += normalized[i];
      } else if (ch === '"') {
        quote = null;
      } else {
        token += ch;
      }
    } else if (ch === "'" || ch === '"') {
      quote = ch;
      inToken = true;
    } else if (ch === "#" && !inToken) {
      while (i < normalized.length && normalized[i] !== "\n") i += 1;
      pushCommand();
    } else if (ch === "\n" || ch === ";") {
      pushCommand();
    } else if ((ch === "&" && normalized[i + 1] === "&") || (ch === "|" && normalized[i + 1] === "|")) {
      i += 1;
      pushCommand();
    } else if (ch === "|") {
      pushCommand();
    } else if (/\s/.test(ch)) {
      pushToken();
    } else if (ch === "\\" && i + 1 < normalized.length) {
      i += 1;
      token += normalized[i];
      inToken = true;
    } else {
      token += ch;
      inToken = true;
    }
  }
  pushCommand();
  return commands;
}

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

const DOCKER_VALUE_FLAGS = new Set([
  "-v", "--volume", "-w", "--workdir", "-e", "--env", "--network", "--tmpfs",
  "--cap-drop", "--cap-add", "--security-opt", "-u", "--user", "--name", "--entrypoint",
]);

function dockerRunImage(argv) {
  for (let i = 2; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--") return argv[i + 1] ?? null;
    if (DOCKER_VALUE_FLAGS.has(arg)) {
      i += 1;
      continue;
    }
    if (arg.startsWith("-")) continue;
    return arg;
  }
  return null;
}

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

function loadWorkflow(file) {
  return parseYaml(read(join(".github/workflows", file)));
}

function jobStep(file, jobId, stepName, doc = loadWorkflow(file)) {
  const jobDef = doc.jobs?.[jobId];
  assert.ok(jobDef, `${file} has no ${jobId} job`);
  const matches = (jobDef.steps || []).filter((step) => step.name === stepName);
  assert.equal(matches.length, 1, `${file} job ${jobId}: expected 1 step named "${stepName}", found ${matches.length}`);
  return matches[0];
}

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
    for (const step of jobDef.steps || []) {
      if (step.uses !== undefined) {
        assert.match(String(step.uses), /^[\w./-]+@[0-9a-f]{40}$/, `${file} job ${jobId}: unpinned action ${step.uses}`);
        if (String(step.uses).startsWith("actions/checkout@")) {
          assert.equal(step.with?.["persist-credentials"], false, `${file} job ${jobId}: actions/checkout must set persist-credentials: false`);
        }
      }
      if (typeof step.run !== "string") continue;
      for (const argv of shellCommands(step.run)) {
        const bin = argv[0];
        if (bin === "npm" && (argv[1] === "ci" || argv[1] === "publish")) {
          npmCounts[argv[1]] += 1;
          assert.ok(argv.includes("--ignore-scripts"), `${file} job ${jobId}: npm ${argv[1]} must pass --ignore-scripts`);
          assert.ok(!argv.some((arg) => /^--(?:no-ignore-scripts|ignore-scripts=)/.test(arg)), `${file} job ${jobId}: conflicting ignore-scripts flag in ${argv.join(" ")}`);
        } else if (/(?:^|\/)pip(?:\d+(?:\.\d+)*)?$/.test(bin) && argv[1] === "install") {
          const onlyBin = optionValues(argv, "--only-binary");
          assert.ok(onlyBin.includes(":all:"), `${file} job ${jobId}: pip install must pass --only-binary=:all:`);
          assert.ok(argv.includes("--require-hashes"), `${file} job ${jobId}: pip install must pass --require-hashes`);
        } else if (bin === "curl") {
          const hasFail = argv.some((arg) => arg === "--fail" || /^-[A-Za-z]*f[A-Za-z]*$/.test(arg));
          assert.ok(hasFail, `${file} job ${jobId}: curl must fail on HTTP errors`);
          assert.ok(optionValues(argv, "--proto").includes("=https"), `${file} job ${jobId}: curl must pass --proto '=https'`);
          assert.ok(argv.includes("--tlsv1.2"), `${file} job ${jobId}: curl must enforce --tlsv1.2`);
          const timeouts = optionValues(argv, "--connect-timeout");
          assert.ok(timeouts.some((v) => /^\d+$/.test(v) && Number(v) > 0), `${file} job ${jobId}: curl must set --connect-timeout`);
        } else if (bin === "docker" && argv[1] === "run") {
          const image = dockerRunImage(argv);
          assert.match(String(image || ""), /@sha256:[0-9a-f]{64}$/, `${file} job ${jobId}: docker run image must be digest-pinned`);
          assert.ok(argv.includes("--read-only"), `${file} job ${jobId}: docker run must pass --read-only`);
          assert.ok(optionValues(argv, "--cap-drop").includes("ALL"), `${file} job ${jobId}: docker run must pass --cap-drop ALL`);
          assert.ok(optionValues(argv, "--security-opt").includes("no-new-privileges"), `${file} job ${jobId}: docker run must pass --security-opt no-new-privileges`);
          const mounts = optionValues(argv, "--volume", "-v");
          assert.ok(mounts.some((m) => m.startsWith("$GITHUB_WORKSPACE:") && m.endsWith(":ro")), `${file} job ${jobId}: docker run must mount $GITHUB_WORKSPACE read-only`);
          if (file === "ci.yml" && jobId === "links") {
            assert.ok(optionValues(argv, "--network").includes("none"), `${file} job ${jobId}: lychee must run with --network none`);
          }
          if (file === "security.yml" && jobId === "osv-scan") {
            const tmpfs = optionValues(argv, "--tmpfs");
            assert.ok(tmpfs.some((spec) => spec.startsWith("/tmp:") && spec.includes("noexec") && spec.includes("nosuid") && spec.includes("nodev")),
              `${file} job ${jobId}: osv-scanner /tmp tmpfs must include noexec,nosuid,nodev`);
          }
        }
      }
    }
  }
  return npmCounts;
}

// Match pip's exact continuation semantics (backslash+newline joins with no added whitespace) and reject wildcards/compound pins.
function checkRequirementsFile(label, text) {
  const logical = text.replace(/\\\r?\n/g, "").split(/\r?\n/)
    .map((line) => line.replace(/#.*$/, "").trim())
    .filter(Boolean);
  assert.ok(logical.length > 0, `${label} has no requirements`);
  for (const entry of logical) {
    assert.match(entry, /^[\w.-]+==[A-Za-z0-9._+-]+(?:\s+--hash=sha256:[0-9a-f]{64})+$/, `${label}: requirement must be exact-pinned with one or more sha256 hashes: ${entry}`);
  }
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
  assert.notEqual(neither.status, 0);
  assert.deepEqual(urls(neither.calls), [mirror, origin]);
  assert.equal(neither.tarballPresent, false);
  assert.equal(neither.tempPresent, false);
  const allCorrupt = fetch([], [mirror, origin], "junk");
  assert.notEqual(allCorrupt.status, 0);
  assert.equal(allCorrupt.tarballPresent, false);
  assert.equal(allCorrupt.tempPresent, false);
});

test("the required Example models check passes only when both halves of models.sh have passed", () => {
  const ci = loadWorkflow("ci.yml");
  const gateJob = ci.jobs.models;
  assert.equal(gateJob.name, "Example models");
  assert.deepEqual(gateJob.needs, ["examples", "lean-mutations"]);
  // A skipped required check counts as passed, so the gate runs whatever the halves ended with.
  assert.equal(gateJob.if, "always()");
  assert.equal(gateJob.permissions, undefined);
  const gateStep = jobStep("ci.yml", "models", "Require both halves to pass", ci);
  assert.equal(gateStep.env?.RESULTS, "${{ needs.examples.result }} ${{ needs.lean-mutations.result }}");
  assert.equal(gateStep.if, undefined);
  assert.ok(!gateStep["continue-on-error"]);
  for (const [results, status] of [["success success", 0], ["success failure", 1], ["failure success", 1],
    ["success skipped", 1], ["cancelled success", 1], ["success ", 1]]) {
    const run = spawnSync("bash", ["-c", gateStep.run], { encoding: "utf8", env: { ...process.env, RESULTS: results } });
    assert.equal(run.status, status, `${results}: ${run.stdout}${run.stderr}`);
  }
  assert.ok(ci.jobs.examples.steps.some((step) => step.run === "bash tests/models.sh --without-lean-mutations"));
  assert.ok(ci.jobs["lean-mutations"].steps.some((step) => step.run === "bash tests/lean-mutations.sh"));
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

  // Self-checks covering edge cases: permissions forms, uppercase job IDs, checkout comments, quoted uses,
  // object-form container, npm flags/comments/continuations, container flags, step resolution, and pip continuations.
  const ciText = read(".github/workflows/ci.yml");
  const secText = read(".github/workflows/security.yml");
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "npm ci")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "npm ci --ignore-scripts=false")), /--ignore-scripts/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("npm ci --ignore-scripts", "npm ci # --ignore-scripts")), /--ignore-scripts/);
  checkWorkflowPolicy("ci.yml", ciText.replace("run: npm ci --ignore-scripts", "run: |\n          npm ci \\\n            --ignore-scripts"));
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("permissions:\n      contents: read", "permissions: write-all")), /write-all/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("permissions:\n      contents: read", "permissions: { contents: write }")), /unexpected write permission/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("contents: read", 'contents: "write"')), /unexpected write permission/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("  check:\n    runs-on: ubuntu-latest\n    timeout-minutes: 10", "  UpperJob:\n    runs-on: ubuntu-latest")), /missing timeout-minutes/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("persist-credentials: false", "# persist-credentials: false\n          fetch-depth: 1")), /persist-credentials: false/);
  assert.throws(() => checkWorkflowPolicy("ci.yml", ciText.replace("--network none ", "")), /--network none/);
  assert.throws(() => checkWorkflowPolicy("security.yml", secText.replace("rw,noexec,nosuid,nodev", "rw,nosuid,nodev")), /noexec,nosuid,nodev/);

  const validQuotedAndObj = `name: Sample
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
      - name: Direct
        uses: "actions/checkout@${"b".repeat(40)}"
        with:
          persist-credentials: false
      - name: Strip
        run: |-
          echo ok
`;
  checkWorkflowPolicy("sample.yaml", validQuotedAndObj);
  assert.equal(jobStep("sample.yaml", "Check", "Strip", parseYaml(validQuotedAndObj)).run, "echo ok");

  checkRequirementsFile("dependabot-multi-hash", `prek==0.5.13 \\\n    --hash=sha256:${"a".repeat(64)} \\\n    --hash=sha256:${"b".repeat(64)}\n`);
  assert.throws(() => checkRequirementsFile("unhashed", "prek==0.5.13\n"), /sha256 hashes/);
  assert.throws(() => checkRequirementsFile("wildcard", `prek==0.5.* --hash=sha256:${"a".repeat(64)}\n`), /exact-pinned/);
  assert.throws(() => checkRequirementsFile("bad-continuation", `prek==0.5.13\\\n--hash=sha256:${"a".repeat(64)}\n`), /exact-pinned/);
});

test("pre-commit hooks, Dependabot cooldowns, and tool version pins stay aligned across CI and scripts", () => {
  const preCommit = read(".pre-commit-config.yaml");
  for (const [, rev] of preCommit.matchAll(/^\s*rev:\s*(.+)$/gm)) {
    assert.match(rev, /^[0-9a-f]{40}\b/, `unpinned pre-commit rev: ${rev}`);
  }

  const dependabot = parseYaml(read(".github/dependabot.yml"));
  assert.ok(Array.isArray(dependabot.updates) && dependabot.updates.length >= 4);
  for (const entry of dependabot.updates) {
    const days = entry.cooldown?.["default-days"];
    assert.ok(typeof days === "number" && days >= 7, `Dependabot ${entry["package-ecosystem"]} must set cooldown default-days >= 7`);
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
  const scanStep = jobStep("gitleaks.yml", "gitleaks", "Scan new commits");
  assert.equal(scanStep.if, undefined);
  assert.ok(!scanStep["continue-on-error"]);
  const runScan = (baseSha, stubExit = 0) => {
    const result = spawnSync("bash", ["-euo", "pipefail", "-c", scanStep.run], {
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
  const pubDoc = loadWorkflow("publish.yml");
  const checkStep = jobStep("publish.yml", "npm", "Check the tag matches the package version", pubDoc);
  const skipStep = jobStep("publish.yml", "npm", "Skip a version that is already published", pubDoc);
  const publishStep = jobStep("publish.yml", "npm", "Publish with provenance", pubDoc);
  assert.equal(publishStep.if, "steps.published.outputs.skip != 'true'");
  assert.ok(!publishStep["continue-on-error"]);

  const dir = fixture();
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

  command(dir, "npm", `if [ "\${STUB_PUBLISHED:-}" = "1" ]; then printf '%s\\n' "${pkgVersion}"; else exit 1; fi`);
  const runSkip = (published) => {
    writeFileSync(outFile, "");
    const result = spawnSync("bash", ["-euo", "pipefail", "-c", skipStep.run], {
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
