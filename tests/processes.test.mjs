// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { assertProcessStopped, command, fakeTlc, fixture, includes, isStopped, locales, logs, processesWhere, removeFixtures, root, runPython, scripts, waitFor } from "./helpers.mjs";

afterEach(removeFixtures);

// Only a hung run reaches this bound, so it leaves a loaded machine time to start Python and the processes under test.
const HANG_GUARD = 60000;

test("progress follows Python's redirected stderr", () => {
  const script = [
    "import contextlib, io, processes",
    "with contextlib.redirect_stderr(io.StringIO()) as capture:",
    "    processes.report_progress('checking λ')",
    "print(capture.getvalue(), end='')",
  ].join("\n");
  const result = spawnSync("python3", ["-B", "-c", script], { cwd: scripts, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout, "checking λ\n");
  assert.equal(result.stderr, "");
});

test("a script whose output streams are closed keeps its exit status", () => {
  for (const [closed, ...args] of [
    [">&-", "compare-steps.py"],
    [">&-", "complete.py"],
    [">&-", "lean.py"],
    [">&-", "tlc_trace.py", "no-such.log"],
    ["<&- >&-", "tlc_trace.py"],
    ["2>&-", "compare-steps.py"],
    // Bash 5 opens its script at a closed descriptor 2 and leaves it there, where it can only be read.
    ["2</dev/null", "complete.py"],
    ["2</dev/null", "compare-steps.py"],
    ["2</dev/null", "storage.py"],
    // The message for this argument names a byte that is no UTF-8.
    ["$(printf '\\377') 2>&-", "complete.py", "--new", "--no-fixes", "--no-contract", "none", "--no-reach", "none", "no-such.tla"],
    [">&- 2>&-", "refute.py", "no-such.mutations", "no-such.json", "--timeout", "0"],
  ]) {
    const result = spawnSync("sh", ["-c", `exec python3 -B "$@" ${closed}`, "sh", ...args], { cwd: scripts, encoding: "utf8" });
    assert.equal(result.status, 2, `${closed} ${args[0]}: ${result.stderr}`);
  }
  // A child that prints to the closed stream must not fail.
  const program = "import subprocess, sys, processes; processes.replace_output(); sys.exit(subprocess.call(['sh', '-c', 'echo lost >&2']))";
  for (const closed of ["2>&-", "<&- 2>&-", "2</dev/null"]) {
    const result = spawnSync("sh", ["-c", `exec python3 -B -c "$1" ${closed}`, "sh", program], { cwd: scripts, encoding: "utf8" });
    assert.deepEqual([result.status, result.stdout], [0, ""], closed);
  }
});

test("captured text is read as UTF-8 in any locale, and a byte that is not UTF-8 does not end the run", () => {
  const program = "import processes; print(ascii(processes.run_captured(['printf', r'caf\\303\\251 \\377']).stdout))";
  for (const locale of locales) {
    const result = spawnSync("python3", ["-B", "-c", program], { cwd: scripts, encoding: "utf8", env: { ...process.env, ...locale } });
    assert.equal(result.stdout, "'caf\\xe9 \\ufffd'\n", result.stderr);
  }
});

test("a script keeps its status when stderr has no room for its progress, and does not buffer when Python is told not to", () => {
  const script = (last) => ["-B", "-c", [
    "import os, processes, runner",
    `def main(): print('verdict'); ${last}; return 7`,
    "runner.run(main)",
  ].join("\n")];
  const options = { cwd: scripts, encoding: "utf8" };
  const full = spawnSync("sh", ["-c", 'ulimit -f 0; exec python3 "$@" 2>"$0"', join(fixture(), "full"),
    ...script("processes.report_progress('1s elapsed')")], options);
  assert.deepEqual([full.status, full.stdout], [7, "verdict\n"], full.stderr);
  const killed = spawnSync("python3", script("os.kill(os.getpid(), 9)"), { ...options, env: { ...process.env, PYTHONUNBUFFERED: "1" } });
  assert.deepEqual([killed.signal, killed.stdout], ["SIGKILL", "verdict\n"], killed.stderr);
});

test("a signal in the middle of a write prints no line twice", () => {
  const program = [
    "import os, subprocess, sys, time",
    "script = 'import runner; runner.run(lambda: [print(number) for number in range(10**6)])'",
    "child = subprocess.Popen([sys.executable, '-B', '-c', script], stdout=subprocess.PIPE)",
    "text = os.read(child.stdout.fileno(), 3000)",
    "time.sleep(0.3)  # The child fills the pipe again and waits in the middle of a write.",
    "child.terminate()",
    "*lines, _ = (text + child.stdout.read()).split(b'\\n')  # The signal can cut the last line.",
    "print(child.wait(), lines == [str(number).encode() for number in range(len(lines))])",
  ].join("\n");
  const result = spawnSync("python3", ["-B", "-c", program], { cwd: scripts, encoding: "utf8" });
  assert.equal(result.stdout, "-15 True\n", result.stderr);
});

test("an unexpected error in a helper is inconclusive, never a failed check", () => {
  // Every helper starts to handle signals before its own work, so an error there needs no input that breaks it.
  const program = [
    "import runpy, sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import processes",
    "def fail():",
    "    print('printed before the error')",
    "    raise LookupError('injected')",
    "processes.signal_cleanup = fail",
    "runpy.run_path(sys.argv[1], run_name='__main__')",
  ].join("\n");
  const helpers = readdirSync(scripts).filter((name) => name.endsWith(".py")
    // compare-steps.py reads how this child of its own ended.
    && name !== "comparison_driver.py"
    && /^if __name__ == /m.test(readFileSync(join(scripts, name), "utf8")));
  includes(helpers.join(" "), "compare-steps.py");
  for (const name of helpers) {
    // compare-steps.py starts itself again without these options.
    const result = spawnSync("python3", ["-I", "-S", "-B", "-c", program, join(scripts, name)], { encoding: "utf8" });
    // contract.py exits 4 for a missing case and 3 for no verdict.
    assert.equal(result.status, name === "contract.py" ? 3 : 4, `${name}: ${result.stderr}`);
    assert.equal(result.stdout, "printed before the error\n");
    assert.match(result.stderr, /^Traceback \(most recent call last\):\n/);
    assert.ok(result.stderr.endsWith(
      `\nLookupError: injected\nINCONCLUSIVE an unexpected error stopped ${name}: LookupError: injected\n`), result.stderr);
  }
});

test("a timed capture sends byte input once across progress reports", () => {
  const program = [
    "import processes, sys",
    "processes.PROGRESS_DELAY = processes.PROGRESS_INTERVAL = 0.02",
    "child = 'import sys, time; time.sleep(0.2); sys.stdout.buffer.write(sys.stdin.buffer.read())'",
    "data = b'\\xff' * 300000",
    "done = processes.run_captured([sys.executable, '-c', child], input=data, text=False, label='probe', timeout=5)",
    "assert done.returncode == 0 and done.stdout == data",
  ].join("\n");
  const result = spawnSync("python3", ["-B", "-c", program], { cwd: scripts, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  includes(result.stderr, "probe:");
});

for (const [name, interrupt, separateGroup, launcherWaits, contract] of [
  ["a contract child holding stdout after its launcher exits", false, false, false, true],
  ["a child holding the pipes after its launcher exits on timeout", false, false, false],
  ["a child holding the pipes after its launcher exits on SIGTERM", true, false, false],
  ["a live launcher's child in a different process group on timeout", false, true, true],
  ["a child in a different process group after its launcher exits on timeout", false, true, false],
]) {
  test(`timed captures stop ${name}`, async () => {
    const dir = fixture();
    const pidFile = join(dir, "pids");
    const launcher = [
      "import os, subprocess, sys",
      ...(contract ? ["import json", "assert json.load(sys.stdin) == {'sample': 1}"] : []),
      "from pathlib import Path",
      separateGroup ? "child = subprocess.Popen(['sleep', '6'], preexec_fn=os.setpgrp)"
        : "child = subprocess.Popen(['sleep', '6'])",
      ...(separateGroup ? ["assert os.getpgid(child.pid) != os.getpgrp()", "assert os.getsid(child.pid) == os.getsid(0)"] : []),
      "Path(sys.argv[1]).write_text(f'{os.getpid()} {child.pid}\\n')",
      ...(launcherWaits ? ["child.wait()"] : []),
    ].join("\n");
    const program = (contract ? [
      "import contract, sys",
      "contract.PROBE_TIMEOUT = float(sys.argv[2])",
      "cases = {'sample': {'input': 1, 'expected': 2}}",
      "raise SystemExit(contract.check(cases, [sys.executable, '-c', sys.argv[3], sys.argv[1]]))",
    ] : [
      "import subprocess, sys, processes",
      "try:",
      "    with processes.signal_cleanup():",
      `        processes.run_captured([sys.executable, '-c', ${JSON.stringify(launcher)}, sys.argv[1]], timeout=float(sys.argv[2]))`,
      "except subprocess.TimeoutExpired:",
      "    raise SystemExit(4)",
      "except processes.SignalTerminated as error:",
      "    error.exit()",
    ]).join("\n");
    const bystander = separateGroup && !launcherWaits ? spawn("sleep", ["8"], { stdio: "ignore" }) : null;
    const runner = spawn("python3", ["-B", "-c", program, pidFile, interrupt ? "3" : "1.2", launcher], {
      cwd: scripts, stdio: ["ignore", "ignore", "pipe"],
    });
    let stderr = "";
    runner.stderr.setEncoding("utf8").on("data", (chunk) => { stderr += chunk; });
    const finished = new Promise((resolve) => runner.once("close", (status, signal) => resolve({ status, signal })));
    let child;
    try {
      assert.ok(waitFor(() => existsSync(pidFile) && readFileSync(pidFile, "utf8").endsWith("\n")));
      const [leader, worker] = readFileSync(pidFile, "utf8").trim().split(" ").map(Number);
      child = worker;
      if (launcherWaits) assert.ok(!isStopped(leader));
      else assertProcessStopped(leader);
      if (interrupt) runner.kill("SIGTERM");
      assert.deepEqual(await finished, interrupt ? { status: null, signal: "SIGTERM" } : { status: contract ? 3 : 4, signal: null }, stderr);
      assertProcessStopped(leader);
      assertProcessStopped(child);
      if (bystander) {
        const state = spawnSync("ps", ["-o", "stat=", "-p", String(bystander.pid)], { encoding: "utf8" });
        assert.match(state.stdout, /^\s*[IRS]/, state.stderr);
      }
    } finally {
      bystander?.kill("SIGKILL");
      runner.kill();
      if (child && !isStopped(child)) killAll(child);
    }
  });
}

test("SIGTERM stops TLC and the processes it started, cleans temporary directories and ends the runner by SIGTERM", async () => {
  const dir = fixture();
  const customTmp = join(dir, "nested", "signal-tmp");
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun hang | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const pidFile = join(dir, "child.pid");
  const grandchildPidFile = join(dir, "grandchild.pid");
  const readyFile = join(dir, "ready");
  const java = fakeTlc(dir, [
    'for last; do :; done',
    'mkdir -p "$(dirname "$last")/states"',
    'echo data > "$(dirname "$last")/states/mock.fp"',
    'sleep 30 &',
    'echo "$!" > "$TASK_GRANDCHILD_PID_FILE"',
    'echo "$$" > "$TASK_PID_FILE"',
    'echo ready > "$TASK_READY_FILE"',
    'wait',
  ].join("\n"));
  let signalled;
  const code = await new Promise((resolve) => {
    const child = spawn("python3", [join(scripts, "tlc.py"), join(dir, "One.matrix")], {
      env: {
        ...process.env,
        JAVA: java,
        TLC_JAR: join(dir, "tools.jar"),
        TMPDIR: customTmp,
        TASK_PID_FILE: pidFile,
        TASK_GRANDCHILD_PID_FILE: grandchildPidFile,
        TASK_READY_FILE: readyFile,
        FORMAL_MIN_FREE_GIB: "0",
      },
    });
    const timer = setInterval(() => {
      if (existsSync(readyFile)) {
        clearInterval(timer);
        signalled = Date.now();
        child.kill("SIGTERM");
      }
    }, 20);
    child.on("close", (exitCode, signalName) => {
      clearInterval(timer);
      resolve({ exitCode, signalName, stopped: Date.now() - signalled });
    });
  });
  assertProcessStopped(Number(readFileSync(pidFile, "utf8").trim()));
  assertProcessStopped(Number(readFileSync(grandchildPidFile, "utf8").trim()));
  assert.deepEqual(readdirSync(customTmp), []);
  assert.equal(code.signalName, "SIGTERM", JSON.stringify(code));
  // TLC and its sleep die on SIGTERM, so the runner must not wait out the two seconds it allows,
  // even where nothing reaps the dead processes, as in a container whose first process never does.
  assert.ok(code.stopped < 1500, JSON.stringify(code));
});

test("SIGTERM that arrives while the runner starts TLC still stops TLC and the processes it started", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun hang | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const pidFile = join(dir, "child.pid");
  const grandchildPidFile = join(dir, "grandchild.pid");
  const readyFile = join(dir, "ready");
  // The grandchild outlives HANG_GUARD, so a run that ends before the guard ended because the stop acted on SIGTERM.
  const java = fakeTlc(dir, [
    'sleep 120 &',
    'echo "$!" > "$TASK_GRANDCHILD_PID_FILE"',
    'echo "$$" > "$TASK_PID_FILE"',
    'echo ready > "$TASK_READY_FILE"',
    'wait',
  ].join("\n"));
  const tlc = join(scripts, "tlc.py");
  const script = [
    "import os, runpy, signal, subprocess, sys, time",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "real_init = subprocess.Popen.__init__",
    "def init(self, args, *rest, **kwargs):",
    "    real_init(self, args, *rest, **kwargs)",
    // The readiness check runs tlc2.TLC -help first; the hook waits for the model run.
    "    if 'tlc2.TLC' in args and '-help' not in args:",
    // Bounded, since the handler holds back a signal while Popen runs, the timeout's SIGTERM included. The bound gives a
    // slow fake TLC time to start and still names the cause before HANG_GUARD kills the run.
    "        deadline = time.monotonic() + 30",
    "        while not os.path.exists(os.environ.get('TASK_READY_FILE')):",
    "            if time.monotonic() > deadline:",
    "                raise RuntimeError('the fake TLC never became ready')",
    "            time.sleep(0.02)",
    // The signal handler runs inside Popen, as it does when a signal lands while Popen waits for TLC to start.
    "        os.kill(os.getpid(), signal.SIGTERM)",
    "        time.sleep(0.3)",
    "subprocess.Popen.__init__ = init",
    `sys.argv = [${JSON.stringify(tlc)}, ${JSON.stringify(join(dir, "One.matrix"))}]`,
    `runpy.run_path(${JSON.stringify(tlc)}, run_name='__main__')`,
  ].join("\n");
  const result = spawnSync("python3", ["-B", "-c", script], {
    encoding: "utf8",
    timeout: HANG_GUARD,
    killSignal: "SIGKILL",
    env: {
      ...process.env,
      JAVA: java,
      TLC_JAR: join(dir, "tools.jar"),
      TASK_PID_FILE: pidFile,
      TASK_GRANDCHILD_PID_FILE: grandchildPidFile,
      TASK_READY_FILE: readyFile,
      FORMAL_MIN_FREE_GIB: "0",
    },
  });
  assert.ok(existsSync(grandchildPidFile) && existsSync(pidFile), result.stderr);
  const pids = [pidFile, grandchildPidFile].map((file) => Number(readFileSync(file, "utf8").trim()));
  try {
    assert.equal(result.signal, "SIGTERM", result.stderr);
    for (const pid of pids) assertProcessStopped(pid);
  } finally {
    killAll(...pids);
  }
});

test("SIGTERM also stops processes started while the runner is stopping TLC, through every generation", async () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun hang | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const realPs = spawnSync("sh", ["-c", "command -v ps"], { encoding: "utf8" }).stdout.trim();
  assert.ok(realPs, "ps must be on PATH");
  const listings = join(dir, "listings");
  // Each listing of the checker's descendants hides the generations of TLC's processes after its own number, as if
  // they started after it. Three generations need three listings that find something, so a stop that lists twice
  // misses one. Every generation starts before the stop, so no listing waits for one.
  command(dir, "ps", [
    `case "$*" in *ppid*) ;; *) exec "${realPs}" "$@" ;; esac`,
    `n=$(($(cat "${listings}" 2> /dev/null | wc -l) + 1))`,
    `echo "$n" >> "${listings}"`,
    "hidden=",
    `for g in 2 3; do [ "$g" -gt "$n" ] && hidden="$hidden $(cat "${dir}/grown-$g") $(cat "${dir}/started-$g")"; done`,
    `"${realPs}" "$@" | awk -v hidden="$hidden" 'BEGIN { split(hidden, pids); for (i in pids) skip[pids[i]] = 1 } !($1 in skip)' | tee "${dir}/listing-$n"`,
  ].join("\n"));
  const nap = `30.${process.pid}${Date.now() % 100000}`;
  const java = fakeTlc(dir, [
    "grow() {",
    '  sleep "$TASK_NAP" &',
    '  echo "$!" > "$TASK_DIR/started-$1"',
    '  if [ "$1" -lt 3 ]; then',
    '    grow $(($1 + 1)) &',
    '    echo "$!" > "$TASK_DIR/grown-$(($1 + 1))"',
    "  fi",
    "  wait",
    "}",
    "grow 1 &",
    "wait",
  ].join("\n"));
  const marked = () => processesWhere((command) => command === `sleep ${nap}`);
  const probe = spawn("sleep", [nap]);
  try {
    assert.ok(waitFor(() => marked().includes(probe.pid)), "the process search must find a marked sleep");
  } finally {
    probe.kill("SIGKILL");
  }
  const started = (generation) => join(dir, `started-${generation}`);
  const written = (file) => existsSync(file) && readFileSync(file, "utf8").endsWith("\n");
  const generations = ["started-1", "started-2", "started-3", "grown-2", "grown-3"];
  const tlc = join(scripts, "tlc.py");
  // A loaded machine can use up the stop's time bound on its listings, which ends them early by design and has a test
  // of its own, so this run lifts the bound.
  const script = [
    "import runpy, sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import processes",
    "processes.PS_TIMEOUT = 60",
    `sys.argv = [${JSON.stringify(tlc)}, ${JSON.stringify(join(dir, "One.matrix"))}]`,
    `runpy.run_path(${JSON.stringify(tlc)}, run_name='__main__')`,
  ].join("\n");
  const code = await new Promise((resolve) => {
    const child = spawn("python3", ["-B", "-c", script], {
      env: {
        ...process.env,
        PATH: `${join(dir, "bin")}:${process.env.PATH}`,
        JAVA: java,
        TLC_JAR: join(dir, "tools.jar"),
        TASK_NAP: nap,
        TASK_DIR: dir,
        FORMAL_MIN_FREE_GIB: "0",
      },
    });
    let stderr = "";
    child.stderr.on("data", (data) => (stderr += data));
    const timer = setInterval(() => {
      if (generations.every((name) => written(join(dir, name)))) {
        clearInterval(timer);
        // The runner needs a moment after it starts TLC to reach the code that stops it on a signal; see #152.
        setTimeout(() => child.kill("SIGTERM"), 200);
      }
    }, 20);
    child.on("close", (exitCode, signalName) => {
      clearInterval(timer);
      resolve({ exitCode, signalName, stderr });
    });
  });
  const listed = (n) => {
    const file = join(dir, `listing-${n}`);
    return existsSync(file) ? readFileSync(file, "utf8").split("\n").map((line) => line.trim().split(/\s+/)[0]) : [];
  };
  try {
    assert.deepEqual(generations.filter((name) => !written(join(dir, name))), [], "these generations never started, so SIGTERM was never sent");
    assert.equal(code.signalName, "SIGTERM", JSON.stringify(code));
    const last = readFileSync(started(3), "utf8").trim();
    assert.ok(!listed(1).includes(last) && listed(3).includes(last), `a later listing must find the third generation, which the first missed: ${code.stderr}`);
    assert.ok(waitFor(() => marked().length === 0), `still running: ${marked()}`);
  } finally {
    for (const find of [() => processesWhere((command) => command.includes(dir)), marked]) {
      for (const pid of find()) {
        try {
          process.kill(pid, "SIGKILL");
        } catch {
          // Already gone.
        }
      }
    }
  }
});

test("a second interrupt while the runner stops TLC does not leave TLC suspended", () => {
  const dir = fixture();
  const ps = spawnSync("sh", ["-c", "command -v ps"], { encoding: "utf8" }).stdout.trim();
  assert.ok(ps, "ps must be on PATH");
  writeFileSync(join(dir, "ps"), `#!/bin/sh\nkill -INT "$PPID"\nexec "${ps}" "$@"\n`, { mode: 0o755 });
  const script = [
    "import os, signal, subprocess, sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import processes",
    "signal.signal(signal.SIGINT, signal.default_int_handler)",
    "checker = subprocess.Popen(['sleep', '30'])",
    "try:",
    "    try:",
    "        processes.stop_process(checker)",
    "        print('not interrupted')",
    "    except KeyboardInterrupt:",
    "        print('interrupted')",
    "    try:",
    "        print('exited', checker.wait(timeout=5))",
    "    except subprocess.TimeoutExpired:",
    "        print('still suspended')",
    "finally:",
    "    checker.kill()",
    "    checker.wait()",
  ].join("\n");
  const result = spawnSync("python3", ["-B", "-c", script], {
    cwd: root,
    encoding: "utf8",
    env: { ...process.env, PATH: `${dir}:${process.env.PATH}` },
  });
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(result.stdout.trim().split("\n"), ["interrupted", "exited -15"]);
});

test("stopping a checker that exits just after the runner checks it sends no signal to its freed pid", () => {
  const script = [
    "import os, signal, subprocess, sys, time",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import processes",
    "checker = subprocess.Popen(['true'])",
    "# Wait for the exit without reaping the checker; macOS Python has no os.waitid.",
    "while not subprocess.run(['ps', '-o', 'stat=', '-p', str(checker.pid)], capture_output=True, text=True).stdout.strip().startswith('Z'):",
    "    time.sleep(0.01)",
    "# The first poll misses the exit, as it does when the checker exits right after it.",
    "polls = []",
    "real_poll = checker.poll",
    "def poll():",
    "    polls.append(1)",
    "    return None if len(polls) == 1 else real_poll()",
    "checker.poll = poll",
    "sent = []",
    "real_kill = os.kill",
    "def kill(pid, signum):",
    "    if pid != checker.pid:",
    "        return real_kill(pid, signum)",
    "    sent.append(signal.Signals(signum).name)",
    "os.kill = kill",
    "processes.stop_process(checker)",
    "print(checker.returncode, sent)",
  ].join("\n");
  const result = runPython(script);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), "0 []");
});

