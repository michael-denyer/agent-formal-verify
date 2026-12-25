# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Locate TLA+ declarations for both baseline comparison and mutation detectors."""

import re
from dataclasses import dataclass

from runner import read_raw
from surface import STRING

HEADER = re.compile(r"-{4,}[ \t]*MODULE\b")
END = re.compile(r"={4,}")
DEFINITION = {"==", "≜"}


def blank_tla_comments(text, *, module_only=False):
    """Blank TLA+ comments without changing token offsets or the contents of strings."""
    out, i = [], 0
    modules = 0
    while i < len(text):
        if text[i] == '"':
            string = STRING.match(text, i)
            if string is None:
                raise ValueError("unterminated TLA+ string")
            out.append(string[0])
            i = string.end()
        elif text.startswith("(*", i):
            start, depth = i, 0
            while i < len(text):
                if text.startswith("(*", i):
                    depth += 1
                    i += 2
                elif text.startswith("*)", i):
                    depth -= 1
                    i += 2
                    if not depth:
                        break
                else:
                    i += 1
            # A following token keeps its source column, even after a nested comment.
            out.append(re.sub(r"[^\s]", " ", text[start:i]))
        elif text.startswith("\\*", i):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            out.append(" " * (end - i))
            i = end
        elif (
            module_only
            and text[i] == "-"
            and (i == 0 or text[i - 1] != "-")
            and (header := HEADER.match(text, i))
        ):
            out.append(header[0])
            i = header.end()
            modules += 1
        elif module_only and text[i] == "=" and (end := END.match(text, i)):
            out.append(end[0])
            i = end.end()
            modules -= 1
            if not modules:
                return "".join(out)
        else:
            out.append(text[i])
            i += 1
    if module_only:
        raise ValueError("cannot locate the end of the TLA+ module")
    return "".join(out)


TOKEN = re.compile(STRING.pattern + r"|\w+|={4,}|(?<!=)==(?!=)|-{4,}|[^\s]", re.DOTALL)
IDENTIFIER = re.compile(r"\w*[A-Za-z]\w*")
DECLARATION = {
    "EXTENDS",
    "VARIABLE",
    "VARIABLES",
    "CONSTANT",
    "CONSTANTS",
    "ASSUME",
    "ASSUMPTION",
    "AXIOM",
    "THEOREM",
    "LEMMA",
    "PROPOSITION",
    "COROLLARY",
    "RECURSIVE",
    "USE",
    "HIDE",
}
DECLARED_NAMES = {"VARIABLE", "VARIABLES", "CONSTANT", "CONSTANTS"}
OPEN = {"(": ")", "[": "]", "{": "}"}
MODULE_NAMES = re.compile(r"\w+(?:\s*,\s*\w+)*")
# No module-level definition starts with LET or a junction bullet.
CONTINUATION = re.compile(r"LET\s|/\\|\\/")
INFIX_NAME = re.compile(r"\\[A-Za-z]\w*")
# The backslash infix symbols in tla2tex.BuiltInSymbols of tla2tools 1.7.4, less \mod, which SANY reads as set
# difference. Only these can head an infix definition; after an operand, any other word such as \T is set difference.
INFIX_SYMBOLS = frozenset(
    {
        "X",
        "approx",
        "asymp",
        "bigcirc",
        "bullet",
        "cap",
        "cdot",
        "circ",
        "cong",
        "cup",
        "div",
        "doteq",
        "equiv",
        "geq",
        "gg",
        "in",
        "intersect",
        "land",
        "leq",
        "ll",
        "lor",
        "notin",
        "o",
        "odot",
        "ominus",
        "oplus",
        "oslash",
        "otimes",
        "prec",
        "preceq",
        "propto",
        "sim",
        "simeq",
        "sqcap",
        "sqcup",
        "sqsubset",
        "sqsubseteq",
        "sqsupset",
        "sqsupseteq",
        "star",
        "subset",
        "subseteq",
        "succ",
        "succeq",
        "supset",
        "supseteq",
        "times",
        "union",
        "uplus",
        "wr",
    }
)
# The other symbols that SANY in tla2tools 1.7.4 accepts in an infix definition such as a ++ b ==. None is a postfix or
# a closing bracket, such as ' or >>, that can end a body before a header.
SYMBOLIC_INFIX = frozenset(
    {
        "!!",
        "##",
        "$",
        "$$",
        "%",
        "%%",
        "&",
        "&&",
        "(+)",
        "(-)",
        "(.)",
        "(/)",
        "(\\X)",
        "*",
        "**",
        "+",
        "++",
        "-",
        "--",
        "-|",
        "..",
        "...",
        "/",
        "//",
        "::=",
        ":=",
        ":>",
        "<",
        "<:",
        "<=",
        "=<",
        "=|",
        ">",
        ">=",
        "??",
        "@@",
        "^",
        "^^",
        "|",
        "|-",
        "|=",
        "||",
    }
)
# The modules each EXTENDS or INSTANCE names, read in code whose comments and strings are blank.
EXTENDS = re.compile(r"\bEXTENDS\s+(\w+(?:\s*,\s*\w+)*)")
INSTANCE = re.compile(r"\bINSTANCE\s+(\w+)")
# Why a baseline compares whole modules: the declaration ranges alone do not establish operator scope.
NESTED_MODULE = "a nested module"
HEADER_IN_GROUP = "a definition that starts a line inside a LET or a bracket"
UNREAD_HEADER = "a definition header that cannot be read"
HEADER_AFTER_TEXT = "a definition header after other text on its line"


