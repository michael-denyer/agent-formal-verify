// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";
import { lib, python } from "./eval-grades.mjs";

// A changed paired case voids its feature's approval, so these keep their reviewed prompts until that approval is
// next renewed. Do not add a case here: a new pair is reviewed with the paragraph in its prompt.
const awaitingRenewal = [
  "lean-step-east", "lean-step-west",
  "queue-window-cedar", "queue-window-elm",
  "search-birch", "search-pine",
  "window-base-north", "window-base-south",
];

const unwrapped = (text) => text.trim().replace(/\s+/g, " ");
const section = readFileSync(join(root, "evals/README.md"), "utf8").split(/^## /m)
  .find((part) => part.startsWith("Write a case prompt\n"));
const paragraph = unwrapped(section.match(/^```text\n([\s\S]+?)^```$/m)[1]);

// The graders name the kinds that need an observed command, and the promotion check names the paired cases.
const survey = python(["-c", `
import json, runpy, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import grade, run
print(json.dumps({
    "cases": [{
        "name": file.parent.name,
        "prompt": run.case_prompt(file.read_text(encoding="utf8")),
        "gradesCommand": any(check["kind"] in grade.TRIAL_CHECKS for check in grade.load_checks(file.parent)),
    } for file in sorted(Path(sys.argv[2]).glob("*/case.yaml"))],
    "paired": [case for _, _, pair in runpy.run_path(sys.argv[3])["FEATURES"].values() for case in pair],
}))
`, lib, join(root, "evals"), join(root, ".github/check-promotion.py")]);
assert.equal(survey.status, 0, survey.stderr);
const { cases, paired } = JSON.parse(survey.stdout);
const asksForStandaloneCommands = ({ prompt }) => unwrapped(prompt).includes(paragraph);

for (const evalCase of cases.filter(({ name, gradesCommand }) => gradesCommand && !awaitingRenewal.includes(name))) {
  test(`${evalCase.name}: the prompt asks for each graded command on its own`, () => {
    assert.ok(asksForStandaloneCommands(evalCase),
      `copy the paragraph under "Write a case prompt" in evals/README.md into evals/${evalCase.name}/case.yaml`);
  });
}

for (const name of awaitingRenewal) {
  test(`${name}: only a paired case without the paragraph waits for a renewal`, () => {
    assert.ok(paired.includes(name), `${name} is not a paired case in .github/check-promotion.py`);
    const evalCase = cases.find((candidate) => candidate.name === name);
    assert.ok(evalCase, `evals/${name} has no case.yaml`);
    assert.ok(!asksForStandaloneCommands(evalCase), `${name} carries the paragraph, so remove it from awaitingRenewal`);
  });
}
