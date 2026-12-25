// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { chmodSync, existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { assertProcessStopped, command, excludes, fakeEverystate, fakeTlc, fixture, includes, locales, logs, removeFixtures, root, run, runPython, scripts, statePredicate, tlcSuccess, untimed } from "./helpers.mjs";

afterEach(removeFixtures);

test("TLC setup names the release to fetch when the pinned JAR is missing, without downloading it", () => {
  const dir = fixture();
  command(dir, "curl", 'echo download >> "$TASK_TRACE"; exit 99');
  const result = run(dir, "setup.sh", ["tla"], { TLC_CACHE: join(dir, "cache") });
  assert.equal(result.status, 3);
  includes(result.stdout, "UNAVAILABLE " + join(dir, "cache/tla2tools-v1.7.4.jar") + " is missing");
  includes(result.stdout, "https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4");
  assert.equal(existsSync(join(dir, "calls")), false);
  assert.equal(existsSync(join(dir, "cache")), false);
});

test("TLC setup rejects a cached JAR that does not match the pin", () => {
  const dir = fixture();
  mkdirSync(join(dir, "cache"));
  writeFileSync(join(dir, "cache/tla2tools-v1.7.4.jar"), "truncated");
  const result = run(dir, "setup.sh", ["tla"], { TLC_CACHE: join(dir, "cache") });
  assert.equal(result.status, 3);
  includes(result.stdout, "UNAVAILABLE ");
  includes(result.stdout, "has sha256");
});

test("the global setup skill selects the pinned JAR even when verification uses everystate or TLC_JAR", () => {
  const skill = readFileSync(join(root, "skills/setup/SKILL.md"), "utf8");
  assert.match(skill, /^\s*TLC_ENGINE=tlc TLC_JAR= bash <skill-dir>\/scripts\/setup\.sh tla$/m);
});

test("an unversioned custom TLC JAR is identified by its digest in text and HTML", () => {
  const dir = fixture();
  const jar = join(dir, "custom.jar");
  const report = join(dir, "report.html");
  writeFileSync(jar, "unversioned build");
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun one |\n");
  const java = command(dir, "unversioned-java", [
    '[ "$1" = "-version" ] && exit 0',
    '[[ "$*" == *"-help"* ]] && { echo "TLC - provides model checking"; exit 1; }',
    tlcSuccess(),
  ].join("\n"));
  const result = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], { JAVA: java, TLC_JAR: jar, TLC_HTML_REPORT: report });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const digest = createHash("sha256").update(readFileSync(jar)).digest("hex");
  const label = `TLC (custom JAR, version unreported, sha256 ${digest})`;
  assert.equal(result.stdout.split("\n")[0], "ENGINE " + label);
  includes(readFileSync(report, "utf8"), `<span>Engine: <code>${label}</code></span>`);
});

test("TLC verification reports a supplied JAR that does not exist", () => {
  const dir = fixture();
  const matrix = join(dir, "empty.matrix");
  writeFileSync(matrix, "");
  const result = run(dir, "tlc-matrix.sh", [matrix], { TLC_JAR: join(dir, "absent.jar") });
  assert.equal(result.status, 3);
  includes(result.stdout, "UNAVAILABLE ");
  includes(result.stdout, "does not exist");
});

