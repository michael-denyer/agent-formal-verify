// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync, chmodSync } from "node:fs";
import { join } from "node:path";
import { afterEach, test } from "node:test";
import { excludes, fakeEverystate, fakeTlc, fixture, includes, logs, removeFixtures, run, tlcSuccess, untimed } from "./helpers.mjs";

afterEach(removeFixtures);

test("tlc-matrix.sh writes HTML report for mixed PASS, FAIL, and reach WITNESS without changing stdout or exit code", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  writeFileSync(join(dir, "checks.matrix"), [
    "spec One.tla",
    "check INVARIANTS Small",
    "reach Full | ok",
    "run ok | N=1",
    "run inv | N=2",
    "run live | N=3",
  ].join("\n") + "\n");
  const java = fakeTlc(dir, [
    'for last; do :; done',
    'cfg="$(dirname "$last")/MC.cfg"',
    'if grep -q "^INVARIANT Reach" "$cfg"; then',
    '  name=$(sed -n "s/^INVARIANT //p" "$cfg")',
    `  sed "s/ReachNegated/$name/g" ${JSON.stringify(join(logs, "tlc-reach.log"))}`,
    '  exit 12',
    'elif grep -q "N = 1" "$cfg"; then',
    tlcSuccess(),
    'elif grep -q "N = 2" "$cfg"; then',
    `  cat ${JSON.stringify(join(logs, "tlc-invariant.log"))}`,
    '  exit 12',
    'else',
    `  cat ${JSON.stringify(join(logs, "tlc-liveness.log"))}`,
    '  exit 12',
    'fi',
  ].join("\n"));

  const without = run(dir, "tlc-matrix.sh", [join(dir, "checks.matrix")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
  });
  const reportPath = join(dir, "report.html");
  const withReport = run(dir, "tlc-matrix.sh", [join(dir, "checks.matrix")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: reportPath,
  });

  assert.equal(without.status, 1);
  assert.equal(withReport.status, without.status);
  assert.equal(untimed(withReport.stdout), untimed(without.stdout));
  assert.ok(existsSync(reportPath), "expected HTML report file to be created");
  const html = readFileSync(reportPath, "utf8");
  includes(html, "<span>Engine: <code>TLC 2.19 (custom JAR)</code></span>");
  includes(html, "checks.matrix");
  includes(html, "<td>One</td><td>ok</td>");
  includes(html, "4 distinct states found");
  includes(html, "Error: Invariant Small is violated.");
  includes(html, "Back to state 1");
  includes(html, "reach Full ok");
  includes(html, "WITNESS");
  excludes(html, "http://");
  excludes(html, "https://");
  // A failing run with a trace also shows the lines the runner prints under it.
  const rows = html.split("<tr>").slice(1).map((row) => row.slice(0, row.indexOf("</tr>")));
  const failRows = rows.filter((row) => row.includes("badge-fail") && row.includes('href="#trace-'));
  assert.equal(failRows.length, 2);
  for (const [row, constants, errorLine] of [
    [failRows[0], "<td><code>N=2</code></td>", "Error: The behavior up to this point is:"],
    [failRows[1], "<td><code>N=3</code></td>", "Error: The following behavior constitutes a counter-example:"],
  ]) {
    includes(row, constants);
    includes(row, "<summary>Output (");
    includes(row, errorLine);
    includes(row, "--- state 1: Initial predicate");
  }
});

test("the HTML report row of a run or reach check under symmetry names the operator", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "Two.tla"), "---- MODULE Two ----\n====\n");
  writeFileSync(join(dir, "checks.matrix"), "spec One.tla\nsymmetry Perms\nreach Full | n=1\nrun n=1 | N=1\nspec Two.tla\nrun n=2 | N=2\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, [
    'for last; do :; done',
    'cfg="$(dirname "$last")/MC.cfg"',
    'if grep -q "^INVARIANT Reach" "$cfg"; then',
    '  name=$(sed -n "s/^INVARIANT //p" "$cfg")',
    `  sed "s/ReachNegated/$name/g" ${JSON.stringify(join(logs, "tlc-reach.log"))}`,
    '  exit 12',
    'fi',
    tlcSuccess(),
  ].join("\n"));
  const reportPath = join(dir, "report.html");
  const result = run(dir, "tlc-matrix.sh", [join(dir, "checks.matrix")], { JAVA: java, TLC_JAR: join(dir, "tools.jar"), TLC_HTML_REPORT: reportPath });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  const html = readFileSync(reportPath, "utf8");
  includes(html, "<td>run</td><td>One</td><td>n=1 under symmetry Perms</td>");
  includes(html, "<td>reach</td><td>One</td><td>reach Full n=1 under symmetry Perms</td>");
  includes(html, "<td>run</td><td>Two</td><td>n=2</td>");
  includes(html, "<h3>One reach Full n=1 under symmetry Perms</h3>");
});

