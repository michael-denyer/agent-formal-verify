// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { chmodSync, cpSync, existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { join, relative } from "node:path";
import { afterEach, test } from "node:test";
import { bundle, command, disconnectProgress, DRIVER, excludes, fixture, includes, KANI, locales, logs, python, removeFixtures, run, scripts, TOOLCHAIN, writeJson } from "./helpers.mjs";
import { calls, runKani, kaniBundle, kaniFixture, rustSource, rustMutation } from "./kani-fixture.mjs";

afterEach(removeFixtures);

test("the Kani completion check needs a satisfied cover in the target's own harnesses", () => {
  const { dir, name } = kaniFixture("failure");
  rustMutation(dir, name);
  const target = join(dir, "src/lib.rs");
  const complete = (...args) => runKani(dir, "complete.py", [target, "--new", "--no-fixes", "--no-contract", "checker fixture", ...args]);
  const passing = complete();
  assert.equal(passing.status, 0, passing.stdout + passing.stderr);
  includes(passing.stdout, `COMPLETE ${realpathSync(target)}`);
  const passingJson = complete("--json");
  assert.equal(passingJson.status, 0, passingJson.stdout + passingJson.stderr);
  const [passed] = JSON.parse(passingJson.stdout).checks.checker.harnesses;
  assert.deepEqual([passed.name, passed.status, passed.unwind], [name, "pass", 3]);
  assert.deepEqual(passed.covers.map(({ status }) => status), ["satisfied"]);

  writeFileSync(join(dir, "baseline.json"), readFileSync(join(logs, "kani-unreachable.json")));
  const uncovered = complete();
  assert.equal(uncovered.status, 1, uncovered.stdout);
  includes(uncovered.stdout, "CHECKER INCOMPLETE");
  const uncoveredJson = complete("--json");
  assert.equal(uncoveredJson.status, 1, uncoveredJson.stdout + uncoveredJson.stderr);
  const [refuted] = JSON.parse(uncoveredJson.stdout).checks.checker.harnesses;
  assert.equal(refuted.status, "refuted");
  assert.deepEqual(refuted.covers.map(({ status }) => status), ["unreachable"]);

  const driver = join(dir, "driver.json");
  writeJson(driver, { ...JSON.parse(readFileSync(driver, "utf8")), harnessSources: { [name]: "src/other.rs" } });
  const wrongSource = complete();
  assert.equal(wrongSource.status, 1, wrongSource.stdout);
  includes(wrongSource.stdout, "Kani compiles no proof harnesses from");
});

test("the Kani completion check accepts a target and mutations that link to files outside the crate", () => {
  const { dir, name } = kaniFixture("failure");
  rustMutation(dir, name);
  const source = join(realpathSync(dir), "src"), target = join(source, "lib.rs"), shared = fixture();
  const complete = (model, checked = target) => {
    const result = runKani(dir, "complete.py", [model, "--new", "--no-fixes", "--no-contract", "checker fixture"]);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    includes(result.stdout, `COMPLETE ${checked}`);
  };
  // A link that stays below its own Cargo.toml leads to the target, even when a member of that workspace holds it.
  const workspace = realpathSync(fixture());
  writeFileSync(join(workspace, "Cargo.toml"), '[workspace]\nmembers = ["member"]\n');
  cpSync(source, join(workspace, "member/src"), { recursive: true });
  cpSync(join(dir, "Cargo.toml"), join(workspace, "member/Cargo.toml"));
  mkdirSync(join(workspace, "models"));
  symlinkSync("../member/src/lib.rs", join(workspace, "models/lib.rs"));
  complete(join(workspace, "models/lib.rs"), join(workspace, "member/src/lib.rs"));
  symlinkSync("lib.rs", join(source, "alias.rs"));
  complete(join(source, "alias.rs"));
  for (const name of ["lib.rs", "lib.mutations"]) {
    renameSync(join(source, name), join(shared, name));
    symlinkSync(join(shared, name), join(source, name));
  }
  complete(target);
  const mutated = runKani(dir, "mutate.py", [join(source, "lib.mutations")]);
  assert.equal(mutated.status, 0, mutated.stdout + mutated.stderr);
});

test("Kani mutation evidence distinguishes assertion failure, cover loss and both", () => {
  const { dir, name, report } = kaniFixture("failure");
  rustMutation(dir, name);
  const { results: [result], summary } = report.verification_results;
  const [assertion] = result.checks;
  const coverReport = JSON.parse(readFileSync(join(logs, "kani-unreachable.json"), "utf8"));
  const cover = { ...coverReport.verification_results.results[0].checks[0], id: 2, function: name };
  const complete = () => {
    const outcome = runKani(dir, "complete.py", [join(dir, "src/lib.rs"), "--new", "--no-fixes", "--json",
      "--no-contract", "checker fixture"]);
    assert.equal(outcome.status, 0, outcome.stdout + outcome.stderr);
    return JSON.parse(outcome.stdout).checks.mutations.results[0].causes;
  };
  const assertionCause = { kind: "assertion_refuted", check: name, category: "assertion", status: "failure",
    description: assertion.description };
  const coverCause = { kind: "cover_lost", check: name, category: "cover", status: "unreachable",
    description: cover.description };
  assert.deepEqual(complete(), [assertionCause]);

  result.checks.push(cover);
  writeJson(join(dir, "report.json"), report);
  assert.deepEqual(complete(), [assertionCause, coverCause]);

  result.checks = [cover];
  result.status = "Success";
  summary.failed = 0;
  summary.successful = 1;
  writeJson(join(dir, "report.json"), report);
  assert.deepEqual(complete(), [coverCause]);
});

test("successful harness counts cannot turn a contradictory failed assertion into detection evidence", () => {
  const { dir, name, report } = kaniFixture("failure");
  rustMutation(dir, name);
  const { results: [result], summary } = report.verification_results;
  result.status = "Success";
  const cover = JSON.parse(readFileSync(join(logs, "kani-unreachable.json"), "utf8")).verification_results.results[0].checks[0];
  const [assertion] = result.checks;
  for (const [failed, checks, reason] of [
    [1, [assertion], "process and result disagree"],
    [0, [assertion], "success with a failed property"],
    [0, [assertion, cover], "success with a failed property"],
  ]) {
    Object.assign(summary, { failed, successful: 1 - failed });
    result.checks = checks;
    writeJson(join(dir, "report.json"), report);
    const done = runKani(dir, "complete.py", [join(dir, "src/lib.rs"), "--new", "--no-fixes", "--json", "--no-contract", "fixture"]);
    assert.equal(done.status, 1, done.stdout + done.stderr);
    const doc = JSON.parse(done.stdout);
    assert.equal(doc.status, "incomplete");
    const [row] = doc.checks.mutations.results;
    assert.equal(row.outcome, "error");
    assert.equal(row.causes, undefined);
    includes(done.stderr, reason);
    excludes(done.stderr, "DETECTED");
  }
  excludes(calls(dir), "--concrete-playback");
});

