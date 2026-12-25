// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { test } from "node:test";
import { runPython, scripts } from "./helpers.mjs";

const finder = [
  "import json, sys",
  "sys.path.insert(0, sys.argv[1])",
  "from tla_changes import Model",
  "for body, checked in json.loads(sys.argv[2]):",
  "    found = Model(body, checked).changes()",
  "    print(json.dumps([[change.definition, change.what, change.apply(body)] for change in found]))",
].join("\n");

const module = (body) => `---- MODULE One ----\nCONSTANTS Max, Quick\nVARIABLES x, y, done, f\n${body}\n====\n`;

// The changes to each model, given as a module's definitions and the names that its matrix checks.
function changes(models) {
  const result = runPython(finder, scripts, JSON.stringify(models.map(([body, checked]) => [module(body), checked])));
  assert.equal(result.status, 0, result.stderr);
  return result.stdout.trim().split("\n").map((line) => JSON.parse(line));
}

// A step's or a property's body, and what each change to it does, in the order of the text.
const steps = [
  ["/\\ ~done\n       /\\ \\/ x < 3\n          \\/ y\n       /\\ x' = 0", [
    "leave out the condition ~done",
    "leave out the condition \\/ x < 3 \\/ y",
    "leave out the alternative x < 3",
    "< becomes =<",
    "leave out the alternative y",
    "skip the update of x",
  ]],
  ["/\\ \\/ done\n       /\\ \\/ y /\\ x < 2\n       /\\ x' = 1", [
    "leave out the condition \\/ done",
    "leave out the condition \\/ y /\\ x < 2",
    "leave out the condition y",
    "leave out the condition x < 2",
    "< becomes =<",
    "skip the update of x",
  ]],
  ["(x > 1 \\/ y) /\\ x' = 2 /\\ y' \\in {done} /\\ UNCHANGED done /\\ f' = f", [
    "leave out the condition (x > 1 \\/ y)",
    "leave out the alternative x > 1",
    "> becomes >=",
    "leave out the alternative y",
    "skip the update of x",
    "skip the update of y",
  ]],
  ["/\\ IF x + 1 = 3 \\/ done\n          THEN /\\ x' = 0\n               /\\ y' = done\n          ELSE x' = x + 1 /\\ y' = y\n       /\\ UNCHANGED done", [
    "leave out the alternative x + 1 = 3",
    "always take THEN, whatever x + 1 = 3 \\/ done",
    "always take ELSE, whatever x + 1 = 3 \\/ done",
    "leave out the alternative done",
    "skip the update of x",
    "skip the update of y",
    "skip the update of x",
  ]],
  ["\\E n \\in 1..3 : x < n /\\ x' = n", [
    "leave out the condition x < n",
    "< becomes =<",
    "skip the update of x",
  ]],
  ["/\\ /\\ done\n          /\\ y\n       /\\ x' = 0", [
    "leave out the condition done",
    "leave out the condition y",
    "skip the update of x",
  ]],
  ["\n        \\/ done\n\t\\/ y /\\ x' = 0", [
    "leave out the alternative done",
    "leave out the condition y",
    "leave out the alternative y /\\ x' = 0",
    "skip the update of x",
  ]],
  ["LET Big == x > 2 /\\ done\n           Small(n, m) == y /\\ ~done\n           Near[n \\in 1..3] == ~y\n       IN Big /\\ Small(x, 1) /\\ Near[x] /\\ x' = 0", [
    "leave out the condition x > 2",
    "> becomes >=",
    "leave out the condition done",
    "leave out the condition y",
    "leave out the condition ~done",
    "leave out the condition Big",
    "leave out the condition Small(x, 1)",
    "leave out the condition Near[x]",
    "skip the update of x",
  ]],
  ["CASE done /\\ y -> x' = 1\n         [] x >= 2 /\\ ~y -> x' = x\n         [] OTHER -> UNCHANGED x", [
    "leave out the condition done",
    "leave out the condition y",
    "leave out the condition x >= 2",
    ">= becomes >",
    "leave out the condition ~y",
  ]],
  ["/\\ f' = [f EXCEPT ![x] = @ /\\ y, ![0] = done]\n       /\\ UNCHANGED <<x, y>>", [
    "skip the update of f",
    "leave out the condition @",
    "leave out the condition y",
  ]],
  ["/\\ \"a /\\\\ b\" \\in y  \\* x < 1 /\\ done\n       /\\ (* 2 \\/ *) x' = 0", [
    "leave out the condition \"a /\\\\ b\" \\in y",
    "skip the update of x",
  ]],
  ["TRUE /\\ x' = x", []],
];
const properties = [
  ["done /\\ (y \\/ x < 1) => x = 0 /\\ y", [
    "leave out the alternative y",
    "leave out the alternative x < 1",
    "< becomes =<",
    "leave out the condition x = 0",
    "imply FALSE in place of x = 0 /\\ y",
    "leave out the condition y",
  ]],
  ["/\\ x \\in 0..3 /\\ f \\subseteq {1}\n        /\\ x \\leq y\n        /\\ y => (done => FALSE)", [
    "leave out the condition x \\leq y",
    "\\leq becomes <",
    "leave out the condition y => (done => FALSE)",
    "imply FALSE in place of (done => FALSE)",
  ]],
  ["~done ~> done", ["imply FALSE in place of done"]],
  ["[](done /\\ y => <>(x >= 1))", [
    "imply FALSE in place of <>(x >= 1)",
    ">= becomes >",
  ]],
];