test("TLC that cannot listen on a local port is unavailable to setup and to the matrix and mutation runners", () => {
  const dir = fixture();
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x' = x + 1\nSmall == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nrun n=4 | N=4\nrun n=5 | N=5\n");
  writeFileSync(join(dir, "One.mutations"), "mutation skip\ndetects Small\n- x + 1\n+ x + 2\n");
  // TLC 1.7.4's output when a sandbox denies binding a socket.
  const java = fakeTlc(dir, [
    'echo run >> "$TASK_TRACE"',
    'echo "Error: TLC threw an unexpected exception."',
    'echo "The exception was a java.util.concurrent.ExecutionException"',
    'echo ": java.rmi.server.ExportException: Listen failed on port: 0; nested exception is: "',
    'printf "\\tjava.net.SocketException: Operation not permitted\\n"',
    'exit 255',
  ].join("\n"));
  const unavailable = "UNAVAILABLE TLC could not listen on a local port (java.rmi.server.ExportException), which it needs even on one machine; "
    + "run the check where processes may listen on localhost, such as outside a sandbox that denies network binding, "
    + "or with TLC_ENGINE=everystate, which opens no port";
  for (const [script, file] of [["tlc-matrix.sh", "One.matrix"], ["mutate.py", "One.mutations"]]) {
    const result = run(dir, script, [join(dir, file)], { JAVA: java, TLC_JAR: join(dir, "tools.jar") });
    assert.equal(result.status, 3, result.stdout + result.stderr);
    assert.equal(result.stdout, `ENGINE TLC 2.19 (custom JAR)\n${unavailable}\n`);
  }
  // Setup finds it with a one-state model, before the agent writes one, and removes that model.
  const tmp = join(dir, "tmp");
  const setup = run(dir, "setup.sh", ["tla"], { JAVA: java, TLC_JAR: join(dir, "tools.jar"), TMPDIR: tmp });
  assert.equal(setup.status, 3, setup.stdout + setup.stderr);
  assert.equal(setup.stdout, `${unavailable}\n`);
  assert.deepEqual(readdirSync(tmp), []);
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "run\nrun\nrun\n");
});

test("TLC setup checks one model, warns of low space once and leaves nothing in TMPDIR", () => {
  const dir = fixture();
  const tmp = join(dir, "tmp");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, `echo run >> "$TASK_TRACE"\n${tlcSuccess()}`);
  const result = run(dir, "setup.sh", ["tla"], { JAVA: java, TLC_JAR: join(dir, "tools.jar"), TMPDIR: tmp, FORMAL_MIN_FREE_GIB: "999999" });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.ok(result.stdout.startsWith(`READY TLC ${join(dir, "tools.jar")}\n`), result.stdout);
  includes(result.stdout, "\nWARN low free space");
  excludes(result.stderr, "WARN");
  assert.equal(readFileSync(join(dir, "calls"), "utf8"), "run\n");
  assert.deepEqual(readdirSync(tmp), []);
});

test("TLC setup reports a Java that does not run, and a JAR from which TLC does not start", () => {
  const dir = fixture();
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const noTlc = command(dir, "no-tlc", '[ "$1" = -version ] && exit 0\necho "Error: Could not find or load main class tlc2.TLC"; exit 1');
  for (const [java, reason] of [
    [join(dir, "absent-java"), "absent-java has no runtime; install a JDK"],
    [command(dir, "no-runtime", "exit 1"), "no-runtime has no runtime; install a JDK"],
    [noTlc, `tlc2.TLC cannot run from ${join(dir, "tools.jar")}`],
  ]) {
    const result = run(dir, "setup.sh", ["tla"], { JAVA: java, TLC_JAR: join(dir, "tools.jar") });
    assert.equal(result.status, 3, result.stdout + result.stderr);
    assert.ok(result.stdout.startsWith("UNAVAILABLE "), result.stdout);
    includes(result.stdout, reason);
  }
  const result = run(dir, "setup.sh", ["tla"], { JAVA: noTlc, TLC_JAR: join(dir, "tools.jar") });
  includes(result.stdout, "\nError: Could not find or load main class tlc2.TLC\n");
  const timeout = run(dir, "setup.sh", ["tla"], { TLC_JAR: join(dir, "tools.jar"), TLC_TIMEOUT: "bogus" });
  assert.equal(timeout.status, 3, timeout.stdout + timeout.stderr);
  assert.ok(timeout.stdout.startsWith("UNAVAILABLE TLC_TIMEOUT="), timeout.stdout);
});

