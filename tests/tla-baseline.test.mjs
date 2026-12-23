// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { fixture, locales, removeFixtures, run, scripts } from "./helpers.mjs";
import { models, baseline, lines, edit, recordedThenEdited, assertChanged, assertUnchanged, tla } from "./baseline-fixture.mjs";

afterEach(removeFixtures);

test("a TLA+ check line that loses a property is changed", () => {
  const outcome = recordedThenEdited(null, "matrix", ({ matrix }) => edit(matrix, "check INVARIANTS TypeOK InWindow", "check INVARIANTS TypeOK"));
  assertChanged(outcome, "matrix", "removed check BoundedQueue.tla INVARIANTS InWindow");
});

test("moving TLA+ checks below their runs loses those runs' guarantees", () => {
  const outcome = recordedThenEdited(null, "matrix", ({ matrix }) => {
    const text = readFileSync(matrix, "utf8");
    const checks = text.split("\n").filter((line) => line.startsWith("check "));
    writeFileSync(matrix, text.split("\n").filter((line) => !line.startsWith("check ")).join("\n") + checks.join("\n") + "\n");
  });
  assertChanged(outcome, "matrix", "removed check BoundedQueue.tla INVARIANTS InWindow");
});

test("a TLA+ reach check records the first matching run's inputs", () => {
  const setup = ({ matrix }) => edit(matrix, "reach WindowFull | window=1", "reach WindowFull | window=");
  const outcome = recordedThenEdited(setup, "matrix", ({ matrix }) => {
    const text = readFileSync(matrix, "utf8");
    const runs = text.split("\n").filter((line) => line.startsWith("run "));
    writeFileSync(matrix, text.split("\n").filter((line) => !line.startsWith("run ")).join("\n") + runs.reverse().join("\n") + "\n");
  });
  assertChanged(outcome, "matrix", "changed reach BoundedQueue.tla WindowFull");
});

test("repeated TLA+ spec sections keep their checks attached to their own runs", () => {
  const setup = ({ matrix }) => writeFileSync(matrix, [
    "spec BoundedQueue.tla", "check INVARIANTS TypeOK InWindow", "run first | Window=1 Items=3",
    "spec BoundedQueue.tla", "check INVARIANTS TypeOK", "run second | Window=2 Items=3", "",
  ].join("\n"));
  const outcome = recordedThenEdited(setup, "matrix", ({ matrix }) => {
    edit(matrix, "check INVARIANTS TypeOK InWindow", "check INVARIANTS TypeOK");
    edit(matrix, "run second", "check INVARIANTS InWindow\nrun second");
  });
  assertChanged(outcome, "matrix", "removed check BoundedQueue.tla INVARIANTS InWindow | [run BoundedQueue.tla first]");
});

test("adding a TLA+ check strengthens an existing run without changing its baseline", () => {
  const setup = ({ matrix }) => edit(matrix, "check INVARIANTS TypeOK InWindow", "check INVARIANTS TypeOK");
  const outcome = recordedThenEdited(setup, "matrix", ({ matrix }) => edit(matrix, "check INVARIANTS TypeOK", "check INVARIANTS TypeOK InWindow"));
  assertUnchanged(outcome, "matrix");
});

test("duplicate TLA+ checks cannot stand in for a check on a different occurrence of the same run label", () => {
  const section = "spec BoundedQueue.tla\ncheck INVARIANTS TypeOK InWindow\nrun same | Window=1 Items=3\n";
  const setup = ({ matrix }) => writeFileSync(matrix, section + section);
  const outcome = recordedThenEdited(setup, "matrix", ({ matrix }) => writeFileSync(matrix,
    section.replace("TypeOK InWindow", "TypeOK InWindow InWindow") + section.replace("TypeOK InWindow", "TypeOK")));
  assertChanged(outcome, "matrix", "removed check BoundedQueue.tla INVARIANTS InWindow");
});

test("an unedited matrix that repeats a spec section compares unchanged", () => {
  const section = "spec BoundedQueue.tla\ncheck INVARIANTS TypeOK InWindow\nrun same | Window=1 Items=3\n";
  const setup = ({ matrix }) => writeFileSync(matrix, section + section);
  assertUnchanged(recordedThenEdited(setup, "matrix", () => {}), "matrix");
});