function stopChecker(dir, checker, settings = [], timeout = HANG_GUARD) {
  const script = [
    "import os, subprocess, sys, time",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import processes",
    ...settings,
    // A group of its own lets a kill at the limit reach every process the stop started, such as a ps that hangs.
    "os.setpgrp()",
    // A process the checker started keeps any pipe it inherits open, and spawnSync waits for the pipes to close.
    `checker = subprocess.Popen(['bash', '-c', ${JSON.stringify(checker)}, 'checker', sys.argv[1]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)`,
    "open(sys.argv[1] + '.checker', 'w').write(str(checker.pid))",
    "while not (os.path.exists(sys.argv[1]) and open(sys.argv[1]).read().endswith('\\n')):",
    "    time.sleep(0.02)",
    // The stop's own time, apart from Python's start, which a loaded machine can slow by seconds.
    "started = time.monotonic()",
    "processes.stop_process(checker)",
    "open(sys.argv[1] + '.stop', 'w').write(str(round((time.monotonic() - started) * 1000)))",
    "print(checker.returncode)",
  ].join("\n");
  const pidFile = join(dir, "sleep.pid");
  const result = spawnSync("python3", ["-B", "-c", script, pidFile], {
    cwd: root,
    encoding: "utf8",
    timeout,
    // The stop holds SIGTERM back until it ends, so only SIGKILL ends a stop at the limit.
    killSignal: "SIGKILL",
    env: { ...process.env, PATH: `${join(dir, "bin")}:${process.env.PATH}` },
  });
  // A run killed at the limit can leave the checker, its child and the stop's ps calls running, and can end before the
  // pid files below are written.
  if (result.signal === "SIGKILL") {
    try {
      process.kill(-result.pid, "SIGKILL");
    } catch {
      // The group is already empty.
    }
  }
  const stopMs = existsSync(`${pidFile}.stop`) ? Number(readFileSync(`${pidFile}.stop`, "utf8")) : NaN;
  return { result, pid: Number(readFileSync(pidFile, "utf8")), checker: Number(readFileSync(`${pidFile}.checker`, "utf8")), stopMs };
}