test("the Kani completion check distinguishes unavailable baseline evidence from a changed baseline", () => {
  const { dir, name } = kaniFixture("failure");
  rustMutation(dir, name);
  const target = join(dir, "src/lib.rs"), record = join(dir, "record.json");
  const source = rustSource(name);
  writeFileSync(target, source);
  const recorded = runKani(dir, "baseline.py", ["record", record, target]);
  assert.equal(recorded.status, 0, recorded.stdout + recorded.stderr);
  excludes(recorded.stdout, "not checked");
  const digest = recorded.stdout.match(/ ([0-9a-f]{64})\n/)[1];
  const complete = () => runKani(dir, "complete.py", [target, "--baseline", record, digest, "--no-fixes", "--no-contract", "checker fixture"],
    { KANI_HOME: join(dir, "missing-kani") });
  const unavailable = complete();
  assert.equal(unavailable.status, 3, unavailable.stdout);
  includes(unavailable.stdout, "BASELINE UNAVAILABLE");
  excludes(unavailable.stdout, "CHANGED ");
  writeFileSync(target, source.replace("cover!(true)", "cover!(false)"));
  const changed = complete();
  assert.equal(changed.status, 1, changed.stdout);
  includes(changed.stdout, `CHANGED ${realpathSync(target)}`);
});

test("the Kani completion check finds the baseline of a linked target under the link, or under the file in another crate", () => {
  const { dir, name } = kaniFixture("failure");
  rustMutation(dir, name);
  const other = realpathSync(fixture()), shared = join(other, "src/lib.rs"), target = join(realpathSync(dir), "src/lib.rs");
  for (const path of ["Cargo.toml", "src"]) cpSync(join(dir, path), join(other, path), { recursive: true });
  rmSync(target);
  symlinkSync(shared, target);
  for (const model of [target, shared]) {
    const record = join(fixture(), "record.json");
    const recorded = runKani(dir, "baseline.py", ["record", record, model]);
    includes(recorded.stdout, `RECORDED ${model} `);
    const digest = recorded.stdout.match(/ ([0-9a-f]{64})\n/)[1];
    const result = runKani(dir, "complete.py", [target, "--baseline", record, digest, "--no-fixes", "--no-contract", "checker fixture"]);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    includes(result.stdout, `UNCHANGED ${model}`);
  }
  // Without its own crate, the file's record holds its text alone, which does not show what Kani compiles under the link.
  rmSync(join(other, "Cargo.toml"));
  const record = join(fixture(), "record.json");
  const digest = runKani(dir, "baseline.py", ["record", record, shared]).stdout.match(/ ([0-9a-f]{64})\n/)[1];
  const refused = runKani(dir, "complete.py", [target, "--baseline", record, digest, "--no-fixes", "--no-contract", "checker fixture"]);
  assert.equal(refused.status, 1, refused.stdout + refused.stderr);
  includes(refused.stdout + refused.stderr, `has no entry for ${target}; its entry for ${shared} was not checked against Kani, so record ${target} from the pre-edit inputs`);
});

test("Kani setup rejects a missing verifier without installing it", () => {
  const dir = kaniBundle();
  rmSync(join(bundle(dir), "bin/kani-driver"));
  command(dir, "cargo", 'echo auto-install >> "$TASK_TRACE"; exit 99');
  const result = runKani(dir, "setup.sh", ["rust"]);
  assert.equal(result.status, 3);
  includes(result.stdout, "UNAVAILABLE");
  includes(result.stdout, `--version ${KANI}`);
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("Kani setup accepts the pinned version", () => {
  const dir = kaniBundle();
  const result = runKani(dir, "setup.sh", ["rust"]);
  assert.equal(result.status, 0);
  includes(result.stdout, `READY Kani ${KANI}`);
});

const kaniRequired = `UNAVAILABLE Kani ${KANI} is required; run cargo install --locked kani-verifier --version ${KANI} then cargo kani setup\n`;

test("Kani setup rejects a different verifier version", () => {
  const dir = kaniBundle({ version: "0.67.0" });
  const result = runKani(dir, "setup.sh", ["rust"]);
  assert.equal(result.status, 3);
  assert.equal(result.stdout, kaniRequired);
});

test("Kani setup adds what the installed driver said when it cannot start", () => {
  const dir = kaniBundle();
  const loader = "/lib/x86_64-linux-gnu/libc.so.6: version 'GLIBC_2.35' not found (required by kani-driver)";
  for (const [body, said] of [[`echo "${loader}" >&2; exit 1`, `exited 1\n${loader}\n`], ["kill -KILL $$", "exited -9\n"]]) {
    writeFileSync(join(bundle(dir), "bin/kani-driver"), `#!/bin/bash\n${body}\n`);
    const result = runKani(dir, "setup.sh", ["rust"]);
    assert.equal(result.status, 3, result.stdout + result.stderr);
    assert.equal(result.stdout, `${kaniRequired}kani-driver --version ${said}`);
  }
});

test("Kani reports an unexecutable bundle as unavailable without a traceback", () => {
  const dir = kaniBundle();
  writeFileSync(join(bundle(dir), "bin/kani-driver"), "invalid executable\n");
  const result = runKani(dir, "setup.sh", ["rust"]);
  assert.equal(result.status, 3);
  includes(result.stdout, `UNAVAILABLE Kani ${KANI} cannot run`);
  excludes(result.stderr, "Traceback");
});

test("a second Ctrl-C while Kani's readiness check is stopped still stops the processes the driver started", async () => {
  const dir = kaniBundle();
  const sleepPid = join(dir, "sleep.pid");
  writeFileSync(join(bundle(dir), "bin/kani-driver"), `#!/bin/bash\nsleep 30 &\necho "$!" > "${sleepPid}"\nwait\n`);
  const realPs = spawnSync("sh", ["-c", "command -v ps"], { encoding: "utf8" }).stdout.trim();
  assert.ok(realPs, "ps must be on PATH");
  // Hold each listing back so the second Ctrl-C arrives while the runner is stopping the driver.
  command(dir, "ps", `sleep 0.5\nexec "${realPs}" "$@"`);
  const outcome = await new Promise((resolve) => {
    const child = spawn("python3", [join(scripts, "kani.py"), "ready"], {
      env: { ...process.env, KANI_HOME: join(dir, "kani"), PATH: `${join(dir, "bin")}:${process.env.PATH}` },
    });
    const timer = setInterval(() => {
      if (existsSync(sleepPid) && readFileSync(sleepPid, "utf8").endsWith("\n")) {
        clearInterval(timer);
        child.kill("SIGINT");
        setTimeout(() => child.kill("SIGINT"), 500);
      }
    }, 20);
    child.on("close", (exitCode, signalName) => {
      clearInterval(timer);
      resolve({ exitCode, signalName });
    });
  });
  const pid = Number(readFileSync(sleepPid, "utf8"));
  const running = () => {
    const state = spawnSync("ps", ["-o", "stat=", "-p", String(pid)], { encoding: "utf8" }).stdout.trim();
    return state !== "" && !state.startsWith("Z");
  };
  try {
    const deadline = Date.now() + 1000;
    while (running() && Date.now() < deadline) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 25);
    assert.ok(!running(), `the driver's sleep ${pid} is still running`);
    assert.equal(outcome.signalName, "SIGINT", JSON.stringify(outcome));
  } finally {
    for (const signal of ["SIGCONT", "SIGKILL"]) {
      try {
        process.kill(pid, signal);
      } catch {
        // Already gone.
      }
    }
  }
});

// The recursion fixture is the unwind one with only Kani's recursion check, as a stub that calls itself fails it.
// No bound ends that recursion, so the reason names the stub rather than a low bound.
const recursionReason = "recursion did not end within the bound, as when a stub calls the function it replaces: "
  + "recursion Failure: recursion unwinding assertion";
for (const outcome of ["success", "failure", "unwind", "recursion", "unsat", "unreachable"]) {
  test(`Kani ${outcome} has the expected wrapper verdict`, () => {
    const { dir, name } = kaniFixture(outcome);
    const result = runKani(dir, "kani-check.sh", [dir]);
    assert.equal(result.status, outcome === "success" ? 0 : 1, result.stdout + result.stderr);
    includes(result.stdout, `${outcome === "success" ? "PASS" : "FAIL"} ${name} unwind=3 checks=`);
    includes(result.stdout, `SUMMARY ${outcome === "success" ? 1 : 0} of 1 harnesses passed`);
    if (outcome === "unwind") includes(result.stdout, "bound too low: unwind Failure");
    if (outcome === "recursion") includes(result.stdout, recursionReason);
    if (outcome !== "success") includes(result.stdout, "src/lib.rs:");
  });

  // Concrete playback turns off CBMC's formula slicing, so only a failed property pays for it.
  const playback = outcome === "failure";
  test(`Kani checks a ${outcome} harness without concrete playback${playback ? ", then reruns it with playback" : ""}`, () => {
    const { dir, name } = kaniFixture(outcome);
    const result = runKani(dir, "kani-check.sh", [dir]);
    assert.equal(result.status, outcome === "success" ? 0 : 1, result.stdout + result.stderr);
    const checks = calls(dir).split("\n").filter((line) => line.includes("--harness "));
    assert.equal(checks.length, playback ? 2 : 1, calls(dir));
    for (const check of checks) includes(check, `--harness ${name} --exact --unwind 3`);
    excludes(checks[0], "concrete-playback");
    if (playback) {
      includes(checks[1], "-Z concrete-playback --concrete-playback print");
      includes(checks[1], "--harness-timeout 5m");
      includes(result.stdout, "Kani fixture check with concrete playback\nConcrete playback unit test fixture");
      excludes(result.stdout, "without concrete playback");
    } else excludes(result.stdout, "Concrete playback unit test");
  });
}

test("Kani's and Cargo's output is read and printed as UTF-8 whatever the locale, with other bytes replaced", () => {
  const { dir, name } = kaniFixture("failure");
  for (const executable of ["bin/kani-driver", "toolchain/bin/cargo"]) {
    writeFileSync(join(bundle(dir), executable), `#!${python}\nimport sys\nsys.stderr.buffer.write(b"note: n \\xe2\\x89\\xa4 4, caf\\xe9\\n")\n${DRIVER}`);
  }
  for (const locale of locales) {
    const result = runKani(dir, "kani-check.sh", [dir], locale);
    assert.equal(result.stderr, "");
    assert.equal(result.status, 1, result.stdout);
    includes(result.stdout, `FAIL ${name} unwind=3 checks=`);
    includes(result.stdout, "note: n ≤ 4, caf\ufffd\n");
    includes(result.stdout, "SUMMARY 0 of 1 harnesses passed");
  }
});

// A harness that stops early leaves hundreds of Undetermined checks, which would bury the one that explains it (#468).
// A category's only Undetermined check keeps its location. Kani lists Undetermined checks before the failed one.
test("Kani counts Undetermined checks by category after the checks that failed", () => {
  const { dir, name, report } = kaniFixture("unwind");
  const checks = report.verification_results.results[0].checks;
  checks.reverse();
  checks.push(...[2, 3, 4].map((id) => ({ ...checks[0], id, category: "pointer_dereference",
    description: "dereference failure: pointer NULL" })));
  writeJson(join(dir, "report.json"), report);
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  const verdict = result.stdout.split("\n").find((line) => line.startsWith(`FAIL ${name}`));
  includes(verdict, "checks=5: bound too low: unwind Failure: unwinding assertion loop 0 at src/lib.rs:49:9; "
    + "assertion Undetermined: attempt to shift left with overflow at ");
  assert.ok(verdict.endsWith("/core/src/fmt/mod.rs:820:38; 3 pointer_dereference Undetermined"), verdict);
  excludes(verdict, "dereference failure");
});

test("Kani reruns a failed assertion with concrete playback when an insufficient bound leaves the harness inconclusive", () => {
  const { dir, report } = kaniFixture("failure");
  const checks = report.verification_results.results[0].checks;
  checks.push({ ...checks[0], category: "unwind", status: "Failure", id: 2 });
  writeJson(join(dir, "report.json"), report);
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "bound too low");
  includes(result.stdout, "Concrete playback unit test fixture");
  assert.equal(calls(dir).split("--concrete-playback").length - 1, 1, calls(dir));
});