test("adding, removing or changing a TLA+ symmetry line, or editing its operator, is changed", () => {
  const symmetric = (line) => [
    "spec BoundedQueue.tla", ...line, "check INVARIANTS TypeOK InWindow", "reach WindowFull | window=1", "run window=1 items=3 | Window=1 Items=3",
    "spec BoundedQueue.tla", "check PROPERTIES AllConsumed", "run window=1 items=3 | Window=1 Items=3", "",
  ].join("\n");
  const setup = (line) => ({ matrix, spec }) => {
    writeFileSync(matrix, symmetric(line));
    edit(spec, "\n====", "\nPerms == {}\nOther == {}\n====");
  };
  const runItem = "[run BoundedQueue.tla window=1 items=3]";
  const reachItem = "[reach BoundedQueue.tla WindowFull | window=1]";
  const added = recordedThenEdited(setup([]), "matrix", ({ matrix }) => writeFileSync(matrix, symmetric(["symmetry Perms"])));
  assertChanged(added, "matrix", `added symmetry BoundedQueue.tla Perms | ${runItem}`, `added symmetry BoundedQueue.tla Perms | ${reachItem}`);
  const removed = recordedThenEdited(setup(["symmetry Perms"]), "matrix", ({ matrix }) => writeFileSync(matrix, symmetric([])));
  assertChanged(removed, "matrix", `removed symmetry BoundedQueue.tla Perms | ${runItem}`, `removed symmetry BoundedQueue.tla Perms | ${reachItem}`);
  const changed = recordedThenEdited(setup(["symmetry Perms"]), "matrix", ({ matrix }) => writeFileSync(matrix, symmetric(["symmetry Other"])));
  assertChanged(changed, "matrix", `removed symmetry BoundedQueue.tla Perms | ${runItem}`, `added symmetry BoundedQueue.tla Other | ${runItem}`);
  const edited = recordedThenEdited(setup(["symmetry Perms"]), "matrix", tla("Perms == {}", "Perms == {{}}"));
  assertChanged(edited, "matrix", "changed definition BoundedQueue.tla Perms");
  assertUnchanged(recordedThenEdited(setup(["symmetry Perms"]), "matrix", () => {}), "matrix");
});

test("an added or removed unfired line is changed", () => {
  const exempt = ({ matrix }) => edit(matrix, "check INVARIANTS TypeOK InWindow", "unfired Produce\ncheck INVARIANTS TypeOK InWindow");
  const added = recordedThenEdited(() => {}, "matrix", exempt);
  assertChanged(added, "matrix", "added unfired BoundedQueue.tla Produce");
  const removed = recordedThenEdited(exempt, "matrix", ({ matrix }) => edit(matrix, "unfired Produce\n", ""));
  assertChanged(removed, "matrix", "removed unfired BoundedQueue.tla Produce");
  assertUnchanged(recordedThenEdited(exempt, "matrix", () => {}), "matrix");
});

test("a TLA+ Spec that loses fairness is changed", () => {
  assertChanged(recordedThenEdited(null, "matrix", tla(" /\\ WF_vars(Consume)", "")), "matrix", "changed definition BoundedQueue.tla Spec");
});

test("a TLA+ subscript that Spec names under [][...]_ and WF_ is changed", () => {
  const outcome = recordedThenEdited(null, "matrix", tla("vars == <<next, consumed>>", "vars == <<next>>"));
  assertChanged(outcome, "matrix", "changed definition BoundedQueue.tla vars");
});

test("a TLA+ subscript is followed in a fairness definition, under a quantifier and after spaces", () => {
  const spec = "Spec == Init /\\ [][Next]_vars /\\ WF_vars(Claim) /\\ WF_vars(Consume)";
  const shapes = [
    "Fairness == WF_vars(Claim) /\\ WF_vars(Consume)\nSpec == Init /\\ [][Next]_<<next, consumed>> /\\ Fairness",
    "Act(k) == Claim \\/ Consume\nSpec == Init /\\ [][Next]_<<next, consumed>> /\\ \\A k \\in {1} : WF_vars(Act(k))",
    "Spec == Init /\\ [] [Next]_vars",
    "Spec == Init /\\ [][Next]_<<next, consumed>> /\\ []<><<Consume>>_vars",
  ];
  for (const shape of shapes) {
    const setup = (files) => {
      edit(files.spec, "UNCHANGED vars", "UNCHANGED <<next, consumed>>");
      edit(files.spec, spec, shape);
    };
    const outcome = recordedThenEdited(setup, "matrix", tla("vars == <<next, consumed>>", "vars == <<next>>"));
    assertChanged(outcome, "matrix", "changed definition BoundedQueue.tla vars");
  }
});

