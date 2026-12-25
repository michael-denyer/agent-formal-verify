# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read Rust source text: blank its comments and string contents, compact its whitespace, and find where a bracketed span
ends."""

import re
from typing import NamedTuple, cast


class RustSource(NamedTuple):
    uncommented: str
    without_comments_or_strings: str
    literals: list


def rust_masks(source, *, outer_docs=None):
    text, mask = list(source), list(source)
    literals = []

    def blank(start, end, *, both):
        for i in range(start, end):
            if source[i] != "\n":
                mask[i] = " "
                if both:
                    text[i] = " "

    i = 0
    while i < len(source):
        if source.startswith("//", i):
            end = source.find("\n", i)
            end = len(source) if end < 0 else end
            if (
                outer_docs is not None
                and source.startswith("///", i)
                and not source.startswith("////", i)
            ):
                outer_docs.append(i)
            blank(i, end, both=True)
            i = end
        elif source.startswith("/*", i):
            depth, start = 0, i
            while i < len(source):
                if source.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif source.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                    if not depth:
                        break
                else:
                    i += 1
            if (
                outer_docs is not None
                and source.startswith("/**", start)
                and not source.startswith(("/***", "/**/"), start)
            ):
                outer_docs.append(start)
            blank(start, i, both=True)
        elif raw := re.compile(r'(?<!\w)[bc]?r(#*)"').match(source, i):
            close = source.find('"' + raw[1], raw.end())
            content_end = len(source) if close < 0 else close
            blank(raw.end(), content_end, both=False)
            i = content_end + 1 + len(raw[1])
            literals.append((raw.start(), min(i, len(source))))
        elif source[i] == '"':
            opening = i
            start = i = i + 1
            while i < len(source) and source[i] != '"':
                i += 2 if source[i] == "\\" else 1
            blank(start, min(i, len(source)), both=False)
            i += 1
            literals.append((opening, min(i, len(source))))
        elif char := re.compile(r"'(?:\\.[^']*|[^'\\])'").match(source, i):
            blank(char.start() + 1, char.end() - 1, both=False)
            i = char.end()
            literals.append(char.span())
        else:
            i += 1
    return RustSource("".join(text), "".join(mask), literals)


# A `#` joins a word into a raw identifier or string, such as `r#x`.
WORD = re.compile(r"[\w#]")
# Include comment openers: removing the space in a division followed by a dereference would start a comment.
COMPOUND = {
    "==",
    "!=",
    "<=",
    ">=",
    "&&",
    "||",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "^=",
    "&=",
    "|=",
    "<<",
    ">>",
    "<<=",
    ">>=",
    "->",
    "=>",
    "::",
    "..",
    "...",
    "..=",
    "//",
    "/*",
}
PUNCTUATION = re.compile(
    "|".join(re.escape(op) for op in sorted(COMPOUND, key=len, reverse=True))
    + r"|[!%&*+./:<=>^|-]"
)
MACRO_GROUP = re.compile(
    r"(?:\bmacro_rules\s*!\s*\w+\s*|\b\w+\s*!\s*)[({\[]|#\s*!?\s*\["
)


def normalized(source):
    """Compact Rust source while keeping literals, token boundaries and punctuation spacing inside macro inputs."""
    lexed = rust_masks(source)
    text = lexed.uncommented
    inside = {i for start, end in lexed.literals for i in range(start, end)}

    mask = lexed.without_comments_or_strings
    punctuation = {match.end(): match[0] for match in PUNCTUATION.finditer(mask)}
    # A procedural macro sees joint punctuation even when Rust has no compound operator for it.
    macro_spaces = set()
    end = 0
    while match := MACRO_GROUP.search(mask, end):
        end = after_closing(mask, match.end() - 1)
        macro_spaces.update(
            run.start() for run in re.compile(r"\s+").finditer(mask, match.end(), end)
        )

    def word(i):
        return i in inside or WORD.match(text, i)

    def space(run):
        start, end = run.span()
        if start in inside:
            return run[0]
        if start == 0 or end == len(text):
            return ""
        if word(start - 1) and word(end):
            return " "
        left = punctuation.get(start)
        if left and (
            left + text[end] in COMPOUND
            or start in macro_spaces
            and PUNCTUATION.match(mask, end)
        ):
            return " "
        return ""

    return re.sub(r"\s+", space, text)


def after_closing(mask, opener):
    closer = {"(": ")", "[": "]", "{": "}"}[mask[opener]]
    depth = 0
    for i in range(opener, len(mask)):
        depth += (mask[i] == mask[opener]) - (mask[i] == closer)
        if not depth:
            return i + 1
    raise ValueError(f"unbalanced {mask[opener]} at offset {opener}")


class RustFunction(NamedTuple):
    name: str
    start: int
    keyword: int
    body: int
    end: int
    method: bool = False


def unsuffixed(name):
    """Return a function name without the [N] that rust_functions adds to the second and later definitions of a name."""
    return re.sub(r"\[\d+\]$", "", name)


RUST_ITEM = re.compile(r"\b(fn|mod)\s+((?:r#)?\w+)\b|\b(impl|trait)\b")


def rust_functions(source):
    """Locate free functions, methods in `impl` and trait blocks outside function bodies and inline modules, and leave
    macro and other item bodies opaque.

    A method's name puts its block's header between angle brackets, such as `proofs::<impl kani::Arbitrary for
    State>::any`.
    """
    mask = source.without_comments_or_strings
    functions, modules, opaque, counts = [], [], [], {}

    def walk(
        start, end, namespace=(), in_function=False, in_body=False, in_block=False
    ):
        i, boundary, item = start, start, None
        while i < end:
            if match := RUST_ITEM.match(mask, i):
                # An `impl` after a pending item, such as `fn f() -> impl Trait`, is a type, not a block.
                if match[3] is None:
                    item = (match[1], match[2], match.start())
                elif item is None and not in_body:
                    item = (match[3], None, match.start())
                i = match.end()
            elif mask[i] in "([":
                stop = after_closing(mask, i)
                header = mask[boundary:i].rstrip()
                if header.endswith("!"):
                    opaque.append((i, stop))
                i = stop
            elif mask[i] == "{":
                stop = after_closing(mask, i)
                header = mask[boundary:i].rstrip()
                macro = re.search(r"\b(?:\w+\s*!|macro_rules\s*!\s*\w+)$", header)
                if item and item[0] == "fn":
                    # A const argument sits between generic delimiters. A braced type macro names its macro before !.
                    # Both belong to the signature; the brace after a never return type opens the function body.
                    const_argument = header.endswith(("<", ",", "=")) and re.compile(
                        r"\s*[,>]"
                    ).match(mask, stop)
                    if macro or const_argument:
                        if macro:
                            opaque.append((i, stop))
                        i = stop
                        continue
                if item and item[0] in ("impl", "trait"):
                    # A braced const argument in the header ends before the next generic argument or closing angle.
                    if re.compile(r"\s*[,>]").match(mask, stop):
                        i = stop
                        continue
                    walk(
                        i + 1,
                        stop - 1,
                        (
                            *namespace,
                            f"<{normalized(source.uncommented[item[2] : i])}>",
                        ),
                        in_body=True,
                        in_block=True,
                    )
                elif item and not macro:
                    kind, name, keyword = item
                    # Only an impl or trait item has no name, and it took the branch above.
                    qualified = (*namespace, cast(str, name))
                    if kind == "fn":
                        owner = "::".join(qualified)
                        counts[owner] = counts.get(owner, 0) + 1
                        suffix = f"[{counts[owner]}]" if counts[owner] > 1 else ""
                        functions.append(
                            RustFunction(
                                owner + suffix,
                                boundary,
                                keyword,
                                i,
                                stop,
                                method=in_block,
                            )
                        )
                    else:
                        modules.append(
                            RustFunction(
                                "::".join(qualified), boundary, keyword, i, stop
                            )
                        )
                    walk(
                        i + 1,
                        stop - 1,
                        qualified,
                        kind == "fn",
                        in_body or kind == "fn",
                    )
                elif (
                    in_function
                    and not macro
                    and not re.search(
                        r"\b(?:impl|trait|struct|enum|union|extern|macro)\b", header
                    )
                ):
                    walk(i + 1, stop - 1, namespace, True, True)
                else:
                    opaque.append((i, stop))
                i = boundary = stop
                item = None
            else:
                if mask[i] == ";":
                    boundary, item = i + 1, None
                i += 1

    walk(0, len(mask))
    return functions, modules, opaque


ATTRIBUTE = re.compile(r"#\s*(!\s*)?\[")
INNER_ATTRIBUTE = re.compile(r"[\s\ufeff]*#\s*!\s*\[")


def arguments(compact):
    """Split a compact attribute's argument list at the commas outside brackets."""
    found, depth, start = [], 0, 0
    for i, character in enumerate(compact):
        depth += (character in "([{") - (character in ")]}")
        if character == "," and not depth:
            found.append(compact[start:i])
            start = i + 1
    return [argument for argument in (*found, compact[start:]) if argument]


def applies_cfg(attribute):
    """Return whether a compact `cfg_attr(predicate, attribute, ...)` applies a cfg in its own attribute list."""
    return any(
        argument.startswith("cfg(")
        or argument.startswith("cfg_attr(")
        and applies_cfg(argument)
        for argument in arguments(attribute[len("cfg_attr(") : -1])[1:]
    )


def outer_attributes(source, start, keyword):
    """Yield the contents of each top-level outer attribute between start and keyword; skip inner attributes."""
    mask = source.without_comments_or_strings
    while attribute := ATTRIBUTE.search(mask, start, keyword):
        opener = attribute.end() - 1
        start = after_closing(mask, opener)
        if not attribute[1]:
            yield rust_masks(source.uncommented[opener + 1 : start - 1])
