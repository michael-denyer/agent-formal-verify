// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";
import { lib, python } from "./eval-grades.mjs";

// These prompts do not carry the paragraph yet. Add it when you next change one, and do not add a case here.
const withoutParagraph = [
  "lean-step-east", "lean-step-west",
  "queue-window-cedar", "queue-window-elm",
  "search-birch", "search-pine",
  "window-base-north", "window-base-south",
];

const unwrapped = (text) => text.trim().replace(/\s+/g, " ");
const section = readFileSync(join(root, "evals/README.md"), "utf8").split(/^## /m)
  .find((part) => part.startsWith("Write a case prompt\n"));
const paragraph = unwrapped(section.match(/^```text\n([\s\S]+?)^```$/m)[1]);

// Every other kind of check needs a command's output.
const survey = python(["-c", `
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import grade, run
print(json.dumps([{
    "name": file.parent.name,
    "prompt": run.case_prompt(file.read_text(encoding="utf8")),
    "gradesCommand": any(check["kind"] not in {"skill", "file", "reply", "judge"} for check in grade.load_checks(file.parent)),
} for file in sorted(Path(sys.argv[2]).glob("*/case.yaml"))]))
`, lib, join(root, "evals")]);
assert.equal(survey.status, 0, survey.stderr);
const cases = JSON.parse(survey.stdout);
const asksForStandaloneCommands = ({ prompt }) => unwrapped(prompt).includes(paragraph);

for (const evalCase of cases.filter(({ name, gradesCommand }) => gradesCommand && !withoutParagraph.includes(name))) {
  test(`${evalCase.name}: the prompt asks for each graded command on its own`, () => {
    assert.ok(asksForStandaloneCommands(evalCase),
      `copy the paragraph under "Write a case prompt" in evals/README.md into evals/${evalCase.name}/case.yaml`);
  });
}

for (const name of withoutParagraph) {
  test(`${name}: only a case without the paragraph is exempt from it`, () => {
    const evalCase = cases.find((candidate) => candidate.name === name);
    assert.ok(evalCase, `evals/${name} has no case.yaml`);
    assert.ok(!asksForStandaloneCommands(evalCase), `${name} carries the paragraph, so remove it from withoutParagraph`);
  });
}