test("a weakened TLA+ property is changed", () => {
  const outcome = recordedThenEdited(null, "matrix", tla("next <= consumed + Window", "next <= consumed + Window + 1"));
  assertChanged(outcome, "matrix", "changed definition BoundedQueue.tla InWindow");
});

test("a TLA+ helper that a property references is changed, and an action that none references is not", () => {
  const helper = tla("AllConsumed == <>(consumed = Items)", "Finished == consumed = Items\nAllConsumed == <>Finished");
  const outcome = recordedThenEdited(helper, "matrix", tla("Finished == consumed = Items", "Finished == consumed >= 0"));
  assertChanged(outcome, "matrix", "changed definition BoundedQueue.tla Finished");
  assertUnchanged(recordedThenEdited(null, "matrix", tla("next' = next + 1", "next' = next + 2")), "matrix");
});

test("a TLA+ operator that only a function definition's domain references is changed", () => {
  const helper = tla("InWindow == consumed <= next /\\ next <= consumed + Window",
    "Slots == 0..Window\nFits[k \\in Slots] == next <= consumed + k\nInWindow == consumed <= next /\\ \\E k \\in DOMAIN Fits : Fits[k]");
  const outcome = recordedThenEdited(helper, "matrix", tla("Slots == 0..Window", "Slots == 0..Items"));
  assertChanged(outcome, "matrix", "changed definition BoundedQueue.tla Slots");
});

test("a TLA+ definition before the module header or after its closing line does not hide a change", () => {
  const trailing = ({ spec }) => {
    edit(spec, "next <= consumed + Window", "next <= consumed + Window + 1");
    writeFileSync(spec, readFileSync(spec, "utf8") + "InWindow == consumed <= next /\\ next <= consumed + Window\n");
  };
  assertChanged(recordedThenEdited(null, "matrix", trailing), "matrix", "changed definition BoundedQueue.tla InWindow");
  const leading = (files) => {
    edit(files.spec, "EXTENDS Naturals", "EXTENDS Naturals, Limits");
    edit(files.spec, "AllConsumed == <>(consumed = Items)", "AllConsumed == <>Equal(consumed, Items)");
    writeFileSync(files.spec, "Equal(n, m) == n = m\n" + readFileSync(files.spec, "utf8"));
    writeFileSync(join(files.dir, "tla/Limits.tla"), "---- MODULE Limits ----\nEqual(n, m) == n = m\n====\n");
  };
  const change = ({ dir }) => edit(join(dir, "tla/Limits.tla"), "n = m", "TRUE");
  assertChanged(recordedThenEdited(leading, "matrix", change), "matrix", "changed definition Limits.tla Equal");
});

test("TLA+ properties follow transitive local imports and leave unrelated action bodies free to change", () => {
  function setup(files) {
    edit(files.spec, "EXTENDS Naturals", "EXTENDS Naturals,\n  Predicates");
    edit(files.spec, "AllConsumed == <>(consumed = Items)", "AllConsumed == <>Finished(consumed, Items)");
    writeFileSync(join(files.dir, "tla/Predicates.tla"),
      "---- MODULE Predicates ----\nEXTENDS Limits\nFinished(n, total) == Equal(n, total)\n====\n");
    writeFileSync(join(files.dir, "tla/Limits.tla"),
      "---- MODULE Limits ----\nEqual(n, m) == n = m\nOtherAction == TRUE\n====\n");
  }
  const change = (from, to) => ({ dir }) => edit(join(dir, "tla/Limits.tla"), from, to);
  assertChanged(recordedThenEdited(setup, "matrix", change("n = m", "TRUE")), "matrix", "changed definition Limits.tla Equal");
  assertUnchanged(recordedThenEdited(setup, "matrix", change("OtherAction == TRUE", "OtherAction == FALSE")), "matrix");
});