test("the changes to a step or a property follow how TLA+ reads its lists and operators", () => {
  const found = changes([
    ...steps.map(([body]) => [`Act == ${body}\nSpec == Act`, []]),
    ...properties.map(([body]) => [`Good == ${body}\nSpec == [][x' = y]_x`, ["Good"]]),
  ]);
  [...steps, ...properties].forEach(([body, expected], at) => {
    assert.deepEqual(found[at].map(([, what]) => what), expected, body);
  });
});

test("a change replaces one part of the text and keeps the columns of the rest", () => {
  const step = [
    "\\/ /\\ ~done",
    "          /\\ x' = 1 /\\ (y \\/",
    "                        done) /\\ y",
    "       \\/ x < 3 /\\ UNCHANGED x",
  ].join("\n");
  const list = [
    "\\/ done \\/ x > 1 \\/ x > 2",
    "       \\/ /\\ x' = 2",
    "          /\\ \\/ x > 3",
    "             \\/ x > 4",
    "       \\/ x > 5",
    "            \\/ x > 6",
  ].join("\n");
  const branch = [
    "IF y THEN \\/ /\\ x < 3 => \\/ done",
    "                                \\/ x > 1",
    "                    /\\ x' = 1",
    "                 \\/ x' = 2 /\\ done",
    "       ELSE x' = 3",
  ].join("\n");
  const edits = [
    [step, "leave out the condition ~done", "/\\ ~done\n", "/\\ TRUE \n"],
    [step, "skip the update of x", "x' = 1", "UNCHANGED x"],
    [step, "leave out the condition (y \\/ done)", "(y \\/\n                        done) /\\ y", "TRUE\n                              /\\ y"],
    [step, "leave out the alternative y", "(y \\/\n                        done)", "( \n                        done)"],
    [step, "leave out the alternative done", "(y \\/\n                        done)", "(y \n                            )"],
    [step, "leave out the alternative x < 3 /\\ UNCHANGED x", "\\/ x < 3 /\\ UNCHANGED x", ""],
    [step, "< becomes =<", "x < 3", "x =< 3"],
    [list, "leave out the alternative done", "\\/ done \\/ x > 1", "\\/         x > 1"],
    [list, "leave out the alternative x > 1", "x > 1 \\/ x > 2", "         x > 2"],
    [list, "leave out the alternative x > 2", " \\/ x > 2", ""],
    [list, "leave out the alternative x > 3", "\\/ x > 3", ""],
    [list, "leave out the alternative x > 4", "\\/ x > 4", ""],
    [list, "leave out the alternative x > 5", "\\/ x > 5\n            \\/ x > 6", "\\/\n               x > 6"],
    [list, "leave out the alternative x > 6", "\\/ x > 6", ""],
    [branch, "always take ELSE, whatever y", "IF y THEN", "IF FALSE\n            THEN"],
    [branch, "< becomes =<", "x < 3 =>", "x =<\n                           3 =>"],
    [branch, "skip the update of x", "x' = 2 /\\ done", "UNCHANGED x /\\ done"],
  ];
  const acts = [step, list, branch];
  const texts = acts.map((act) => "A note about x /\\ y before the module.\n" + module("Act == " + act + "\nSpec == Act"));
  const result = runPython(finder, scripts, JSON.stringify(texts.map((text) => [text, []])));
  assert.equal(result.status, 0, result.stderr);
  const found = result.stdout.trim().split("\n").map((line) => Object.fromEntries(JSON.parse(line).map(([, what, edited]) => [what, edited])));
  for (const [act, what, old, edited] of edits) {
    const at = acts.indexOf(act);
    assert.equal(found[at][what].replace(/ +$/gm, ""), texts[at].replace(old, () => edited).replace(/ +$/gm, ""), what);
  }
});

