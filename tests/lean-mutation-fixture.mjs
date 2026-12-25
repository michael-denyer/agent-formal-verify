// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { command, elanListsPin, fixture, leanPin, logs, run, writeLeanProject } from "./helpers.mjs";

export function freezeRecord(path, theorems) {
  const names = [["Step.step", "definition"], ...theorems.map((name) => [name, "theorem"])];
  const audit = names.map(([name, kind]) => ({
    module: "Model.Step", name, kind, type: "Prop", typeExpr: "Prop", valueExpr: null,
  }));
  const typeHash = createHash("sha256").update("Prop").digest("hex");
  const declarations = audit.map(({ name, kind, type }) => ({ name, kind, type, typeHash, valueHash: null }));
  writeFileSync(path, JSON.stringify({ format: 1, module: "Model.Step", toolchain: leanPin, declarations }));
  return audit.map((entry) => "STATEMENT " + JSON.stringify(entry)).join("\n");
}

export function leanProject() {
  const dir = fixture();
  const project = join(dir, "lean");
  writeLeanProject(project);
  mkdirSync(join(project, "Model"));
  return { dir, project };
}

export const leanNote = "NOTE Lean detections mean existing proofs fail, not that theorem statements are false or hypotheses satisfiable.\n";

export const leanDecl = (name, line, { private: hidden = false, theorem = true, type = "Prop" } = {}) =>
  ({ name, private: hidden, theorem, type, start: [line, 0], end: [line + 1, 0] });

export const leanCommand = (property, line, statement = "Prop") =>
  ({ property, statement, start: [line, 0], end: [line + 1, 0] });

export const leanError = (line, extra = {}) => ({ pos: { line, column: 2 }, data: "unsolved goals", ...extra });

export const leanAnalysis = (declarations, errors = [], commands = []) => ({ declarations, errors, commands });

export function leanMutations(model, frozen, baseline, mutations, outcomes, env = {}, launch = run) {
  const { dir, project } = leanProject();
  writeFileSync(join(project, "Model/Step.lean"), model);
  const audit = freezeRecord(join(project, "Model/Step.statements"), frozen);
  writeFileSync(join(project, "Model/Step.mutations"), mutations);
  command(dir, "lean", "exit 0");
  const config = join(dir, "analysis.json");
  writeFileSync(config, JSON.stringify({ baseline, mutations: outcomes }));
  writeFileSync(join(dir, "calls"), "");
  command(dir, "elan", [
    elanListsPin,
    '[ "$4" = "--version" ] && { echo version >> "$TASK_TRACE"; exit 0; }',
    '[ "$6" = query ] && { sleep "${TASK_LEAN_BUILD_DELAY:-0}"; echo "$TASK_PROJECT/.lake/build/lib/lean/Model/Step.olean"; exit 0; }',
    '[[ "$9" == */lean-analysis.lean && "${10}" == audit ]] && { echo "$TASK_AUDIT"; echo "AUDITED 1 declarations"; exit 0; }',
    '[[ "$8" == */lean-replay.lean ]] && { sed "s/^/replaying /" "$AFV_REPLAY_MODULES"; exit 0; }',
    `[ "$4" = --print-prefix ] && { echo "${dir}"; exit 0; }`,
    '[ "$6" = env ] && [ "$7" != lean ] && { shift 6; exec "$@"; }',
    'echo analyse >> "$TASK_TRACE"',
    '[[ "$9" == */lean-analysis.lean && "${10}" == analyze ]] || { echo "unexpected elan call: $*" >&2; exit 9; }',
    '[ -z "${TASK_LEAN_DELAY-}" ] || sleep "$TASK_LEAN_DELAY"',
    '[ -z "${TASK_LEAN_NOTE-}" ] || echo "$TASK_LEAN_NOTE"',
    '[ -z "${TASK_LEAN_FAIL-}" ] || exit 1',
    '[ -z "${TASK_LEAN_KILL-}" ] || [[ "$(< "${11}")" != *"$TASK_LEAN_KILL"* ]] || kill -KILL $$',
    'python3 "$TASK_LEAN_DRIVER" "$TASK_LEAN_CONFIG" "${11}" || exit "$?"',
    'kind=mutant',
    '[ "${11}" -ef "$TASK_PROJECT/Model/Step.lean" ] && kind=original',
    'if [ "${TASK_LEAN_HANG-}" = "$kind" ]; then',
    '  sleep 8 &',
    '  printf "%s\\n" "$$" "$!" "${11}" > "$TASK_TRACE.hang"',
    '  wait',
    'fi',
  ].join("\n"));
  const result = launch(dir, "mutate.py", [join(project, "Model/Step.mutations")], {
    TASK_PROJECT: project, TASK_AUDIT: audit, LEAN_PATH: join(project, ".lake/build/lib/lean"),
    TASK_LEAN_DRIVER: join(logs, "lean-analysis.py"), TASK_LEAN_CONFIG: config, ...env,
  });
  assert.equal(readFileSync(join(project, "Model/Step.lean"), "utf8"), model);
  return {
    ...result,
    modelPath: realpathSync(join(project, "Model/Step.lean")),
    calls: readFileSync(join(dir, "calls"), "utf8").trim().split("\n").filter(Boolean),
  };
}

export const noStep = "mutation no step\n- n + 1\n+ n\n";

// The Approximations section that Lean completion requires, after the model so that its lines keep their numbers.
export const ledger = "/-!\n## Approximations\n\n- exact `step` step.c:1: the same increment.\n-/\n";

export function completeLean(dir, mutations, env, properties, ...args) {
  const witnesses = properties.map((theorem) => "WITNESS " + JSON.stringify({ status: "no-hypotheses", theorem, reason: "" }));
  return run(dir, "complete.py",
    [mutations.replace(/\.mutations$/, ".lean"), "--new", "--no-fixes", "--no-contract", "checker fixture", ...args],
    { ...env, TASK_AUDIT: [env.TASK_AUDIT, ...witnesses].join("\n") });
}
