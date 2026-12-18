# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run fixed queue observations and discriminating faults on the selected TLA engine."""

import copy
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "skills/formal-verify/scripts")
)
import comparison_tla
import tlc_engines

root = Path(__file__).resolve().parents[1]

rows = json.loads((root / "tests/fixtures/queue-comparison/rows.json").read_text())
data = {"cases": [row["input"] for row in rows]}
example = root / "skills/formal-verify/examples"
with tempfile.TemporaryDirectory(prefix="queue tla ") as temp:
    work = Path(temp)
    module = work / "QueueProjection.tla"
    model = work / "BoundedQueue.tla"
    adapter = (example / "queue-comparison/QueueProjection.tla").read_text()
    original = (example / "tla-template/BoundedQueue.tla").read_text()
    module.write_text(adapter)
    model.write_text(original)
    (work / ".#Unrelated.tla").symlink_to("missing")

    def check(name, expected, first=None, inputs=None):
        selected = rows if inputs is None else inputs
        report = {}
        status = comparison_tla.compare(
            str(module), {"cases": [row["input"] for row in selected]}, selected, report
        )
        assert status == expected, (name, status, report)
        if expected == 0:
            assert report["count"] == 62, report
            assert [
                (run["operations"], run["transitions"], run["last_id"])
                for run in report["runs"]
            ] == [(26, 25, "w1-6-6-consume"), (36, 35, "w2-6-6-consume")], report
        if first:
            assert report["first_difference"]["id"] == first, report
        if expected in (3, 4):
            assert report["status"] == "inconclusive", report
        print(
            f"{name}: {status} {report['status']} {first or report.get('reason', '')}",
            flush=True,
        )
        return report

    check("healthy", 0)
    mutations = [
        ("claim counter", "next' = next + 1", "next' = next", "w1-0-0-claim"),
        (
            "last ready slot",
            'ELSE IF slot[consumed] = "ready"',
            'ELSE IF slot[consumed] = "ready" /\\ consumed + 1 < next',
            "w1-1-0-consume",
        ),
        ("blocked worker phase", '[w] = "wait"', '[w] = "claim"', "w1-1-0-claim"),
        (
            "successful consumer phase",
            'cpc\' = "idle"',
            'cpc\' = "wait"',
            "w1-1-0-consume",
        ),
        (
            "nondeterministic successor",
            'wpc\' = [wpc EXCEPT ![w] = "publish"]',
            'wpc\' \\in {[wpc EXCEPT ![w] = "publish"], [wpc EXCEPT ![w] = "claim"]}',
            "w1-0-0-claim",
        ),
    ]
    for name, old, new, first in mutations:
        assert old in original
        model.write_text(original.replace(old, new))
        check(name, 1, first)
    model.write_text(original)
    for name, changed in [
        ("skipped row", adapter.replace("cursor + 1", "cursor + 2")),
        (
            "duplicate claim rows",
            adapter.replace(
                "row == Rows[cursor]",
                "row == Rows[IF cursor % 2 = 0 THEN cursor - 1 ELSE cursor]",
            ),
        ),
        ("wrong cursor", adapter.replace("cursor' = cursor + 1", "cursor' = cursor")),
        ("no initial states", adapter.replace("cursor = 1", "cursor \\in {}")),
        ("parse failure", adapter.replace("ProjectionOK ==", "ProjectionOK == ???")),
    ]:
        module.write_text(changed)
        check(name, 4)
    module.write_text(adapter)
    model.write_text(original.replace("Claim(w) ==", "Claim(w) == ???"))
    check("model parse failure", 4)
    model.write_text(original)
    altered = copy.deepcopy(rows)
    altered[3]["outcome"] = "refused"
    check(
        "wrong expected outcome with unchanged counters", 1, "w1-1-0-consume", altered
    )
    for name, incomplete in [
        ("missing case", rows[:-1]),
        ("extra case", rows + rows[:1]),
        ("reordered cases", [rows[1], rows[0], *rows[2:]]),
    ]:
        check(name, 4, inputs=incomplete)

    # Corrupt a real row-4 violation, including a footer retained after the
    # terminal state was dropped. The one-state replay must reject row 3.
    model.write_text(
        original.replace("consumed' = consumed + 1", "consumed' = consumed")
    )
    checker = type(tlc_engines.engine())
    native = checker.run
    for fault in ("cut", "interrupted", "footer retained"):

        def truncated(self, *args, fault=fault, **kwargs):
            status, log, timeout = native(self, *args, **kwargs)
            if not kwargs["reach"] and kwargs.get("progress_label", "").endswith(
                "window=1"
            ):
                assert "\nState 4:" in log, log
                prefix, tail = log.split("\nState 4:", 1)
                if fault == "footer retained":
                    lines = tail.splitlines()
                    footer = next(
                        i
                        for i, line in enumerate(lines)
                        if " states generated, " in line
                    )
                    log = prefix + "\n" + "\n".join(lines[footer:]) + "\n"
                else:
                    log = prefix + "\n"
                if fault == "interrupted":
                    status = -15
            return status, log, timeout

        with patch.object(checker, "run", truncated):
            check("terminal trace " + fault, 4)
    model.write_text(original)

    # Substituting healthy staged bytes must not claim to have checked the
    # original broken source, even when every engine task reports agreement.
    model.write_text(
        original.replace("consumed' = consumed + 1", "consumed' = consumed")
    )
    native_matrix = comparison_tla.tlc.check_matrix

    def replace_staged_model(matrix, *args, **kwargs):
        Path(matrix).with_name("BoundedQueue.tla").write_text(original)
        return native_matrix(matrix, *args, **kwargs)

    with patch.object(comparison_tla.tlc, "check_matrix", replace_staged_model):
        staged = check("changed staged source", 4)
        assert "TLA modules supplied to the engine changed" in staged["reason"], staged

    def replace_engine_copy(self, directory, *args, **kwargs):
        (directory / "BoundedQueue.tla").write_text(original)
        return native(self, directory, *args, **kwargs)

    with patch.object(checker, "run", replace_engine_copy):
        staged = check("changed engine copy", 4)
        assert "TLA modules supplied to the engine changed" in staged["reason"], staged
    model.write_text(original)

    def replace_engine_config(self, directory, *args, **kwargs):
        result = native(self, directory, *args, **kwargs)
        with (directory / "MC.cfg").open("a", encoding="utf-8") as config:
            config.write("\nCHECK_DEADLOCK FALSE\n")
        return result

    with patch.object(checker, "run", replace_engine_config):
        staged = check("changed engine configuration", 4)
        assert "TLA configuration supplied to the engine changed" in staged["reason"], (
            staged
        )

    for phase in ("listing", "exploration"):
        for change in ("module", "configuration"):

            def replace_coverage_input(
                self, directory, name, *args, phase=phase, change=change, **kwargs
            ):
                covering = directory.name.startswith("actions.")
                listing = name.startswith("Actions")
                selected = covering and listing == (phase == "listing")
                if selected and change == "module":
                    with (directory / "BoundedQueue.tla").open(
                        "a", encoding="utf-8"
                    ) as model_input:
                        model_input.write("\n")
                result = native(self, directory, name, *args, **kwargs)
                if selected and change == "configuration":
                    with (directory / "MC.cfg").open("a", encoding="utf-8") as config:
                        config.write("\n")
                return result

            with patch.object(checker, "run", replace_coverage_input):
                staged = check(f"changed coverage {phase} {change}", 4)
                field = "modules" if change == "module" else change
                assert (
                    f"TLA {field} supplied to the engine changed" in staged["reason"]
                ), staged

    # Resolve imports from the entry module's own directory, even when the entry is a link.
    source = work / "source"
    source.mkdir()
    shutil.copyfile(module, source / module.name)
    module.unlink()
    module.symlink_to(source / module.name)
    (source / "BoundedQueue.tla").write_text(
        original.replace("next' = next + 1", "next' = next")
    )
    check("entry link keeps sibling model", 0)
    model.write_text(
        original.replace(
            "EXTENDS Naturals, Sequences", "EXTENDS Naturals, Sequences, Rules"
        ).replace("next' = next + 1", "next' = next + Increment")
    )
    (work / "Rules.tla").write_text("---- MODULE Rules ----\nIncrement == 1\n====\n")
    check("transitive sibling import", 0)
    (work / "Rules.tla").write_text("---- MODULE Rules ----\nIncrement == 0\n====\n")
    check("changed transitive sibling", 1, "w1-0-0-claim")

    ambient = work / "ambient library"
    ambient.mkdir()
    (ambient / "Rules.tla").write_text("---- MODULE Rules ----\nIncrement == 1\n====\n")
    (work / "Rules.tla").unlink()
    before = Path.cwd()
    try:
        os.chdir(ambient)
        check("the host working directory cannot supply a missing transitive import", 4)
    finally:
        os.chdir(before)
    if checker is tlc_engines.Tlc:
        for option in ("JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS"):
            previous_option = os.environ.get(option)
            os.environ.update({option: f'-DTLA-Library="{ambient}"'})
            try:
                result = check("ambient library option " + option, 4)
                assert not any(
                    Path(name).name == "Rules.tla" for name in result["inputs"]
                ), result
            finally:
                if previous_option is None:
                    os.environ.pop(option, None)
                else:
                    os.environ.update({option: previous_option})

    # Keep the native engine's version checks and real watched-process timeout,
    # but substitute a sleeping executable for searches. A huge finite domain
    # can consume gigabytes before the deadline; timeout coverage needs no states.
    module.unlink()
    module.write_text(adapter)
    model.write_text(original)
    previous = os.environ.get("TLC_TIMEOUT")
    os.environ.update(TLC_TIMEOUT="1s")
    native_watch = checker._run_watched
    timed_searches = []

    def delayed_search(self, command, log, progress_label=""):
        result = native_watch(self, ["/bin/sleep", "30"], log, progress_label)
        timed_searches.append(result)
        return result

    try:
        with patch.object(checker, "_run_watched", delayed_search):
            check("timeout", 4)
        assert len(timed_searches) == 4, timed_searches
        assert all(
            timed_out and status != 0 and not log.strip()
            for status, log, timed_out in timed_searches
        ), timed_searches
    finally:
        if previous is None:
            os.environ.pop("TLC_TIMEOUT", None)
        else:
            os.environ.update(TLC_TIMEOUT=previous)
