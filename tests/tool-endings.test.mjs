// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
// What each command says when a tool that it calls does not finish.
import assert from "node:assert/strict";
import { existsSync, linkSync, lstatSync, mkdirSync, readdirSync, readFileSync, renameSync, rmSync, symlinkSync } from "node:fs";
import { basename, join } from "node:path";
import { afterEach, before, test } from "node:test";
import { commands, eachOf, outcome } from "./commands.mjs";
import { command, fixture, python, removeFixtures } from "./helpers.mjs";

afterEach(removeFixtures);

// The executables of a fixture, which are the tools that its command calls.
const tools = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
  const path = join(dir, entry.name);
  if (entry.isDirectory()) return entry.name === ".git" ? [] : tools(path);
  return entry.isFile() && lstatSync(path).mode & 0o100 ? [path] : [];
});

// Stand in for each tool of a fixture and for git: number and note the calls, and end call number `end`. The tools share
// one file, because macOS takes 0.1 s to check each new executable file.
const standIn = [
  'n=1; until mkdir "$AFV_CALLS/$n" 2>/dev/null; do n=$((n + 1)); done',
  'printf "%s " "$0" "$@" > "$AFV_CALLS/$n/call"',
  'tool=$0.real; [ -e "$tool" ] || { PATH=${PATH#*:}; tool=${0##*/}; }',
  'if [ "$n" = "$AFV_END" ]; then',
  '  [ "$AFV_ENDING" = fails ] && { echo "cannot go on: café" >&2; exit 128; }',
  '  "$tool" "$@" | tee "$AFV_CALLS/$n/said"; kill -KILL $$',
  "fi",
  'exec "$tool" "$@"',
].join("\n");
let shared;
function number(dir, end = 0, ending = "") {
  if (!existsSync(shared ?? "")) shared = command(fixture(), "stand-in", standIn);
  const calls = join(dir, "numbered calls");
  mkdirSync(calls);
  for (const tool of tools(dir)) {
    renameSync(tool, `${tool}.real`);
    linkSync(shared, tool);
  }
  linkSync(shared, join(dir, "bin/git"));
  return { AFV_CALLS: calls, AFV_END: String(end), AFV_ENDING: ending };
}

// The calls that each command makes in a plain run, in order, each from the tool's path in the fixture on.
const called = {};
before(async () => {
  await eachOf(Object.keys(commands), async (name) => {
    let env;
    const run = await outcome(name, { change: (dir) => (env = number(dir)) });
    assert.equal(run.status, commands[name].status ?? 0, `${name}: ${run.stdout}${run.stderr}`);
    const place = `${basename(join(env.AFV_CALLS, ".."))}/`;
    called[name] = readdirSync(env.AFV_CALLS).sort((a, b) => a - b).map((n) => {
      const call = readFileSync(join(env.AFV_CALLS, n, "call"), "utf8");
      return call.slice(call.indexOf(place) + place.length);
    });
  });
});

// Repeat every command once for each of its cases. Each run must fail with a message that matches shown, unless settled.
async function expectFailures(cases, shown) {
  const wrong = [];
  await eachOf(Object.keys(commands).flatMap((name) => cases(name).map((one) => ({ name, ...one }))), async ({ name, title, change, settled }) => {
    const { status, stdout, stderr, left } = await outcome(name, { change });
    const said = stdout + stderr;
    // A record is no verdict, so it may end well when it says what it could not ask.
    const fails = status !== 0 || name === "baseline.py record";
    if (/Traceback/.test(said) || left.length || !(settled?.() || (fails && shown.test(said)))) wrong.push({ name, title, status, said, left });
  });
  assert.deepEqual(wrong, []);
}

// A freeze needs the toolchain's folder only for a faster analysis.
const optional = (name, call) => name === "lean-check.sh --freeze" && call.includes("--print-prefix");
for (const [title, ending, shown, answered] of [
  ["is killed after it printed its result, as when memory runs out", "killed", /\bexit(ed)? (-9|137)\b|\bsignal 9\b/,
    // The exit status of TLC's version banner depends on its release. A mutation that broke Good stays detected.
    (_call, said) => existsSync(said) && /Good is violated|provides model checking/.test(readFileSync(said, "utf8"))],
  // Status 128 is how git fails. It is no answer, except to a question for a commit that may not be there.
  ["fails with a message", "fails", /cannot go on: caf(é|\\u00e9)/, (call) => call.includes("rev-parse --verify")],
]) {
  test(`every command says so when a tool ${title}`, () => expectFailures((name) => called[name].map((call, index) => {
    let env;
    return {
      title: `call ${index + 1}, ${call}`,
      change: (dir) => (env = number(dir, index + 1, ending)),
      settled: () => optional(name, call) || answered(call, join(env.AFV_CALLS, String(index + 1), "said")),
    };
  }), shown));
}

test("every command says so when a tool is missing", async () => {
  const toolsOf = (name) => [...new Set(called[name].map((call) => call.split(" ")[0]))];
  const absent = new Set(Object.keys(commands).flatMap(toolsOf).map((tool) => basename(tool)));
  const system = join(fixture(), "system");
  mkdirSync(system);
  symlinkSync(python, join(system, "python3"));
  for (const folder of ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]) {
    for (const name of readdirSync(folder)) {
      if (!absent.has(name) && !lstatSync(join(system, name), { throwIfNoEntry: false })) symlinkSync(join(folder, name), join(system, name));
    }
  }
  await expectFailures((name) => toolsOf(name).map((tool) => ({
    title: tool,
    change: (dir) => {
      rmSync(join(dir, tool), { force: true });
      return { PATH: `${join(dir, "bin")}:${system}` };
    },
  })), /UNAVAILABLE|No such file or directory/);
});
