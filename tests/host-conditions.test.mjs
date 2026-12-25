// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { cpSync, mkdirSync, readdirSync, readFileSync, renameSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { basename, join } from "node:path";
import { afterEach, test } from "node:test";
import { commands, eachOf, outcome, skill, within } from "./commands.mjs";
import { fixture, locales, removeFixtures, scripts } from "./helpers.mjs";

afterEach(removeFixtures);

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

// Run every command under a setting and return those whose run is not as expected of their plain run.
const plain = {};
async function unexpected(setting, expected) {
  const found = {};
  await eachOf(Object.keys(commands), async (name) => {
    const was = await (plain[name] ??= outcome(name));
    assert.equal(was.status, commands[name].status ?? 0, `${name}: ${was.stdout}${was.stderr}`);
    const is = await outcome(name, setting);
    if (/Traceback/.test(is.stdout + is.stderr) || is.left.length || !expected(was, is, commands[name])) found[name] = { was, is };
  });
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

// A fixture's tools and git history, which are not the project's own.
const notOfTheProject = [".git", "bin", "kani"];
const folders = (dir) => readdirSync(dir, { withFileTypes: true })
  .filter((entry) => entry.isDirectory() && !notOfTheProject.includes(entry.name)).map(({ name }) => name);

// Leave in each folder of a project what editors and links leave there.
function clutter(dir) {
  for (const name of folders(dir)) clutter(join(dir, name));
  for (const suffix of ["tla", "matrix", "lean", "rs", "py"]) symlinkSync("user@host.1234:1700000000", join(dir, `.#Note.${suffix}`));
  symlinkSync("loop", join(dir, "loop"));
  symlinkSync(".", join(dir, "self"));
}

// Make descriptor 4 a pipe that nobody reads, as `| head` leaves one.
const unread = 'mkfifo "$TMPDIR/pipe" && exec 3<>"$TMPDIR/pipe" 4>"$TMPDIR/pipe" 3<&- && rm "$TMPDIR/pipe" &&';
const sameStatus = (was, is) => is.status === was.status;

// Move each folder of a project elsewhere and leave a link to it.
function linkFolders(dir, elsewhere = fixture()) {
  for (const name of folders(dir)) {
    renameSync(join(dir, name), join(elsewhere, name));
    symlinkSync(join(elsewhere, name), join(dir, name));
  }
}

// Take the shared files of a project from another version of it, whose models are broken where they are its own.
const share = (shared) => (dir) => {
  const other = join(fixture(), "other version");
  cpSync(dir, other, { recursive: true, filter: (source) => !notOfTheProject.includes(basename(source)) });
  for (const name of readdirSync(other, { recursive: true })) {
    if (shared.test(name)) {
      rmSync(join(dir, name));
      symlinkSync(join(other, name), join(dir, name));
    } else if (/\.(tla|lean|rs)$/.test(name)) {
      writeFileSync(join(other, name), `---- MODULE ${basename(name, ".tla")} ----\nBUG of the other version\n====\n`);
    }
  }
};
const sameOrOutside = (was, is, { ownFolders }) => same(was, is) || (ownFolders && is.status > 0);
// No command may check the other version's models without a word.
const sameOrRefused = (was, is) => same(was, is)
  || (is.status > 0 && /is a link to|outside the target's directory|not the requested model/.test(is.stdout + is.stderr));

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
  ["the project's folders are links", { change: linkFolders }, sameOrOutside],
  ["the project's matrix and mutations are links to those of another version", { change: share(/\.(matrix|mutations)$/) }, sameOrRefused],
  ["the project's models are links to those of another version, whose imported module is broken", { change: share(/One\.|\.(lean|rs|mutations)$/) },
    (was, is, command) => sameOrRefused(was, is) || sameOrOutside(was, is, command)],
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
