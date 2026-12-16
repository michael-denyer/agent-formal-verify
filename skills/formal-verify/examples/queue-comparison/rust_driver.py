# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Compile and observe the production queue in a fresh build directory."""
import subprocess
from pathlib import Path


def run(data, side):
    if data['settings'][side].keys() != {'overflow_checks'} or data['settings'][side]['overflow_checks'] is not True:
        raise ValueError('unsupported Rust build settings')
    source = Path(__file__).parents[1] / 'kani-template/src/lib.rs'
    subprocess.run(['rustc', '--edition=2021', '--crate-type=lib', '--crate-name=bounded_queue',
                    '-C', 'overflow-checks=yes', str(source), '-o', 'libbounded_queue.rlib'], check=True)
    rows = []
    for case in data['cases']:
        if case['operation'] not in ('claim', 'consume') or len(case['pre']) != 2 or len(case['arguments']) != 1:
            raise ValueError('expected queue operation, two counters and window')
        next_, consumed = case['pre']
        window = case['arguments'][0]
        if max(next_, consumed, window) > 65535:
            raise ValueError('queue uses u16')
        args = f'{window}, state' if case['operation'] == 'claim' else 'state'
        rows.append(f'{{ let state = State {{ next: {next_}, consumed: {consumed} }}; '
                    f'show({case["operation"]}({args}), state); }}')
    Path('main.rs').write_text('''use bounded_queue::{claim,consume,State};
fn show(result: Option<State>, original: State) {
    let (tag, s) = match result { Some(s) => ("accepted",s), None => ("refused",original) };
    println!("{} {} {}",tag,s.next,s.consumed);
}
fn main() {''' + '\n'.join(rows) + '}')
    subprocess.run(['rustc', '--edition=2021', '-C', 'overflow-checks=yes', '--extern',
                    'bounded_queue=libbounded_queue.rlib', 'main.rs', '-o', 'queue'], check=True)
    lines = subprocess.check_output([str(Path('queue').resolve())], text=True).splitlines()
    if len(lines) != len(data['cases']):
        raise ValueError('incomplete native output')
    results = []
    for case, line in zip(data['cases'], lines):
        tag, next_, consumed = line.split()
        results.append({'input': case, 'outcome': tag, 'value': None, 'post': [int(next_), int(consumed)]})
    return {'results': results, 'settings': data['settings'],
            'tools': {'rustc': subprocess.check_output(['rustc', '--version'], text=True).strip()}}
