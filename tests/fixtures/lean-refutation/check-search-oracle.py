# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Check the frozen finite queue oracle against arithmetic and both actual Lean guards.

The version 1 fixture uses the claim.json argument shape. Each Nat is replaced
by an inclusive [start, stop] pair. The product follows the order of the
arguments and record fields, with the last field varying fastest.
"""

import itertools
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[3] / "skills/formal-verify/scripts")
)
from refute import select_edit


def inclusive(bounds):
    start, stop = bounds
    return range(start, stop + 1)


def domain(inputs):
    width, before, after = inputs
    return [
        [w, [head, tail], [new_head, new_tail]]
        for w, head, tail, new_head, new_tail in itertools.product(
            inclusive(width), *map(inclusive, before), *map(inclusive, after)
        )
    ]


def refutes(row, *, mutated):
    width, (head, tail), (new_head, new_tail) = row
    if not 0 <= head - tail <= width:
        return False
    space = width - (head - tail)
    if not mutated and space == 0:
        return False
    return (new_head, new_tail) == (head + 1, tail) and new_head - new_tail > width


def proof(row, expected):
    width, (head, tail), (new_head, new_tail) = row
    before, after = f"⟨{head}, {tail}⟩", f"⟨{new_head}, {new_tail}⟩"
    proposition = (
        f"Invariant {width} {before} ∧ claim {width} {before} = some {after}"
        f" ∧ ¬ Invariant {width} {after}"
    )
    if not expected:
        proposition = f"¬ ({proposition})"
    return f"example : {proposition} := by decide\n"


def check_lean(work, pin, source, filename, proofs):
    # Retain the actual State, Invariant and claim before the unrelated consume
    # definition and the expected proof failures of the edited full model.
    prefix, marker, _ = source.partition("\ndef consume ")
    assert marker, "queue fixture no longer ends the claim section at consume"
    module = work / filename
    module.write_text(
        prefix + "\n" + "".join(proofs) + "\nend BoundedQueue\n", encoding="utf-8"
    )
    result = subprocess.run(
        ["elan", "run", pin, "lean", module.name],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)


def main():
    project, work = map(Path, sys.argv[1:])
    pin = (project / "lean-toolchain").read_text(encoding="utf-8").strip()
    oracle = json.loads(
        Path(__file__).with_name("search-oracles.json").read_text(encoding="utf-8")
    )
    model = project / "Model/BoundedQueue.lean"
    example = (
        Path(__file__).resolve().parents[3]
        / "skills/formal-verify/examples/lean-template"
    )
    claim = json.loads((example / "claim.json").read_text(encoding="utf-8"))
    assert oracle["version"] == 1
    assert (
        oracle["mutation"] == claim["mutation"]
        and oracle["theorem"] == claim["theorem"]
    )
    assert oracle["cases"]["one-past-window"]["expected"] == [claim["inputs"]]

    original = model.read_text(encoding="utf-8")
    mutated = select_edit(
        model, model.with_suffix(".mutations"), oracle["mutation"]
    ).apply()
    rows = []
    hits = []
    for name, case in oracle["cases"].items():
        candidates = domain(case["inputs"])
        assert len(candidates) == case["tuples"], (name, len(candidates))
        found = [row for row in candidates if refutes(row, mutated=True)]
        assert found == case["expected"], (name, found, case["expected"])
        rows.extend(candidates)
        hits.extend(case["expected"])
        print(
            f"PASS arithmetic {name} · {len(candidates)} tuples, {len(found)} refutations"
        )

    # This enabled claim preserves the invariant. The second violates the
    # destination invariant but starts from a state outside the premise.
    preserving = [1, [0, 0], [1, 0]]
    vacuous = [1, [0, 2], [1, 2]]
    assert preserving in rows and preserving not in hits
    assert not refutes(vacuous, mutated=True)
    rows.append(vacuous)

    assert not any(refutes(row, mutated=False) for row in rows)
    original_proofs = [proof(row, False) for row in rows]
    original_proofs.append("example : claim 1 ⟨1, 0⟩ = none := by decide\n")
    check_lean(work, pin, original, "SearchOracleOriginal.lean", original_proofs)

    mutated_proofs = [proof(row, row in hits) for row in rows]
    mutated_proofs.extend(
        (
            (
                "example : Invariant 1 ⟨0, 0⟩ ∧ claim 1 ⟨0, 0⟩ = some ⟨1, 0⟩"
                " ∧ Invariant 1 ⟨1, 0⟩ := by decide\n"
            ),
            (
                "example : ¬ Invariant 1 ⟨0, 2⟩ ∧ claim 1 ⟨0, 2⟩ = some ⟨1, 2⟩"
                " ∧ ¬ Invariant 1 ⟨1, 2⟩ := by decide\n"
            ),
        )
    )
    check_lean(work, pin, mutated, "SearchOracleMutated.lean", mutated_proofs)
    print(f"PASS Lean {pin} · {len(rows)} rows checked with each guard")


if __name__ == "__main__":
    main()
