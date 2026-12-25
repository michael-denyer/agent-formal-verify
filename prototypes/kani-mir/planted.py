#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run the trial rule on published packages in which every feature condition is replaced by `kani`.

Few packages use Kani, so this shows how the rule judges many items that only one build has. The script skips files
above 200 kB and packages that wrap a system interface, such as `windows-sys`, because they have thousands of features.
"""

import argparse
import hashlib
import re
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import own_items

REGISTRY = Path.home() / ".cargo/registry/src"
FEATURE = re.compile(r'\bfeature\s*=\s*"[^"\n]*"')
SKIPPED = re.compile(r"(?:windows|web-sys|js-sys|winapi|linux-raw-sys|libc|objc2-)")
NAME = re.compile("name `([^`]*)`")


class Planted(type(Path())):
    """The path of a file whose features are read as `kani`."""

    def read_text(self, *arguments, **options):
        return FEATURE.sub("kani", super().read_text(*arguments, **options))


def readable(path):
    """Say whether a path is a source file that this test reads."""
    if not path.is_file() or path.stat().st_size >= 200_000:
        return False
    try:
        path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return False
    return True


def judge(folder):
    """Return how many items only Kani's build has in a package, and what the rule lists."""
    files = [
        Planted(path)
        for path in sorted(folder.rglob("*.rs"))
        if not {"tests", "benches", "examples"} & set(path.relative_to(folder).parts)
        and readable(path)
    ]
    sources = own_items.read(files)
    own = sum(len(own_items.own_guards(source)[1]) for source in sources.values())
    rows = [
        (folder.name, str(path.relative_to(folder)), line, why, " ".join(shown.split()))
        for path, line, why, shown in own_items.listed(sources)
    ]
    return own, rows


def uses(crate, file, name):
    """Return the first lines where shipped code of a file has a name."""
    path = next(Planted(each) for each in REGISTRY.glob(f"*/{crate}/{file}"))
    source = own_items.read([path])[path]
    gone = [(guard.code, guard.end) for guard in own_items.own_guards(source)[0]]
    shipped = own_items.without(source.mask, gone)
    attributes = [each.span() for each in own_items.ATTRIBUTE.finditer(shipped)]
    shipped = own_items.without(shipped, attributes)
    lines = source.text.splitlines()
    for use in [*re.finditer(rf"\b{name}\b", shipped)][:4]:
        number = shipped.count("\n", 0, use.start())
        yield f"{number + 1}: {lines[number].strip()[:150]}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--draw",
        type=int,
        default=0,
        help="show this many lines, at most one for each package and name, in the order of a hash of both",
    )
    parser.add_argument("--jobs", type=int, default=8)
    arguments = parser.parse_args()
    folders = [
        folder
        for folder in sorted(REGISTRY.glob("*/*"))
        if folder.is_dir() and not SKIPPED.match(folder.name)
    ]
    with ProcessPoolExecutor(arguments.jobs) as pool:
        judged = list(pool.map(judge, folders, chunksize=4))
    rows = [row for _, found in judged for row in found]
    print(
        f"{len(folders)} packages, {sum(own for own, _ in judged):,} items of Kani's own, "
        f"{len(rows):,} lines of the rule in {len({row[0] for row in rows})} packages"
    )
    for why, count in Counter(NAME.sub("name", row[3]) for row in rows).most_common():
        print(f"{count:7,}  {why}")
    distinct = {}
    for row in rows:
        name = NAME.search(row[3])
        package = re.sub(r"-\d.*", "", row[0])
        key = package, name[1] if name else row[3] + Path(row[1]).name
        distinct.setdefault(key, row)
    print(f"{len(distinct):7,}  different by package and name")
    # The order of the hashes is as good as chance, and a change to the rule keeps the draws that it still lists.
    order = sorted(
        distinct, key=lambda key: hashlib.sha256(repr(key).encode()).digest()
    )
    drawn = [distinct[key] for key in order[: arguments.draw]]
    for number, (crate, file, line, why, shown) in enumerate(drawn, 1):
        print(f"\n{number}. {crate} {file}:{line}: {why}: {shown[:170]}")
        if name := NAME.search(why):
            for use in uses(crate, file, name[1]):
                print(f"    {use}")


if __name__ == "__main__":
    main()
