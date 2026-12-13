// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { command, fixture, installKani, KANI, logs, run, writeJson } from "./helpers.mjs";

export const calls = (dir) => (existsSync(join(dir, "calls")) ? readFileSync(join(dir, "calls"), "utf8") : "");
export const runKani = (dir, script, args = [], extra = {}) => run(dir, script, args, { KANI_HOME: join(dir, "kani"), ...extra });

export const kaniBundle = (config = {}) => installKani(fixture(), config);

export function kaniFixture(outcome = "success", config = {}) {
  const report = JSON.parse(readFileSync(join(logs, `kani-${outcome}.json`), "utf8"));
  const name = report.verification_results.results[0].harness_id;
  const dir = kaniBundle({ harnesses: { [name]: 3 }, ...config });
  writeFileSync(join(dir, "Cargo.toml"), '[package]\nname="fixture"\nversion="0.1.0"\n');
  writeJson(join(dir, "report.json"), report);
  command(dir, "cargo", `shift; if [ ! -x "$KANI_HOME/kani-${KANI}/bin/kani-driver" ]; then echo auto-install >> "$TASK_TRACE"; exit 99; fi; exec "$KANI_HOME/kani-${KANI}/bin/kani-driver" "$@"`);
  return { dir, name, report };
}

export const originalStep = "const STEP: u8 = 1;";
export const mutatedStep = "const STEP: u8 = 2;";
export const stepEdit = `- ${originalStep}\n+ ${mutatedStep}\n`;
export const rustSource = (name) => `${originalStep}
#[cfg(kani)]
mod proofs {
  #[kani::proof]
  #[kani::unwind(3)]
  fn ${name.split("::").at(-1)}() {
    assert_eq!(super::STEP, 1);
    kani::cover!(true);
  }
}
`;

export function rustMutation(dir, name, label = "guard") {
  writeFileSync(join(dir, "baseline.json"), readFileSync(join(logs, "kani-success.json")));
  mkdirSync(join(dir, "src"), { recursive: true });
  writeFileSync(join(dir, "src/lib.rs"), rustSource(name));
  const mutations = join(dir, "src/lib.mutations");
  writeFileSync(mutations, `mutation ${label}\ndetects ${name}\n${stepEdit}`);
  return mutations;
}