// The definitions that take part in a change to an alternative of the first one, with single spaces, as they are after it.
function withoutAlternatives(...definitions) {
  const text = module([...definitions, "Up == x < 3 /\\ (y \\/ done) /\\ x' = x + 1", "Down(n) == x > n /\\ x' = x - 1"].join("\n"));
  const result = runPython(finder, scripts, JSON.stringify([[text, []]]));
  assert.equal(result.status, 0, result.stderr);
  const from = definitions[0].split(" == ")[0];
  return JSON.parse(result.stdout).filter(([name, what]) => name === from && what.startsWith("leave out the alternative ")).map(([, what, edited]) => [
    what.replace("leave out the alternative ", ""),
    ...edited.split("\n").slice(3, 3 + definitions.length).map((line) => line.replace(/ +/g, " ").replace(/ \)/g, ")").trim()),
  ]);
}

test("a step is left out together with every promise that Spec makes about it", () => {
  assert.deepEqual(withoutAlternatives("Next == Up \\/ Down(1) \\/ Down(2)", "Main == Down(2) \\/ Up", "Spec == [][Next]_x /\\ WF_x(Up) /\\ WF_x(Down(1)) /\\ SF_x(Main)"), [
    ["Up and its fairness", "Next == Down(1) \\/ Down(2)", "Main == Down(2) \\/ FALSE", "Spec == [][Next]_x /\\ WF_x(FALSE) /\\ WF_x(Down(1)) /\\ SF_x(Main)"],
    ["Down(1) and its fairness", "Next == Up \\/ Down(2)", "Main == Down(2) \\/ Up", "Spec == [][Next]_x /\\ WF_x(Up) /\\ WF_x(FALSE) /\\ SF_x(Main)"],
    ["Down(2) and its fairness", "Next == Up \\/ Down(1)", "Main == FALSE \\/ Up", "Spec == [][Next]_x /\\ WF_x(Up) /\\ WF_x(Down(1)) /\\ SF_x(Main)"],
  ]);
  assert.deepEqual(withoutAlternatives("Next == Quick \\/ (\\E n \\in 1..Max : Down(n))", "Quick == Up", "Spec == [][Next]_x /\\ WF_x(Up) /\\ \\A m \\in 1..Max : SF_x(Down((m)) \\/ Up)"), [
    ["Quick and its fairness", "Next == (\\E n \\in 1..Max : Down(n))", "Quick == Up", "Spec == [][Next]_x /\\ WF_x(FALSE) /\\ \\A m \\in 1..Max : SF_x(Down((m)) \\/ FALSE)"],
    ["(\\E n \\in 1..Max : Down(n)) and its fairness", "Next == Quick", "Quick == Up", "Spec == [][Next]_x /\\ WF_x(Up) /\\ \\A m \\in 1..Max : SF_x(FALSE \\/ Up)"],
  ]);
  assert.deepEqual(withoutAlternatives("Next == Up \\/ Down(1)", "Spec == WF_x(Up) /\\ SF_<<x, y>>(Down(1)) /\\ [][Next]_x"), [
    ["Up and its fairness", "Next == Down(1)", "Spec == WF_x(FALSE) /\\ SF_<<x, y>>(Down(1)) /\\ [][Next]_x"],
    ["Down(1) and its fairness", "Next == Up", "Spec == WF_x(Up) /\\ SF_<<x, y>>(FALSE) /\\ [][Next]_x"],
  ]);
});

test("the fairness stays when the model can still take the step, and when only the fairness or a guard changes", () => {
  const spec = "Spec == [][Up \\/ Next]_y /\\ WF_y(Up) /\\ WF_y(x' = 1)";
  assert.deepEqual(withoutAlternatives("Next == Up \\/ x' = 1", spec), [
    ["Up", "Next == x' = 1", spec],
    ["x' = 1 and its fairness", "Next == Up", "Spec == [][Up \\/ Next]_y /\\ WF_y(Up) /\\ WF_y(FALSE)"],
  ]);
  const promised = "Spec == [][Up \\/ Down(1)]_y /\\ WF_y(Up) /\\ SF_y(Main)";
  assert.deepEqual(withoutAlternatives("Main == Up \\/ Down(1)", promised), [["Up", "Main == Down(1)", promised], ["Down(1)", "Main == Up", promised]]);
  const chosen = "Spec == [][\\E n \\in 1..2 : Down(n)]_y /\\ WF_y(Main)";
  assert.deepEqual(withoutAlternatives("Main == Down(1) \\/ Down(2)", chosen), [["Down(1)", "Main == Down(2)", chosen], ["Down(2)", "Main == Down(1)", chosen]]);
  const after = "Spec == WF_y(Up) /\\ [][Up \\/ Next]_y";
  assert.deepEqual(withoutAlternatives("Next == Up \\/ x' = 1", after)[0], ["Up", "Next == x' = 1", after]);
  const guarded = "Spec == [][Act]_y /\\ WF_y(Act /\\ x = 5)";
  assert.deepEqual(withoutAlternatives("Act == (y \\/ x = 5) /\\ Up", guarded), [["y", "Act == ( x = 5) /\\ Up", guarded], ["x = 5", "Act == (y) /\\ Up", guarded]]);
});