test("tlc-matrix.sh rejects invalid TLC_HTML_REPORT paths upfront without invoking TLC", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, 'echo started >> "$TASK_TRACE"');
  const existingDir = join(dir, "existing-dir");
  mkdirSync(existingDir);

  for (const badPath of [join(dir, "missing", "report.html"), existingDir]) {
    const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
      JAVA: java,
      TLC_JAR: join(dir, "tools.jar"),
      TLC_HTML_REPORT: badPath,
    });
    assert.equal(res.status, 3, badPath);
    includes(res.stdout, "UNAVAILABLE TLC_HTML_REPORT=");
    assert.equal(existsSync(join(dir, "calls")), false);
  }

  if (process.getuid && process.getuid() !== 0) {
    const roDir = join(dir, "readonly");
    mkdirSync(roDir);
    chmodSync(roDir, 0o555);
    try {
      const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
        JAVA: java,
        TLC_JAR: join(dir, "tools.jar"),
        TLC_HTML_REPORT: join(roDir, "report.html"),
      });
      assert.equal(res.status, 3);
      includes(res.stdout, "UNAVAILABLE TLC_HTML_REPORT=");
      assert.equal(existsSync(join(dir, "calls")), false);
    } finally {
      chmodSync(roDir, 0o755);
    }
  }
});

test("empty or whitespace TLC_HTML_REPORT and tlc.py ready do not write reports", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, tlcSuccess());

  for (const envVal of ["", "   \t  "]) {
    const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
      JAVA: java,
      TLC_JAR: join(dir, "tools.jar"),
      TLC_HTML_REPORT: envVal,
    });
    assert.equal(res.status, 0, res.stdout + res.stderr);
  }
  const readyReport = join(dir, "ready-report.html");
  const ready = run(dir, "tlc.py", ["ready"], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: readyReport,
  });
  assert.equal(ready.status, 0, ready.stdout + ready.stderr);
  assert.equal(existsSync(readyReport), false);
});

test("mutate.py with TLC_HTML_REPORT set does not create or overwrite the report file", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\nStep == x' = x + 1\nSmall == TRUE\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nrun n=4 | N=4\n");
  writeFileSync(join(dir, "One.mutations"), "mutation skip\ndetects Small\n- x' = x + 1\n+ x' = x + 2 \\* BUG\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, [
    'for last; do :; done',
    `if grep -q BUG "$last"; then cat ${JSON.stringify(join(logs, "tlc-invariant.log"))}; exit 12; fi`,
    tlcSuccess(),
  ].join("\n"));

  const absentReport = join(dir, "should-not-exist.html");
  const res1 = run(dir, "mutate.py", [join(dir, "One.mutations")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: absentReport,
  });
  assert.equal(res1.status, 0, res1.stdout + res1.stderr);
  assert.equal(existsSync(absentReport), false);

  const existingReport = join(dir, "keep-me.html");
  writeFileSync(existingReport, "sentinel");
  const res2 = run(dir, "mutate.py", [join(dir, "One.mutations")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: existingReport,
  });
  assert.equal(res2.status, 0, res2.stdout + res2.stderr);
  assert.equal(readFileSync(existingReport, "utf8"), "sentinel");
});