for (const [label, config, note] of [
  ["prints no test", { playbackExit: 137 }, "concrete playback printed no test (exit 137); its output follows:\nKani fixture check with concrete playback"],
  ["cannot run", { deleteDriverAfterCheck: true }, "concrete playback did not run: cannot execute Kani"],
]) {
  test(`Kani keeps a failed check's output when its concrete playback rerun ${label}`, () => {
    const { dir, name } = kaniFixture("failure", config);
    const result = runKani(dir, "kani-check.sh", [dir]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, `FAIL ${name} unwind=3 checks=1: assertion`);
    includes(result.stdout, `Kani fixture check without concrete playback\n${note}`);
    includes(result.stdout, "SUMMARY 0 of 1 harnesses passed");
    excludes(result.stderr, "Traceback");
  });
}

for (const damage of ["unknown status", "wrong version", "wrong harness", "incomplete", "empty checks"]) {
  test(`Kani rejects ${damage}`, () => {
    const { dir, report } = kaniFixture();
    const result = report.verification_results.results[0];
    if (damage === "unknown status") result.checks[0].status = "Unknown";
    if (damage === "wrong version") report.metadata.kani_version = "0.1.0";
    if (damage === "wrong harness") result.harness_id = "other";
    if (damage === "incomplete") report.verification_results.summary.executed = 0;
    if (damage === "empty checks") result.checks = [];
    writeJson(join(dir, "report.json"), report);
    const done = runKani(dir, "kani-check.sh", [dir]);
    assert.equal(done.status, 1);
    excludes(done.stdout, "PASS ");
    includes(done.stdout, "verification did not complete");
  });
}

test("Kani rejects a crate without harnesses", () => {
  const { dir } = kaniFixture("success", { harnesses: {} });
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 1);
  includes(result.stdout, "no proof harnesses");
  excludes(result.stdout, "SUMMARY");
});

for (const script of ["kani-check.sh", "mutate.py"]) {
  test(`Kani ${script} reports malformed harness metadata as a failure without a traceback`, () => {
    const { dir, name } = kaniFixture("success", { metadata: [] });
    const result = runKani(dir, script, [script === "mutate.py" ? rustMutation(dir, name) : dir]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "FAIL malformed Kani discovery record");
    excludes(result.stderr, "Traceback");
  });

  test(`Kani ${script} reports a harness without a valid start line as malformed`, () => {
    const harness = { pretty_name: "check", original_file: "src/lib.rs", original_start_line: 0, attributes: { kind: "Proof", unwind_value: 3 } };
    const { dir, name } = kaniFixture("success", { metadata: { proof_harnesses: [harness] } });
    const result = runKani(dir, script, [script === "mutate.py" ? rustMutation(dir, name) : dir]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "FAIL malformed Kani harness name, source, line or attributes");
  });
}

