// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { cpSync, existsSync, mkdirSync, readFileSync, realpathSync, renameSync, symlinkSync, writeFileSync } from "node:fs";
import { basename, join } from "node:path";
import { afterEach, test } from "node:test";
import { command, fixture, removeFixtures, root } from "./helpers.mjs";

afterEach(removeFixtures);
const jar = "pinned TLC fixture bytes";
const jarSha256 = createHash("sha256").update(jar).digest("hex");
const filename = "tla2tools-v1.7.4.jar";

function repository() {
  const dir = fixture();
  // Concurrent test files write the live __pycache__ by temp file and rename, which races with the copy.
  cpSync(join(root, "evals/lib"), join(dir, "evals/lib"), {
    recursive: true, filter: (source) => basename(source) !== "__pycache__",
  });
  mkdirSync(join(dir, "skills/formal-verify/scripts"), { recursive: true });
  writeFileSync(join(dir, "skills/formal-verify/scripts/tlc_engines.py"), `class Tlc:
    version = "v1.7.4"
    sha256 = "${jarSha256}"
`);
  mkdirSync(join(dir, "evals/tla-example"));
  writeFileSync(join(dir, "evals/tla-example/case.yaml"), "name: example\n");
  mkdirSync(join(dir, "custom cache"));
  writeFileSync(join(dir, "custom cache", filename), jar);
  mkdirSync(join(dir, "home"));
  return dir;
}

function provide(dir, env = {}, library = "evals/lib/fixture.sh") {
  return spawnSync("bash", ["-c", 'source "$1"; provide_tools tla', "bash", `${dir}/${library}`], {
    cwd: dir, encoding: "utf8", env: { PATH: process.env.PATH, HOME: join(dir, "home"), ...env },
  });
}

test("TLC fixture respects custom cache and explicit jar precedence", () => {
  for (const explicit of [false, true]) {
    const dir = repository();
    const source = join(dir, "custom cache", filename);
    const env = explicit ? { TLC_JAR: source, TLC_CACHE: join(dir, "missing") } : { TLC_CACHE: join(dir, "custom cache") };
    const result = provide(dir, env);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(join(dir, "home/.cache/tla", filename), "utf8"), jar);
    assert.equal(readFileSync(source, "utf8"), jar);
  }
});

test("prepared evals survive the scaffold's stripped environment without changing the default suite", () => {
  const dir = repository();
  const prepare = () => spawnSync("python3", ["-I", "-B", join(dir, "evals/lib/tlc-fixture.py"), "prepare"], {
    cwd: dir, encoding: "utf8", env: { PATH: process.env.PATH, HOME: join(dir, "home"), TLC_CACHE: join(dir, "custom cache") },
  });
  const first = prepare();
  assert.equal(first.status, 0, first.stderr);
  const stage = first.stdout.trim();
  assert.match(stage, /^evals-tlc\.[^/]+$/);
  assert.ok(existsSync(join(dir, stage, "tla-example/case.yaml")));
  assert.equal(existsSync(join(dir, "evals/.tools")), false);
  const result = provide(dir, {}, `${stage}/lib/fixture.sh`);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(readFileSync(join(dir, "home/.cache/tla", filename), "utf8"), jar);
  const provenance = JSON.parse(readFileSync(join(dir, stage, ".tools/tla/provenance.json"), "utf8"));
  assert.equal(provenance.source, realpathSync(join(dir, "custom cache", filename)));
  assert.equal(provenance.sha256, jarSha256);
  assert.notEqual(prepare().stdout.trim(), stage);
  writeFileSync(join(dir, stage, ".tools/tla", filename), "tampered jar");
  const tampered = provide(dir, {}, `${stage}/lib/fixture.sh`);
  assert.equal(tampered.status, 1, tampered.stderr);
  assert.match(tampered.stderr, /does not match its SHA256$/m);
});

