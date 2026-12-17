// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import { copyFileSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const example = join(root, "skills/formal-verify/examples/receive-window-contract");
const original = readFileSync(join(root, "evals/lean-receive-window/commits/5-name-last-sequence-number/window.py"), "utf8");
export const variants = {
  original,
  partial: original.replace("seq <= self.last()", "seq <  self.last()"),
  full: original.replace("return self.base + self.size\n", "return self.base + self.size - 1\n"),
  both: original.replace("seq <= self.last()", "seq <  self.last()").replace("return self.base + self.size\n", "return self.base + self.size - 1\n"),
  refuse: original.replace("return 0 <= seq - self.base and seq <= self.last()", "return False"),
};
export function observedWindow(cwd, variant) {
  copyFileSync(join(example, "observed-cases.json"), join(cwd, "cases.json"));
  copyFileSync(join(example, "observed-probe.py"), join(cwd, "probe.py"));
  writeFileSync(join(cwd, "window.py"), variants[variant]);
}
export function freshProbe(cwd) {
  return ["python3", "-B", "-X", `pycache_prefix=${join(cwd, "empty-cache")}`, "probe.py"];
}