test("tlc-matrix.sh rejects trailing slash TLC_HTML_REPORT without creating or modifying target", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, 'echo started >> "$TASK_TRACE"');

  const missingOut = join(dir, "out-missing");
  const resMissing = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: `${missingOut}/`,
  });
  assert.equal(resMissing.status, 3, resMissing.stdout + resMissing.stderr);
  includes(resMissing.stdout, "UNAVAILABLE TLC_HTML_REPORT=");
  assert.equal(existsSync(missingOut), false);
  assert.equal(existsSync(join(dir, "calls")), false);

  const existingOut = join(dir, "out-existing");
  writeFileSync(existingOut, "keep-sentinel");
  const resExisting = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: `${existingOut}/`,
  });
  assert.equal(resExisting.status, 3, resExisting.stdout + resExisting.stderr);
  includes(resExisting.stdout, "UNAVAILABLE TLC_HTML_REPORT=");
  assert.equal(readFileSync(existingOut, "utf8"), "keep-sentinel");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("tlc-matrix.sh rejects dot and parent-dot TLC_HTML_REPORT paths without modifying target or calling TLC", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, `echo started >> "$TASK_TRACE"; ${tlcSuccess()}`);
  const existingFile = join(dir, "existing.txt");
  writeFileSync(existingFile, "keep-existing");

  for (const badPath of [`${existingFile}/.`, ".", "..", `${dir}/missing/..`]) {
    const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
      JAVA: java,
      TLC_JAR: join(dir, "tools.jar"),
      TLC_HTML_REPORT: badPath,
    });
    assert.equal(res.status, 3, `${badPath}: ${res.stdout}${res.stderr}`);
    includes(res.stdout, "UNAVAILABLE TLC_HTML_REPORT=");
    includes(res.stdout, "is a directory");
    assert.equal(readFileSync(existingFile, "utf8"), "keep-existing");
    assert.equal(existsSync(join(dir, "calls")), false);
  }
});

test("tlc-matrix.sh rejects overlong filename and 0o000 parent directory without traceback or TLC call", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, 'echo started >> "$TASK_TRACE"');

  const overlong = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: join(dir, "a".repeat(300)),
  });
  assert.equal(overlong.status, 3, overlong.stdout + overlong.stderr);
  includes(overlong.stdout, "UNAVAILABLE TLC_HTML_REPORT=");
  excludes(overlong.stderr, "Traceback");
  assert.equal(existsSync(join(dir, "calls")), false);

  if (process.getuid && process.getuid() !== 0) {
    const lockedDir = join(dir, "locked");
    mkdirSync(lockedDir);
    chmodSync(lockedDir, 0o000);
    try {
      const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
        JAVA: java,
        TLC_JAR: join(dir, "tools.jar"),
        TLC_HTML_REPORT: join(lockedDir, "report.html"),
      });
      assert.equal(res.status, 3, res.stdout + res.stderr);
      includes(res.stdout, "UNAVAILABLE TLC_HTML_REPORT=");
      excludes(res.stderr, "Traceback");
      assert.equal(existsSync(join(dir, "calls")), false);
    } finally {
      chmodSync(lockedDir, 0o755);
    }
  }
});

test("tlc-matrix.sh rejects non-regular file (FIFO) TLC_HTML_REPORT without invoking TLC", (t) => {
  const dir = fixture();
  const fifoPath = join(dir, "report.fifo");
  const mk = spawnSync("mkfifo", [fifoPath], { encoding: "utf8" });
  if (mk.error || mk.status !== 0) {
    t.skip("mkfifo unavailable");
    return;
  }
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, 'echo started >> "$TASK_TRACE"');

  const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: fifoPath,
  });
  assert.equal(res.status, 3, res.stdout + res.stderr);
  includes(res.stdout, "UNAVAILABLE TLC_HTML_REPORT=");
  assert.equal(existsSync(join(dir, "calls")), false);
});

test("tlc-matrix.sh prints an unusable TLC_HTML_REPORT on one line, even with a newline in its directory", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    JAVA: fakeTlc(dir, 'echo started >> "$TASK_TRACE"'),
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: join(dir, "a\nb", "report.html"),
  });
  assert.equal(res.status, 3, res.stdout + res.stderr);
  assert.equal(res.stdout, `UNAVAILABLE TLC_HTML_REPORT='${join(dir, "a\\nb", "report.html")}' is not in an existing directory; `
    + "set it to a file in an existing directory that you can write to, or unset it to write no report\n");
});

test("tlc-matrix.sh reports a missing Java before a bad TLC_HTML_REPORT", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    JAVA: join(dir, "no-java"),
    TLC_HTML_REPORT: join(dir, "missing", "report.html"),
  });
  assert.equal(res.status, 3, res.stdout + res.stderr);
  includes(res.stdout, "has no runtime");
  excludes(res.stdout, "TLC_HTML_REPORT");
});

