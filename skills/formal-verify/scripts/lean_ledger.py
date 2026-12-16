# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read the approximation ledger in a Lean model's header comment.

The header is the first comment that opens with /-! at the start of a line. Its ledger is the part of it under the
Markdown heading Approximations, up to the next heading of the same or a higher level or the end of the comment.
Each entry is one list item:

    - <class> `<declaration>` <path>:<line>[-<line>]: <reason>

The class is exact, over, under or divergent. A line indented under an entry continues its reason, even one that
starts with #. Text may come before the first entry and after a lower heading that groups entries; after an entry,
each line is an entry, a continuation of one, a lower heading or blank.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

CLASSES = ("exact", "over", "under", "divergent")
SECTION = "Approximations"
FORM = "- <class> `<declaration>` <path>:<line>: <reason>"
# A Markdown ATX heading: up to three spaces, one to six #, and a title without its closing #s.
HEADING = re.compile(r" {0,3}(?P<level>#{1,6})(?:[ \t]+(?P<title>.*?))??(?:[ \t]+#+)?[ \t]*")
ENTRY = re.compile(r"(?P<kind>\S+)[ \t]+`(?P<declaration>[^`]+)`[ \t]+"
                   r"(?P<location>(?P<path>\S+?):(?P<start>[0-9]+)(?:-(?P<end>[0-9]+))?):(?:[ \t]+(?P<reason>.*))?")
ITEM = re.compile(r"[-*+](?:[ \t]+|$)")
FENCE = re.compile(r"(`{3,}|~{3,})")
# The largest line number an entry may give; Python refuses to convert integers of thousands of digits.
DIGITS = 9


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


def heading(line):
    """Return a Markdown heading's level and title, or None for any other line."""
    match = HEADING.fullmatch(line)
    return (len(match["level"]), match["title"] or "") if match else None


def near_miss(line):
    """A heading meant as the section, such as one in another case, with emphasis or with a colon."""
    found = heading(line)
    return found is not None and re.sub(r"[*_`:]", "", found[1]).strip().casefold() == SECTION.casefold()


def read(text):
    """Parse the ledger of a model source, without resolving its declarations."""
    lines = header(text)
    if lines is None:
        return Ledger("absent")
    first = next((index for index, (_, line) in enumerate(lines) if (heading(line) or (0, ""))[1] == SECTION), None)
    if first is None:
        near = next((number for number, line in lines if near_miss(line)), None)
        if near is None:
            return Ledger("absent")
        return Ledger("invalid", problems=((near, f"write this heading as ## {SECTION}"),), line=near)
    level, problems = heading(lines[first][1])[0], []
    items, current, end, fence = [], None, len(lines), None
    for index in range(first + 1, len(lines)):
        number, line = lines[index]
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip(" \t"))
        under = current is not None and indent > current[1]
        if fence is not None and fence[1] is not None and not under:
            # A fence inside an entry ends with the entry, as in Markdown.
            fence = None
        if fence is not None:
            # Fenced text is neither an entry nor a heading; it belongs to the entry it is indented under.
            if under:
                current[2].append(stripped)
            if stripped.startswith(fence[0]) and not stripped.strip(fence[0][0]):
                fence = None
            continue
        opened = FENCE.match(stripped)
        if opened is not None:
            fence = (opened[1], current if under else None)
            if under:
                current[2].append(stripped)
            elif current is not None:
                problems.append((number, "text after the first entry must be an entry or indented under one"))
            continue
        found = None if under else heading(line)
        if ITEM.match(stripped):
            current = (number, indent, [ITEM.sub("", stripped, count=1)])
            items.append(current)
        elif found is not None and found[0] <= level:
            end = index
            break
        elif found is not None:
            if found[1] == SECTION:
                problems.append((number, f"a second {SECTION} section; keep one"))
            current = None
        elif current is None:
            continue
        elif indent > current[1]:
            current[2].append(stripped)
        else:
            problems.append((number, "text after the first entry must be an entry or indented under one"))
    problems += [(number, f"a second {SECTION} section; keep one")
                 for number, line in lines[end:] if (heading(line) or (0, ""))[1] == SECTION]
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
    digits = max(len(match["start"]), len(match["end"] or ""))
    start, end = (int(match["start"]), int(match["end"] or match["start"])) if digits <= DIGITS else (0, 0)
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
