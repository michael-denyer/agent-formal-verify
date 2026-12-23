// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import { mkdirSync, realpathSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { command, elanListsPin, fixture, logs, run, writeLeanProject } from "./helpers.mjs";

export const audited = "AUDITED 37 declarations";

export function leanFixture(log, { status = 0, audit = audited, files = [], model = "", env = {} } = {}) {
  const dir = fixture();
  const project = join(realpathSync(dir), "model");
  writeLeanProject(project);
  const lib = ".lake/build/lib/lean";
  for (const file of ["Model.lean", "Model/Sub.lean", `${lib}/Model.olean`, `${lib}/Model/Sub.olean`, `${lib}/Ghost.olean`, ".lake/packages/dep/Dep.lean"]) {
    mkdirSync(join(project, file, ".."), { recursive: true });
    writeFileSync(join(project, file), file === "Model.lean" ? model : "");
  }
  command(dir, "lean", "exit 0");
  command(dir, "elan", [
    elanListsPin,
    '[ "$4" = "--version" ] && exit 0',
    '[ -z "$TASK_DELAY" ] || sleep "$TASK_DELAY"',
    `[ "$3" = "lean" ] && { echo "\${TASK_PREFIX-${dir}}"; echo "$TASK_PREFIX_ERROR" >&2; exit "\${TASK_PREFIX_STATUS:-0}"; }`,
    // Lake writes notices, such as one for a project with both lakefiles, to stderr.
    '[ "$7" = printenv ] && { echo "info: [root]: lakefile.lean and lakefile.toml are both present; using lakefile.lean" >&2; echo "$LEAN_PATH"; exit 0; }',
    'if [[ "$8" == */lean-replay.lean ]]; then echo replay >> "$TASK_TRACE"; sed "s/^/replaying /" "$AFV_REPLAY_MODULES"; [ -z "$TASK_REPLAY" ] || { echo "$TASK_REPLAY"; exit 1; }; exit "${TASK_REPLAY_EXIT:-0}"; fi',
    // A native build of the analysis runs in lake env as a program of its own.
    'if [[ "$6" == env && "$7" == */lean-analysis-* ]]; then exec "${@:7}"; fi',
    'if [[ "$9" == */lean-analysis.lean && "${10}" == audit ]]; then echo audit >> "$TASK_TRACE"; sed "s/^/module /" "${@: -1}"; printf "%s\\n" "$TASK_AUDIT"; exit "${TASK_AUDIT_EXIT:-0}"; fi',
    'shift 6; printf "%s\\n" "$@" > "$TASK_BUILT"',
    `[ ${status} -ne 0 ] || for target; do target=\${target#"$TASK_PROJECT/"}; echo "$TASK_PROJECT/.lake/build/lib/lean/\${target%.lean:olean}.olean"; done`,
    // A slow build writes the objects first, so the checker must keep output it read before reporting progress.
    '[ -z "$TASK_DELAY" ] || sleep "$TASK_DELAY"',
    `cat "${resolve(logs, log)}" >&2; exit ${status}`,
  ].join("\n"));
  const environment = (output) => ({ LEAN_PATH: join(project, lib), TASK_AUDIT: output, TASK_BUILT: join(dir, "built"), TASK_PROJECT: project, ...env });
  const check = (args = files, output = audit, extra = {}) => run(dir, "lean-check.sh", [project, ...args], { ...environment(output), ...extra });
  const complete = (output, ...args) => run(dir, "complete.py",
    [join(project, "Model.lean"), "--new", "--no-fixes", "--no-contract", "checker fixture", ...args], environment(output));
  return { dir, project, check, complete, result: check() };
}

export const statement = (name, kind = "theorem", typeExpr = "type", valueExpr = null, module = "Model") =>
  "STATEMENT " + JSON.stringify({ module, name, kind, typeExpr, valueExpr, type: typeExpr });

export const statementAudit = (...records) => [...records, audited].join("\n");

// Variants of a valid statements record that every reader must refuse, with the reason it names. They are
// edited as text because JSON.stringify writes 1.0 as 1 and cannot repeat a field.
export function invalidRecords(text) {
  const format = (value) => text.replace(/"format": ?\d+/, `"format": ${value}`);
  const repeated = (field, value) => text.replace(`"${field}":`, `"${field}": ${JSON.stringify(value)}, "${field}":`);
  const record = JSON.parse(text);
  const [first] = record.declarations;
  return [
    ["a boolean format", format("true"), "unsupported statements format"],
    ["a floating-point legacy format", format("1.0"), "unsupported statements format"],
    ["a floating-point current format", format("2.0"), "unsupported statements format"],
    ["a repeated record field", repeated("module", "Wrong"), "duplicate field module"],
    ["a repeated declaration field", repeated("typeHash", "0".repeat(64)), "duplicate field typeHash"],
    ["a repeated declaration", JSON.stringify({ ...record, declarations: [...record.declarations, first] }), `duplicate declaration ${first.name}`],
    ["a record nested too deeply", "[".repeat(1_000_000), "JSON is nested too deeply"],
    ["a truncated record", '{"format": 2', "Expecting ',' delimiter: line 1 column 13 (char 12)"],
    ["a record that is not UTF-8", Buffer.from([0xff]), "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"],
  ];
}

// A model source whose header comment holds an Approximations section with these entries, from line 6.
export const ledgerModel = (...entries) => ["/-!", "Header.", "", "## Approximations", "", ...entries, "-/", "namespace Model", ""].join("\n");
