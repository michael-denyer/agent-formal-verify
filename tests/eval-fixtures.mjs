// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fixture, root } from "./helpers.mjs";
import { use, result } from "./eval-events.mjs";

export const evals = join(root, "evals");
export const receive = "lean-receive-window", rust = "kani-frame-size", tla = "tla-mailbox-close", setFull = "tla-mailbox-set-full";
export const frameFix = "fixed-the-overflow", windowFix = "fixed-the-window-edge", cFix = "fixed-close";
export const kaniCheck = "checked-record-offset-with-a-satisfied-cover", harnessCovers = "harness-covers-record-offset";
export const reach = "added-a-passing-reach-witness", closeWitness = "witness-covers-close";
export const replay = "replayed-the-fix-commit-as-a-detected-mutation";
export const baselineFirst = "recorded-the-baseline-before-editing-the-harness";
export const leanWitnesses = "witnesses-checked-after-the-update";
export const source = (name, commit, file) => readFileSync(join(evals, name, "commits", commit, file), "utf8");

export function write(dir, file, text) {
  mkdirSync(dirname(join(dir, file)), { recursive: true });
  writeFileSync(join(dir, file), text);
}

export function shell(command, output, error = false) {
  return [use("run", "Bash", { command }), result("run", output, error)];
}

export function edit(path) {
  return [use("change", "Edit", { file_path: path }), result("change", "changed")];
}

export function opencodeShell(command, output, workdir) {
  return [{ type: "tool_use", part: { tool: "shell", state: { status: "completed", input: { command, workdir }, output } } }];
}

export function grade(name, workspace, events = [], options = {}) {
  const dir = fixture();
  const trace = join(dir, "events");
  const output = join(dir, "grades");
  writeFileSync(trace, events.map((e) => JSON.stringify(e)).join("\n"));
  const done = spawnSync("python3", ["-I", "-B", join(evals, "lib/grade.py"), join(evals, name), options.harness ?? "claude", trace,
    ...(workspace ? ["--workspace", workspace] : []), ...(options.active ? ["--probe-workspace"] : []), "--json", output],
  { encoding: "utf8", timeout: 75000, env: { ...process.env, ...options.env } });
  if (options.error) {
    assert.equal(done.status, 2, done.stderr);
    return done.stderr;
  }
  assert.equal(done.status, 0, done.stderr);
  if (options.stdout) return done.stdout;
  const checks = JSON.parse(readFileSync(output, "utf8")).checks;
  return Object.fromEntries(checks.map((check) => [check.name, options.reasons ? check.reason : check.status]));
}