@dataclass(frozen=True)
class Declaration:
    name: str
    depth: int
    start: int
    end: int

    @property
    def definition(self):
        return self.name not in DECLARATION and self.name != "INSTANCE"


@dataclass(frozen=True)
class Module:
    source: str
    code: str
    declarations: tuple[Declaration, ...]
    # The reasons a baseline cannot rely on the declaration ranges, each once, in the order found.
    fallbacks: tuple[str, ...]

    @property
    def conservative(self):
        """Whether a baseline compares the whole module tree instead of the declarations."""
        return bool(self.fallbacks)

    @property
    def extends(self):
        """The module names after each EXTENDS, in order."""
        return tuple(
            name
            for group in EXTENDS.findall(STRING.sub('""', self.code))
            for name in IDENTIFIER.findall(group)
        )

    @property
    def instances(self):
        """The module name after each INSTANCE, named or not, in order."""
        return tuple(INSTANCE.findall(STRING.sub('""', self.code)))


def _definition_name(tokens, code, i, openings):
    """Return the name that the definition whose == is token i declares, and the index of the header's first token.

    The index is negative when no token stands before the header.
    """
    # A function or operator can take parameters between its name and ==.
    name = openings.get(i - 1, i) - 1
    declared = tokens[name][0]
    # An infix definition such as a \prec b == is named by its operator and starts at its first operand.
    # SANY starts one there even after another definition on the same line.
    if (
        name >= 3
        and tokens[name - 2][0] == "\\"
        and tokens[name - 2].end() == tokens[name - 1].start()
        and tokens[name - 1][0] in INFIX_SYMBOLS
        and IDENTIFIER.fullmatch(declared)
    ):
        return "\\" + tokens[name - 1][0], name - 3
    if name == i - 1 and IDENTIFIER.fullmatch(declared):
        # A symbolic one such as a ++ b == is read the same way, when the touching tokens between its operands
        # spell one symbol of SYMBOLIC_INFIX. The walk steps over the word X of (\X).
        run = name - 1
        if code.endswith("(\\X)", 0, tokens[run].end()):
            run -= 3
        while tokens[run - 1].end() == tokens[run].start() and not IDENTIFIER.fullmatch(
            tokens[run - 1][0]
        ):
            run -= 1
        symbol = code[tokens[run].start() : tokens[name - 1].end()]
        if symbol in SYMBOLIC_INFIX and IDENTIFIER.fullmatch(tokens[run - 1][0]):
            return symbol, run - 1
        if code[tokens[name - 2].start() : tokens[name - 1].end()] == "-.":
            # The prefix definition -. a == has no left operand, so its header can touch the body before it.
            return "-.", name - 2
    return declared, name