test("a multi-line LOCAL definition with a tab after LOCAL does not hide the imported operator of that name", () => {
  function setup(files) {
    edit(files.spec, "EXTENDS Naturals", "EXTENDS Naturals, Shared, Hidden");
    edit(files.spec, "AllConsumed == <>(consumed = Items)", "AllConsumed == <>Finished(consumed, Items)");
    writeFileSync(join(files.dir, "tla/Shared.tla"), "---- MODULE Shared ----\nFinished(n, total) == n = total\n====\n");
    writeFileSync(join(files.dir, "tla/Hidden.tla"), "---- MODULE Hidden ----\nLOCAL\tFinished(n, total) ==\n  TRUE\n====\n");
  }
  assertChanged(recordedThenEdited(setup, "matrix", ({ dir }) => edit(join(dir, "tla/Shared.tla"), "n = total", "TRUE")),
    "matrix", "changed definition Shared.tla Finished");
});

test("a locally imported operator with an indented header is tracked", () => {
  const setup = (files) => {
    edit(files.spec, "EXTENDS Naturals", "EXTENDS Naturals, Limits");
    edit(files.spec, "AllConsumed == <>(consumed = Items)", "AllConsumed == <>Equal(consumed, Items)");
    writeFileSync(join(files.dir, "tla/Limits.tla"), "---- MODULE Limits ----\n  Equal(n, m) == n = m\n====\n");
  };
  assertChanged(recordedThenEdited(setup, "matrix", ({ dir }) =>
    edit(join(dir, "tla/Limits.tla"), "n = m", "TRUE")), "matrix", "Limits.tla");
});

test("a local TLA+ instance retains both its operator bodies and its substitutions", () => {
  function setup(files) {
    edit(files.spec, "AllConsumed == <>(consumed = Items)",
      "Bounds == INSTANCE Limit WITH Max <- Items\nAllConsumed == <>Bounds!Finished(consumed)");
    writeFileSync(join(files.dir, "tla/Limit.tla"),
      "---- MODULE Limit ----\nCONSTANT Max\nFinished(n) == n = Max\n====\n");
  }
  assertChanged(recordedThenEdited(setup, "matrix", ({ dir }) =>
    edit(join(dir, "tla/Limit.tla"), "n = Max", "TRUE")), "matrix", "Limit.tla");
  assertChanged(recordedThenEdited(setup, "matrix", tla("Max <- Items", "Max <- Window")), "matrix", "BoundedQueue.tla");
});

test("indented LET definitions keep per-definition records for actions and properties", () => {
  const setup = (files) => {
    edit(files.spec, "         /\\ next' = next + 1", "         /\\ LET step == 1\n            IN next' = next + step");
    edit(files.spec, "AllConsumed == <>(consumed = Items)", "AllConsumed ==\n    LET done == consumed = Items\n    IN <>done");
  };
  assertUnchanged(recordedThenEdited(setup, "matrix", tla("step == 1", "step == 2")), "matrix");
  assertChanged(recordedThenEdited(setup, "matrix", tla("done == consumed = Items", "done == consumed >= 0")),
    "matrix", "changed definition BoundedQueue.tla AllConsumed");
});

test("a nested LET closes only its own scope, so a later definition of the outer LET stays local", () => {
  const setup = tla("AllConsumed == <>(consumed = Items)",
    "AllConsumed ==\n    LET done == LET all == Items IN consumed = all\n        also == TRUE\n    IN <>(done /\\ also)");
  assertChanged(recordedThenEdited(setup, "matrix", tla("also == TRUE", "also == FALSE")),
    "matrix", "changed definition BoundedQueue.tla AllConsumed");
});

test("an imported module with an indented LET definition keeps per-definition records", () => {
  const setup = (files) => {
    edit(files.spec, "EXTENDS Naturals", "EXTENDS Naturals, Limits");
    edit(files.spec, "AllConsumed == <>(consumed = Items)", "AllConsumed == <>Equal(consumed, Items)");
    writeFileSync(join(files.dir, "tla/Limits.tla"),
      "---- MODULE Limits ----\nEqual(n, m) ==\n  LET same == n = m IN same\nOtherAction == TRUE\n====\n");
  };
  const change = (from, to) => ({ dir }) => edit(join(dir, "tla/Limits.tla"), from, to);
  assertChanged(recordedThenEdited(setup, "matrix", change("same == n = m", "same == TRUE")), "matrix", "changed definition Limits.tla Equal");
  assertUnchanged(recordedThenEdited(setup, "matrix", change("OtherAction == TRUE", "OtherAction == FALSE")), "matrix");
});

