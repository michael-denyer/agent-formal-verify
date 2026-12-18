# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read the approximation ledger in a Lean model's header comment.

The header is the first comment that opens with /-! at the start of a line. Its ledger is the part of it under the
Markdown heading Approximations, up to the next heading of the same or a higher level or the end of the comment.
Each entry is one bullet item:

    - <class> `<declaration>` <path>:<line>[-<line>]: <reason>

The class is exact, over, under or divergent. A line indented to an entry's text continues its reason, even one that
starts with #, a bullet or a code fence; an indented bullet that reads as an entry, a word and then a backticked name,
is one. Prose may come before the first entry and after a lower heading that groups entries. Anything else is a
problem rather than skipped: text after an entry that is not indented under it, a code fence outside an entry, an
entry in a numbered list or a quote, and another heading meant as the section's, so that no entry a reader of the
Markdown sees is left out unreported. Headings in a code fence elsewhere in the header do not count.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from lean_source import comments

CLASSES = ("exact", "over", "under", "divergent")
SECTION = "Approximations"
FORM = "- <class> `<declaration>` <path>:<line>: <reason>"
# A Markdown ATX heading: up to three spaces, one to six #, and a title without its closing #s.
HEADING = re.compile(
    r" {0,3}(?P<level>#{1,6})(?:[ \t]+(?P<title>.*?))??(?:[ \t]+#+)?[ \t]*"
)
ENTRY = re.compile(
    r"(?P<kind>\S+)[ \t]+`(?P<declaration>[^`]+)`[ \t]+"
    r"(?P<location>(?P<path>\S+?):(?P<start>[0-9]+)(?:-(?P<end>[0-9]+))?):(?:[ \t]+(?P<reason>.*))?"
)
ITEM = re.compile(r"[-*+](?:[ \t]+|$)")
# Lines that Markdown reads as a numbered item or a block quote, and the start of a code fence.
NESTED = re.compile(r"(?:[0-9]{1,9}[.)](?:[ \t]|$)|>)")
FENCE = re.compile(r"(?:`{3,}|~{3,})")
SETEXT = re.compile(r" {0,3}(?:=+|-+)[ \t]*")
# An item's text reads as an entry when, after any further markers, a word comes before a backticked name.
MARKERS = re.compile(r"(?:(?:[-*+>]|[0-9]{1,9}[.)])[ \t]*)+")
ENTRYISH = re.compile(r"\S+[ \t]+`")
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
        return {
            "class": self.kind,
            "declaration": self.declaration,
            "location": self.location,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Ledger:
    """status is recorded, absent or invalid; problems are (line, message) pairs."""

    status: str
    entries: tuple = ()
    problems: tuple = ()
    line: int = 0

    def counts(self):
        return ", ".join(
            f"{sum(entry.kind == kind for entry in self.entries)} {kind}"
            for kind in CLASSES
        )

    def recorded_lines(self, source):
        yield f"LEDGER recorded {source}: {self.counts()}"
        for entry in self.entries:
            yield f"LEDGER {entry.kind} {entry.declaration} {entry.location}: {entry.reason}"

    @classmethod
    def from_record(cls, record, source):
        """Read a single recorded ledger for this source using the same entry grammar as the writer."""
        if (
            not isinstance(record, dict)
            or record.get("source") != source
            or record.get("status") != "recorded"
            or record.get("problems")
            or not isinstance(record.get("entries"), list)
            or not record["entries"]
        ):
            return None
        entries, problems = [], []
        for row in record["entries"]:
            keys = ("class", "declaration", "location", "reason")
            if not isinstance(row, dict) or not all(
                isinstance(row.get(k), str) and row[k].strip() for k in keys
            ):
                return None
            text = "{class} `{declaration}` {location}: {reason}".format_map(row)
            entry = entry_of(0, text, problems)
            if problems or entry is None or entry.record() != row:
                return None
            entries.append(entry)
        return cls("recorded", tuple(entries))


def entryish(text):
    """Whether an item's text reads as an entry rather than prose."""
    return (
        ENTRYISH.match(text[len(m[0]) :] if (m := MARKERS.match(text)) else text)
        is not None
    )


def header(text):
    """Return the header comment's lines after /-! as (line number, text) pairs, or None when there is none."""
    for start, end, closed in comments(text):
        line_start = text.rfind("\n", 0, start) + 1
        if text.startswith("/-!", start) and not text[line_start:start].strip(" \t"):
            if not closed:
                return None
            first = text.count("\n", 0, start)
            return [
                (first + 1 + offset, line)
                for offset, line in enumerate(text[start + 3 : end - 2].split("\n"))
            ]
    return None


def heading(line):
    """Return a Markdown heading's level and title, or None for any other line."""
    match = HEADING.fullmatch(line)
    return (len(match["level"]), match["title"] or "") if match else None


def titled(lines, index):
    """Whether the line at index is a heading meant as the section: exact, or in another case, with emphasis, with a
    colon or underlined. Returns "exact", "near" or None."""
    line = lines[index][1]
    found = heading(line)
    underlined = (
        found is None
        and index + 1 < len(lines)
        and line.strip()
        and not ITEM.match(line.strip())
        and SETEXT.fullmatch(lines[index + 1][1])
    )
    if found is None and not underlined:
        return None
    title = found[1] if found is not None else line.strip()
    if found is not None and title == SECTION:
        return "exact"
    return (
        "near"
        if re.sub(r"[*_`:]", "", title).strip().casefold() == SECTION.casefold()
        else None
    )


def fences(lines):
    """The indexes of lines in a code fence, its own lines included."""
    fenced, fence = set(), None
    for index, (_, line) in enumerate(lines):
        stripped, indent = (
            line.strip(),
            len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip(" ")),
        )
        if fence is not None:
            fenced.add(index)
            if (
                indent <= 3
                and stripped.startswith(fence)
                and not stripped.strip(fence[0])
            ):
                fence = None
        elif indent <= 3 and (opened := FENCE.match(stripped)) is not None:
            fenced.add(index)
            fence = opened[0]
    return fenced