test("TLC setup adds what an installed Java said when it cannot start, and nothing for an absent one", () => {
  const dir = fixture();
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  // What a JDK 21 prints under a JAVA_TOOL_OPTIONS written for an older release.
  const refused = command(dir, "refused", [
    `echo "Unrecognized VM option 'UseConcMarkSweepGC'" >&2`,
    'echo "Error: Could not create the Java Virtual Machine." >&2',
    "exit 1",
  ].join("\n"));
  const killed = command(dir, "killed", "kill -KILL $$");
  const denied = command(dir, "denied", "exit 0");
  chmodSync(denied, 0o644);
  // macOS has a java that prints this when no JDK is installed. A locale without the apostrophe must not change the status.
  const stub = command(dir, "stub", 'echo "The operation couldn’t be completed." >&2; exit 1');
  for (const [java, said, locale] of [
    [refused, `${refused} -version exited 1\nUnrecognized VM option 'UseConcMarkSweepGC'\nError: Could not create the Java Virtual Machine.\n`],
    [killed, `${killed} -version exited -9\n`],
    [denied, `[Errno 13] Permission denied: '${denied}'\n`],
    [join(dir, "absent-java"), ""],
    [stub, `${stub} -version exited 1\nThe operation couldn’t be completed.\n`, { PYTHONUTF8: "1" }],
    [stub, `${stub} -version exited 1\nThe operation couldn\ufffd\ufffd\ufffdt be completed.\n`, locales[0]],
  ]) {
    const result = run(dir, "setup.sh", ["tla"], { JAVA: java, TLC_JAR: join(dir, "tools.jar"), ...locale });
    assert.equal(result.status, 3, result.stdout + result.stderr);
    assert.equal(result.stdout, `UNAVAILABLE ${java} has no runtime; install a JDK and set JAVA to its java binary\n${said}`);
  }
});

test("TLC setup is unavailable when TLC prints its help but cannot check a model", () => {
  const dir = fixture();
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  for (const body of [
    'echo "java.lang.InternalError: Error loading java.security file"; exit 1',
    'echo "java.lang.InternalError: Error loading java.security file"',
  ]) {
    const java = fakeTlc(dir, body);
    const result = run(dir, "setup.sh", ["tla"], { JAVA: java, TLC_JAR: join(dir, "tools.jar") });
    assert.equal(result.status, 3, result.stdout + result.stderr);
    assert.equal(result.stdout, `UNAVAILABLE TLC did not complete a one-state model with ${java} and ${join(dir, "tools.jar")}\n`
      + "java.lang.InternalError: Error loading java.security file\n");
  }
  const killed = fakeTlc(dir, "kill -KILL $$");
  const silent = run(dir, "setup.sh", ["tla"], { JAVA: killed, TLC_JAR: join(dir, "tools.jar") });
  assert.equal(silent.status, 3, silent.stdout + silent.stderr);
  assert.equal(silent.stdout, `UNAVAILABLE TLC did not complete a one-state model with ${killed} and ${join(dir, "tools.jar")}\nTLC exited -9\n`);
  const slow = run(dir, "setup.sh", ["tla"], {
    JAVA: fakeTlc(dir, "sleep 30"), TLC_JAR: join(dir, "tools.jar"), TLC_TIMEOUT: "1s",
  });
  assert.equal(slow.status, 3, slow.stdout + slow.stderr);
  assert.equal(slow.stdout, "UNAVAILABLE TLC did not finish a one-state model within 1s; set TLC_TIMEOUT to change the limit\n");
});

test("TLC setup accepts a JAR whose TLC prints its help and exits non-zero", () => {
  const dir = fixture();
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = command(dir, "help-java", `[ "$1" = -version ] && exit 0
if [[ "$*" == *" -help" ]]; then echo "TLC - provides model checking and simulation"; exit 1; fi
${tlcSuccess()}`);
  const result = run(dir, "setup.sh", ["tla"], { JAVA: java, TLC_JAR: join(dir, "tools.jar") });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "READY TLC " + join(dir, "tools.jar"));
});

test("TLC setup accepts a Java whose output is not UTF-8", () => {
  const dir = fixture();
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = command(dir, "latin1-java", "printf 'Picked up _JAVA_OPTIONS: -Dx=\\351\\n' >&2\n[ \"$1\" = -version ] && exit 0\n"
    + `if [[ "$*" == *" -help" ]]; then echo "TLC - provides model checking and simulation"; exit 0; fi\n${tlcSuccess()}`);
  const result = run(dir, "setup.sh", ["tla"], { JAVA: java, TLC_JAR: join(dir, "tools.jar") });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "READY TLC " + join(dir, "tools.jar"));
});

