# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Lean comment spans shared by header parsing and mutation matching."""

import re

# Lean's character literals; a quote after an identifier character is a prime, as in x'.
CHARACTER = re.compile(r"'(?:\\(?:u\{[0-9a-fA-F]+\}|x[0-9a-fA-F]{2}|.)|[^'\\\n])'")
RAW_STRING = re.compile(r'r(#*)"')


def comments(text):
    """Return (start, end, closed) for each outermost Lean comment, in order.

    A comment is a line comment from -- to the end of its line or a block comment from /- to its matching -/, which
    may nest. end is just past the comment, or the end of the text when a block comment is not closed. Comment marks
    inside escaped identifiers, string and character literals do not count.
    """
    spans, position, length = [], 0, len(text)
    while position < length:
        after_name = position > 0 and (
            text[position - 1].isalnum() or text[position - 1] in "_'!?"
        )
        if text.startswith("--", position):
            end = text.find("\n", position)
            end = length if end < 0 else end
            spans.append((position, end, True))
            position = end
        elif text.startswith("/-", position):
            depth, scan = 1, position + 2
            while scan < length and depth:
                if text.startswith("/-", scan):
                    depth, scan = depth + 1, scan + 2
                elif text.startswith("-/", scan):
                    depth, scan = depth - 1, scan + 2
                else:
                    scan += 1
            spans.append((position, scan, not depth))
            position = scan
        elif text[position] == "«":
            end = text.find("»", position + 1)
            position = length if end < 0 else end + 1
        elif text[position] == '"':
            scan = position + 1
            while scan < length and text[scan] != '"':
                scan += 2 if text[scan] == "\\" else 1
            position = scan + 1
        elif not after_name and (raw := RAW_STRING.match(text, position)) is not None:
            end = text.find('"' + raw[1], raw.end())
            position = length if end < 0 else end + 1 + len(raw[1])
        elif (
            text[position] == "'"
            and not after_name
            and (character := CHARACTER.match(text, position)) is not None
        ):
            position = character.end()
        else:
            position += 1
    return spans