def read_module(source):
    """Keep raw and comment-free text at identical offsets, and say why a baseline must compare whole modules."""
    header = HEADER.search(source)
    if header is None:
        raise ValueError("cannot locate the TLA+ module header")
    source = source[header.start() :]
    code = blank_tla_comments(source, module_only=True)
    tokens = list(TOKEN.finditer(code))
    declarations = []
    fallbacks = []
    depth = lets = 0
    groups, openings = [], {}
    active, start = None, 0
    last_definition = -1

    def finish(end):
        if active is None:
            return
        # Keep leading indentation: TLA+ uses columns to group junctions.
        line_start = code.rfind("\n", 0, start) + 1
        begin = line_start if not code[line_start:start].strip() else start
        stop = begin + len(code[begin:end].rstrip())
        declarations.append(Declaration(active, depth, begin, stop))

    for i, token in enumerate(tokens):
        word = token[0]
        if word.startswith("----"):
            finish(token.start())
            active = None
            if i + 1 < len(tokens) and tokens[i + 1][0] == "MODULE":
                depth += 1
                if depth > 1:
                    fallbacks.append(NESTED_MODULE)
            continue
        if not depth:
            continue
        if word.startswith("===="):
            if groups or lets:
                raise ValueError(
                    "cannot locate TLA+ detector declarations across an unfinished group or LET"
                )
            finish(token.start())
            active = None
            depth -= 1
            if not depth:
                break
        if word in OPEN:
            groups.append((OPEN[word], i))
        elif groups and word == groups[-1][0]:
            _, opening = groups.pop()
            openings[i] = opening
        if word == "LET":
            lets += 1
        elif word == "IN":
            lets = max(lets - 1, 0)
        if word in DEFINITION and i:
            line = code.rfind("\n", 0, token.start()) + 1
            if lets or groups:
                # A new column-zero header within a continued LET is ambiguous.
                if (
                    last_definition < line
                    and code[line : line + 1].strip()
                    and not CONTINUATION.match(code, line)
                ):
                    fallbacks.append(HEADER_IN_GROUP)
                continue
            declared, name = _definition_name(tokens, code, i, openings)
            if name < 0 or not (
                IDENTIFIER.fullmatch(tokens[name][0]) or declared == "-."
            ):
                fallbacks.append(UNREAD_HEADER)
                continue
            local = name > 0 and tokens[name - 1][0] == "LOCAL"
            header = tokens[name - local].start()
            # Multiple definitions may share a line. Only an actual preceding
            # definition token counts, never an equals sign in a string.
            line = code.rfind("\n", 0, header) + 1
            if header > line and last_definition < line:
                fallbacks.append(HEADER_AFTER_TEXT)
            last_definition = token.start()
            finish(header)
            active, start = declared, header
        elif lets or groups:
            continue
        elif (
            word in DECLARATION
            or word == "INSTANCE"
            and tokens[i - 1][0] not in DEFINITION
        ):
            header = (
                tokens[i - 1].start() if tokens[i - 1][0] == "LOCAL" else token.start()
            )
            finish(header)
            active, start = word, header

    return Module(source, code, tuple(declarations), tuple(dict.fromkeys(fallbacks)))


def reached(directory, module):
    """List a module and each one that it reaches by EXTENDS and INSTANCE through the files in directory."""
    names = [module]
    for name in names:
        source = directory / f"{name}.tla"
        if not source.is_file():
            continue
        try:
            parsed = read_module(read_raw(source))
        except ValueError:
            continue
        for found in (*parsed.extends, *parsed.instances):
            if found not in names:
                names.append(found)
    return names


def detector_sources(source, detectors):
    """Use exact source slices including indentation for mutation comparisons."""
    module = read_module(source)
    units, imports = {}, []
    for unit in module.declarations:
        text = module.source[unit.start : unit.end]
        code = module.code[unit.start : unit.end]
        if unit.name in DECLARED_NAMES:
            names = set(IDENTIFIER.findall(code)) & detectors
        else:
            names = {unit.name} & detectors
        for name in names:
            units.setdefault(name, []).append(text)
        if unit.depth == 1 and unit.name in {"EXTENDS", "INSTANCE"}:
            match = MODULE_NAMES.match(code.partition(unit.name)[2].lstrip())
            if match is None:
                raise ValueError(f"cannot read the module name in {text!r}")
            imports.append((tuple(part.strip() for part in match[0].split(",")), text))

    for name, bodies in units.items():
        if len(bodies) != 1:
            raise ValueError(
                f"cannot locate TLA+ detector '{name}' unambiguously: multiple definitions in the edited module"
            )
    return {name: bodies[0] for name, bodies in units.items()}, tuple(imports)


def imported_detector(module, name, imports, cache):
    """Confirm that an unqualified sibling import leads to the missing detector."""
    pending = [
        module.with_name(f"{part}.tla") for parts, _ in imports for part in parts
    ]
    seen = {module}
    while pending:
        path = pending.pop()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        key = path, name
        if key not in cache:
            cache[key] = detector_sources(
                path.read_text(encoding="utf-8", errors="replace"), {name}
            )
        definitions, dependencies = cache[key]
        if name in definitions and not re.match(r"\s*LOCAL\b", definitions[name]):
            return True
        pending.extend(
            path.with_name(f"{part}.tla") for parts, _ in dependencies for part in parts
        )
    return False