for (const script of ["kani-check.sh", "mutate.py"]) {
  test(`Kani ${script} names its bundled toolchain when the crate needs a newer library feature`, () => {
    const { dir, name } = kaniFixture("success", { listError: "error[E0658]: use of unstable library feature `drop_guard`" });
    const result = runKani(dir, script, [script === "mutate.py" ? rustMutation(dir, name) : dir]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "error[E0658]");
    includes(result.stdout, `bundled ${TOOLCHAIN}`);
    excludes(result.stderr, "Traceback");
  });
}

test("Kani adds no toolchain note to other discovery failures", () => {
  const { dir } = kaniFixture("success", { listError: "error[E0425]: cannot find value `x` in this scope" });
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "Kani discovery failed (exit 1):\nerror[E0425]");
  excludes(result.stdout, TOOLCHAIN);
});

test("a Kani driver that is killed is named with its exit status, in discovery and in a harness check", () => {
  for (const [step, said] of [
    ["--only-codegen", "Kani discovery failed (exit -9)"],
    ["--export-json", "verification did not complete: Kani wrote no report (exit -9)"],
  ]) {
    const { dir } = kaniFixture();
    const driver = join(bundle(dir), "bin/kani-driver");
    renameSync(driver, `${driver}.real`);
    writeFileSync(driver, `#!/bin/bash\n[[ " $* " == *" ${step} "* ]] && kill -KILL $$\nexec "${driver}.real" "$@"\n`);
    chmodSync(driver, 0o755);
    const result = runKani(dir, "kani-check.sh", [dir]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, said);
  }
});

test("Kani distinguishes malformed projects from unavailable tools", () => {
  const { dir } = kaniFixture();
  const result = runKani(dir, "kani-check.sh", [join(dir, "missing")]);
  assert.equal(result.status, 1);
  includes(result.stdout, "Cargo.toml is missing");
});

test("Kani does not invoke cargo when its custom bundle is absent or incomplete", () => {
  const dir = fixture();
  command(dir, "cargo", 'echo invoked >> "$TASK_TRACE"; exit 99');
  for (const home of [join(dir, "absent"), join(dir, "incomplete")]) {
    mkdirSync(home, { recursive: true });
    const result = run(dir, "setup.sh", ["rust"], { KANI_HOME: home });
    assert.equal(result.status, 3);
    includes(result.stdout, "UNAVAILABLE");
    assert.equal(existsSync(join(dir, "calls")), false);
  }
});

