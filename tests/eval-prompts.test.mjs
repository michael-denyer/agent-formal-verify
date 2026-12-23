// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { root } from "./helpers.mjs";
import { lib, python } from "./eval-grades.mjs";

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
const gradedCases = JSON.parse(survey.stdout).filter(({ gradesCommand }) => gradesCommand);
assert.notEqual(gradedCases.length, 0, "the survey found no case that grades a command");

for (const { name, prompt } of gradedCases) {
  test(`${name}: the prompt asks for each graded command on its own`, () => {
    assert.ok(unwrapped(prompt).includes(paragraph),
      `copy the paragraph under "Write a case prompt" in evals/README.md into evals/${name}/case.yaml`);
  });
}