test("an indented TLA+ definition after a LET closes, or a column-0 one inside a LET, compares the whole module", () => {
  for (const replacement of [
    "Unused ==\n  LET one == 1 IN one\n  Finished == consumed = Items\nAllConsumed == <>Finished",
    "AllConsumed ==\n  LET\nFinished == consumed = Items\n  IN <>Finished",
    "AllConsumed ==\n  LET Finished == consumed = Items\na ++ b == a + b\n  IN <>Finished",
  ]) {
    const setup = tla("AllConsumed == <>(consumed = Items)", replacement);
    assertChanged(recordedThenEdited(setup, "matrix", tla("Finished == consumed = Items", "Finished == TRUE")),
      "matrix", "changed module text");
  }
});

test("a TLA+ Init that Spec narrows is changed", () => {
  assertChanged(recordedThenEdited(null, "matrix", tla("Init == next = 0 /\\ consumed = 0", "Init == next = 0 /\\ consumed = 0 /\\ Items = 0")), "matrix", "changed definition BoundedQueue.tla Init");
});

test("an edit on an unindented continuation line of a TLA+ property is changed", () => {
  const unindented = tla("InWindow == consumed <= next /\\ next <= consumed + Window", "InWindow ==\nconsumed <= next /\\\nnext <= consumed + Window");
  const outcome = recordedThenEdited(unindented, "matrix", tla("\nnext <= consumed + Window", "\nnext <= consumed + Window + 1"));
  assertChanged(outcome, "matrix", "changed definition BoundedQueue.tla InWindow");
});

test("a TLA+ operator with an operator parameter is its own recorded definition", () => {
  const higherOrder = (files) => {
    edit(files.spec, "InWindow == consumed <= next /\\ next <= consumed + Window", "InWindow == consumed <= next /\\ next <= consumed + Window /\\ Holds(Bounded)");
    edit(files.spec, "\nSpec ==", "\nBounded(n) == n >= 0\nHolds(P(_)) == P(next)\n\nSpec ==");
  };
  const outcome = recordedThenEdited(higherOrder, "matrix", tla("Holds(P(_)) == P(next)", "Holds(P(_)) == TRUE"));
  assertChanged(outcome, "matrix", "changed definition BoundedQueue.tla Holds");
});

test("TLA+ definitions with nested brackets or a leading digit are their own recorded definitions", () => {
  const named = (files) => {
    edit(files.spec, "InWindow == consumed <= next /\\ next <= consumed + Window", "InWindow == consumed <= next /\\ next <= 1aBound /\\ Pair[[a |-> 0]] = 0");
    edit(files.spec, "\nSpec ==", "\n1aBound == consumed + Window\nPair[r \\in [a : {0, 1}]] == r.a\n\nSpec ==");
  };
  assertChanged(recordedThenEdited(named, "matrix", tla("1aBound == consumed + Window", "1aBound == consumed + Window + 1")), "matrix", "changed definition BoundedQueue.tla 1aBound");
  assertChanged(recordedThenEdited(named, "matrix", tla("== r.a", "== 0")), "matrix", "changed definition BoundedQueue.tla Pair");
});

