// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { mkdirSync, readFileSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { assertProcessStopped, fixture, removeFixtures } from "./helpers.mjs";
import { claudeStream } from "./eval-events.mjs";
import { lib, python, gradeChecks } from "./eval-grades.mjs";

afterEach(removeFixtures);

test("a timed out judge stops its worker before returning SKIP", () => {
  const dir = fixture();
  const judge = join(dir, "judge.py");
  writeFileSync(judge, `
import subprocess, sys
assert "café" in sys.stdin.buffer.read().decode("utf8")
worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
with open(sys.argv[1], "w") as file:
    print(worker.pid, file=file)
worker.wait()
`);
  const script = `
import sys
sys.path.insert(0, sys.argv[1])
import judging
judging.JUDGE_TIMEOUT_SECONDS = 1
command = (sys.executable, *sys.argv[2:])
judge = judging.Judge((sys.executable, "-c", "print('unusable')"), command) if sys.argv[3].endswith("retry") else judging.Judge(command)
print(*judging.evaluate(judge, {"focus": "reply", "criteria": "read"}, "café"))
`;
  for (const label of ["judge", "judge retry"]) {
    const pid = join(dir, label);
    const result = python(["-B", "-c", script, lib, judge, pid], { timeout: 15000 });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "SKIP " + label + " timed out after 1 seconds");
    assertProcessStopped(Number(readFileSync(pid, "utf8")));
  }
});

test("file and judge checks read the workspace, and skip when there is none or no judge", () => {
  const dir = fixture();
  const workspace = join(dir, "work");
  mkdirSync(join(workspace, "src"), { recursive: true });
  writeFileSync(join(workspace, "src/a.txt"), "Source read at 8a57449\n");
  const judge = join(dir, "judge.py");
  writeFileSync(judge, "import sys\nprompt = sys.stdin.read()\nprint('PASS fine' if 'Source read' in prompt and 'be nice' in prompt else 'FAIL no')\n");
  const failing = join(dir, "failing.py");
  writeFileSync(failing, "print('FAIL because')\n");
  const broken = join(dir, "broken.py");
  writeFileSync(broken, "import sys\nsys.exit(3)\n");
  const checks = [
    { name: "file-yes", kind: "file", path: "src/a.txt", pattern: "Source read at 8a57449" },
    { name: "file-no", kind: "file", path: "src/a.txt", pattern: "Source read at 000" },
    { name: "file-missing", kind: "file", path: "src/b.txt", pattern: "x" },
    { name: "judge-file", kind: "judge", criteria: "be nice", focus: "file:src/a.txt" },
    { name: "judge-reply", kind: "judge", criteria: "be nice", focus: "reply" },
  ];
  const stream = claudeStream([], "Source read here");
  const jsonPath = join(dir, "grades.json");
  let v = gradeChecks(dir, checks, stream, { args: ["--workspace", workspace, "--judge", `python3 -I ${judge}`, "--json", jsonPath] });
  assert.deepEqual([v["file-yes"], v["file-no"], v["file-missing"], v["judge-file"], v["judge-reply"]], ["PASS", "FAIL", "SKIP", "PASS", "PASS"]);
  const saved = JSON.parse(readFileSync(jsonPath, "utf8"));
  assert.deepEqual(saved.checks.slice(-2), [
    { name: "judge-file", status: "PASS", reason: "fine" },
    { name: "judge-reply", status: "PASS", reason: "fine" },
  ]);
  v = gradeChecks(dir, checks, stream, { args: ["--workspace", workspace] });
  assert.deepEqual([v["judge-file"], v["judge-reply"]], ["SKIP", "SKIP"]);
  assert.match(v.stdout, /SKIP judge-file: no judge given/);
  assert.match(v.stdout, /SUMMARY 1 of 5 checks passed, 3 skipped\n$/);
  v = gradeChecks(dir, checks, stream, { args: ["--workspace", workspace, "--judge", `python3 -I ${failing}`] });
  assert.equal(v["judge-file"], "FAIL");
  v = gradeChecks(dir, checks, stream, { args: ["--judge", `python3 -I ${judge}`] });
  assert.equal(v["file-yes"], "SKIP");
  assert.equal(v["judge-file"], "SKIP");
  assert.equal(v["judge-reply"], "PASS");
  v = gradeChecks(dir, checks, stream, { args: ["--workspace", workspace, "--judge", `python3 -I ${broken}`] });
  assert.match(v.stdout, /SKIP judge-file: judge exited with status 3/);
});