test("a package that reaches a shared evals folder through a link prepares its own TLC fixture", () => {
  const first = repository();
  const second = fixture();
  symlinkSync(join(first, "evals"), join(second, "evals"));
  // Only the second package has the TLC pin that the fixture reads.
  renameSync(join(first, "skills"), join(second, "skills"));
  const env = { PATH: process.env.PATH, TLC_CACHE: join(first, "custom cache") };
  const prepared = spawnSync("python3", ["-I", "-B", "evals/lib/tlc-fixture.py", "prepare"], { cwd: second, encoding: "utf8", env });
  assert.equal(prepared.status, 0, prepared.stderr);
  assert.ok(existsSync(join(second, prepared.stdout.trim(), "tla-example/case.yaml")));
  // A case's scaffold names the library through its own directory.
  const scaffolded = provide(second, env, "evals/tla-example/../lib/fixture.sh");
  assert.equal(scaffolded.status, 0, scaffolded.stderr);
});

test("a link to the TLC fixture from a folder that is no package prepares the script's own package", () => {
  const dir = repository();
  const links = fixture();
  symlinkSync(join(dir, "evals/lib/tlc-fixture.py"), join(links, "prepare-tlc"));
  symlinkSync(join(dir, "evals"), join(links, "evals"));
  symlinkSync(join(dir, "evals/lib"), join(links, "lib"));
  const env = { PATH: process.env.PATH, TLC_CACHE: join(dir, "custom cache") };
  for (const link of ["prepare-tlc", "evals/lib/tlc-fixture.py", "lib/tlc-fixture.py"]) {
    const prepared = spawnSync("python3", ["-I", "-B", join(links, link), "prepare"], { encoding: "utf8", env });
    assert.equal(prepared.status, 0, `${link}: ${prepared.stderr}`);
    assert.ok(existsSync(join(dir, prepared.stdout.trim(), "tla-example/case.yaml")), link);
  }
});

test("TLC fixture uses the operator's default cache when no override is selected", () => {
  const dir = repository();
  mkdirSync(join(dir, "operator/.cache/tla"), { recursive: true });
  writeFileSync(join(dir, "operator/.cache/tla", filename), jar);
  const result = spawnSync("python3", ["-I", "-B", join(dir, "evals/lib/tlc-fixture.py"), "provide", join(dir, "operator"), join(dir, "home")], {
    encoding: "utf8", env: { PATH: process.env.PATH },
  });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(readFileSync(join(dir, "home/.cache/tla", filename), "utf8"), jar);
});

test("TLC fixture preserves Java from PATH in a macOS zsh login", { skip: process.platform !== "darwin" }, () => {
  const dir = repository();
  const jdk = join(dir, "JDK '21");
  mkdirSync(join(jdk, "bin"), { recursive: true });
  const java = command(jdk, "java", 'echo "fixture Java 21"');
  const env = { HOME: join(dir, "home"), PATH: `${join(jdk, "bin")}:${process.env.PATH}` };
  const staged = provide(dir, { ...env, TLC_CACHE: join(dir, "custom cache") });
  assert.equal(staged.status, 0, staged.stderr);
  const login = spawnSync("/bin/zsh", ["-lc", 'command -v java && java -version && test -z "${JAVA+x}${TLC_CACHE+x}"'], {
    cwd: dir, encoding: "utf8", env,
  });
  assert.equal(login.status, 0, login.stderr);
  assert.deepEqual(login.stdout.trim().split("\n"), [java, "fixture Java 21"]);
});

test("TLC fixture rejects missing and unpinned explicit jars", () => {
  const dir = repository();
  const bad = join(dir, "bad.jar");
  writeFileSync(bad, "another TLC version");
  for (const [source, reason] of [[bad, /bad\.jar does not match its SHA256$/m], [join(dir, "missing.jar"), /No such file or directory: .*missing\.jar/]]) {
    const result = provide(dir, { TLC_JAR: source });
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, reason);
    assert.equal(existsSync(join(dir, "home/.cache/tla", filename)), false);
  }
});