test("TLC setup accepts an explicitly supplied local JAR", () => {
  const dir = fixture();
  const jar = join(dir, "local tools.jar");
  writeFileSync(jar, "user supplied");
  const result = run(dir, "setup.sh", ["tla"], { JAVA: fakeTlc(dir, tlcSuccess()), TLC_JAR: jar });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  includes(result.stdout, "READY TLC " + jar);
});

test("invalid TLC_ENGINE values exit 3 with UNAVAILABLE across setup, matrix, and mutate before report checks", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x + 1\nSmall == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "One.mutations"), "mutation m\ndetects Small\n- x + 1\n+ x\n");
  for (const [script, args] of [
    ["setup.sh", ["tla"]],
    ["tlc-matrix.sh", [join(dir, "One.matrix")]],
    ["mutate.py", [join(dir, "One.mutations")]],
  ]) {
    const res = run(dir, script, args, {
      TLC_ENGINE: "bogus\nengine",
      TLC_HTML_REPORT: join(dir, "missing", "report.html"),
    });
    assert.equal(res.status, 3, res.stdout + res.stderr);
    assert.equal(res.stdout, "UNAVAILABLE TLC_ENGINE='bogus\\nengine' is not supported; use 'tlc' or 'everystate'\n");
    excludes(res.stdout, "TLC_HTML_REPORT");
  }
});

test("everystate readiness checks version floor without requiring Java or tla2tools.jar", () => {
  const dir = fixture();
  const missing = run(dir, "setup.sh", ["tla"], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: join(dir, "no-such-everystate"),
    JAVA: join(dir, "no-such-java"),
    TLC_CACHE: join(dir, "empty-cache"),
  });
  assert.equal(missing.status, 3);
  includes(missing.stdout, "UNAVAILABLE ");
  includes(missing.stdout, "cannot run");

  const failing = run(dir, "setup.sh", ["tla"], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: command(dir, "bad-exit", 'echo "boom" >&2; exit 2'),
    JAVA: join(dir, "no-such-java"),
  });
  assert.equal(failing.status, 3);
  includes(failing.stdout, "UNAVAILABLE ");
  includes(failing.stdout, "--version failed");
  includes(failing.stdout, "boom");
  const killed = run(dir, "setup.sh", ["tla"], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: command(dir, "killed-everystate", "kill -KILL $$"),
    JAVA: join(dir, "no-such-java"),
  });
  assert.equal(killed.status, 3);
  includes(killed.stdout, "--version failed (exit -9); ");

  const garbage = run(dir, "setup.sh", ["tla"], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: command(dir, "not-everystate", 'echo "something else 1.0"'),
    JAVA: join(dir, "no-such-java"),
  });
  assert.equal(garbage.status, 3);
  includes(garbage.stdout, "did not report an everystate version");

  const old = run(dir, "setup.sh", ["tla"], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: command(dir, "old-es", 'echo "everystate 0.4.5"'),
    JAVA: join(dir, "no-such-java"),
  });
  assert.equal(old.status, 3);
  includes(old.stdout, "is everystate 0.4.5, want 0.4.6 or later");

  const ok = run(dir, "setup.sh", ["tla"], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: fakeEverystate(dir, 'echo run >> "$TASK_TRACE"', "0.4.6"),
    JAVA: join(dir, "no-such-java"),
    TLC_CACHE: join(dir, "empty-cache"),
  });
  assert.equal(ok.status, 0, ok.stdout + ok.stderr);
  includes(ok.stdout, `READY everystate 0.4.6 ${join(dir, "bin", "everystate")}`);
  // everystate opens no port, so its setup checks no model.
  assert.equal(existsSync(join(dir, "calls")), false);

  const newer = run(dir, "setup.sh", ["tla"], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: command(dir, "es-newer", 'echo "everystate 0.5.0"'),
    JAVA: join(dir, "no-such-java"),
    TLC_CACHE: join(dir, "empty-cache"),
  });
  assert.equal(newer.status, 0, newer.stdout + newer.stderr);
  includes(newer.stdout, `READY everystate 0.5.0 ${join(dir, "bin", "es-newer")}`);
});

