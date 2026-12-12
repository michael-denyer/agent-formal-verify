# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read the source of a TLA+ mutation's named detector."""
import re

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
        elif module_only and text[i] == "-" and (i == 0 or text[i - 1] != "-") and (header := HEADER.match(text, i)):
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
DECLARATION = {"EXTENDS", "VARIABLE", "VARIABLES", "CONSTANT", "CONSTANTS", "ASSUME", "ASSUMPTION",
               "AXIOM", "THEOREM", "LEMMA", "PROPOSITION", "COROLLARY", "RECURSIVE", "USE", "HIDE"}
DECLARED_NAMES = {"VARIABLE", "VARIABLES", "CONSTANT", "CONSTANTS"}
OPEN = {"(": ")", "[": "]", "{": "}"}
MODULE_NAMES = re.compile(r"\w+(?:\s*,\s*\w+)*")


def detector_sources(source, detectors):
    """Read the direct declarations of these detectors from the edited module.

    Follow module and LET scope with comments and strings opaque. Use token offsets
    so indented, multiline and adjacent headers do not misplace an edit. Imported
    detectors have no local body; return the names and text of their potential imports.
    """
    header = HEADER.search(source)
    if header is None:
        raise ValueError("cannot locate the TLA+ module header")
    source = source[header.start():]
    code = blank_tla_comments(source, module_only=True)
    tokens = list(TOKEN.finditer(code))
    units, imports = {}, []
    depth = lets = 0
    groups, openings = [], {}
    active, start = None, 0

    def finish(end):
        if active is None:
            return
        # Keep leading indentation: TLA+ uses columns to group junctions.
        line_start = code.rfind("\n", 0, start) + 1
        begin = line_start if not code[line_start:start].strip() else start
        stop = begin + len(code[begin:end].rstrip())
        if active in DECLARED_NAMES:
            names = set(IDENTIFIER.findall(code[start + len(active):stop])) & detectors
        else:
            names = {active} & detectors
        for name in names:
            units.setdefault(name, []).append(source[begin:stop])
        if depth == 1 and active in {"EXTENDS", "INSTANCE"}:
            _, _, rest = code[start:stop].partition(active)
            match = MODULE_NAMES.match(rest.lstrip())
            if match is None:
                raise ValueError(f"cannot read the module name in {source[begin:stop]!r}")
            modules = tuple(part.strip() for part in match[0].split(","))
            imports.append((modules, source[begin:stop]))

    for i, token in enumerate(tokens):
        word = token[0]
        if word.startswith("----"):
            finish(token.start())
            active = None
            if i + 1 < len(tokens) and tokens[i + 1][0] == "MODULE":
                depth += 1
            continue
        if not depth:
            continue
        if word.startswith("===="):
            if groups or lets:
                raise ValueError("cannot locate TLA+ detector declarations across an unfinished group or LET")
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
        if lets or groups:
            continue
        if word in DEFINITION and i:
            # A function or operator can take parameters between its name and ==.
            name = openings.get(i - 1, i) - 1
            name_token = tokens[name]
            if IDENTIFIER.fullmatch(name_token[0]):
                local = name > 0 and tokens[name - 1][0] == "LOCAL"
                header = tokens[name - local].start()
                finish(header)
                active, start = name_token[0], header
        elif word in DECLARATION or word == "INSTANCE" and tokens[i - 1][0] not in DEFINITION:
            header = tokens[i - 1].start() if tokens[i - 1][0] == "LOCAL" else token.start()
            finish(header)
            active, start = word, header

    finish(len(source))
    for name, bodies in units.items():
        if len(bodies) != 1:
            raise ValueError(f"cannot locate TLA+ detector '{name}' unambiguously: multiple definitions in the edited module")
    return {name: bodies[0] for name, bodies in units.items()}, tuple(imports)


def imported_detector(module, name, imports, cache):
    """Confirm that an unqualified sibling import leads to the missing detector."""
    pending = [module.with_name(f"{part}.tla") for parts, _ in imports for part in parts]
    seen = {module}
    while pending:
        path = pending.pop()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        key = path, name
        if key not in cache:
            cache[key] = detector_sources(path.read_text(encoding="utf-8"), {name})
        definitions, dependencies = cache[key]
        if name in definitions and not re.match(r"\s*LOCAL\b", definitions[name]):
            return True
        pending.extend(path.with_name(f"{part}.tla") for parts, _ in dependencies for part in parts)
    return False