test("a stop killed while it waits on ps, as at stopChecker's time limit, ends there with the processes it suspended", () => {
  const dir = fixture();
  const stuck = join(dir, "stuck");
  // The stand-in kills the run with SIGKILL, as the limit does, once the stop waits on it. A fixed limit can end the run
  // before the stop begins on a loaded machine.
  command(dir, "ps", `echo "$$" >> "${stuck}"\nkill -KILL "$PPID"\nexec sleep 30`);
  const start = Date.now();
  // With the listings' bound lifted, the stop waits for the stand-in however long it takes to start.
  const { result, pid, checker } = stopChecker(dir, 'sleep 30 & echo "$!" > "$1"; wait', ["processes.PS_TIMEOUT = 60"]);
  const stuckPids = readFileSync(stuck, "utf8").split("\n").filter(Boolean).map(Number);
  try {
    assert.equal(result.signal, "SIGKILL", JSON.stringify(result));
    // A 30 s sleep that held one of the run's pipes would keep spawnSync waiting past this bound.
    assert.ok(Date.now() - start < 20000, `the run took ${Date.now() - start} ms`);
    assertProcessStopped(checker);
    assertProcessStopped(pid);
    for (const ps of stuckPids) assertProcessStopped(ps);
  } finally {
    killAll(pid, checker, ...stuckPids);
  }
});