test("what uses constants alone is left as it is", () => {
  const body = [
    "Limit == Max + 1",
    "Wide == IF Quick THEN Limit > 2 ELSE Max < 3 /\\ Quick",
    "Act == /\\ Quick /\\ x < Limit /\\ (y \\/ ~Quick) /\\ Unknown > Max",
    "       /\\ x' = IF Wide THEN 1 ELSE IF x = Max THEN 2 ELSE 3",
    "Spec == Act",
  ].join("\n");
  const [found] = changes([[body, []]]);
  assert.deepEqual(found.map((change) => change.slice(0, 2)), [
    "leave out the condition x < Limit",
    "< becomes =<",
    "leave out the condition (y \\/ ~Quick)",
    "leave out the alternative y",
    "leave out the condition Unknown > Max",
    "> becomes >=",
    "skip the update of x",
    "always take THEN, whatever x = Max",
    "always take ELSE, whatever x = Max",
  ].map((what) => ["Act", what]));
});

test("the changes cover what Spec and the checked names use, without a variable's type", () => {
  const body = [
    "TypeOK == x \\in 0..3 /\\ (y => done)",
    "Init == x = 0 /\\ y \\in BOOLEAN /\\ done",
    "Move == x' = 1 /\\ UNCHANGED y",
    "Act == ~done /\\ Move",
    "Spec == Init /\\ [][Act \\/ UNCHANGED x]_x /\\ WF_x(Act)",
    "Small == x < 3",
    "Good == TypeOK /\\ Small",
    "Full == x = 3 /\\ y",
  ].join("\n");
  const [checked, unchecked] = changes([[body, ["Good"]], [body, []]]);
  const behaviour = [
    ["Init", "leave out the condition done"],
    ["Move", "skip the update of x"],
    ["Act", "leave out the condition ~done"],
    ["Spec", "leave out the condition Init"],
    ["Spec", "leave out the alternative Act and its fairness"],
    ["Spec", "leave out the alternative UNCHANGED x"],
    ["Spec", "leave out the condition WF_x(Act)"],
  ];
  assert.deepEqual(unchecked.map((change) => change.slice(0, 2)), behaviour);
  assert.deepEqual(checked.map((change) => change.slice(0, 2)), [
    ["TypeOK", "leave out the condition (y => done)"],
    ["TypeOK", "imply FALSE in place of done"],
    ...behaviour,
    ["Small", "< becomes =<"],
    ["Good", "leave out the condition TypeOK"],
    ["Good", "leave out the condition Small"],
  ]);
});

test("only what Spec names outside its temporal formulas says where a run starts", () => {
  const rest = "Shut == y \\in {2} /\\ f = 1\nInit == x = 0 /\\ Shut /\\ (CASE done -> y [] OTHER -> TRUE)\nMove == x = 1 /\\ Shut /\\ x' = 2\nNext == Move\n";
  const specs = [
    "Spec == Init /\\ [][Next]_x /\\ WF_x(Move)",
    "Spec == Init /\\ WF_x(Move) /\\ [][Next]_x",
    "Safe == Init /\\ [][Next]_x\nSpec == Safe /\\ WF_x(Move)",
    "Fair == WF_x(Move)\nSafe == Init /\\ [][Next]_x\nSpec == Safe /\\ Fair",
  ];
  const guards = [
    ["Shut", "leave out the condition y \\in {2}"],
    ["Shut", "leave out the condition f = 1"],
    ["Init", "leave out the condition Shut"],
    ["Init", "leave out the condition (CASE done -> y [] OTHER -> TRUE)"],
    ["Move", "leave out the condition x = 1"],
    ["Move", "leave out the condition Shut"],
    ["Move", "skip the update of x"],
  ];
  const inline = "Safe == x = 0 /\\ [][x = 1 /\\ x' = 2]_x\nSpec == Safe /\\ WF_x(x' = 2)";
  const found = changes([...specs.map((spec) => rest + spec), inline].map((body) => [body, []])).map((made) => made.map((change) => change.slice(0, 2)));
  specs.forEach((spec, at) => assert.deepEqual(found[at].filter(([name]) => !["Spec", "Safe", "Fair"].includes(name)), guards, spec));
  assert.deepEqual(found.at(-1).filter(([, what]) => what.includes("x = 1")), [["Safe", "leave out the condition x = 1"]]);
});
