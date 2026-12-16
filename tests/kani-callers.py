# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Real Kani controls for the installed single-call Rust example."""
import shutil
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/formal-verify/scripts'))
import kani

EXAMPLE = ROOT / 'skills/formal-verify/examples/kani-caller'
SOURCE = (EXAMPLE / 'src/lib.rs').read_text()
verifier = kani.Kani()

with tempfile.TemporaryDirectory(prefix='kani-callers-') as temporary:
    work = Path(temporary)

    def check(label, harness, replacements=()):
        crate = work / label
        shutil.copytree(EXAMPLE, crate)
        source = SOURCE
        for old, new in replacements:
            assert old in source, old
            source = source.replace(old, new)
        (crate / 'src/lib.rs').write_text(source)
        build = work / (label + '-build')
        try:
            bounds = kani.discover(crate, build, verifier)
        except kani.CheckError as error:
            if label != 'wrong-stub':
                raise
            assert 'absent_replacement' in str(error), error
            print(label, 'DISCOVERY ERROR: absent replacement', flush=True)
            return error
        name = 'proofs::' + harness
        outcome = kani.verify(crate, build, verifier, name, bounds[name].unwind)
        print(label, outcome.verdict.name, outcome.failures, flush=True)
        return outcome

    for harness in ('frame_caller', 'offset_caller', 'frame_result', 'offset_result'):
        outcome = check(harness, harness)
        assert outcome.verdict is kani.Verdict.PASS, outcome
        assert outcome.covers and all(status == 'Satisfied' for status, _ in outcome.covers)
        if harness.endswith('_caller'):
            assert any('callee entry reached' in text for _, text in outcome.covers)

    for label, harness, old, new in (
        ('frame-limit', 'frame_caller', 'if count > MAX_RECORDS {', 'if false {'),
        ('offset-limit', 'offset_caller', 'if index >= count || count > MAX_RECORDS {', 'if index >= count {'),
    ):
        outcome = check(label, harness, [(old, new)])
        assert outcome.verdict is kani.Verdict.REFUTED
        assert any(r.category == 'assertion' and 'callee argument at most 1024' in r.description
                   for r in outcome.refutations), outcome

    for harness, old in (('frame_caller', 'if count > MAX_RECORDS {'),
                         ('offset_caller', 'if index >= count || count > MAX_RECORDS {')):
        outcome = check('refuse-' + harness, harness, [(old, 'if true {')])
        assert outcome.verdict is kani.Verdict.REFUTED
        assert outcome.refutations and all(r.category == 'cover' for r in outcome.refutations), outcome

    relaxed = [('if index >= count || count > MAX_RECORDS {', 'if index > count || count > MAX_RECORDS {')]
    outcome = check('index-result', 'offset_result', relaxed)
    assert any(r.category == 'assertion' and 'offset exact result' in r.description for r in outcome.refutations)
    outcome = check('index-caller', 'offset_caller', relaxed)
    assert all(r.category == 'cover' for r in outcome.refutations), outcome

    outcome = check('overflow', 'frame_caller', [
        ('let result = frame_size(count, width);', 'let _overflow = count + 1;\n        let result = frame_size(count, width);')])
    assert outcome.verdict is kani.Verdict.REFUTED
    assert any(r.category == 'assertion' and 'overflow' in r.description for r in outcome.refutations), outcome
    assert not any('callee argument' in r.description for r in outcome.refutations), outcome

    outcome = check('wrong-stub', 'frame_caller', [
        ('#[kani::stub(records_bytes, checked_records_bytes)]', '#[kani::stub(records_bytes, absent_replacement)]')])
    assert isinstance(outcome, kani.CheckError), outcome

    outcome = check('narrow-input', 'frame_caller', [
        ('let count: u16 = kani::any();', 'let count: u16 = kani::any();\n        kani::assume(count < 1024);')])
    assert outcome.verdict is kani.Verdict.REFUTED
    assert outcome.refutations and all(r.category == 'cover' for r in outcome.refutations), outcome