test("infix operator definitions and column-zero LET lines keep per-definition records", () => {
  const unused = tla("Unused == 5", "Unused == 6");
  const infix = (files) => {
    edit(files.spec, "\nSpec ==", "\na \\prec b == a < b\nUnused == 5\n\nSpec ==");
    edit(files.spec, "next <= consumed + Window", "next \\prec consumed + Window + 1");
  };
  assertChanged(recordedThenEdited(infix, "matrix", tla("a \\prec b == a < b", "a \\prec b == a <= b")), "matrix",
    "changed definition BoundedQueue.tla \\prec");
  assertUnchanged(recordedThenEdited(infix, "matrix", unused), "matrix");
  const shared = (files) => {
    edit(files.spec, "\nSpec ==", "\nSpare == TRUE  a \\prec b == a < b\nUnused == 5\n\nSpec ==");
    edit(files.spec, "next <= consumed + Window", "next \\prec consumed + Window + 1");
  };
  assertChanged(recordedThenEdited(shared, "matrix", tla("a \\prec b == a < b", "a \\prec b == a <= b")), "matrix",
    "changed definition BoundedQueue.tla \\prec");
  assertUnchanged(recordedThenEdited(shared, "matrix", unused), "matrix");
  // A body that ends in an unspaced set difference or conjunction is not the start of an infix definition.
  const difference = (files) => {
    edit(files.spec, "\nSpec ==", "\nTail == {1}\nPool == {1, 2}\nUnused == Pool \\Tail\nLimit == Window\n\nSpec ==");
    edit(files.spec, "next <= consumed + Window", "next <= consumed + Limit");
  };
  assertChanged(recordedThenEdited(difference, "matrix", tla("Limit == Window", "Limit == Window + 1")), "matrix",
    "changed definition BoundedQueue.tla Limit");
  // SANY reads \mod as set difference too, although tla2tex typesets it as an operator.
  for (const word of ["Tail", "mod"]) {
    const wrapped = (files) => {
      edit(files.spec, "\nSpec ==", `\n${word} == {1}\nPool == {1, 2}\nUnused ==\nPool \\${word} Limit == Window\n\nSpec ==`);
      edit(files.spec, "next <= consumed + Window", "next <= consumed + Limit");
    };
    assertChanged(recordedThenEdited(wrapped, "matrix", tla("Limit == Window", "Limit == Window + 1")), "matrix");
  }
  const conjunction = (files) => edit(files.spec, "\nSpec ==", "\nSpare == TRUE /\\TRUE\nUnused == 5\n\nSpec ==");
  assertUnchanged(recordedThenEdited(conjunction, "matrix", tla("Unused == 5", "Unused == 6")), "matrix");
  const symbolic = (files) => edit(files.spec, "\nSpec ==", "\na ++ b == a + b\nUnused == 5\n\nSpec ==");
  assertUnchanged(recordedThenEdited(symbolic, "matrix", unused), "matrix");
  const local = tla("InWindow == consumed <= next /\\ next <= consumed + Window", "InWindow ==\nLET d == consumed + Window IN\nconsumed <= next /\\ next <= d");
  assertChanged(recordedThenEdited(local, "matrix", tla("consumed + Window IN", "consumed + Window + 1 IN")), "matrix", "changed definition BoundedQueue.tla InWindow");
  const conjunct = (files) => {
    edit(files.spec, "InWindow == consumed <= next /\\ next <= consumed + Window", "InWindow ==\n/\\ LET d == consumed + Window IN next <= d\n/\\ consumed <= next");
    edit(files.spec, "\nSpec ==", "\nUnused == 5\n\nSpec ==");
  };
  assertUnchanged(recordedThenEdited(conjunct, "matrix", unused), "matrix");
  assertChanged(recordedThenEdited(conjunct, "matrix", tla("consumed + Window IN", "consumed + Window + 1 IN")), "matrix", "changed definition BoundedQueue.tla InWindow");
});

