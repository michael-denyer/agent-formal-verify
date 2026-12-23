// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { bundle, DRIVER, excludes, fixture, includes, KANI, logs, python, removeFixtures, scripts, writeJson } from "./helpers.mjs";
import { calls, runKani, kaniFixture, originalStep, mutatedStep, stepEdit, rustSource, rustMutation } from "./kani-fixture.mjs";

afterEach(removeFixtures);

test("Rust rejects body, header, attribute and spanning edits to the compiled harness", () => {
  const { dir, name } = kaniFixture("failure");
  const path = rustMutation(dir, name);
  const doc = "  /// Proof docs with fn failure() { tokens }";
  const raw = rustSource(name)
    .replace("  #[kani::proof]", doc + "\n  #[cfg_attr(kani, kani::proof)]")
    .replace("#[kani::unwind(3)]", "#[kani::unwind(\n    3\n  )]")
    .replace("  fn failure() {", '  pub fn failure()\n  {\n    let _ = r#"not } /* a comment */"#;');
  const line = raw.split("\n").findIndex((text) => text.includes("pub fn failure")) + 1;
  writeFileSync(join(dir, "src/lib.rs"), raw);
  writeJson(join(dir, "driver.json"), { version: KANI, harnesses: {}, metadata: { proof_harnesses: [
    { pretty_name: name, original_file: "src/lib.rs", original_start_line: line, attributes: { kind: "Proof", unwind_value: 3 } },
  ] } });
  const cases = [
    "- super::STEP, 1\n+ super::STEP, 2",
    "- pub fn failure()\n+ fn failure()",
    "-     3\n+     4",
    "- cfg_attr(kani, kani::proof)\n+ kani::proof",
    "- /// Proof docs\n+ /// Changed docs",
    ["- " + originalStep, "- #[cfg(kani)]", "- mod proofs {", "- " + doc,
      "+ " + mutatedStep, "+ #[cfg(kani)]", "+ mod proofs {", "+   /// changed"].join("\n"),
  ];
  for (const edit of cases) {
    writeFileSync(path, ["mutation self edit", "detects " + name, edit, ""].join("\n"));
    const result = runKani(dir, "mutate.py", [path]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "mutation 'self edit' changes Rust harness '" + name + "'");
    excludes(result.stdout, "DETECTED");
  }
  excludes(calls(dir), "--export-json");
});

test("Rust uses the compiler's source line to distinguish a same-name implementation helper", () => {
  const { dir, name } = kaniFixture("failure");
  const mutations = rustMutation(dir, name);
  const raw = rustSource(name).replace("mod proofs {", 'mod proofs {\n  const DOC: &str = r#"fn failure() {"#;')
    .replace("    assert_eq!(super::STEP, 1);", "    assert_eq!(super::failure(), 1);")
    + "fn failure() -> u8 { STEP }\n";
  writeFileSync(join(dir, "src/lib.rs"), raw);
  const line = raw.split("\n").findIndex((text) => text === "  fn failure() {") + 1;
  const metadata = (start) => writeJson(join(dir, "driver.json"), { version: KANI, harnesses: {}, metadata: { proof_harnesses: [
    { pretty_name: name, original_file: "src/lib.rs", original_start_line: start, attributes: { kind: "Proof", unwind_value: 3 } },
  ] } });
  metadata(line);
  // The replacement matches the whole file and changes only the called implementation.
  const mark = (sign, source) => source.trimEnd().split("\n").map((text) => sign + " " + text);
  const edit = [...mark("-", raw), ...mark("+", raw.replace(originalStep, mutatedStep))];
  writeFileSync(mutations, ["mutation implementation context", "detects " + name, ...edit, ""].join("\n"));
  const result = runKani(dir, "mutate.py", [mutations]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "DETECTED implementation context");

  metadata(1);
  const unresolved = runKani(dir, "mutate.py", [mutations]);
  assert.equal(unresolved.status, 1, unresolved.stdout + unresolved.stderr);
  includes(unresolved.stdout, "cannot locate Rust harness '" + name + "' unambiguously");
  excludes(unresolved.stdout, "DETECTED");
});

