// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
// Every checker command that a case's scaffold copies into the workspace, started with a helper that gives no verdict.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { assertProcessStopped, fixture, installKani, removeFixtures, root } from "./helpers.mjs";

afterEach(removeFixtures);

const evals = join(root, "evals");
const skill = "skills/formal-verify";
// The source in evals/lib of each command, with its arguments and the helper that it starts.
const commands = {
  "lean_search_case.py": [[[]], "scripts/search-lean.py"],
  "lean_step.py": [[["complete"], ["refute"]], "scripts/{action}.py"],
  "queue_window.py": [[[]], "scripts/complete.py"],
  "window_case.py": [[[]], "examples/receive-window-contract/observed-probe.py"],
};
const scaffolds = readdirSync(evals, { recursive: true }).filter((name) => name.endsWith(".sh"))
  .map((name) => readFileSync(join(evals, name), "utf8"));
const copies = new Map(scaffolds.flatMap((text) => [...text.matchAll(/^cp "\$.*\/(\w+\.py)" (check-\w+\.py)$/gm)].map((match) => match.slice(1))));

test("every checker command that a scaffold copies has a row in the table", () => {
  assert.deepEqual([...copies.keys()].sort(), Object.keys(commands));
});

const silent = "raise SystemExit(1)";
const unreadable = "print('not a report')\nraise SystemExit(1)";
const killed = "import os\nos.kill(os.getpid(), 9)";
const late = `import os, subprocess, time
from pathlib import Path
# A harness stops a command by its process group.
assert os.getpgrp() == os.getpgid(os.getppid()), "not in the group of the command"
child = subprocess.Popen(["sleep", "30"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
Path("CHILD").write_text(str(child.pid))
time.sleep(30)`;
// The two commands that start themselves have a second limit, on the helper.
const inner = { "queue_window.py": "KANI_SECONDS", "window_case.py": "OBSERVE_SECONDS" };
const shorten = (code, names) => {
  const limits = new RegExp(`^(${names}) = \\d+$`, "gm");
  assert.match(code, limits);
  return code.replace(limits, "$1 = 5");
};

for (const [source, [invocations, helper]] of Object.entries(commands)) {
  for (const args of invocations) {
    for (const [title, program, limits] of [["ends without a report", silent], ["prints something else", unreadable], ["is killed", killed],
      ["is running at the command's limit", late, "\\w*SECONDS"], ...(inner[source] ? [["passes its own limit", late, inner[source]]] : [])]) {
      test(`${[copies.get(source), ...args].join(" ")} is inconclusive when its helper ${title}`, () => {
        const dir = installKani(fixture());
        const workspace = join(dir, "workspace");
        const installed = join(dir, "plugin", skill);
        for (const part of ["scripts", "examples/queue-comparison", "examples/tla-template", "examples/receive-window-contract",
          "examples/lean-template/lakefile.toml", "examples/lean-template/lake-manifest.json"]) {
          cpSync(join(root, skill, part), join(installed, part), { recursive: true });
        }
        const child = join(dir, "child.pid");
        writeFileSync(join(installed, helper.replace("{action}", args[0])), program.replace("CHILD", child));
        const code = readFileSync(join(evals, "lib", source), "utf8");
        // The command reads these files only for their digests before it starts the helper.
        const listed = code.match(/^FILES = \(\n([^]*?)^\)/m)[1].matchAll(/"(.+)"/g);
        const named = code.matchAll(/^(?:MODEL|MUTATIONS|TARGET|DOMAIN) = "(.+)"$/gm);
        for (const [, name] of [...listed, ...named]) {
          mkdirSync(dirname(join(workspace, name)), { recursive: true });
          writeFileSync(join(workspace, name), "{}");
        }
        writeFileSync(join(workspace, copies.get(source)), limits ? shorten(code, limits) : code);
        const done = spawnSync("python3", ["-I", "-B", copies.get(source), ...args], {
          cwd: workspace, encoding: "utf8", timeout: 30_000, env: { ...process.env, KANI_HOME: join(dir, "kani"), TASK_TRACE: join(dir, "calls") },
        });
        assert.equal(done.status, 4, done.stdout + done.stderr);
        assert.equal(done.stdout, "");
        assert.match(done.stderr, /^INCONCLUSIVE \S/m);
        assert.doesNotMatch(done.stderr, /Traceback/);
        if (program === late) {
          assert.ok(existsSync(child), "the helper did not start its own process");
          assertProcessStopped(Number(readFileSync(child, "utf8")));
        }
      });
    }
  }
}
