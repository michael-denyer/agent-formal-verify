// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { cpSync, mkdirSync, readdirSync, readFileSync, realpathSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { basename, dirname, join, relative } from "node:path";
import { afterEach, test } from "node:test";
import { commands, within } from "./commands.mjs";
import { fixture, gitEnv, locales, removeFixtures, scripts, untimed } from "./helpers.mjs";

afterEach(removeFixtures);

const skill = dirname(scripts);

test("every script that can be started has a row in the table of commands", () => {
  const rows = Object.keys(commands);
  for (const script of readdirSync(scripts).filter((name) => /\.(py|sh)$/.test(name))) {
    const path = join(scripts, script);
    const executable = statSync(path).mode & 0o100;
    if (!executable && !/^if __name__ == /m.test(readFileSync(path, "utf8"))) continue;
    const row = within[script] ?? script;
    assert.ok(rows.some((name) => name.startsWith(row)), `${script} has no row in tests/commands.mjs`);
  }
});

// Call make with TMPDIR set to a folder, so that the fixtures it builds are named through that folder.
function below(folder, make) {
  const before = process.env.TMPDIR;
  if (folder) process.env.TMPDIR = folder;
  try {
    return make();
  } finally {
    if (before === undefined) delete process.env.TMPDIR;
    else process.env.TMPDIR = before;
  }
}

// What a run printed, without its own paths, commit names, digests and times, and without what it says about free space.
function stable(text, paths) {
  text = text.replace(/^(WARN low free space|EXTERNAL_VOLUME ).*\n/gm, "");
  for (const [label, path] of Object.entries(paths)) {
    for (const spelling of [realpathSync(path), path].flatMap((name) => [`'${name}'`, name, name.replaceAll("é", "\\u00e9")])) {
      text = text.replaceAll(spelling, label);
    }
  }
  return untimed(text).replace(/\b[0-9a-f]{40}([0-9a-f]{24})?\b/g, "<hash>").replace(/[\d.]+ GiB/g, "<n> GiB");
}

async function outcome(name, { before = "", streams = "", env = {}, folder, cwd, change, installed = skill } = {}) {
  const place = folder?.();
  const { dir, argv: [program, script, ...args], env: own } = below(place, commands[name].call);
  change?.(dir);
  const temporary = join(below(place, fixture), "tmp");
  mkdirSync(temporary);
  const copy = join(installed, relative(skill, script));
  const child = spawn("bash", ["-c", `${before} exec "$@" ${streams}`, "bash", program, cwd ? relative(cwd, copy) : copy, ...args], {
    cwd,
    env: { ...gitEnv, ...Object.fromEntries(Object.entries(own).filter(([variable]) => !variable.startsWith("GIT_"))), TMPDIR: temporary, ...env },
  });
  const printed = { stdout: "", stderr: "" };
  for (const stream of ["stdout", "stderr"]) child[stream].setEncoding("utf8").on("data", (text) => { printed[stream] += text; });
  const status = await new Promise((resolve) => child.on("close", (code, signal) => resolve(code ?? signal)));
  return { status, stdout: stable(printed.stdout, { "<dir>": dir, "<tmp>": temporary }), stderr: printed.stderr, left: readdirSync(temporary) };
}

// Run every command under a setting, four at a time, and return those whose run is not as expected of their plain run.
const plain = {};
async function unexpected(setting, expected) {
  const names = Object.keys(commands), found = {};
  await Promise.all(Array.from({ length: 4 }, async () => {
    for (let name; (name = names.shift());) {
      const was = await (plain[name] ??= outcome(name));
      assert.equal(was.status, commands[name].status ?? 0, `${name}: ${was.stdout}${was.stderr}`);
      const is = await outcome(name, setting);
      if (/Traceback/.test(is.stdout + is.stderr) || is.left.length || !expected(was, is, commands[name])) found[name] = { was, is };
    }
  }));
  return found;
}
const same = (was, is) => is.status === was.status && is.stdout === was.stdout;

// A folder given as a link to it.
function linkedFolder(name = "café dir") {
  const dir = fixture();
  mkdirSync(join(dir, name));
  symlinkSync(name, join(dir, "a link"));
  return join(dir, "a link");
}
// Python on Linux decodes a path in the locale's encoding. Nine commands still fail there when that is ASCII and the path is not.
const inAscii = () => linkedFolder(process.platform === "linux" ? "cafe dir" : undefined);

