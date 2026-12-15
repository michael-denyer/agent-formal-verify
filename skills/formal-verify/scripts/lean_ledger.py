# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read the approximation ledger in a Lean model's header comment.

The header is the first comment that opens with /-! at the start of a line. Its ledger is the part of it under the
Markdown heading Approximations, up to the next heading or the end of the comment. Each entry is one list item:

    - <class> `<declaration>` <path>:<line>[-<line>]: <reason>

The class is exact, over, under or divergent. A line indented under an entry continues its reason. Text may come
before the first entry; after it, each line is an entry, a continuation of one, or blank.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

CLASSES = ("exact", "over", "under", "divergent")
SECTION = "Approximations"
FORM = "- <class> `<declaration>` <path>:<line>: <reason>"
HEADING = re.compile(r"[ \t]*#{1,6}[ \t]+(.*?)[ \t]*")
ENTRY = re.compile(r"(?P<kind>\S+)[ \t]+`(?P<declaration>[^`]+)`[ \t]+"
                   r"(?P<location>(?P<path>\S+?):(?P<start>[0-9]+)(?:-(?P<end>[0-9]+))?):(?:[ \t]+(?P<reason>.*))?")
ITEM = re.compile(r"[-*](?:[ \t]+|$)")


@dataclass(frozen=True)
class Entry:
    line: int
    kind: str
    declaration: str
    location: str
    reason: str

    def record(self):
        return {"class": self.kind, "declaration": self.declaration, "location": self.location, "reason": self.reason}


@dataclass(frozen=True)
class Ledger:
    """status is recorded, absent or invalid; problems are (line, message) pairs."""
    status: str
    entries: tuple = ()
    problems: tuple = ()
    line: int = 0

    def counts(self):
        return ", ".join(f"{sum(entry.kind == kind for entry in self.entries)} {kind}" for kind in CLASSES)


def header(text):
    """Return the header comment's lines after /-! as (line number, text) pairs, or None when there is none."""
    lines = text.split("\n")
    first = next((index for index, line in enumerate(lines) if line.lstrip().startswith("/-!")), None)
    if first is None:
        return None
    start = sum(len(line) + 1 for line in lines[:first]) + lines[first].index("/-!") + 3
    # Lean's block comments nest.
    depth, position = 1, start
    while position < len(text):
        if text.startswith("/-", position):
            depth, position = depth + 1, position + 2
        elif text.startswith("-/", position):
            depth -= 1
            if not depth:
                break
            position += 2
        else:
            position += 1
    else:
        return None
    return [(first + 1 + offset, line) for offset, line in enumerate(text[start:position].split("\n"))]


def read(text):
    """Parse the ledger of a model source, without resolving its declarations."""
    lines = header(text)
    if lines is None:
        return Ledger("absent")
    headings = [index for index, (_, line) in enumerate(lines) if HEADING.fullmatch(line)]
    sections = [index for index in headings if HEADING.fullmatch(lines[index][1]).group(1) == SECTION]
    if not sections:
        return Ledger("absent")
    problems = [(lines[index][0], f"a second {SECTION} section; keep one") for index in sections[1:]]
    first = sections[0]
    end = next((index for index in headings if index > first), len(lines))
    items, current = [], None
    for number, line in lines[first + 1:end]:
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip(" \t"))
        if ITEM.match(stripped):
            current = (number, indent, [ITEM.sub("", stripped, count=1)])
            items.append(current)
        elif current is None:
            continue
        elif indent > current[1]:
            current[2].append(stripped)
        else:
            problems.append((number, "text after the first entry must be an entry or indented under one"))
    entries = []
    for number, _, parts in items:
        entry = entry_of(number, " ".join(parts), problems)
        if entry is not None:
            entries.append(entry)
    if not items:
        problems.append((lines[first][0], f"the {SECTION} section has no entries; write each as {FORM}"))
    status = "invalid" if problems else "recorded"
    return Ledger(status, tuple(entries), tuple(sorted(problems)), lines[first][0])


def entry_of(number, text, problems):
    match = ENTRY.fullmatch(text)
    if match is None:
        problems.append((number, f"write the entry as {FORM}"))
        return None
    kind, reason = match["kind"], (match["reason"] or "").strip()
    if kind not in CLASSES:
        problems.append((number, f"unknown class {kind}; use {', '.join(CLASSES[:-1])} or {CLASSES[-1]}"))
    start, end = int(match["start"]), int(match["end"] or match["start"])
    if start < 1 or end < start:
        problems.append((number, f"{match['location']} is not a line or a range of lines"))
    if not reason:
        problems.append((number, "give the entry a reason after the location"))
    return Entry(number, kind, match["declaration"].strip(), match["location"], reason)


def resolve(ledger, names):
    """Qualify each entry's declaration by the model's declaration names; one that names none or several is a problem."""
    if ledger.status == "absent":
        return ledger
    entries, problems = [], list(ledger.problems)
    for entry in ledger.entries:
        written = entry.declaration
        matches = [written] if written in names else sorted(name for name in names if name.endswith("." + written))
        if len(matches) == 1:
            entries.append(replace(entry, declaration=matches[0]))
        elif not matches:
            problems.append((entry.line, f"`{written}` names no declaration of the model"))
        else:
            problems.append((entry.line, f"`{written}` names {len(matches)} declarations, {', '.join(matches)}; qualify it"))
    return replace(ledger, status="invalid" if problems else "recorded", entries=tuple(entries),
                   problems=tuple(sorted(problems)))