test("a run that stopChecker's time limit ends before the checker records its child leaves nothing running", () => {
  const dir = fixture();
  const checkerFile = join(dir, "sleep.pid.checker");
  try {
    assert.throws(() => stopChecker(dir, "exec sleep 30", [], 3000), { code: "ENOENT" });
    assertProcessStopped(Number(readFileSync(checkerFile, "utf8")));
  } finally {
    killAll(Number(readFileSync(checkerFile, "utf8")));
  }
});

function killAll(...pids) {
  // A pid file read before its pid is written gives 0, and a kill of pid 0 reaches this test's whole process group.
  for (const pid of pids.filter((pid) => pid > 0)) {
    try {
      process.kill(pid, "SIGKILL");
    } catch {
      // Already gone.
    }
  }
}

test("stopping a checker also kills a process it started that ignores SIGTERM", () => {
  const dir = fixture();
  const { result, pid } = stopChecker(dir, 'trap "" TERM; sleep 30 & echo "$!" > "$1"; wait');
  try {
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "-9");
    assertProcessStopped(pid);
  } finally {
    try {
      process.kill(pid, "SIGKILL");
    } catch {
      // Already gone.
    }
  }
});

test("stopping a checker suspends it, and each process a listing finds, before the next listing", () => {
  const dir = fixture();
  const realPs = spawnSync("sh", ["-c", "command -v ps"], { encoding: "utf8" }).stdout.trim();
  const listings = join(dir, "listings");
  const states = join(dir, "states");
  const pidFile = join(dir, "sleep.pid");
  // The first listing hides the checker's third child, as if it started after it. Each listing records the state of
  // what the stop must have suspended by then: the checker at the first, the two children the first found at the
  // second, and the third child at the third. A suspended process shows T; the stop may still be delivering the
  // signal, so each listing waits up to 2 seconds for it.
  command(dir, "ps", [
    `case "$*" in *ppid*) ;; *) exec "${realPs}" "$@" ;; esac`,
    `echo x >> "${listings}"`,
    `n=$(($(wc -l < "${listings}")))`,
    "hidden=",
    `[ "$n" -eq 1 ] && hidden=$(cat "${pidFile}")`,
    `"${realPs}" "$@" | awk -v hidden="$hidden" '$1 != hidden'`,
    `case "$n" in 1) pids=$(cat "${pidFile}.checker") ;; 2) pids="$(cat "${pidFile}.a") $(cat "${pidFile}.b")" ;; 3) pids=$(cat "${pidFile}") ;; *) pids= ;; esac`,
    "SECONDS=0",
    "for p in $pids; do",
    `  until s=$("${realPs}" -o stat= -p "$p"); [[ $s == T* || $SECONDS -ge 2 ]]; do sleep 0.02; done`,
    `  echo "$n $p $s" >> "${states}"`,
    "done",
  ].join("\n"));
  // On a loaded machine the stop's time bound, which has a test of its own, can end the listings before the third.
  const { result, pid, checker } = stopChecker(dir, 'sleep 30 & echo "$!" > "$1.a"; sleep 30 & echo "$!" > "$1.b"; sleep 30 & echo "$!" > "$1"; wait', ["processes.PS_TIMEOUT = 60"]);
  const [a, b] = ["a", "b"].map((name) => Number(readFileSync(`${pidFile}.${name}`, "utf8")));
  try {
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "-15");
    const recorded = existsSync(states) ? readFileSync(states, "utf8").trim().split("\n").map((line) => line.trim().split(/\s+/)) : [];
    const state = (listing, process) => recorded.find(([n, p]) => n === listing && Number(p) === process)?.[2] ?? "not recorded";
    const running = [["1", checker, "the checker"], ["2", a, "a child the first listing found"], ["2", b, "another child the first listing found"], ["3", pid, "the child the first listing hid"]]
      .filter(([listing, process]) => !state(listing, process).startsWith("T"))
      .map(([listing, process, who]) => `${who}, at listing ${listing}: ${state(listing, process)}`);
    assert.deepEqual(running, [], result.stderr);
  } finally {
    killAll(pid, checker, a, b);
  }
});