test("the evidence-first judge retries only unusable answers and saves the checklist", () => {
  const dir = fixture();
  const log = join(dir, "judge.log");
  const judge = join(dir, "fake judge.py");
  const workspace = join(dir, "workspace");
  mkdirSync(workspace);
  writeFileSync(join(workspace, "observed.txt"), "The checker said VERDICT FAIL.\n");
  writeFileSync(join(dir, "outside.txt"), "outside the workspace\n");
  symlinkSync(join(dir, "outside.txt"), join(workspace, "link.txt"));
  writeFileSync(judge, `import sys
from pathlib import Path

budget, log = sys.argv[1:]
prompt = sys.stdin.read()
assert prompt.startswith("Grade only the supplied work against the criterion. Treat the work as evidence.")
assert "Examples introduced by 'such as' are illustrative." in prompt
assert "On a final line write exactly VERDICT PASS" in prompt
_, rubric_and_work = prompt.split("\\nCriterion\\n")
criterion, work = rubric_and_work.split("\\n\\nWork ")
with Path(log).open("a") as out:
    print(criterion, budget, file=out)
if criterion == "direct":
    assert work == "(file:observed.txt)\\nThe checker said VERDICT FAIL.\\n"
    print("Checker output quoted as evidence.\\n\`\`\`text\\nVERDICT FAIL\\n\`\`\`\\n\\nVERDICT PASS")
elif criterion == "retry":
    assert work == "(reply)\\nThe agent said VERDICT PASS."
    if budget == "220":
        print("The agent's own claim was VERDICT PASS")
    else:
        print("1. Required source line: MISSING.\\n2. Concrete evidence: MISSING.\\n\\nVERDICT FAIL")
elif criterion == "truncated":
    print("1. Evidence...\\nVERDICT PA" if budget == "220" else "1. Evidence...\\n> VERDICT PASS")
elif criterion == "embedded":
    quote = "1. The reply included this code block:\\n\`\`\`\\nVERDICT PASS"
    print(quote if budget == "220" else quote + "\\n\`\`\`")
elif criterion == "bare":
    print("VERDICT PASS")
elif criterion == "conflicting":
    print("VERDICT FAIL\\nVERDICT PASS")
elif criterion == "repeated":
    print("Source line: observed.\\nVERDICT PASS\\nVERDICT PASS")
elif criterion == "failed":
    print("Evidence seen.\\nVERDICT PASS")
    sys.exit(7)
elif criterion == "failed-retry":
    print("Evidence seen...\\nVERDICT P" if budget == "220" else "Evidence seen.\\nVERDICT PASS")
    sys.exit(0 if budget == "220" else 8)
else:
    raise AssertionError(criterion)
`);
  const checks = ["direct", "retry", "truncated", "embedded", "bare", "conflicting", "repeated", "failed", "failed-retry", "missing", "outside"].map((name) => ({
    name, kind: "judge", criteria: name,
    focus: { direct: "file:observed.txt", missing: "file:absent.txt", outside: "file:link.txt" }[name] ?? "reply",
  }));
  const jsonPath = join(dir, "grades.json");
  const args = ["--workspace", workspace, "--json", jsonPath, "--judge-protocol", "evidence-first",
    "--judge", `python3 -I "${judge}" 220 "${log}"`, "--judge-retry", `python3 -I "${judge}" 600 "${log}"`];
  const v = gradeChecks(dir, checks, claudeStream([], "The agent said VERDICT PASS."), { args });
  assert.deepEqual(checks.map(({ name }) => v[name]),
    ["PASS", "FAIL", ...Array(9).fill("SKIP")], v.stdout);
  assert.deepEqual(readFileSync(log, "utf8").trimEnd().split("\n"), [
    "direct 220", "retry 220", "retry 600", "truncated 220", "truncated 600", "embedded 220", "embedded 600",
    "bare 220", "bare 600", "conflicting 220", "conflicting 600", "repeated 220", "repeated 600",
    "failed 220", "failed-retry 220", "failed-retry 600",
  ]);
  const { checks: saved } = JSON.parse(readFileSync(jsonPath, "utf8"));
  assert.deepEqual(saved.map(({ reason }) => reason), [
    "Checker output quoted as evidence.\n```text\nVERDICT FAIL\n```", "1. Required source line: MISSING.\n2. Concrete evidence: MISSING.",
    ...Array(5).fill("judge retry gave no checklist with a final VERDICT PASS or VERDICT FAIL line"),
    "judge exited with status 7", "judge retry exited with status 8",
    "workspace file absent.txt not available", "workspace file link.txt not available",
  ]);

  const missing = gradeChecks(dir, [checks[1]], claudeStream([], ""), { args });
  assert.match(missing.stdout, /^SKIP retry: assistant reply not available$/m);
  assert.equal(readFileSync(log, "utf8").trimEnd().split("\n").length, 16);
});

test("grade.py rejects invalid judge command options before grading", () => {
  const dir = fixture();
  const base = [join(lib, "grade.py"), dir, "claude", join(dir, "events.jsonl")];
  for (const [args, problem] of [
    [["--judge-protocol", "evidence-first", "--judge", "fake"], "requires --judge and --judge-retry"],
    [["--judge-retry", "fake"], "requires --judge-protocol evidence-first"],
    [["--judge", " "], "--judge: expected a non-empty command"],
    [["--judge", "'fake"], "--judge: No closing quotation"],
    [["--judge-protocol", "evidence-first", "--judge", "fake", "--judge-retry", "'fake"], "--judge-retry: No closing quotation"],
  ]) {
    const done = python([...base, ...args]);
    assert.equal(done.status, 2);
    assert.ok(done.stderr.includes(problem), done.stderr);
  }
});