test("a symbolic TLA+ infix definition is its own record, kept whether or not a property uses it", () => {
  const symbolic = (files) => {
    edit(files.spec, "\nSpec ==", "\nPlus(a, b) == a + b\na ++ b == Plus(a, b)\nUnused == 5\na (+) b == a + b\n\nSpec ==");
    edit(files.spec, "next <= consumed + Window", "next <= consumed ++ Window");
  };
  assertUnchanged(recordedThenEdited(symbolic, "matrix", tla("Unused == 5", "Unused == 6")), "matrix");
  assertChanged(recordedThenEdited(symbolic, "matrix", tla("Plus(a, b)\n", "Plus(b, a)\n")), "matrix",
    "changed definition BoundedQueue.tla ++");
  assertChanged(recordedThenEdited(symbolic, "matrix", tla("Plus(a, b) == a + b", "Plus(a, b) == b + a")), "matrix",
    "changed definition BoundedQueue.tla Plus");
  assertChanged(recordedThenEdited(symbolic, "matrix", tla("a (+) b == a + b", "a (+) b == b + a")), "matrix",
    "changed definition BoundedQueue.tla (+)");
  const imported = (files) => {
    edit(files.spec, "EXTENDS Naturals", "EXTENDS Naturals, Ops");
    edit(files.spec, "next <= consumed + Window", "next <= Plus(consumed, Window) ** 1");
    writeFileSync(join(files.dir, "tla/Ops.tla"),
      "---- MODULE Ops ----\nEXTENDS Naturals\nLOCAL a ++ b == a + b\nPlus(a, b) == a ++ b\na ** b == a * b\n====\n");
  };
  const ops = (from, to) => ({ dir }) => edit(join(dir, "tla/Ops.tla"), from, to);
  assertChanged(recordedThenEdited(imported, "matrix", ops("a + b", "b + a")), "matrix", "changed definition Ops.tla ++");
  assertChanged(recordedThenEdited(imported, "matrix", ops("a * b", "b * a")), "matrix", "changed definition Ops.tla **");
  // SANY starts the definition at a ++ b == even when the header is split over two lines or follows another definition.
  for (const header of ["a ++\nb", "Unused == 5 a ++ b"]) {
    const split = (files) => {
      edit(files.spec, "\nSpec ==", `\n${header} == a + b\n\nSpec ==`);
      edit(files.spec, "next <= consumed + Window", "next <= consumed ++ Window");
    };
    assertChanged(recordedThenEdited(split, "matrix", tla("== a + b", "== b + a")), "matrix",
      "changed definition BoundedQueue.tla ++");
  }
});

test("a (\\X) infix or -. prefix TLA+ definition is its own record wherever its header stands", () => {
  // SANY 1.7.4 accepts each header. Each definition is named by its operator, not an operand: the X of (\X) is a word
  // token, and -. has no left operand, so its header can touch the end of the definition before it.
  const operators = {
    "(\\X)": { from: "== a + b", to: "== b + a", use: "next <= consumed (\\X) Window",
      headers: ["a (\\X) b", "a (\\X)\nb", "a\n(\\X) b", "Unused == 5 a (\\X) b", "Unused == 5 a(\\X)b"] },
    "-.": { from: "== 0 - a", to: "== 1 - a", use: "next <= consumed - -Window",
      headers: ["-. a", "-.\na", "Unused == 5 -. a", "Unused == 5-. a", "Unused == 5 -.a", "Unused == 5 LOCAL -. a"] },
  };
  for (const [operator, { from, to, use, headers }] of Object.entries(operators)) {
    for (const header of headers) {
      const setup = (files) => {
        edit(files.spec, "\nSpec ==", `\n${header} ${from}\n\nSpec ==`);
        edit(files.spec, "next <= consumed + Window", use);
      };
      assertChanged(recordedThenEdited(setup, "matrix", tla(from, to)), "matrix",
        `changed definition BoundedQueue.tla ${operator}`);
      if (header.startsWith("Unused")) {
        assertUnchanged(recordedThenEdited(setup, "matrix", tla("Unused == 5", "Unused == 6")), "matrix");
      }
    }
  }
});

test("a TLA+ comment edit and an added run line leave the model unchanged", () => {
  assertUnchanged(recordedThenEdited(null, "matrix", tla("\\* Stutter at the end", "\\* Stutters at the very end")), "matrix");
  assertUnchanged(recordedThenEdited(null, "matrix", tla("consumed <= next /\\", "consumed <=   next (* why *) /\\")), "matrix");
  assertUnchanged(recordedThenEdited(null, "matrix", ({ matrix }) => edit(matrix, "run window=4 items=0 | Window=4 Items=0", "run window=4 items=0 | Window=4 Items=0\nrun window=2 items=2 | Window=2 Items=2")), "matrix");
});

test("TLA+ comment markers inside strings do not hide changes to a property", () => {
  for (const literal of [String.raw`"(*"`, String.raw`"\\*"`, String.raw`"\"(*"`]) {
    const property = `AllConsumed == <>(consumed = Items) /\\ ${literal} # "bad"`;
    const setup = tla("AllConsumed == <>(consumed = Items)", property);
    assertChanged(recordedThenEdited(setup, "matrix", tla(' # "bad"', ' # "worse"')), "matrix", "changed definition BoundedQueue.tla AllConsumed");
  }
});