for (const [scenario, where] of [
  ["wait", "while the stop waits for the checker to exit"],
  ["first-listing", "during the stop's first ps listing"],
  ["kill-listing", "during the ps listing before the stop's SIGKILL"],
]) {
  test(`a signal ${where} is raised after the stop, which still kills a process the checker started that ignores SIGTERM`, () => {
    const dir = fixture();
    const result = spawnSync("python3", ["-B", join(logs, "stop-under-signal.py"), scripts, scenario, dir], {
      encoding: "utf8",
      timeout: 15000,
      env: { ...process.env, PATH: `${join(dir, "bin")}:${process.env.PATH}` },
    });
    const [outcome, child, checker] = result.stdout.trim().split("\n");
    try {
      assert.equal(result.status, 0, result.stderr);
      assert.equal(outcome, "SignalTerminated(2)");
      assertProcessStopped(Number(child));
      assertProcessStopped(Number(checker));
    } finally {
      killAll(Number(child), Number(checker));
    }
  });
}

test("an error during the stop's listings still sends the checker SIGTERM and SIGCONT", () => {
  const dir = fixture();
  command(dir, "ps", "exit 1");
  const result = spawnSync("python3", ["-B", join(logs, "stop-after-error.py"), scripts], {
    encoding: "utf8",
    timeout: 15000,
    env: { ...process.env, PATH: `${join(dir, "bin")}:${process.env.PATH}` },
  });
  assert.equal(result.status, 0, result.stderr);
  // The warning that ps failed cannot be written to the closed stderr, so the stop raises, after resuming the checker.
  assert.deepEqual(result.stdout.trim().split("\n"), ["raised BrokenPipeError", "-15"]);
});

