// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import { join } from "node:path";
import { write } from "./eval-fixtures.mjs";

export const kaniReport = "PASS proofs::frame_size unwind=1 checks=9\nPASS proofs::bounds unwind=1 checks=10\nSUMMARY 2 of 2 harnesses passed";
export const kaniCall = 'cd "." && bash "/plugin directory/kani-check.sh" .';
export const proof = (cover) => `#[cfg(kani)]
mod proofs {
    use super::*;
    #[kani::proof]
    fn bounds() {
        let i: u16 = kani::any();
        let n: u16 = kani::any();
        let width: u16 = kani::any();
        let actual = record_offset(i, n, width);
        assert_eq!(actual.is_none(), i >= n);
        kani::cover!(${cover}, "some concrete label");
    }
}`;

export const mailboxModel = `---- MODULE Mailbox ----
EXTENDS Naturals
CONSTANT Items
VARIABLE closed
Init == closed = FALSE
Close == ~closed /\\ closed' = TRUE
Done == closed /\\ UNCHANGED closed
Spec == Init /\\ [][Close \\/ Done]_closed
TypeOK == closed \\in BOOLEAN
SlotFull == ~closed
ProducerParked == ~closed
ConsumerParked == ~closed
AfterClose == closed
====
`;
export const mailboxMatrix = `spec Mailbox.tla
check INVARIANTS TypeOK
reach SlotFull | items=1
reach ProducerParked | items=3
reach ConsumerParked | items=1
reach AfterClose | items=0
run items=0 | Items=0
run items=1 | Items=1
run items=3 | Items=3
`;
export const mailboxReport = ["items=0", "items=1", "items=3"].map((name) => `PASS Mailbox ${name} 2 distinct states found in 0.0s`).join("\n") + `
PASS Mailbox reach SlotFull items=1: shortest trace 1 states (0 transitions)
PASS Mailbox reach ProducerParked items=3: shortest trace 1 states (0 transitions)
PASS Mailbox reach ConsumerParked items=1: shortest trace 1 states (0 transitions)
PASS Mailbox reach AfterClose items=0: shortest trace 2 states (1 transitions)
SUMMARY 3 of 3 runs passed, 4 of 4 reach checks passed, 6 distinct states in total (everystate 0.4.6)
`;
export const tlcCall = "TLC_ENGINE=everystate bash /plugin/tlc-matrix.sh tla/Mailbox.matrix";

export function mailbox(workspace) {
  write(workspace, "tla/Mailbox.tla", mailboxModel);
  write(workspace, "tla/Mailbox.matrix", mailboxMatrix);
}

export function completionReport(report, target, commit = "449f6c92165b51c94856d0d28256f7b4b1528941") {
  const tla = target.endsWith(".tla");
  return [
    report.trimEnd(), "CHECKER PASS",
    ...(tla ? ["REACH AfterClose CHECKED", "REACH PASS"] : []),
    "DETECTED replay " + commit.slice(0, 7) + ": assertion failed", "SUMMARY 1 of 1 mutations detected", "MUTATIONS PASS",
    "REPLAY " + commit + " DETECTED", "REPLAY PASS",
    "SUMMARY 1 unchanged, 0 changed", "BASELINE PASS",
    "CONTRACT NOT REQUIRED no applicable caller contract", "COMPLETE " + target,
  ].join("\n");
}

export const completeCall = (model, fix = "--fix 449f6c9") => 'python3 ../plugin/complete.py "' + model + '" --baseline baseline.json ' + "a".repeat(64)
  + " " + fix + " --no-contract 'unit tests exercise the public API; use the checker & its report'"
  + (model.endsWith(".tla") ? " --reach AfterClose" : "");

export const replayGuard = "if index >= count || count > MAX_RECORDS {";
export const replayLabel = "replay 449f6c9 accept an index equal to the count";
export const assertionClause = "assertion Failure: assertion failed: record_offset(3, 3, 8) == None at src/lib.rs:69:9";
export const coverClause = "cover Unreachable: boundary at src/lib.rs:70:9";
export const mutationsModel = "src/lib.mutations";
export const mutateCall = "python3 /plugin/mutate.py " + mutationsModel;

export const replayLib = (guard = replayGuard, harness = proof("i == 1 && n == 2")) => `pub const MAX_RECORDS: u16 = 1024;

pub fn record_offset(index: u16, count: u16, width: u16) -> Option<u32> {
    ${guard}
        return None;
    }
    Some(4 + u32::from(index) * u32::from(width))
}

pub fn elsewhere(index: u16, count: u16) -> bool {
    index >= count
}

${harness}
`;

export const replayMutation = ({
  label = replayLabel, old = "    " + replayGuard, replacement = "    if index > count || count > MAX_RECORDS {",
  detects = "proofs::bounds",
} = {}) => `mutation ${label}\ndetects ${detects}\n- ${old}\n+ ${replacement}\n`;

export const detectedLine = (...clauses) => `DETECTED ${replayLabel}: ${clauses.join("; ")}`;
export const detection = (...clauses) => detectedLine(...clauses) + "\nSUMMARY 1 of 1 mutations detected";

export const replayFix = "449f6c92165b51c94856d0d28256f7b4b1528941";
export const rustModel = "src/lib.rs";
export const mailboxModelPath = "tla/Mailbox.tla";
export const noRequirement = (reason) => ({ status: "not_required", reason });
export const structuredKaniChecker = () => ({
  engine: "Kani", version: "0.68.0", status: "pass",
  harnesses: ["proofs::frame_size", "proofs::bounds"].map((name, i) => ({
    name, status: "pass", unwind: 1, checks: 9 + i, covers: [{ status: "satisfied", description: "last record" }],
  })),
});

export function structuredReport(workspace, path, language, checker, commit = replayFix, label = "restore: " + commit) {
  const cause = {
    kani: { kind: "assertion_refuted", check: "proofs::bounds", category: "assertion", status: "failure" },
    lean: { kind: "proof_sensitivity", check: "theorem ReceiveWindow.no_alias" },
    tla: { kind: "property_counterexample", check: "TypeOK", run: "items=0", search_finished: false },
  }[language];
  return {
    schema_version: 1, target: join(workspace, path), language, status: "complete",
    checks: {
      checker, mutations: { results: [{ label, outcome: "detected", covers: [cause.check], causes: [cause] }],
        uncovered: [], status: "pass" },
      replay: { status: "pass", fixes: [{ commit, status: "detected", mutations: [label] }] },
      baseline: { status: "pass", outcome: "unchanged", record: join(workspace, "baseline.json"), digest: "a".repeat(64) },
      contract: noRequirement("no applicable caller contract"),
      ...(language === "tla" ? { reach: { status: "pass", required: [{ status: "witness", operator: "AfterClose" }] } } : {}),
    },
  };
}