test("everystate's answers about a state predicate checked as a property fail the run in each release", () => {
  for (const [version, answer] of [["0.4.6", statePredicate["everystate 0.4.6"]], ["0.4.12", statePredicate.tlc]]) {
    const dir = fixture();
    writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
    writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck PROPERTIES Small\nrun n=4 | N=4\n");
    const result = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")],
      { TLC_ENGINE: "everystate", EVERYSTATE: fakeEverystate(dir, tlcSuccess(), version), FAKE_LEVEL: answer });
    assert.equal(result.status, 1, result.stdout + result.stderr);
    includes(untimed(result.stdout), "FAIL One n=4 in <t>s: everystate checks a state predicate under PROPERTIES in the initial states only; "
      + "check Small under INVARIANTS\n");
  }
});

test("TLC_ENGINE=everystate runs native CLI with -lncheck final, no Java/JAR, and engine provenance in SUMMARY", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), [
    "spec One.tla",
    "check INVARIANTS Small",
    "reach Full | n=1",
    "run n=1 | N=1",
  ].join("\n") + "\n");
  const es = fakeEverystate(dir, [
    'printf "%s\\n" "$*" >> "$TASK_TRACE"',
    'for last; do :; done',
    'run_dir=$(dirname "$last")',
    '[ ! -d "$run_dir/java" ] || { echo "unexpected java tmpdir" >&2; exit 99; }',
    'if grep -q "^INVARIANT Reach" "$run_dir/MC.cfg"; then',
    '  name=$(sed -n "s/^INVARIANT //p" "$run_dir/MC.cfg")',
    `  sed "s/ReachNegated/$name/g" ${JSON.stringify(join(logs, "tlc-reach.log"))}`,
    '  exit 12',
    'fi',
    tlcSuccess(12, 7),
  ].join("\n"));
  const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: es,
    JAVA: join(dir, "no-such-java"),
    TLC_CACHE: join(dir, "empty-cache"),
    TLC_WORKERS: "3",
  });
  assert.equal(res.status, 0, res.stdout + res.stderr);
  includes(res.stdout, "PASS One n=1 7 distinct states found");
  includes(res.stdout, "PASS One reach Full n=1: shortest trace 2 states (1 transitions)");
  includes(res.stdout, "SUMMARY 1 of 1 runs passed, 1 of 1 reach checks passed, 7 distinct states in total (everystate 0.4.6)");
  const calls = readFileSync(join(dir, "calls"), "utf8").trim().split("\n");
  assert.equal(calls.length, 2);
  includes(calls[0], "-workers 3");
  includes(calls[0], "-lncheck final");
  excludes(calls[0], "-deadlock");
  excludes(calls[0], "-cp");
  excludes(calls[0], "-metadir");
  excludes(calls[0], "-cleanup");
  includes(calls[1], "-workers 1");
  includes(calls[1], "-deadlock");
  includes(calls[1], "-lncheck final");
});