test("Rust mutations stage a workspace with its temporary root inside the crate", () => {
  const { dir, name } = kaniFixture("failure", { requiredCrateFiles: { "scratch/input": "keep" } });
  const mutations = rustMutation(dir, name);
  const scratch = join(dir, "scratch");
  mkdirSync(scratch);
  writeFileSync(join(scratch, "input"), "keep");
  symlinkSync(scratch, join(dir, "scratch-alias"));
  const result = runKani(dir, "mutate.py", [mutations], { TMPDIR: scratch });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "DETECTED guard");
  assert.deepEqual(readdirSync(scratch), ["input"]);
});

test("live staged crates omit mutation work trees through both paths to the temporary root", () => {
  const dir = fixture();
  const scratch = join(dir, "scratch");
  mkdirSync(scratch);
  writeFileSync(join(scratch, "input"), "keep");
  symlinkSync(scratch, join(dir, "alias"));
  const program = `
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from kani import CrateSources
crate = Path(sys.argv[2]).resolve()
sources = CrateSources({crate}, set())
for name in ("first", "second"):
    work = crate / "scratch" / name
    work.mkdir()
    copy = sources.stage(crate, work)
    for relative in ("scratch", "alias"):
        directory = copy / relative
        assert sorted(p.name for p in directory.iterdir()) == ["input"], list(directory.iterdir())
        assert (directory / "input").read_text() == "keep"
`;
  const result = spawnSync("python3", ["-B", "-c", program, scripts, dir], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});

test("Rust mutations copy a crate that holds a dangling symlink, such as an editor lock file", () => {
  const { dir, name } = kaniFixture("failure");
  const mutations = rustMutation(dir, name);
  symlinkSync("user@host.1234:1700000000", join(dir, "src/.#lib.rs"));
  const result = runKani(dir, "mutate.py", [mutations]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "DETECTED guard");
});

test("Rust mutations copy a crate whose folder links lead back to a folder that holds them", () => {
  const { dir, name } = kaniFixture("failure");
  const mutations = rustMutation(dir, name);
  for (const folder of ["examples/app/node_modules", "one", "two"]) mkdirSync(join(dir, folder), { recursive: true });
  // npm makes this link in an example app that depends on the crate around it.
  symlinkSync("../../..", join(dir, "examples/app/node_modules/fixture"));
  symlinkSync("../two", join(dir, "one/two"));
  symlinkSync("../one", join(dir, "two/one"));
  const result = runKani(dir, "mutate.py", [mutations]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "DETECTED guard");
});

test("Rust mutations build each staged copy in one target directory, which the run removes", () => {
  const { dir, name } = kaniFixture("failure");
  const mutations = rustMutation(dir, name);
  writeFileSync(mutations, `mutation first\ndetects ${name}\n${stepEdit}\nmutation second\ndetects ${name}\n${stepEdit}`);
  const tmp = join(dir, "tmp");
  mkdirSync(tmp);
  const result = runKani(dir, "mutate.py", [mutations], { TMPDIR: tmp, FORMAL_MIN_FREE_GIB: "0" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "DETECTED first");
  includes(result.stdout, "DETECTED second");
  const option = (args, flag) => args[args.indexOf(flag) + 1];
  // Discovery, the unmutated check and the two mutations.
  const runs = calls(dir).split("\n").filter((line) => line.includes("--target-dir")).map((line) => line.split(" "));
  assert.equal(runs.length, 4, calls(dir));
  const targets = new Set(runs.map((args) => option(args, "--target-dir")));
  assert.equal(targets.size, 1, calls(dir));
  assert.ok([...targets][0].startsWith(realpathSync(tmp)), [...targets][0]);
  const manifests = new Set(runs.map((args) => option(args, "--manifest-path")));
  assert.equal(manifests.size, 1, calls(dir));
  assert.ok([...manifests][0].startsWith(realpathSync(tmp)), calls(dir));
  assert.deepEqual(readdirSync(tmp), []);
});

for (const local of [true, false]) {
  test(`Rust mutations ${local ? "isolate a path dependency's" : "cache a registry dependency's"} custom build target`, () => {
    const { dir, name } = kaniFixture("failure");
    const dep = join(dir, "dependency");
    mkdirSync(dep);
    writeFileSync(join(dep, "Cargo.toml"), '[package]\nname="dep"\nversion="0.1.0"\nbuild="codegen.rs"\n');
    const mutations = rustMutation(dir, name);
    writeJson(join(dir, "driver.json"), {
      version: KANI, harnesses: { [name]: 3 },
      cargoMetadata: {
        version: 1, workspace_root: dir, target_directory: join(dir, "target"), packages: [
          { source: null, targets: [{ kind: ["lib"] }], manifest_path: join(dir, "Cargo.toml"), dependencies: [] },
          { source: local ? null : "registry+https://example.invalid", targets: [{ kind: ["custom-build"] }],
            manifest_path: join(dep, "Cargo.toml"), dependencies: [] },
        ],
      },
    });
    const result = runKani(dir, "mutate.py", [mutations]);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    const targets = [...calls(dir).matchAll(/--target-dir (\S+)/g)].map((match) => match[1]);
    assert.equal(new Set(targets).size, local ? 2 : 1, calls(dir));
  });
}

test("SIGTERM during a Rust mutation removes the shared target directory", async () => {
  const { dir, name } = kaniFixture("failure");
  const mutations = rustMutation(dir, name);
  const tmp = join(dir, "tmp");
  mkdirSync(tmp);
  const ready = join(dir, "ready");
  // The mutated check writes the target directory's path and waits to be stopped.
  writeFileSync(join(bundle(dir), "bin/kani-driver"), `#!${python}
import pathlib, sys, time
args = sys.argv[1:]
if "--harness" in args and (pathlib.Path(args[args.index("--manifest-path") + 1]).parent / "src/lib.rs").read_text().startswith(${JSON.stringify(mutatedStep)}):
    pathlib.Path(${JSON.stringify(ready)}).write_text(args[args.index("--target-dir") + 1] + "\\n")
    time.sleep(30)
${DRIVER}`);
  const outcome = await new Promise((resolve) => {
    const child = spawn("python3", [join(scripts, "mutate.py"), mutations], {
      env: { ...process.env, KANI_HOME: join(dir, "kani"), TASK_TRACE: join(dir, "calls"), TMPDIR: tmp, FORMAL_MIN_FREE_GIB: "0" },
    });
    const timer = setInterval(() => {
      if (existsSync(ready) && readFileSync(ready, "utf8").endsWith("\n")) {
        clearInterval(timer);
        child.kill("SIGTERM");
      }
    }, 20);
    child.on("close", (exitCode, signalName) => {
      clearInterval(timer);
      resolve({ exitCode, signalName });
    });
  });
  assert.equal(outcome.signalName, "SIGTERM", JSON.stringify(outcome));
  const target = readFileSync(ready, "utf8").trim();
  assert.ok(target.startsWith(realpathSync(tmp)), target);
  assert.deepEqual(readdirSync(tmp), []);
});

for (const workspace of [false, true]) {
  test(`Rust mutations preserve ${workspace ? "workspace inheritance and transitive" : "sibling"} path dependencies`, () => {
    const { dir, name } = kaniFixture("failure");
    const root = join(dir, "project");
    const crate = join(root, "proof");
    const shared = join(dir, "shared");
    const files = {
      "proof/Cargo.toml": '[package]\nname="proof"\nversion="0.1.0"\n[dependencies]\nlogic={path="../logic"}\n',
      "proof/src/target/mod.rs": "pub const STEP: u8 = 1;\n",
      "proof/custom-output/stale": "prior build\n",
      "proof/target/CACHEDIR.TAG": "Signature: 8a477f597d28d172789f06886806bc55\n",
      "proof/target/debug/stale": "build from before the output directory moved\n",
      "logic/Cargo.toml": '[package]\nname="logic"\nversion="0.1.0"\n[dependencies]\nshared={path="../../shared"}\n',
      "logic/src/lib.rs": "pub fn step(n: u8) -> u8 { shared::step(n) }\n",
    };
    if (workspace) {
      files["Cargo.toml"] = '[workspace]\nmembers=["proof","logic"]\n[workspace.package]\nedition="2021"\n';
      files["Cargo.lock"] = "# workspace lock\n";
      files["proof/Cargo.toml"] += "[package.edition]\nworkspace=true\n";
    }
    for (const [path, text] of Object.entries(files)) {
      mkdirSync(join(root, path, ".."), { recursive: true });
      writeFileSync(join(root, path), text);
    }
    mkdirSync(join(shared, "src"), { recursive: true });
    writeFileSync(join(shared, "Cargo.toml"), '[package]\nname="shared"\nversion="0.1.0"\n');
    writeFileSync(join(shared, "src/lib.rs"), "pub fn step(n: u8) -> u8 { n + 1 }\n");
    const mutations = rustMutation(crate, name);
    writeFileSync(join(dir, "baseline.json"), readFileSync(join(logs, "kani-success.json")));
    writeJson(join(dir, "driver.json"), {
      version: KANI, harnesses: { [name]: 3 },
      cargoMetadata: {
        version: 1, workspace_root: workspace ? root : crate, target_directory: join(crate, "custom-output"),
        packages: [
          { source: null, targets: [{ kind: ["lib"] }], manifest_path: join(crate, "Cargo.toml"), dependencies: [{ path: join(root, "logic") }] },
          { source: null, targets: [{ kind: ["lib"] }], manifest_path: join(root, "logic/Cargo.toml"), dependencies: [{ path: shared }] },
          { source: null, targets: [{ kind: ["lib"] }], manifest_path: join(shared, "Cargo.toml"), dependencies: [] },
        ],
      },
      excludedCrateFiles: ["custom-output/stale", "target/debug/stale"],
      requiredCrateFiles: {
        "src/target/mod.rs": files["proof/src/target/mod.rs"],
        "src/lib.rs": rustSource(name).replace(originalStep, mutatedStep),
        "../logic/src/lib.rs": files["logic/src/lib.rs"],
        "../../shared/src/lib.rs": "pub fn step(n: u8) -> u8 { n + 1 }\n",
        ...(workspace ? { "../Cargo.toml": files["Cargo.toml"], "../Cargo.lock": files["Cargo.lock"] } : {}),
      },
    });
    const result = runKani(dir, "mutate.py", [mutations]);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    includes(result.stdout, "DETECTED guard");
    assert.equal(readFileSync(join(crate, "src/lib.rs"), "utf8"), rustSource(name));
    for (const [path, text] of Object.entries(files)) assert.equal(readFileSync(join(root, path), "utf8"), text);
  });
}

for (const [label, config, error] of [
  ["failed", { cargoMetadataStatus: 1 }, "Cargo metadata failed"],
  ["malformed", { cargoMetadata: [] }, "malformed Cargo metadata"],
  ["unsupported", { cargoMetadata: { version: 2 } }, "unsupported Cargo metadata version"],
  ["relative", { cargoMetadata: { version: 1, workspace_root: "relative", target_directory: "/build", packages: [] } }, "Cargo metadata returned a relative source path"],
]) {
  test(`Rust mutations reject ${label} Cargo metadata before checking a mutation`, () => {
    const { dir, name } = kaniFixture("failure", config);
    const result = runKani(dir, "mutate.py", [rustMutation(dir, name)]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, `FAIL ${error}`);
    excludes(result.stdout, "DETECTED");
    excludes(result.stderr, "Traceback");
    excludes(calls(dir), "--export-json");
  });
}

for (const [label, directives, error] of [
  ["typo", () => "detects proofs::missing", "unknown harness 'proofs::missing'"],
  ["limited", (name) => `detects ${name}\nonly small`, "Rust mutations do not support 'only'"],
]) {
  test(`Rust mutation rejects ${label} before verifying any mutation`, () => {
    const { dir, name } = kaniFixture("failure");
    const mutations = rustMutation(dir, name);
    writeFileSync(mutations, readFileSync(mutations, "utf8") + `mutation ${label}\n${directives(name)}\n${stepEdit}`);
    const result = runKani(dir, "mutate.py", [mutations]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, error);
    excludes(result.stdout, "DETECTED");
    excludes(calls(dir), "--export-json");
  });
}

test("a Rust compilation error never counts as a detected mutation", () => {
  const { dir, name } = kaniFixture("failure", { compileError: true });
  const mutations = rustMutation(dir, name, "invalid");
  const result = runKani(dir, "mutate.py", [mutations]);
  assert.equal(result.status, 1);
  includes(result.stdout, "did not reach a verdict");
  excludes(result.stdout, "DETECTED");
});