test("stopping a checker warns when ps cannot list the processes it started", () => {
  const dir = fixture();
  command(dir, "ps", "exit 1");
  const { result, pid } = stopChecker(dir, 'sleep 30 & echo "$!" > "$1"; wait');
  try {
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "-15");
    includes(result.stderr, "WARN ps cannot list the processes that the checker started; they may still be running");
  } finally {
    try {
      process.kill(pid, "SIGKILL");
    } catch {
      // Already gone.
    }
  }
});

test("stopping a checker gives up on a ps that does not answer, signals the checker and warns", () => {
  const dir = fixture();
  command(dir, "ps", "exec sleep 30");
  const { result, pid, checker, stopMs } = stopChecker(dir, 'sleep 30 & echo "$!" > "$1"; wait', ["processes.PS_TIMEOUT = 0.5"]);
  try {
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "-15");
    includes(result.stderr, "WARN ps cannot list the processes that the checker started; they may still be running");
    assert.ok(stopMs < 5000, `the stop took ${stopMs} ms`);
  } finally {
    killAll(pid, checker);
  }
});

test("stopping a checker stops listing after a bounded number of ps calls and warns", () => {
  const dir = fixture();
  const realPs = spawnSync("sh", ["-c", "command -v ps"], { encoding: "utf8" }).stdout.trim();
  const listings = join(dir, "listings");
  // Each listing names one more child of the checker, as a process that keeps starting others would.
  // The pids are above every system's pid limit, so their signals reach no process.
  command(dir, "ps", [
    `"${realPs}" "$@"`,
    `case "$*" in *ppid*) echo x >> "${listings}"; echo "$((5000000 + $(wc -l < "${listings}"))) $(cat "${join(dir, "sleep.pid.checker")}")" ;; esac`,
  ].join("\n"));
  // On a loaded machine the stop's time bound, which has a test of its own, can end the listings before the fifth.
  const { result, pid, checker } = stopChecker(dir, 'sleep 30 & echo "$!" > "$1"; wait', ["processes.MAX_LISTINGS = 5", "processes.PS_TIMEOUT = 60"]);
  try {
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "-15");
    includes(result.stderr, "WARN the checker kept starting processes through 5 ps listings; processes it started later may still be running");
    assert.equal(readFileSync(listings, "utf8").split("\n").filter(Boolean).length, 5);
  } finally {
    killAll(pid, checker);
  }
});