// TLC_TIMEOUT's deadline is set before the binary starts, so on a loaded machine one second can pass before the fake
// writes its pid. Every processes.guarded call, the `everystate --version` probe included, hands its process on only once
// the fake has written that process's pid to TASK_PID_FILE or the process has ended, so the limit stops a binary that
// ran. The deadline is unchanged. After 30 s the process is handed on anyway.
function tlcAfterStart(dir, args, extra) {
  const program = [
    "import sys, time",
    "from pathlib import Path",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import processes, runner, tlc",
    "guarded = processes.guarded",
    `pid_file = Path(${JSON.stringify(extra.TASK_PID_FILE)})`,
    "def wrote_pid(process):",
    "    try:",
    "        return pid_file.read_text().strip() == str(process.pid)",
    "    except FileNotFoundError:",
    "        return False",
    "def guarded_after_start(command, body, **options):",
    "    def after_start(process):",
    "        give_up = time.monotonic() + 30",
    "        while process.poll() is None and time.monotonic() < give_up and not wrote_pid(process):",
    "            time.sleep(0.01)",
    "        return body(process)",
    "    return guarded(command, after_start, **options)",
    "processes.guarded = guarded_after_start",
    `sys.argv = ${JSON.stringify(["tlc.py", ...args])}`,
    "runner.run(tlc.main)",
  ].join("\n");
  return spawnSync("python3", ["-B", "-c", program], {
    encoding: "utf8",
    env: {
      ...process.env,
      PATH: join(dir, "bin") + ":" + process.env.PATH,
      JAVA: command(dir, "java", "exit 0"),
      TLC_JAR: "",
      TASK_TRACE: join(dir, "calls"),
      ...extra,
    },
  });
}

test("everystate timeouts stop the binary, report everystate in messages, and forward progress with [everystate]", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nreach Full | n=1\nrun n=1 | N=1\n");
  const pidFile = join(dir, "child.pid");
  const es = fakeEverystate(dir, [
    'echo "Progress(5) at 2026-12-01 00:00:01: 200 states generated"',
    'echo "$$" > "$TASK_PID_FILE"',
    'exec sleep 30',
  ].join("\n"));
  const timedOut = tlcAfterStart(dir, [join(dir, "One.matrix")], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: es,
    JAVA: join(dir, "no-such-java"),
    TLC_TIMEOUT: "1s",
    TASK_PID_FILE: pidFile,
  });
  assert.equal(timedOut.status, 1, timedOut.stderr);
  includes(untimed(timedOut.stdout), "FAIL One n=1 in <t>s: everystate timed out after 1s; set TLC_TIMEOUT to change the limit");
  includes(timedOut.stdout, "FAIL One reach Full n=1: everystate did not complete the reach check");
  const pid = Number(readFileSync(pidFile, "utf8").trim());
  assertProcessStopped(pid);

  const progressEs = fakeEverystate(dir, [
    'echo "Progress(9) at 2026-12-01 00:00:01: 400 states generated, 200 distinct states found, 10 states left on queue."',
    'sleep 0.25',
    tlcSuccess(400, 200),
  ].join("\n"));
  const script = [
    "import sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import tlc, tlc_engines",
    "tlc_engines.PROGRESS_DELAY = 0.05",
    "tlc_engines.PROGRESS_INTERVAL = 0.05",
    `sys.argv = ['tlc.py', ${JSON.stringify(join(dir, "One.matrix"))}]`,
    "sys.exit(tlc.main())",
  ].join("; ");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  const streamed = spawnSync("python3", ["-B", "-c", script], {
    cwd: root,
    encoding: "utf8",
    env: { ...process.env, TLC_ENGINE: "everystate", EVERYSTATE: progressEs, JAVA: join(dir, "no-such-java") },
  });
  assert.equal(streamed.status, 0, streamed.stderr + streamed.stdout);
  assert.equal(untimed(streamed.stdout), "ENGINE everystate 0.4.6\nPASS One n=1 200 distinct states found in <t>s\nPASS One actions: every action everystate lists fired in some run\nSUMMARY 1 of 1 runs passed, 200 distinct states in total (everystate 0.4.6)\n");
  assert.match(streamed.stderr, /\[everystate\] One n=1: \d+s elapsed: Progress\(9\)/);
});

test("tlc_results.violation accepts both TLC 2.19 and named temporal violation lines", () => {
  const script = [
    "import json, sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import tlc_results",
    "cases = [",
    "  'Error: Temporal properties were violated.',",
    "  'Error: Temporal property Live was violated.',",
    "  'Error: Temporal properties Live, Fair were violated.',",
    "  'Error: Temporal property was violated.',",
    "]",
    "print(json.dumps([None if v is None else v.kind for v in (tlc_results.violation(c) for c in cases)]))",
  ].join("\n");
  const result = runPython(script);
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout), ["Temporal", "Temporal", "Temporal", null]);
});