def read(text):
    """Parse the ledger of a model source, without resolving its declarations."""
    lines = header(text)
    if lines is None:
        return Ledger("absent")
    fenced = fences(lines)
    names = [
        (index, titled(lines, index))
        for index in range(len(lines))
        if index not in fenced
    ]
    first = next((index for index, kind in names if kind == "exact"), None)
    if first is None:
        near = next((lines[index][0] for index, kind in names if kind == "near"), None)
        if near is None:
            return Ledger("absent")
        return Ledger(
            "invalid",
            problems=((near, f"write this heading as ## {SECTION}"),),
            line=near,
        )
    level, problems = heading(lines[first][1])[0], []
    second = f"a second {SECTION} section; keep one"
    problems += [
        (lines[index][0], second) for index, kind in names if kind and index < first
    ]
    items, current, end = [], None, len(lines)
    for index in range(first + 1, len(lines)):
        number, line = lines[index]
        stripped = line.strip()
        if not stripped:
            continue
        # Markdown counts a tab as up to four columns.
        indent = len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip(" "))
        under = current is not None and indent >= current[1]
        marker, nested = ITEM.match(stripped), NESTED.match(stripped)
        if marker is not None and (not under or entryish(stripped[marker.end() :])):
            # The entry's text starts after the marker; a line indented that far continues it.
            text = stripped[marker.end() :]
            current = (
                number,
                indent + (len(marker[0].expandtabs(4)) if text else 2),
                [text],
            )
            items.append(current)
            continue
        if nested is not None and entryish(stripped):
            problems.append(
                (
                    number,
                    f"write each entry as {FORM}, outside any numbered list or quote",
                )
            )
            continue
        if under and current is not None:
            current[2].append(stripped)
            continue
        found = heading(line)
        if found is not None and found[0] <= level:
            end = index
            break
        if found is not None or titled(lines, index):
            if titled(lines, index):
                problems.append((number, second))
            current = None
            continue
        if FENCE.match(stripped) and indent <= 3:
            problems.append(
                (
                    number,
                    "keep code fences out of the section, except indented under an entry",
                )
            )
        elif current is not None:
            problems.append(
                (number, "text after an entry must be an entry or indented under one")
            )
    problems += [
        (lines[index][0], second) for index, kind in names if kind and index >= end
    ]
    entries = []
    for number, _, parts in items:
        entry = entry_of(number, " ".join(parts), problems)
        if entry is not None:
            entries.append(entry)
    if not items:
        problems.append(
            (
                lines[first][0],
                f"the {SECTION} section has no entries; write each as {FORM}",
            )
        )
    status = "invalid" if problems else "recorded"
    return Ledger(status, tuple(entries), tuple(sorted(set(problems))), lines[first][0])


def entry_of(number, text, problems):
    match = ENTRY.fullmatch(text)
    if match is None:
        problems.append((number, f"write the entry as {FORM}"))
        return None
    kind, reason = match["kind"], (match["reason"] or "").strip()
    if kind not in CLASSES:
        problems.append(
            (
                number,
                f"unknown class {kind}; use {', '.join(CLASSES[:-1])} or {CLASSES[-1]}",
            )
        )
    digits = max(len(match["start"]), len(match["end"] or ""))
    start, end = (
        (int(match["start"]), int(match["end"] or match["start"]))
        if digits <= DIGITS
        else (0, 0)
    )
    if start < 1 or end < start:
        problems.append(
            (number, f"{match['location']} is not a line or a range of lines")
        )
    elif re.search(r":[0-9]+$", match["path"]):
        problems.append(
            (
                number,
                f"{match['location']}: give a line or a range of lines, without a column",
            )
        )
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
        matches = (
            [written]
            if written in names
            else sorted(name for name in names if name.endswith("." + written))
        )
        if len(matches) == 1:
            entries.append(replace(entry, declaration=matches[0]))
        elif not matches:
            problems.append(
                (entry.line, f"`{written}` names no declaration of the model")
            )
        else:
            problems.append(
                (
                    entry.line,
                    f"`{written}` names {len(matches)} declarations, {', '.join(matches)}; qualify it",
                )
            )
    return replace(
        ledger,
        status="invalid" if problems else "recorded",
        entries=tuple(entries),
        problems=tuple(sorted(problems)),
    )