test("whitespace inside TLA+ string literals is part of the property", () => {
  const setup = tla("AllConsumed == <>(consumed = Items)", 'AllConsumed == <>(consumed = Items) /\\ "a b" # "a  b"');
  assertChanged(recordedThenEdited(setup, "matrix", tla('"a  b"', '"a b"')), "matrix", "changed definition BoundedQueue.tla AllConsumed");
});

test("a TLA+ run whose constants change is changed", () => {
  const outcome = recordedThenEdited(null, "matrix", ({ matrix }) => edit(matrix, "Window=4 Items=5", "Window=4 Items=1"));
  assertChanged(outcome, "matrix", "changed run BoundedQueue.tla window=4 items=5");
});

test("a TLA+ property that names a missing operator fails", () => {
  const files = models();
  edit(files.matrix, "check PROPERTIES AllConsumed", "check PROPERTIES NoSuchProperty");
  const result = baseline(files.dir, "record", files.record, files.matrix);
  assert.equal(result.status, 1);
  assert.ok(lines(result)[0].startsWith("FAIL baseline:"));
  assert.ok(result.stdout.includes("NoSuchProperty"));
});

test("compare names a change that the locale cannot encode", () => {
  const files = models();
  edit(files.matrix, "run window=4 items=5 | Window=4 Items=5", "run items≤5 | Window=4 Items=5");
  assert.equal(baseline(files.dir, "record", files.record, files.matrix).status, 0);
  edit(files.matrix, "run items≤5 | Window=4 Items=5", "run items≤5 | Window=4 Items=6");
  for (const locale of locales) {
    const result = run(files.dir, "baseline.py", ["compare", files.record], locale);
    assertChanged({ files, result, out: lines(result) }, "matrix", "changed run BoundedQueue.tla items≤5");
  }
});

test("a malformed matrix line fails the record", () => {
  const files = models();
  edit(files.matrix, "reach WindowFull | window=1", "reach WindowFull");
  const result = baseline(files.dir, "record", files.record, files.matrix);
  assert.equal(result.status, 1);
  assert.ok(result.stdout.includes("malformed reach"));
});

function model(imported) {
  const dir = fixture();
  const base = join(dir, "Sample.tla");
  const matrix = join(dir, "Sample.matrix");
  const record = join(dir, "record.json");
  const limits = join(dir, "Limits.tla");
  const write = (bound) => {
    const body = 'Unused == "==" (* gap *) Limit == ' + bound;
    if (imported) writeFileSync(limits, "---- MODULE Limits ----\n" + body + "\n====\n");
    writeFileSync(base, "---- MODULE Sample ----\n" + (imported ? "EXTENDS Limits" : body)
      + "\nSpec == TRUE\nGood == Limit = 1\n====\n");
  };
  write(1);
  writeFileSync(matrix, "spec Sample.tla\ncheck INVARIANT Good\nrun small |\n");
  const saved = run(dir, "baseline.py", ["record", record, matrix]);
  assert.equal(saved.status, 0, saved.stdout + saved.stderr);
  return { dir, record, write };
}

for (const imported of [false, true]) {
  test("baseline tracks an adjacent dependency in " + (imported ? "a sibling module" : "the root module"), () => {
    const { dir, record, write } = model(imported);
    const compare = () => run(dir, "baseline.py", ["compare", record]);
    assert.equal(compare().status, 0);
    write(2);
    const changed = compare();
    assert.equal(changed.status, 1);
    assert.match(changed.stdout, /changed definition (Sample|Limits)\.tla Limit/);
  });
}

test("a valid old record that omitted an adjacent definition needs trusted re-recording", () => {
  const { dir, record, write } = model(false);
  const older = spawnSync("python3", ["-B", "-c", [
    "import baseline, json, sys",
    "from pathlib import Path",
    "path = Path(sys.argv[1])",
    "doc = json.loads(path.read_text())",
    "entry, = doc['models'].values()",
    "entry['surface']['TLA+ layout version'] = 1",
    "del entry['surface']['definition Sample.tla Limit']",
    "entry['digest'] = baseline.entry_digest(entry)",
    "path.write_text(json.dumps(doc))",
  ].join("\n"), record], { cwd: scripts, encoding: "utf8" });
  assert.equal(older.status, 0, older.stderr);
  write(2);
  const result = run(dir, "baseline.py", ["compare", record]);
  assert.equal(result.status, 1);
  assert.match(result.stdout, /changed TLA\+ layout version/);
});