test("tlc-matrix.sh exits 3 when the report cannot be written after passing runs, and 1 after a failing run", () => {
  const passing = tlcSuccess();
  const failing = `cat ${JSON.stringify(join(logs, "tlc-invariant.log"))}; exit 12`;
  for (const [body, status, outcome] of [[passing, 3, "PASS One n=1"], [failing, 1, "FAIL One n=1"]]) {
    const dir = fixture();
    writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
    writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
    writeFileSync(join(dir, "tools.jar"), "user supplied");
    const out = join(dir, "out");
    mkdirSync(out);
    const report = join(out, "report.html");
    // The directory passes the check before TLC starts and is gone when the report is written.
    const java = fakeTlc(dir, `rmdir ${JSON.stringify(out)}\n${body}`);
    const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
      JAVA: java,
      TLC_JAR: join(dir, "tools.jar"),
      TLC_HTML_REPORT: report,
    });
    assert.equal(res.status, status, res.stdout + res.stderr);
    const lines = res.stdout.trimEnd().split("\n");
    assert.equal(lines[0], "ENGINE TLC 2.19 (custom JAR)");
    includes(lines[1], outcome);
    includes(lines.at(-2), "SUMMARY ");
    assert.match(lines.at(-1), /^UNAVAILABLE TLC_HTML_REPORT='[^']+report\.html' could not be written: .+; set it to a file in an existing directory/);
    excludes(res.stderr, "Traceback");
    assert.equal(existsSync(report), false);
  }
});

test("tlc-matrix.sh with zero-run matrix or non-matching filter exits 1 without creating or overwriting TLC_HTML_REPORT", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "Zero.matrix"), "spec One.tla\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\nrun n=1 | N=1\n");
  writeFileSync(join(dir, "tools.jar"), "user supplied");
  const java = fakeTlc(dir, tlcSuccess());

  const absentReport = join(dir, "zero-absent.html");
  const zeroRes = run(dir, "tlc-matrix.sh", [join(dir, "Zero.matrix")], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: absentReport,
  });
  assert.equal(zeroRes.status, 1, zeroRes.stdout + zeroRes.stderr);
  includes(zeroRes.stdout, "FAIL no run");
  assert.equal(existsSync(absentReport), false);

  const existingReport = join(dir, "filter-keep.html");
  writeFileSync(existingReport, "sentinel");
  const filterRes = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix"), "no-such-label"], {
    JAVA: java,
    TLC_JAR: join(dir, "tools.jar"),
    TLC_HTML_REPORT: existingReport,
  });
  assert.equal(filterRes.status, 1, filterRes.stdout + filterRes.stderr);
  includes(filterRes.stdout, "FAIL no run");
  assert.equal(readFileSync(existingReport, "utf8"), "sentinel");
});

test("tlc-matrix.sh with TLC_ENGINE=everystate records engine metadata and parameterized action names in HTML reports", () => {
  const dir = fixture();
  writeFileSync(join(dir, "One.tla"), "---- MODULE One ----\n====\n");
  writeFileSync(join(dir, "One.matrix"), "spec One.tla\ncheck INVARIANTS Small\nrun n=1 | N=1\n");
  const reportPath = join(dir, "report.html");
  const es = fakeEverystate(dir, [
    'cat <<\'LOG\'',
    'Error: Invariant Small is violated.',
    'Error: The behavior up to this point is:',
    'State 1: <Initial predicate>',
    '/\\ x = 0',
    'State 2: <Claim("w1") line 10, col 1 to line 12, col 5 of module One>',
    '/\\ x = 1',
    'LOG',
    'exit 12',
  ].join("\n"));
  const res = run(dir, "tlc-matrix.sh", [join(dir, "One.matrix")], {
    TLC_ENGINE: "everystate",
    EVERYSTATE: es,
    JAVA: join(dir, "no-such-java"),
    TLC_HTML_REPORT: reportPath,
  });
  assert.equal(res.status, 1, res.stdout + res.stderr);
  includes(res.stdout, '--- state 2: Claim("w1")');
  includes(res.stdout, "SUMMARY 0 of 1 runs passed, 0 distinct states in total (everystate 0.4.6)");
  const doc = readFileSync(reportPath, "utf8");
  includes(doc, "<title>everystate Report — One.matrix</title>");
  includes(doc, "<h1>everystate Matrix Report: One.matrix</h1>");
  includes(doc, "<span>Engine: <code>everystate 0.4.6</code></span>");
  includes(doc, 'Claim(&quot;w1&quot;)');
  includes(doc, "Claim(#34;w1#34;)");
});