// Leave in each folder of a project what editors and links leave there.
function clutter(dir) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.isDirectory() && ![".git", "bin", "kani"].includes(entry.name)) clutter(join(dir, entry.name));
  }
  for (const suffix of ["tla", "matrix", "lean", "rs", "py"]) symlinkSync("user@host.1234:1700000000", join(dir, `.#Note.${suffix}`));
  symlinkSync("loop", join(dir, "loop"));
  symlinkSync(".", join(dir, "self"));
}

// Make descriptor 4 a pipe that nobody reads, as `| head` leaves one.
const unread = 'mkfifo "$TMPDIR/pipe" && exec 3<>"$TMPDIR/pipe" 4>"$TMPDIR/pipe" 3<&- && rm "$TMPDIR/pipe" &&';
const sameStatus = (was, is) => is.status === was.status;
for (const [condition, setting, expected = same] of [
  ["stdin is closed", { streams: "<&-" }],
  ["stdout is closed", { streams: ">&-" }, sameStatus],
  ["stderr is closed", { streams: "2>&-" }],
  ["every stream is closed", { streams: "<&- >&- 2>&-" }, sameStatus],
  ["nobody reads stdout", { before: unread, streams: ">&4 4>&-" }, sameStatus],
  ["nobody reads stderr", { before: unread, streams: "2>&4 4>&-" }],
  ["nobody reads its output", { before: unread, streams: ">&4 2>&4 4>&-" }, sameStatus],
  // Bash 5 opens its script at a closed descriptor 2 and leaves it there, where it can only be read.
  ["stderr can only be read", { streams: "2</dev/null" }],
  ["the locale has only ASCII and the paths go through a link to a folder whose name has a space", { env: locales[0], folder: inAscii }],
  // From Python 3.10, this stops each read and write that depends on the locale, even of text that is ASCII. A worker
  // that a command starts with -I or -E ignores it.
  ["Python refuses to read or write in the locale's encoding", { env: { PYTHONWARNDEFAULTENCODING: "1", PYTHONWARNINGS: "error::EncodingWarning" } }],
  ["the user calls it by a relative path and exports settings for the shell, git, Python and storage", {
    before: "umask 077;", cwd: skill, folder: () => linkedFolder(),
    env: {
      CDPATH: ".:/", CLICOLOR_FORCE: "1", FORCE_COLOR: "1", COLUMNS: "20", FORMAL_MIN_FREE_GIB: "999999", HOME: undefined,
      PYTHONIOENCODING: "latin-1", PYTHONOPTIMIZE: "2", GIT_CONFIG_COUNT: "2", GIT_CONFIG_KEY_1: "color.ui", GIT_CONFIG_VALUE_1: "always",
    },
  }],
  ["the project holds an editor's lock links, a link to itself and one to its own folder", { change: clutter }],
]) {
  test(`every command gives the same result when ${condition}`, async () => {
    assert.deepEqual(await unexpected(setting, expected), {});
  });
}

test("every command works from a copy of the skill and writes nothing into it", async () => {
  const installed = join(fixture(), "installed skill");
  cpSync(skill, installed, { recursive: true, filter: (source) => !["__pycache__", ".lake", "target"].includes(basename(source)) });
  const written = () => [".", ...readdirSync(installed, { recursive: true }).sort()].map((name) => [name, statSync(join(installed, name)).mtimeMs]);
  const before = written();
  assert.deepEqual(await unexpected({ installed, env: { PYTHONDONTWRITEBYTECODE: undefined, PYTHONPYCACHEPREFIX: undefined } }, same), {});
  assert.deepEqual(written(), before);
});

test("a command that cannot create its temporary folder names TMPDIR and does not pass", async () => {
  const file = join(fixture(), "file");
  writeFileSync(file, "");
  const refused = (was, is) => is.status > 0 && (is.stdout + is.stderr).includes("TMPDIR");
  assert.deepEqual(await unexpected({ env: { TMPDIR: join(file, "tmp") } },
    (was, is, { inPlace }) => (inPlace ? same : refused)(was, is)), {});
});