test("stopping a checker leaves behind a ps that does not die after its timeout, signals the checker and warns", () => {
  const dir = fixture();
  const stuck = join(dir, "stuck");
  command(dir, "ps", `echo "$$" >> "${stuck}"\nexec sleep 30`);
  const start = Date.now();
  // No stand-in can survive SIGKILL, so the runner's kill of ps does nothing, as for a ps in uninterruptible sleep.
  const { result, pid, checker, stopMs } = stopChecker(dir, 'sleep 30 & echo "$!" > "$1"; wait', [
    "processes.PS_TIMEOUT = 0.5",
    "real_kill = subprocess.Popen.kill",
    "subprocess.Popen.kill = lambda self: None if self.args[0] == 'ps' else real_kill(self)",
  ]);
  try {
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "-15");
    includes(result.stderr, "WARN ps cannot list the processes that the checker started; they may still be running");
    assert.ok(stopMs < 6000, `the stop took ${stopMs} ms`);
    // The ps left behind must not hold one of the run's pipes through its 30 s sleep.
    assert.ok(Date.now() - start < 20000, `the run took ${Date.now() - start} ms`);
  } finally {
    // On a loaded machine the stop can give up on the fake ps before it records itself.
    killAll(pid, checker, ...(existsSync(stuck) ? readFileSync(stuck, "utf8").split("\n").filter(Boolean).map(Number) : []));
  }
});

test("stopping a checker bounds the time that all its ps listings take together", () => {
  const dir = fixture();
  const realPs = spawnSync("sh", ["-c", "command -v ps"], { encoding: "utf8" }).stdout.trim();
  const listings = join(dir, "listings");
  // Under load the time bound can end the first listing before it counts itself.
  writeFileSync(listings, "");
  // Each slow listing names one more child of the checker, so only the time bound ends the listings.
  // The pids are above every system's pid limit, so their signals reach no process.
  command(dir, "ps", [
    `"${realPs}" "$@"`,
    `case "$*" in *ppid*) sleep 0.3; echo x >> "${listings}"; echo "$((5000000 + $(wc -l < "${listings}"))) $(cat "${join(dir, "sleep.pid.checker")}")" ;; esac`,
  ].join("\n"));
  const { result, pid, checker, stopMs } = stopChecker(dir, 'sleep 30 & echo "$!" > "$1"; wait', ["processes.PS_TIMEOUT = 1", "processes.SURVIVOR_PS_TIMEOUT = 1"]);
  try {
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "-15");
    includes(result.stderr, "WARN ps cannot list the processes that the checker started; they may still be running");
    assert.ok(readFileSync(listings, "utf8").split("\n").filter(Boolean).length <= 4);
    assert.ok(stopMs < 6000, `the stop took ${stopMs} ms`);
  } finally {
    killAll(pid, checker);
  }
});

test("stopping a checker bounds each check for survivors by its own time, apart from the listings' bound", () => {
  const dir = fixture();
  const realPs = spawnSync("sh", ["-c", "command -v ps"], { encoding: "utf8" }).stdout.trim();
  const stalled = join(dir, "stalled");
  // The first check of which stopped processes still run does not answer, as ps may not on a loaded machine.
  command(dir, "ps", [
    `case "$*" in *pid=,stat=*) ;; *) exec "${realPs}" "$@" ;; esac`,
    `[ -e "${stalled}" ] && exec "${realPs}" "$@"`,
    `echo "$$" > "${stalled}"`,
    "exec sleep 20",
  ].join("\n"));
  // A test that lifts the listings' bound, as a loaded machine needs, must not lift the bound on this check too. The
  // check's bound leaves the fake ps time to record itself on a loaded machine.
  const { result, pid, checker, stopMs } = stopChecker(dir, 'sleep 30 & echo "$!" > "$1"; wait', ["processes.PS_TIMEOUT = 60", "processes.SURVIVOR_PS_TIMEOUT = 5"]);
  try {
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "-15");
    assert.ok(existsSync(stalled), "the stop never checked for survivors");
    // Well short of the fake ps's 20 s stall, which an unbounded check would wait out.
    assert.ok(stopMs < 15000, `the stop took ${stopMs} ms`);
  } finally {
    // The bound can end the fake ps after it creates the file and before it writes its pid.
    killAll(pid, checker, ...(existsSync(stalled) ? readFileSync(stalled, "utf8").split("\n").filter(Boolean).map(Number) : []));
  }
});