test("Kani refuses an unfinished installer archive before invoking cargo", () => {
  const dir = kaniBundle();
  writeFileSync(join(dir, "kani/incomplete.tar.gz"), "archive");
  command(dir, "cargo", 'echo invoked >> "$TASK_TRACE"; exit 99');
  const result = runKani(dir, "setup.sh", ["rust"]);
  assert.equal(result.status, 3);
  includes(result.stdout, "incomplete Kani setup");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("Kani uses the complete pinned bundle without a registered installer", () => {
  const dir = kaniBundle();
  command(dir, "cargo", 'echo auto-install >> "$TASK_TRACE"; exit 99');
  const result = runKani(dir, "setup.sh", ["rust"]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  excludes(calls(dir), "auto-install");
});

test("temporary files that Kani's tools leave in TMPDIR go with the runner's work directory", () => {
  const { dir } = kaniFixture("success");
  const tmp = join(dir, "tmp");
  mkdirSync(tmp);
  // A tool stopped partway, such as goto-cc, leaves its temporary file behind.
  const driver = join(bundle(dir), "bin/kani-driver");
  writeFileSync(driver, `#!${python}\nimport os, sys\nif sys.argv[1:] != ["--version"]:\n    open(os.path.join(os.environ.get("TMPDIR"), "goto-cc-left"), "w").close()\n${DRIVER}`);
  const result = runKani(dir, "kani-check.sh", [dir], { TMPDIR: tmp, FORMAL_MIN_FREE_GIB: "0" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.deepEqual(readdirSync(tmp), []);
});

test("long Kani runs report their elapsed time on stderr without changing stdout", () => {
  const { dir, name } = kaniFixture("success");
  const quick = runKani(dir, "kani.py", ["check", dir]);
  // The driver takes a moment over each build and check, as a cold build or a slow solver does.
  writeFileSync(join(bundle(dir), "bin/kani-driver"), `#!${python}\nimport sys, time\nif sys.argv[1:] != ["--version"]:\n    time.sleep(0.25)\n${DRIVER}`);
  const script = [
    "import sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import kani, processes",
    "processes.PROGRESS_DELAY = 0.05",
    "processes.PROGRESS_INTERVAL = 0.05",
    `sys.argv = ['kani.py', 'check', ${JSON.stringify(dir)}]`,
    "sys.exit(kani.main())",
  ].join("; ");
  const options = {
    encoding: "utf8",
    env: { ...process.env, KANI_HOME: join(dir, "kani"), TASK_TRACE: join(dir, "calls") },
  };
  const result = spawnSync("python3", ["-B", "-c", script], options);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  for (const label of ["discovery", name]) assert.match(result.stderr, new RegExp(`^\\[kani\\] ${label}: \\d+s elapsed$`, "m"));
  assert.equal(result.stdout, quick.stdout);
  excludes(quick.stderr, "elapsed");
  const silent = spawnSync("sh", ["-c", 'exec python3 -B -c "$1" 2>&-', "sh", script], options);
  assert.equal(silent.status, 0, silent.stdout);
  assert.equal(silent.stdout, quick.stdout);

  const disconnected = disconnectProgress(script, options);
  assert.match(disconnected.stderr, /\[kani\] discovery: \d+s elapsed/);
  assert.equal(disconnected.status, 0, disconnected.stdout);
  assert.equal(disconnected.stdout, quick.stdout);

  writeFileSync(join(dir, "report.json"), readFileSync(join(logs, "kani-failure.json"), "utf8").replaceAll("proofs::failure", name));
  const failure = disconnectProgress(script, options);
  assert.equal(failure.status, 1, failure.stdout);
  includes(failure.stdout, "assertion failed: x < 9");
  includes(failure.stdout, "SUMMARY 0 of 1 harnesses passed");
});

test("Kani keeps rustup toolchain libraries a parent cargo exports away from the bundled toolchain", () => {
  const { dir } = kaniFixture("success", { expectLibraryPath: "/opt/keep/lib" });
  const loader = process.platform === "darwin" ? "DYLD_FALLBACK_LIBRARY_PATH" : "LD_LIBRARY_PATH";
  const result = runKani(dir, "kani.py", ["check", dir], { [loader]: "/home/.rustup/toolchains/stable/lib:/opt/keep/lib" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});

for (const outcome of ["success", "failure"]) {
  test(`Rust mutation is ${outcome === "success" ? "missed" : "detected"} by its named harness`, () => {
    const { dir, name } = kaniFixture(outcome);
    const mutations = rustMutation(dir, name);
    const result = runKani(dir, "mutate.py", [mutations]);
    assert.equal(result.status, outcome === "success" ? 1 : 0, result.stdout + result.stderr);
    includes(result.stdout, `${outcome === "success" ? "MISSED" : "DETECTED"} guard`);
    assert.equal(readFileSync(join(dir, "src/lib.rs"), "utf8"), rustSource(name));
    excludes(calls(dir), "concrete-playback");
  });
}

test("Kani reports unavailable Python before running a check", () => {
  const dir = kaniBundle();
  command(dir, "bash", 'exec /bin/bash "$@"');
  command(dir, "dirname", 'exec /usr/bin/dirname "$@"');
  const result = runKani(dir, "kani-check.sh", [dir], { PATH: join(dir, "bin") });
  assert.equal(result.status, 3);
  includes(result.stdout, "UNAVAILABLE python3");
  excludes(result.stdout, "SUMMARY");
});

test("Kani rejects a missing named harness before running verification", () => {
  const { dir } = kaniFixture();
  const result = runKani(dir, "kani-check.sh", [dir, "missing"]);
  assert.equal(result.status, 1);
  includes(result.stdout, "unknown harnesses: missing");
  excludes(calls(dir), "--export-json");
});

test("Kani requires an explicit unwind bound", () => {
  const { dir, name } = kaniFixture();
  writeJson(join(dir, "driver.json"), { version: KANI, harnesses: { [name]: null } });
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 1);
  includes(result.stdout, "needs #[kani::unwind(N)]");
});

function withShouldPanicHarness(fixture) {
  const harness = (name, file, shouldPanic) =>
    ({ pretty_name: name, original_file: file, original_start_line: 6, attributes: { kind: "Proof", should_panic: shouldPanic, unwind_value: 3 } });
  writeJson(join(fixture.dir, "driver.json"), { version: KANI, harnesses: {}, metadata: { proof_harnesses: [
    harness(fixture.name, "src/lib.rs", false), harness("proofs::panics", "src/other.rs", true),
  ] } });
  return fixture;
}

test("Kani rejects a selected should_panic harness before running verification", () => {
  const { dir } = withShouldPanicHarness(kaniFixture());
  for (const harnesses of [[], ["proofs::panics"]]) {
    const result = runKani(dir, "kani-check.sh", [dir, ...harnesses]);
    assert.equal(result.status, 1);
    includes(result.stdout, "proofs::panics is marked #[kani::should_panic]");
    excludes(calls(dir), "--export-json");
  }
});

test("Kani checks the other harnesses of a crate that has a should_panic harness", () => {
  const { dir, name } = withShouldPanicHarness(kaniFixture());
  const result = runKani(dir, "kani-check.sh", [dir, name]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, `PASS ${name}`);
});

test("Rust mutations reject a should_panic harness they name and check the others", () => {
  const { dir, name } = withShouldPanicHarness(kaniFixture("failure"));
  const detected = runKani(dir, "mutate.py", [rustMutation(dir, name)]);
  assert.equal(detected.status, 0, detected.stdout + detected.stderr);
  includes(detected.stdout, "DETECTED guard");
  const rejected = runKani(dir, "mutate.py", [rustMutation(dir, "proofs::panics")]);
  assert.equal(rejected.status, 1);
  includes(rejected.stdout, "FAIL proofs::panics is marked #[kani::should_panic]");
});

// Add source to the fixture's crate, and give the harness's program the harness's own line and the lines that hold reaches.
function withSource({ dir, name }, source, reaches = []) {
  const mutations = rustMutation(dir, name), driver = join(dir, "driver.json");
  const text = rustSource(name) + source;
  writeFileSync(join(dir, "src/lib.rs"), text);
  const line = (part) => text.split("\n").findIndex((each) => each.includes(part)) + 1;
  const program = [`fn ${name.split("::").at(-1)}(`, ...reaches].map((part) => ["src/lib.rs", line(part)]);
  writeJson(driver, { ...JSON.parse(readFileSync(driver, "utf8")), reaches: { [name]: program } });
  return { dir, name, mutations, line };
}

const kaniClamp = "pub fn clamp(i: usize, len: usize) -> usize { if i < len { i } else { 0 } }";
const shippedClamp = "pub fn clamp(i: usize, _len: usize) -> usize { i }";
const shippedLimit = "const LIMIT: usize = 1024;";
const twoVersions = `#[cfg(kani)]
${kaniClamp}
#[cfg(not(kani))]
${shippedClamp}
#[cfg(not(kani))]
${shippedLimit}
`;
// The places where twoVersions ships other code than Kani compiles, as evidence and as printed lines.
function shippedPlaces(line) {
  const places = [shippedClamp, shippedLimit].map((code) => ({ file: "src/lib.rs", line: line(code), code: `#[cfg(not(kani))] ${code}` }));
  return { places, printed: places.map((place) => `DIFFERS ${place.file}:${place.line} under Kani: ${place.code}\n`).join("") };
}
const completeRust = (dir) =>
  runKani(dir, "complete.py", [join(dir, "src/lib.rs"), "--new", "--no-fixes", "--no-contract", "checker fixture", "--json"]);

test("a harness that reaches a function Kani compiles in place of the shipped one fails before verification", () => {
  const { dir, name, mutations, line } = withSource(kaniFixture("failure"), twoVersions, [kaniClamp]);
  const { places, printed } = shippedPlaces(line);
  const reason = `${name} checks clamp at src/lib.rs:${line(kaniClamp)}, which Kani compiles in place of the code that ships at ` +
    `src/lib.rs:${line(shippedClamp)}: #[cfg(not(kani))] ${shippedClamp}\n` +
    "Keep one version. If Kani needs a replacement, name it in the harness with #[kani::stub].";
  for (const [script, target, before] of [["kani-check.sh", dir, printed], ["mutate.py", mutations, ""]]) {
    const result = runKani(dir, script, [target]);
    assert.deepEqual([result.status, result.stdout], [1, `${before}FAIL ${reason}\n`], result.stderr);
  }
  const completion = completeRust(dir);
  assert.equal(completion.status, 1, completion.stdout + completion.stderr);
  const { checker } = JSON.parse(completion.stdout).checks;
  assert.deepEqual([checker.reason, checker.differs_under_kani], [reason, places]);
  excludes(calls(dir), "--export-json");
});

test("the Kani checker prints each other place where Kani compiles other code than the crate ships", () => {
  const { dir, name, line } = withSource(kaniFixture("failure"), twoVersions);
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const { places, printed } = shippedPlaces(line);
  assert.ok(result.stdout.startsWith(`${printed}PASS ${name} `), result.stdout);
  const completion = completeRust(dir);
  assert.equal(completion.status, 0, completion.stdout + completion.stderr);
  assert.deepEqual(JSON.parse(completion.stdout).checks.checker.differs_under_kani, places);
});

test("a harness inside a module that also ships passes unless it reaches a function with two versions", () => {
  const check = (reaches) => {
    const { dir, name } = withSource(kaniFixture(), "#[cfg(not(kani))]\nmod proofs { pub fn step(x: u8) -> u8 { x } }\n", reaches);
    const file = join(dir, "src/lib.rs");
    writeFileSync(file, readFileSync(file, "utf8").replace("mod proofs {", "mod proofs { pub fn step(x: u8) -> u8 { x + 1 }"));
    return { name, ...runKani(dir, "kani-check.sh", [dir]) };
  };
  const passing = check([]);
  assert.equal(passing.status, 0, passing.stdout + passing.stderr);
  includes(passing.stdout, "under Kani: #[cfg(not(kani))] mod proofs { pub fn step(x: u8) -> u8 { x } }\n");
  const failing = check(["mod proofs {"]);
  assert.equal(failing.status, 1, failing.stdout + failing.stderr);
  includes(failing.stdout, `FAIL ${failing.name} checks proofs::step at src/lib.rs:3, which Kani compiles in place of`);
});

test("the Kani checker fails when it cannot tell whether Kani compiles the code that ships", () => {
  const tool = (dir) => join(bundle(dir), "bin/goto-instrument");
  for (const { reason, config, source = "", change = () => {} } of [
    { reason: "goto-instrument cannot read the program of proofs::", change: (dir) => writeFileSync(tool(dir), "#!/bin/sh\necho 'no symbols' >&2\nexit 6\n") },
    { reason: "cannot execute goto-instrument: ", change: (dir) => rmSync(tool(dir)) },
    { reason: "Cargo left no record of the source files", config: { record: false } },
    { reason: "cannot tell whether Kani compiles the code that ships: ", source: "fn open() { cfg!(kani" },
  ]) {
    const { dir } = withSource(kaniFixture("success", config), twoVersions + source, [kaniClamp]);
    change(dir);
    const result = runKani(dir, "kani-check.sh", [dir]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, `FAIL ${reason}`);
    excludes(result.stderr, "Traceback");
    excludes(calls(dir), "--export-json");
  }
});

test("Rust mutation coverage reports harnesses no mutation targets", () => {
  const { dir, name } = kaniFixture("failure");
  writeJson(join(dir, "driver.json"), { version: KANI, harnesses: { [name]: 3, "proofs::other": 3 } });
  const mutations = rustMutation(dir, name);
  const result = runKani(dir, "mutate.py", [mutations]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "DETECTED guard");
  includes(result.stdout, "UNCOVERED proofs::other");
});

test("Kani limits each harness to five minutes unless KANI_HARNESS_TIMEOUT sets another limit", () => {
  const { dir } = kaniFixture();
  assert.equal(runKani(dir, "kani-check.sh", [dir]).status, 0);
  includes(calls(dir), "--harness-timeout 5m");
  assert.equal(runKani(dir, "kani-check.sh", [dir], { KANI_HARNESS_TIMEOUT: "90s" }).status, 0);
  includes(calls(dir), "--harness-timeout 90s");
  const zeros = `${"0".repeat(4300)}5m`;
  for (const [value, limit] of [["", "5m"], ["  ", "5m"], [" 2h\n", "2h"], ["+90", "+90"], [zeros, zeros]]) {
    const { dir: fresh } = kaniFixture();
    assert.equal(runKani(fresh, "kani-check.sh", [fresh], { KANI_HARNESS_TIMEOUT: value }).status, 0);
    includes(calls(fresh), `--harness-timeout ${limit} --export-json`);
  }
});

test("Kani reports a KANI_HARNESS_TIMEOUT that is not a positive Kani limit as unavailable before checking", () => {
  const { dir } = kaniFixture();
  for (const value of ["0", "0s", "+00", "1.5m", "-1s", "10min", "4294967296", "004294967296", "１０s"]) {
    const result = runKani(dir, "kani-check.sh", [dir], { KANI_HARNESS_TIMEOUT: value });
    assert.equal(result.status, 3, `${value}: ${result.stdout}${result.stderr}`);
    includes(result.stdout, `UNAVAILABLE KANI_HARNESS_TIMEOUT='${value}'`);
    excludes(result.stdout, "SUMMARY");
    excludes(result.stderr, "Traceback");
  }
  excludes(calls(dir), "--export-json");
  assert.equal(runKani(dir, "kani-check.sh", [dir], { KANI_HARNESS_TIMEOUT: "4294967295" }).status, 0);
  includes(calls(dir), "--harness-timeout 4294967295 --export-json");
});

test("Rust mutations and Kani setup report an unusable KANI_HARNESS_TIMEOUT as unavailable", () => {
  const { dir, name } = kaniFixture("failure");
  const mutations = rustMutation(dir, name);
  for (const [script, args] of [["mutate.py", [mutations]], ["setup.sh", ["rust"]]]) {
    const result = runKani(dir, script, args, { KANI_HARNESS_TIMEOUT: "0" });
    assert.equal(result.status, 3, `${script}: ${result.stdout}${result.stderr}`);
    includes(result.stdout, "UNAVAILABLE KANI_HARNESS_TIMEOUT='0'");
  }
  excludes(calls(dir), "--export-json");
});

// Structural fixes come before a longer limit: raising the limit alone repeated timeouts in agent runs (#457).
const timeoutRemedy = "harness limit; stub the standard-library function the formula comes from, or give the length "
  + "a concrete value or a small symbolic range, and raise KANI_HARNESS_TIMEOUT only when the harness is already as "
  + "small as its property allows";

test("Kani reports a harness that reaches its timeout with the limit in effect", () => {
  const { dir, name } = kaniFixture("timeout");
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, `FAIL ${name}`);
  includes(result.stdout, "within the 5m harness limit");
  includes(result.stdout, timeoutRemedy);
  excludes(result.stdout, "KANI_HARNESS_TIMEOUT=");
  excludes(result.stdout, "no property checks");
  for (const value of ["90s", "90", "+090"]) {
    includes(runKani(dir, "kani-check.sh", [dir], { KANI_HARNESS_TIMEOUT: value }).stdout, "within the 90s harness limit");
  }
});

// The recorded log holds real `Unwinding loop` lines: 6 from core's UTF-8 validation, 4 from CBMC's memcmp, which
// has no column, 3 from the hashbrown crate that the standard library vendors, 2 from a crate loop and 1 from memchr,
// and one `Not unwinding loop` line, which is not an unrolled iteration.
const unwound = "most unwound: core::str::validations::run_utf8_validation (6 iterations, standard library), "
  + "memcmp (4 iterations, CBMC library), hashbrown::raw::RawTableInner::find_inner (3 iterations, dependency)";
const stubRemedy = "; stub the first or its public caller, or give its input a concrete length";

function unwoundVerdict(outcome, log) {
  const { dir, name, report } = kaniFixture(outcome === "undetermined" ? "unwind" : outcome, { log });
  if (outcome === "undetermined") {
    const result = report.verification_results.results[0];
    result.checks = result.checks.filter((check) => check.category !== "unwind");
    writeJson(join(dir, "report.json"), report);
  }
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  return result.stdout.split("\n").find((line) => line.startsWith(`FAIL ${name}`));
}

for (const outcome of ["timeout", "unwind", "undetermined"]) {
  test(`Kani names the most unwound functions of a harness that ends with ${outcome}`, () => {
    const verdict = unwoundVerdict(outcome, join(logs, "kani-unwinding.log"));
    includes(verdict, unwound);
    excludes(verdict, "sum_to (");
    // The timeout message already names the stub, and an unwinding failure may need only a larger bound.
    (outcome === "undetermined" ? includes : excludes)(verdict, stubRemedy);
  });
}

// The loops CBMC unrolled beside a recursion are not what recursed. The failed recursion check names the function,
// and a stub by the function it replaces, as Kani 0.68.0 exported for a `from_utf8` stub that calls
// `String::from_utf8` (#469).
test("Kani names the function of a failed recursion check, not the unwound loops", () => {
  const verdict = unwoundVerdict("recursion", join(logs, "kani-unwinding.log"));
  includes(verdict, "recursion unwinding assertion in <alloc::string::String>::from_utf8 at src/lib.rs:11:13");
  excludes(verdict, "most unwound");
});

// Kani stops at the first failed recursion and leaves the others Undetermined, which may have ended in time.
test("Kani gives failure reasons only for failed bound checks", () => {
  const { dir, name, report } = kaniFixture("recursion");
  const checks = report.verification_results.results[0].checks;
  checks.push(
    { ...checks[0], id: 2, status: "Undetermined", function: "<Node as Walk>::walk" },
    { ...checks[0], id: 3, status: "Undetermined", category: "unwind", description: "unwinding assertion loop 0",
      location: { file: "src/lib.rs", line: 49, column: 9 } },
  );
  writeJson(join(dir, "report.json"), report);
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  const verdict = result.stdout.split("\n").find((line) => line.startsWith(`FAIL ${name}`));
  includes(verdict, `${recursionReason} in <alloc::string::String>::from_utf8 at src/lib.rs:11:13`);
  includes(verdict, "; recursion Undetermined: recursion unwinding assertion at src/lib.rs:11:13");
  includes(verdict, "; unwind Undetermined: unwinding assertion loop 0 at src/lib.rs:49:9");
  excludes(verdict, "Walk");
});

test("Kani names a crate loop on top without the stub remedy", () => {
  const log = join(fixture(), "crate.log");
  writeFileSync(log, readFileSync(join(logs, "kani-unwinding.log"), "utf8").split("\n")
    .filter((line) => line.includes("function sum_to ")).join("\n") + "\n");
  const verdict = unwoundVerdict("undetermined", log);
  includes(verdict, "most unwound: sum_to (2 iterations, crate code)");
  excludes(verdict, stubRemedy);
});

for (const [outcome, log] of [["failure", "kani-unwinding.log"], ["timeout", null]]) {
  test(`Kani names no unwound function for ${outcome}${log ? "" : " without loop lines"}`, () => {
    const { dir } = kaniFixture(outcome, log ? { log: join(logs, log) } : {});
    excludes(runKani(dir, "kani-check.sh", [dir]).stdout, "most unwound");
  });
}

test("a Rust mutation that reaches the harness timeout never counts as detected", () => {
  const { dir, name } = kaniFixture("timeout");
  const result = runKani(dir, "mutate.py", [rustMutation(dir, name)]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "within the 5m harness limit");
  includes(result.stdout, timeoutRemedy);
  excludes(result.stdout, "DETECTED");
});

// Kani 0.68.0 reports out_of_memory when the system kills CBMC and exit_code_6 when CBMC exits 6, each time without checks.
// The loops to stub follow the first one, as they follow a timeout.
for (const [exitStatus, reason, loops] of [
  ["out_of_memory", "Kani reports that the solver ran out of memory; stub the standard-library function the formula comes "
    + "from, or give the length a concrete value or a small symbolic range, and use a machine with more memory only when "
    + "the harness is already as small as its property allows", [unwound]],
  ["exit_code_6", "Kani returned no property checks; its solver ended with exit_code_6", []],
]) {
  test(`Kani names a solver that ended with ${exitStatus}, and the harness and a mutation get no verdict`, () => {
    const { dir, name, report } = kaniFixture("timeout", { log: join(logs, "kani-unwinding.log") });
    Object.assign(report.error_details[0], { error_type: "verification_failure", failed_properties_type: "Other", exit_status: exitStatus });
    writeJson(join(dir, "report.json"), report);
    const mutated = runKani(dir, "mutate.py", [rustMutation(dir, name)]);
    assert.equal(mutated.status, 1, mutated.stdout + mutated.stderr);
    includes(mutated.stdout, "did not reach a verdict");
    includes(mutated.stdout, `verification did not complete: ${reason}`);
    excludes(mutated.stdout, "DETECTED");

    rmSync(join(dir, "baseline.json"));
    const checked = runKani(dir, "complete.py", [join(dir, "src/lib.rs"), "--new", "--no-fixes", "--json", "--no-contract", "fixture"]);
    assert.equal(checked.status, 1, checked.stdout + checked.stderr);
    const [harness] = JSON.parse(checked.stdout).checks.checker.harnesses;
    assert.equal(harness.status, "inconclusive");
    assert.deepEqual(harness.reasons, [`verification did not complete: ${reason}`, ...loops]);
  });
}

for (const outcome of ["unwind", "recursion"]) {
  test(`an insufficient Rust ${outcome} bound never counts as a detected mutation`, () => {
    const { dir, name } = kaniFixture(outcome);
    const mutations = rustMutation(dir, name, "loop");
    const result = runKani(dir, "mutate.py", [mutations]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "did not reach a verdict");
    includes(result.stdout, outcome === "unwind" ? "bound too low" : recursionReason);
    excludes(result.stdout, "DETECTED");
  });
}

// The checks that Kani 0.68.0 fails for limits of its own. The first two come from a call to a foreign function, without
// and with the unstable c-ffi feature, and the third from the unstable shadow memory.
for (const [label, category, description] of [
  ["a construct Kani does not support", "unsupported_construct", 'call to foreign "C" function `clock` is not currently supported by Kani'],
  ["a function without a definition", "assertion", "Function `clock` with missing definition is unreachable"],
  ["the size limit of Kani's shadow memory", "assertion", "The object size exceeds the maximum size supported by Kani's shadow memory model (64)"],
]) {
  test(`a Rust mutation that reaches ${label} never counts as detected`, () => {
    const { dir, name, report } = kaniFixture("failure");
    Object.assign(report.verification_results.results[0].checks[0], { category, description });
    writeJson(join(dir, "report.json"), report);
    const result = runKani(dir, "mutate.py", [rustMutation(dir, name)]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "did not reach a verdict");
    includes(result.stdout, description);
    excludes(result.stdout, "DETECTED");
  });
}

for (const incomplete of [
  { category: "unwind", status: "Failure" },
  { category: "assertion", status: "Undetermined" },
  { category: "cover", status: "Success" },
  { category: "assertion", status: "Satisfied" },
]) {
  test(`Rust mutation rejects a counter-example accompanied by ${incomplete.category} ${incomplete.status}`, () => {
    const { dir, name, report } = kaniFixture("failure");
    const checks = report.verification_results.results[0].checks;
    checks.push({ ...checks[0], ...incomplete, id: 2 });
    writeJson(join(dir, "report.json"), report);
    const mutations = rustMutation(dir, name, "incomplete");
    const result = runKani(dir, "mutate.py", [mutations]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "did not reach a verdict");
    excludes(result.stdout, "DETECTED");
  });
}

for (const script of ["kani-check.sh", "mutate.py"]) {
  const target = (dir, name) => (script === "mutate.py" ? rustMutation(dir, name) : dir);

  test(`Kani ${script} reports a driver lost after discovery as a failed check`, () => {
    const { dir, name } = kaniFixture("failure", { deleteDriverAfterList: true });
    const result = runKani(dir, script, [target(dir, name)]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "cannot execute Kani");
    excludes(result.stdout, "DETECTED");
    excludes(result.stderr, "Traceback");
  });

  test(`Kani ${script} keeps a relative home valid in temporary work directories`, () => {
    const { dir, name } = kaniFixture(script === "mutate.py" ? "failure" : "success", { expectResolvedHome: true });
    const result = runKani(dir, script, [target(dir, name)], { KANI_HOME: relative(process.cwd(), join(dir, "kani")) });
    assert.equal(result.status, 0, result.stdout + result.stderr + calls(dir));
    excludes(calls(dir), "auto-install");
    includes(result.stdout, script === "mutate.py" ? "DETECTED guard" : "SUMMARY 1 of 1 harnesses passed");
  });

  test(`Kani ${script} bypasses a shadowed auto-installing cargo-kani wrapper`, () => {
    const { dir, name } = kaniFixture(script === "mutate.py" ? "failure" : "success");
    command(dir, "cargo-kani", 'echo auto-install >> "$TASK_TRACE"; exit 99');
    command(dir, "cargo", 'cargo-kani "$@"');
    const result = runKani(dir, script, [target(dir, name)]);
    assert.equal(result.status, 0, result.stdout + result.stderr + calls(dir));
    excludes(calls(dir), "auto-install");
  });
}

test("the Rust checker does not treat a crate argument as a readiness command", () => {
  const dir = kaniBundle();
  const result = runKani(dir, "kani-check.sh", ["--ready"]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "Cargo.toml is missing");
  excludes(result.stdout, "READY");
  excludes(result.stdout, "SUMMARY");
});

for (const reachable of [false, true]) {
  test(`Kani requires a cover even with ${reachable ? "successful" : "unreachable"} assertions`, () => {
    const { dir, report } = kaniFixture();
    report.verification_results.results[0].checks = report.verification_results.results[0].checks
      .filter((check) => check.category !== "cover")
      .map((check) => ({ ...check, status: reachable ? "Success" : "Unreachable" }));
    writeJson(join(dir, "report.json"), report);
    const result = runKani(dir, "kani-check.sh", [dir]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "no satisfied kani::cover! witness");
  });
}

for (const script of ["kani-check.sh", "mutate.py"]) {
  test(`Kani ${script} rejects safety success before an unreachable property without a cover`, () => {
    const { dir, name, report } = kaniFixture();
    const checks = report.verification_results.results[0].checks;
    report.verification_results.results[0].checks = [
      { ...checks[0], status: "Success", category: "assertion", description: "attempt to add with overflow" },
      { ...checks[0], id: 2, status: "Unreachable", category: "assertion", description: "assertion failed: next > 0" },
    ];
    writeJson(join(dir, "report.json"), report);
    const result = runKani(dir, script, [script === "mutate.py" ? rustMutation(dir, name) : dir]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "no satisfied kani::cover! witness");
    excludes(result.stdout, "DETECTED");
  });
}

for (const outcome of ["unsat", "unreachable"]) {
  test(`an existing cover becoming ${outcome} detects a mutation only after the original passes`, () => {
    const { dir, name } = kaniFixture(outcome);
    const result = runKani(dir, "mutate.py", [rustMutation(dir, name)]);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    includes(result.stdout, "DETECTED guard");
    assert.equal(calls(dir).split("--export-json").length - 1, 2);
  });
}

for (const outcome of ["failure", "unwind", "timeout"]) {
  test(`Rust mutations reject an original harness with ${outcome} before mutating`, () => {
    const { dir, name } = kaniFixture("failure");
    const mutations = rustMutation(dir, name);
    writeFileSync(join(dir, "baseline.json"), readFileSync(join(logs, `kani-${outcome}.json`)));
    const result = runKani(dir, "mutate.py", [mutations]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, `unmutated Rust harness '${name}' did not pass`);
    excludes(result.stdout, "DETECTED");
    assert.equal(calls(dir).split("--export-json").length - 1, 1);
    if (outcome === "failure") includes(result.stdout, "Concrete playback unit test fixture");
    else excludes(calls(dir), "concrete-playback");
  });
}

test("Rust mutation coverage includes all harnesses in its file and excludes unrelated files", () => {
  const { dir, name } = kaniFixture("failure");
  const mutations = rustMutation(dir, name);
  writeJson(join(dir, "driver.json"), {
    version: KANI,
    harnesses: { [name]: 3, "same_file::other": 3, "another_file::proof": 3 },
    harnessSources: { "another_file::proof": "src/other.rs" },
  });
  const result = runKani(dir, "mutate.py", [mutations]);
  assert.equal(result.status, 1, result.stdout + result.stderr);
  includes(result.stdout, "UNCOVERED same_file::other");
  excludes(result.stdout, "UNCOVERED another_file::proof");
});

test("Rust mutations may explicitly target a harness declared in another file", () => {
  const { dir, name } = kaniFixture("failure");
  const mutations = rustMutation(dir, name);
  writeJson(join(dir, "driver.json"), {
    version: KANI, harnesses: { [name]: 3, "unrelated::proof": 3 },
    harnessSources: { [name]: "src/proofs.rs", "unrelated::proof": "src/other.rs" },
  });
  const result = runKani(dir, "mutate.py", [mutations]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "DETECTED guard");
  excludes(result.stdout, "UNCOVERED");
});

for (const script of ["kani-check.sh", "mutate.py"]) {
  test(`Kani ${script} keeps E0658 diagnostics when toolchain metadata is missing`, () => {
    const { dir, name } = kaniFixture("success", { listError: "error[E0658]: use of unstable feature at src/lib.rs:7" });
    rmSync(join(bundle(dir), "rust-toolchain-version"));
    const result = runKani(dir, script, [script === "mutate.py" ? rustMutation(dir, name) : dir]);
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(result.stdout, "error[E0658]");
    includes(result.stdout, "src/lib.rs:7");
    includes(result.stdout, "version metadata unavailable");
    excludes(result.stderr, "Traceback");
  });
}

test("Kani codegen discovery and verification enable stubs and leave list reports untouched", () => {
  const { dir } = kaniFixture();
  writeFileSync(join(dir, "kani-list.json"), "existing report\n");
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const invocations = calls(dir).trim().split("\n").filter((line) => line.includes("--target-dir"));
  assert.equal(invocations.length, 2);
  for (const invocation of invocations) includes(invocation, "-Z stubbing");
  includes(invocations[0], "--only-codegen");
  assert.equal(readFileSync(join(dir, "kani-list.json"), "utf8"), "existing report\n");
});

test("Kani metadata discovery preserves the standard-harness filter", () => {
  const { dir, name } = kaniFixture();
  writeJson(join(dir, "driver.json"), {
    version: KANI, harnesses: { [name]: 3 },
    metadata: { proof_harnesses: [
      { pretty_name: name, original_file: "src/lib.rs", original_start_line: 1, attributes: { kind: "Proof", unwind_value: 3 } },
      { pretty_name: "contract", original_file: "src/lib.rs", original_start_line: 1, attributes: { kind: { ProofForContract: { target_fn: "target" } } } },
    ] },
  });
  const result = runKani(dir, "kani-check.sh", [dir]);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "SUMMARY 1 of 1 harnesses passed");
  excludes(calls(dir), "--harness contract");
});

test("installed caller checks remain unavailable without Kani", () => {
  const dir = fixture();
  mkdirSync(join(dir, "src"));
  const example = new URL("../skills/formal-verify/examples/kani-caller/", import.meta.url);
  for (const file of ["Cargo.toml", "src/lib.rs", "src/lib.mutations"]) {
    writeFileSync(join(dir, file), readFileSync(new URL(file, example)));
  }
  for (const [script, target] of [["kani-check.sh", dir], ["mutate.py", join(dir, "src/lib.mutations")]]) {
    const result = run(dir, script, [target], { KANI_HOME: join(dir, "absent-kani") });
    assert.equal(result.status, 3, result.stdout + result.stderr);
    excludes(result.stdout, "DETECTED");
    excludes(result.stdout, "PASS proofs::");
  }
});
