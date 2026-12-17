# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""The bounded queue's input domain, data encoding and trace interpretation."""
from pathlib import Path


def prepare(data, rows):
    expected = [(window, next_, consumed, operation)
                for window in (1, 2) for next_ in range(7) for consumed in range(next_ + 1)
                if next_ - consumed <= window for operation in ('claim', 'consume')]
    actual = []
    identifiers = set()
    groups = {1: [], 2: []}
    if len(rows) != len(expected):
        raise ValueError('queue projection requires all 62 ordered operations')
    if len(data['cases']) != len(expected):
        raise ValueError('queue projection requires the full input domain')
    for case, row in zip(data['cases'], rows):
        if row['input'] != case or not isinstance(case['id'], str) or not case['id'] or case['id'] in identifiers:
            raise ValueError('queue projection requires aligned rows and unique input IDs')
        identifiers.add(case['id'])
        if (not isinstance(case['pre'], list) or len(case['pre']) != 2
                or not isinstance(case['arguments'], list) or len(case['arguments']) != 1):
            raise ValueError('queue projection requires two counters and one window')
        if any(type(n) is not int or not 0 <= n <= 2147483647 for n in (*case['pre'], *case['arguments'])):
            raise ValueError('queue projection requires bounded integer inputs')
        next_, consumed = case['pre']
        window, = case['arguments']
        actual.append((window, next_, consumed, case['operation']))
        if (row['outcome'] not in ('accepted', 'refused') or row['value'] is not None
                or not isinstance(row['post'], list) or len(row['post']) != 2
                or any(type(n) is not int or not 0 <= n <= 2147483647 for n in row['post'])):
            raise ValueError('queue projection requires a known outcome and two TLC integers')
        if window not in groups:
            raise ValueError('unsupported queue window')
        groups[window].append(row)
    if actual != expected:
        raise ValueError('queue projection domain is missing, reordered, duplicated or extra')
    return groups


def vectors(groups):
    def tuple_(values):
        return '<<' + ', '.join(str(n) for n in values) + '>>'

    def rows(window):
        return '<<\n' + ',\n'.join(
            f'  <<{tuple_(row["input"]["pre"])}, "{row["input"]["operation"]}", '
            f'"{row["outcome"]}", {tuple_(row["post"])}>>' for row in groups[window]) + '\n>>'

    return ('---- MODULE QueueVectors ----\nVectors(w) == IF w = 1 THEN '
            + rows(1) + ' ELSE ' + rows(2) + '\n====\n')


def imports(module):
    # The installed adapter uses the existing example rather than a second model copy.
    # A target-owned adapter resolves every imported module beside its entry point.
    bundled = Path(__file__).with_name('QueueProjection.tla')
    if module.name == bundled.name and module.parent.resolve() == bundled.parent.resolve():
        return [module.parent, bundled.parent.parent / 'tla-template']
    return [module.parent]


def trace_rows(trace, rows, *, complete):
    if trace is None or trace.lasso or not trace.steps:
        raise ValueError('projection trace is absent or cyclic')
    if complete and len(trace.steps) != len(rows):
        raise ValueError('last-row witness skipped or added a row')
    if len(trace.steps) > len(rows):
        raise ValueError('projection trace exceeds the declared rows')
    for cursor, step in enumerate(trace.steps, 1):
        values = dict(step.values)
        pre = rows[cursor - 1]['input']['pre']
        if step.number != cursor or any(values.get(name) != str(value)
                                       for name, value in zip(('cursor', 'next', 'consumed'), (cursor, *pre))):
            raise ValueError('projection trace cursor or counters do not match the ordered input')
    return rows[len(trace.steps) - 1]['input']['id']