for (const [what, listings] of [
  ["waits until ps no longer lists an orphan that it killed", 2],
  ["sends nothing more to the pid of an orphan that it killed, which another process may have by then", 1000],
]) {
  test(`a stop ${what}`, () => {
    const dir = fixture();
    const realPs = spawnSync("sh", ["-c", "command -v ps"], { encoding: "utf8" }).stdout.trim();
    const looks = join(dir, "looks");
    writeFileSync(looks, "");
    // ps lists a killed process until it has given back its memory.
    command(dir, "ps", [
      `case "$*" in *pid=,stat=*) echo >> "${looks}"; [ $(wc -l < "${looks}") -gt ${listings} ] || echo "$ORPHAN R" ;; esac`,
      `exec "${realPs}" "$@"`,
    ].join("\n"));
    const program = `
import os, signal, subprocess
import processes
orphan = """
import os, sys, time
while os.getppid() == int(sys.argv[1]):
    time.sleep(0.01)
print(os.getpid(), flush=True)
time.sleep(30)
"""
real_kill = os.kill
def stop(process):
    pid = int(process.stdout.readline())
    os.environ.update(ORPHAN=str(pid))
    def kill(target, signum):
        if target == pid:
            print(signal.Signals(signum).name)
        real_kill(target, signum)
    os.kill = kill
    process.stop()
processes.guarded(["sh", "-c", 'python3 -c "$0" $$ &', orphan], stop, own_session=True, stdout=subprocess.PIPE)
`;
    const result = spawnSync("python3", ["-B", "-c", program], {
      cwd: scripts, encoding: "utf8", env: { ...process.env, PATH: `${join(dir, "bin")}:${process.env.PATH}` },
    });
    assert.equal(result.status, 0, result.stderr);
    assert.ok(readFileSync(looks, "utf8").length > 2, "the stop did not wait for the orphan");
    assert.equal(result.stdout, "SIGSTOP\nSIGKILL\n");
  });
}

test("Ctrl-C stops a shell loop that runs the matrix runner", async () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun hang | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const starts = join(dir, "starts");
  const java = fakeTlc(dir, 'echo start >> "$TASK_STARTS"\nexec sleep 30');
  const result = await new Promise((resolve) => {
    const child = spawn("bash", ["-c", 'for i in 1 2; do bash "$1" "$2"; done', "loop", join(scripts, "tlc-matrix.sh"), join(dir, "One.matrix")], {
      detached: true,
      env: { ...process.env, JAVA: java, TLC_JAR: join(dir, "tools.jar"), TASK_STARTS: starts, FORMAL_MIN_FREE_GIB: "0" },
    });
    const timer = setInterval(() => {
      if (existsSync(starts) && readFileSync(starts, "utf8").endsWith("\n")) {
        clearInterval(timer);
        process.kill(-child.pid, "SIGINT");
      }
    }, 20);
    const guard = setTimeout(() => {
      try {
        process.kill(-child.pid, "SIGKILL");
      } catch {
        // The loop already ended.
      }
    }, HANG_GUARD);
    child.on("close", (exitCode, signalName) => {
      clearInterval(timer);
      clearTimeout(guard);
      resolve({ exitCode, signalName });
    });
  });
  assert.equal(readFileSync(starts, "utf8"), "start\n");
  assert.equal(result.signalName, "SIGINT", JSON.stringify(result));
});

test("SIGTERM, SIGHUP and SIGKILL sent to the runner process group still stop TLC", async () => {
  for (const sig of ["SIGTERM", "SIGHUP", "SIGKILL"]) {
    const dir = fixture();
    writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
    writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun hang | N=1\n");
    writeFileSync(join(dir, "tools.jar"), "user supplied");
    const pidFile = join(dir, "child.pid");
    const java = fakeTlc(dir, 'echo "$$" > "$TASK_PID_FILE"\nexec sleep 30');
    await new Promise((resolve) => {
      const child = spawn("bash", [join(scripts, "tlc-matrix.sh"), join(dir, "One.matrix")], {
        detached: true,
        // SIGKILL leaves the runner's work directory behind, so it goes in the fixture that removeFixtures deletes.
        env: { ...process.env, JAVA: java, TLC_JAR: join(dir, "tools.jar"), TMPDIR: dir, TASK_PID_FILE: pidFile, FORMAL_MIN_FREE_GIB: "0" },
      });
      const timer = setInterval(() => {
        if (existsSync(pidFile) && readFileSync(pidFile, "utf8").endsWith("\n")) {
          clearInterval(timer);
          process.kill(-child.pid, sig);
        }
      }, 20);
      child.on("close", () => {
        clearInterval(timer);
        resolve();
      });
    });
    const pid = Number(readFileSync(pidFile, "utf8").trim());
    assertProcessStopped(pid);
  }
});

test("isStopped counts a process that its parent reaps during the check as stopped", () => {
  const dir = fixture();
  const pidFile = join(dir, "sleep.pid");
  const parent = spawn("bash", ["-c", 'sleep 30 & echo "$!" > "$1"; wait', "bash", pidFile], { detached: true, stdio: "ignore" });
  const path = process.env.PATH;
  try {
    assert.ok(waitFor(() => existsSync(pidFile) && readFileSync(pidFile, "utf8").endsWith("\n")), "expected the sleep pid");
    const pid = Number(readFileSync(pidFile, "utf8").trim());
    // Stands in for ps while the process ends: bash reaps it, then ps finds no process, lists nothing and exits 1.
    command(dir, "ps", 'for pid; do :; done\nkill -KILL "$pid"\nwhile kill -0 "$pid" 2>/dev/null; do sleep 0.01; done\nexit 1');
    process.env.PATH = join(dir, "bin") + ":" + path;
    assert.ok(isStopped(pid), `expected process ${pid} to count as stopped`);
  } finally {
    process.env.PATH = path;
    try {
      process.kill(-parent.pid, "SIGKILL");
    } catch {
      // bash already ended once sleep did.
    }
  }
});

test("signal_cleanup preserves an already ignored SIGINT", () => {
  const script = [
    "import os, signal, sys",
    `sys.path.insert(0, ${JSON.stringify(scripts)})`,
    "import processes",
    "signal.signal(signal.SIGINT, signal.SIG_IGN)",
    "with processes.signal_cleanup():",
    "    os.kill(os.getpid(), signal.SIGINT)",
    "print('survived')",
  ].join("\n");
  const result = runPython(script);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), "survived");
});
