# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read the text that `rustc -Zunpretty=mir` prints, and find where two builds of one source differ."""

import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from functools import cache, cached_property
from itertools import pairwise
from typing import NamedTuple

# The rules that remove noise, in the order in which they are added. Each count in the report is for one step.
RAW = 0  # The text of the function differs.
ALIGNED = 1  # Statements are matched by source position, so an extra one does not renumber the rest.
NO_UNWINDING = 2  # Without the blocks that only run while a panic unwinds, and the flags that only they read.
FOLDED = 3  # Without the branches that a constant such as `cfg!(debug_assertions)` never takes.
CHECKS = 4  # Without code of debug builds that only stops the program and calls nothing that returns.
CALLS = 5  # That code can also call a function that gets nothing it could change.
STEPS = {
    RAW: "text",
    ALIGNED: "aligned",
    NO_UNWINDING: "no unwinding",
    FOLDED: "constants folded",
    CHECKS: "checks without calls",
    CALLS: "checks with calls",
}

SPAN = re.compile(r"(.*?):(\d+):(\d+): (\d+):(\d+)(?: \(#\d+\))?$")
IMPL = r"<impl at [^>]*>"
CONSTANT = re.compile(
    rf"(?:const |static (?:mut )?)?((?:{IMPL}|::|[^:<]|<(?!impl at ))*?): (?!:)"
)
CLOSURE = re.compile(r"[^(]*\{closure#\d+\}\(_1: [^{]*(\{closure@[^}]*\})")
LOCAL = re.compile(r"\b_(\d+)\b")
WHOLE_LOCAL = re.compile(r"_\d+")
DECLARED = re.compile(
    r"\s*let (?:mut )?_(\d+): (.*);\s+// (?:return place )?in scope \d+ at (.*)$"
)
VARIABLE = re.compile(r"\n *debug (\S+) => _(\d+);")
BLOCK = re.compile(r" {4}bb(\d+)( \(cleanup\))?: \{$")
TARGETS = re.compile(r" -> \[([^\[\]]*)\]$")
TARGET = re.compile(r" -> bb(\d+)$")
NO_TARGET = re.compile(r" -> unwind(?::? \w+(?:\(\w+\))?)$")
STORAGE = re.compile(
    r"(?:Storage(?:Live|Dead)|FakeRead|PlaceMention|AscribeUserType|Retag|Coverage|BackwardIncompatibleDropHint)\b"
    r"|nop$|ConstEvalCounter$"
)
PROMOTED = re.compile(r"(?<!\*)const (?:(?!const ).)*?::promoted\[(\d+)\]")
ALLOCATION = re.compile(r"\balloc(\d+)\b")
AGGREGATE = re.compile(r" = (\{closure@[^}]*\}|[\w:]+(?:::<.*>)?) \{ (\w+: .*) \}$")
# A closure that captures nothing is printed without fields.
EMPTY_CLOSURE = re.compile(r" = (\{closure@[^}]*\})$")
# A crate can be `no_std` in one build alone, and its paths then name another of these three for the same item.
LIBRARY = re.compile(r"\b(?:std|core|alloc)::")
CLEANUP = re.compile(r"\n {4}bb\d+ \(cleanup\): \{\n.*?\n {4}\}\n", re.DOTALL)
UNWIND_TARGET = re.compile(r", unwind: bb\d+\]")
NUMBER = re.compile(r"\bbb\d+")
# The number of a field. The position of a statement already says which field its source names.
FIELD = re.compile(r"\.\d+(?=: )")
# Which expansion of a macro a position belongs to. Macros that only one build has renumber the rest.
EXPANSION = re.compile(r" \(#\d+\)")
BORROWED = re.compile(r"&(?:raw )?mut \(*(\*?)\(*_(\d+)")
MOVED = re.compile(r"\bmove \(*_(\d+)")
# A type whose values can be copied, so that moving one takes nothing away.
COPIED = re.compile(r"(?:bool|char|[iuf]\d+|[iu]size|&(?!.*\bmut ).*|\*const .*)$")
# Types through which a shared reference can change a value.
SHARED_CHANGE = re.compile(
    r"\b(?:std|core)::(?:cell|sync)::(?!Exclusive)|\b(?:Mutex|RwLock)<|\*mut "
)
# Functions of the library that only read what such a type holds.
ONLY_READS = re.compile(
    r"(?:std|core)::fmt::"
    r"|(?:std|core)::ptr::(?:const_ptr|mut_ptr|non_null)::.*::(?:is_null|is_aligned|addr|cast\w*|align_offset"
    r"|\w*add|\w*sub|\w*offset|offset_from\w*|len)(?:::<[^()]*>)?\("
    r"|<?(?:std|core|alloc)::.*::(?:load|get|borrow|deref|as_ptr|as_ref|strong_count|weak_count|is_locked"
    r"|is_completed|is_poisoned|len)(?:::<[^()]*>)?\("
)


@cache
def plain(text):
    """Return the text of a body without what it does while a panic unwinds."""
    if "(cleanup)" in text:
        text = UNWIND_TARGET.sub("]", CLEANUP.sub("\n", text))
    for action in ("unwind unreachable", "unwind continue"):
        text = text.replace(f", {action}]", "]").replace(f" -> {action};", ";")
    return text.replace("core::", "std::").replace("alloc::", "std::")


@cache
def renumbered(text):
    """Return a plain text with its blocks numbered in the order in which it names them."""
    numbers = {}
    return NUMBER.sub(
        lambda found: numbers.setdefault(found[0], f"bb{len(numbers)}"), plain(text)
    )


def same(one, other):
    """Say whether two texts of a body differ in their unwinding or their numbers at most."""
    return plain(one) == plain(other) or renumbered(one) == renumbered(other)


class Span(NamedTuple):
    file: str
    line: int
    column: int
    end_line: int
    end_column: int


def span_of(text):
    found = SPAN.match(text)
    return Span(found[1], *map(int, found.groups()[1:])) if found else None


class Body(NamedTuple):
    """A function, constant or static, as printed."""

    name: str
    header: str
    text: str

    @property
    def identity(self):
        """The name, or for a closure its position, because an extra closure renumbers the rest."""
        closure = CLOSURE.match(self.header)
        return closure[1] if closure else self.name

    @property
    def constructs(self):
        """Whether this is the constructor of a variant or a tuple struct, which the compiler makes."""
        places = re.findall(
            r"// (?:return place in )?scope \d+ at (.*)$", self.text, re.MULTILINE
        )
        return len(places) == 3 and len(set(places)) == 1 and " = " in self.text


class Printed:
    """The bodies that one build prints, by name, and what their text refers to."""

    def __init__(self, text):
        self.bodies, self.allocations, self.contents = defaultdict(list), {}, {}
        # The fields of a type that some build does not have.
        self.extra_fields = {}
        # Whether a function only reads, by its name.
        self.readers = {}
        for chunk in text.split("\n}\n"):
            for_const_evaluation = False
            i = 0
            while i < len(chunk):
                end = chunk.find("\n", i)
                end = len(chunk) if end < 0 else end
                line = chunk[i:end]
                if line.startswith("// MIR FOR CTFE"):
                    for_const_evaluation = True
                elif allocation := re.match(r"alloc(\d+) (\(.*)", line):
                    self.allocations[allocation[1]] = allocation[2]
                    if allocation[2].endswith("{"):
                        self.allocations[allocation[1]] += chunk[end:]
                        break
                elif line.endswith(" {") and not line.startswith(" "):
                    # A `const fn` is printed twice. The second one is for the compiler's own evaluation.
                    if not for_const_evaluation:
                        self._add(line, chunk[i:])
                    break
                elif " = const " in line and line.endswith(";"):
                    self._add(line, line)
                i = end + 1

    def _add(self, header, text):
        if header.startswith("fn "):
            name = header[3 : header.index("(")]
        else:
            found = CONSTANT.match(header)
            name = found[1] if found else header
        self.bodies[name].append(Body(name, header, text))

    def allocation(self, number, outer=()):
        """Return what the memory that a number names holds, with the memory to which it points."""
        if number in outer or number not in self.allocations:
            return "alloc"
        if number not in self.contents:
            self.contents[number] = ALLOCATION.sub(
                lambda found: self.allocation(found[1], (*outer, number)),
                self.allocations[number].replace("─", ""),
            )
        return self.contents[number]

    def fields(self):
        """Return the names of the fields of each type of which the build makes a value."""
        found = defaultdict(set)
        for bodies in self.bodies.values():
            for body in bodies:
                if " { " in body.text or "{closure@" in body.text:
                    for line in body.text.split("\n"):
                        code = line[: line.rfind("// scope ")].rstrip(" ;")
                        if made := AGGREGATE.search(code):
                            found[without_types(made[1])] |= {
                                name for name, _ in fields_of(made[2])
                            }
                        elif made := EMPTY_CLOSURE.search(code):
                            found[made[1]] |= set()
        return found

    def only_reads(self, call):
        """Say whether a call is of a function of the crate that changes nothing but its own variables."""
        name = without_types(call.partition("(")[0])
        if name not in self.readers:
            # A function that calls itself does not count.
            self.readers[name] = False
            bodies = self.bodies.get(name, ())
            if len(bodies) == 1:
                graph = Graph(bodies[0], self, CALLS)
                none = Common(graph, [], [])
                self.readers[name] = not any(
                    none.changed_by(node, CALLS) for node in graph.nodes
                )
        return self.readers[name]


def without_types(path):
    """Return a path up to its first list of types."""
    return path.partition("::<")[0]


def fields_of(text):
    """Return the name and the value of each field in the text between the braces of a value."""
    depth, start, parts = 0, 0, []
    for i, sign in enumerate(text):
        if sign in "([{":
            depth += 1
        elif sign in ")]}":
            depth -= 1
        elif sign == "," and not depth and re.match(r", \w+: ", text[i:]):
            parts.append(text[start:i])
            start = i + 2
    parts.append(text[start:])
    return [tuple(part.partition(": ")[::2]) for part in parts]


class Node:
    """A statement, or the end of a block."""

    __slots__ = ("dead", "ends_block", "key", "next", "reads", "span", "text", "writes")

    def __init__(self, text, span=None, ends_block=True, following=()):
        self.text, self.span, self.ends_block = text, span, ends_block
        # Whether it assigns a value that nothing reads.
        self.dead = False
        # The label and the block of each successor, and after `Graph` has linked them the node.
        self.next = list(following)
        self.key = None
        # The place to which it assigns, or None.
        self.writes, value = split_assignment(text)
        self.reads = [int(n) for n in LOCAL.findall(value)]
        if self.writes and self.written is None:
            self.reads += [int(n) for n in LOCAL.findall(self.writes)]

    @property
    def written(self):
        """The local that the node writes as a whole, or None."""
        if self.writes and WHOLE_LOCAL.fullmatch(self.writes):
            return int(self.writes[1:])
        return None

    @property
    def calls(self):
        """Whether the node is a call. An assignment that ends a block is one."""
        return self.ends_block and self.writes is not None


def split_assignment(text):
    """Return the place that a statement assigns to, or None, and the rest."""
    depth = 0
    for i, sign in enumerate(text):
        if sign in "([":
            depth += 1
        elif sign in ")]":
            depth -= 1
        elif sign == " " and not depth:
            if text.startswith(" = ", i):
                return text[:i], text[i + 3 :]
            return None, text
    return None, text


class Graph:
    """The statements of a body and what follows each of them, after the noise rules up to a step."""

    def __init__(self, body, printed, step):
        self.body, self.printed = body, printed
        self.types, self.place = {}, None
        self.variables = {int(n): name for name, n in VARIABLE.findall(body.text)}
        self.arguments = set()
        # What a local is called in every build: its variable, or its type and position.
        self.names = {}
        self.blocks, cleanup = self._read(body.text)
        if step >= NO_UNWINDING:
            # An `async` function has a state for each way in which it ended, and one of them is a panic.
            cleanup |= {
                n
                for n, nodes in self.blocks.items()
                if "resumed after panicking" in nodes[0].text
            }
            for nodes in self.blocks.values():
                nodes[-1].next = [
                    (label, block)
                    for label, block in nodes[-1].next
                    if label != "unwind" and block not in cleanup
                ]
        if step >= FOLDED:
            self._fold()
        live = self._reachable(step)
        if step >= NO_UNWINDING:
            self._mark_dead_values(live)
        while step >= FOLDED and self._drop_idle_branches(live):
            self._mark_dead_values(live)
        self.nodes = self._link(live)

    def _read(self, text):
        header, *lines = text.split("\n")
        if not header.endswith(" {"):
            # A constant whose value is printed on its own line.
            value = header.partition(" = ")[2].rstrip(";")
            return {0: [Node(f"_0 = {value}", ends_block=False), Node("return")]}, set()
        blocks, cleanup, nodes = {}, set(), None
        for line in lines:
            if nodes is None and (declared := DECLARED.match(line)):
                number, kind = int(declared[1]), declared[2]
                self.types[number] = kind
                if number == 0:
                    self.place = span_of(declared[3])
                self.names[number] = f"‹{kind} at {EXPANSION.sub('', declared[3])}›"
            elif block := BLOCK.match(line):
                nodes = blocks[int(block[1])] = []
                if block[2]:
                    cleanup.add(int(block[1]))
            elif (
                nodes is not None
                and line.startswith("        ")
                and line[8:9] not in (" ", "/", "")
            ):
                nodes.append(self._node(line))
        self.names |= {
            number: f"‹{name}›" for number, name in self.variables.items()
        } | {0: "‹return›"}
        if header.startswith("fn "):
            for number, kind in re.findall(
                r"[(,] ?_(\d+): (.*?)(?=, _\d+: |\) -> )", header
            ):
                self.arguments.add(int(number))
                self.types[int(number)], self.names[int(number)] = (
                    kind,
                    f"‹argument {number}›",
                )
        return blocks, cleanup

    def _node(self, line):
        cut = line.rfind("// scope ")
        code = (line[8:cut] if cut >= 0 else line[8:]).rstrip().rstrip(";")
        span = span_of(line[line.index(" at ", cut) + 4 :]) if cut >= 0 else None
        following, ends = [], True
        if found := TARGETS.search(code):
            for target in found[1].split(", "):
                label, _, block = target.partition(": ")
                if block.startswith("bb"):
                    following.append((label, int(block[2:])))
        elif found := TARGET.search(code):
            following.append(("", int(found[1])))
        elif not (found := NO_TARGET.search(code)):
            ends = False
        if found:
            code = code[: found.start()]
        return Node(self._with_common_fields(code), span, ends, following)

    def _with_common_fields(self, code):
        """Leave out the fields that some build does not have, such as one for checks in debug builds."""
        if (
            not self.printed.extra_fields
            or " { " not in code
            or not (made := AGGREGATE.search(code))
        ):
            return code
        extra = self.printed.extra_fields.get(without_types(made[1]))
        if not extra:
            return code
        kept = [
            f"{name}: {value}"
            for name, value in fields_of(made[2])
            if name not in extra
        ]
        if not kept and made[1].startswith("{closure@"):
            return code[: made.end(1)]
        return f"{code[: made.start(2)]}{', '.join(kept)} }}"

    def _values(self):
        """Return the locals that hold one constant truth value wherever they are read."""
        assigned, changed = defaultdict(list), set()
        for nodes in self.blocks.values():
            for node in nodes:
                if node.written is not None:
                    assigned[node.written].append(node)
                elif node.writes:
                    changed.add(int(LOCAL.search(node.writes)[1]))
                changed.update(int(n) for _, n in BORROWED.findall(node.text))
        known = {}
        while True:
            before = len(known)
            for local, nodes in assigned.items():
                if local not in known and local not in changed and len(nodes) == 1:
                    value = value_of(nodes[0].text.partition(" = ")[2], known)
                    if value is not None and not nodes[0].ends_block:
                        known[local] = value
            if len(known) == before:
                return known

    def _fold(self):
        known, modes = self._values(), set()
        for nodes in self.blocks.values():
            last = nodes[-1]
            if last.text.endswith("::kani_contract_mode()"):
                # A contract keeps the body of its function in the branch that Kani takes outside its own checks.
                modes.add(f"switchInt(copy _{last.written})")
                nodes[-1] = Node("goto", last.span, True, last.next)
        for nodes in self.blocks.values():
            last = nodes[-1]
            if last.text in modes:
                nodes[-1] = Node(
                    "goto", last.span, True, [("", dict(last.next)["otherwise"])]
                )
            elif last.text.startswith("switchInt("):
                value = value_of(last.text[len("switchInt(") : -1], known)
                if value is not None:
                    targets = dict(last.next)
                    taken = targets.get(str(int(value)), targets.get("otherwise"))
                    nodes[-1] = Node("goto", last.span, True, [("", taken)])

    def _reachable(self, step):
        """Return the statements of each block that can run, without those that do nothing."""

        def idle(node):
            nothing = step >= FOLDED and node.text.endswith(" = const ()")
            return node.text == "goto" or nothing or STORAGE.match(node.text)

        seen, pending = set(), [0]
        while pending:
            block = pending.pop()
            if block not in seen:
                seen.add(block)
                pending += [each for _, each in self.blocks[block][-1].next]
        return {
            block: [node for node in self.blocks[block] if not idle(node)]
            for block in seen
        }

    def _drop_idle_branches(self, live):
        """Leave out branches that all go to the same place, and say whether there was one."""

        def entry(block):
            seen = set()
            while (
                block not in seen
                and self.blocks[block][-1].next
                and all(node.dead for node in live[block])
            ):
                seen.add(block)
                block = self.blocks[block][-1].next[0][1]
            return block

        dropped = False
        for block, nodes in live.items():
            last = self.blocks[block][-1]
            if last.text.startswith("switchInt("):
                targets = {entry(after) for _, after in last.next}
                if len(targets) == 1:
                    self.blocks[block][-1] = Node(
                        "goto", last.span, True, [("", *targets)]
                    )
                    nodes.pop()
                    dropped = True
        return dropped

    def _drop_flags(self, live):
        """Return the locals in which the compiler keeps whether a value still needs its destructor."""
        kinds = defaultdict(set)
        for nodes in live.values():
            for node in nodes:
                if node.written is not None:
                    constant = node.text.endswith((" = const true", " = const false"))
                    kinds[node.written].add("set" if constant else "other")
                for n in node.reads:
                    kinds[n].add(
                        "read" if node.text == f"switchInt(copy _{n})" else "other"
                    )
        return {
            n
            for n, kind in kinds.items()
            if kind == {"set", "read"} and n not in self.variables
        }

    def _mark_dead_values(self, live):
        """Mark assignments to locals that nothing reads, and leave out those that only say what to destroy."""
        flags = self._drop_flags(live)
        for block, nodes in live.items():
            live[block] = [node for node in nodes if node.written not in flags]
        nodes = [
            node
            for nodes in live.values()
            for node in nodes
            if node.written and not node.ends_block
        ]
        reads = Counter(
            n
            for nodes in live.values()
            for node in nodes
            if not node.dead
            for n in set(node.reads)
        )
        again = True
        while again:
            again = False
            for node in nodes:
                if not node.dead and not reads[node.written]:
                    node.dead = again = True
                    reads.subtract(set(node.reads))

    def _link(self, live):
        """Replace the blocks by links between nodes, and return the nodes in the order of a walk from the start."""
        first = {}

        def entry(block):
            path = []
            while block not in first:
                if block in path:
                    first[block] = Node("loop {}")
                    break
                path.append(block)
                if live[block]:
                    first[block] = live[block][0]
                    break
                following = self.blocks[block][-1].next
                if not following:
                    first[block] = Node("stop")
                    break
                block = following[0][1]
            for each in path:
                first[each] = first[block]
            return first[block]

        for block in live:
            entry(block)
        for block, nodes in live.items():
            following = [
                (label, entry(each)) for label, each in self.blocks[block][-1].next
            ]
            for node, after in pairwise(nodes):
                node.next = [("", after)]
            if nodes:
                nodes[-1].next = following
        ordered, seen, pending = [], set(), [entry(0)]
        while pending:
            node = pending.pop()
            if id(node) not in seen:
                seen.add(id(node))
                ordered.append(node)
                pending += [after for _, after in reversed(node.next)]
        for node in ordered:
            node.key = self._key(node)
        return ordered

    def _key(self, node):
        """Return what a statement is in every build: its position, and its text without the build's own numbers."""
        if node.text == "return":
            # A contract of Kani's moves it to the attribute.
            return None, node.text
        text = PROMOTED.sub(self._promoted, node.text)
        text = ALLOCATION.sub(lambda found: self.printed.allocation(found[1]), text)
        text = LOCAL.sub(
            lambda found: self.names.get(int(found[1]), found[0]), FIELD.sub("", text)
        )
        return node.span, LIBRARY.sub("std::", text)

    def _promoted(self, found):
        """Name a promoted constant by its value, as an extra one renumbers those after it."""
        bodies = self.printed.bodies.get(f"{self.body.name}::promoted[{found[1]}]")
        if not bodies:
            return found[0]
        return f"promoted {[node.key[1] for node in Graph(bodies[0], self.printed, FOLDED).nodes]}"

    @cached_property
    def extent(self):
        """The file and the lines of the function, from its signature to the brace that closes it."""
        if self.place is None:
            return None
        ends = [node.span for node in self.nodes if node.text == "return" and node.span]
        ends = [span.line for span in ends if span.file == self.place.file]
        return self.place.file, range(
            self.place.line, max([self.place.line, *ends]) + 1
        )


def value_of(code, known):
    """Return the truth value of an operand or a negation, or None when it is not constant."""
    if code in ("const true", "const false"):
        return code == "const true"
    if found := re.fullmatch(r"(?:no_retag )?(?:copy|move) _(\d+)", code):
        return known.get(int(found[1]))
    if found := re.fullmatch(r"Not\((.*)\)", code):
        value = value_of(found[1], known)
        return None if value is None else not value
    return None


class Common:
    """The code that Kani's build of a function has in common with one that ships."""

    def __init__(self, graph, used, paired):
        # Used holds the nodes whose value both builds use, and paired also those whose value one of them ignores.
        self.graph, self.used = graph, {id(node) for node in used}
        self.reads = {
            n for node in used if not node.text.startswith("drop(") for n in node.reads
        }
        self.given = graph.arguments | {node.written for node in paired}

    def reads_after(self, local, node):
        """Say whether common code can read a local after a node, or whether it is the result."""
        if not self.used or local and local not in self.reads:
            return False
        seen, pending = set(), [node]
        while local and pending:
            for _, after in pending.pop().next:
                if id(after) not in seen:
                    seen.add(id(after))
                    pending.append(after)
                    if (
                        id(after) in self.used
                        and local in after.reads
                        and not after.text.startswith("drop(")
                    ):
                        return True
        return not local

    def changed_by(self, node, step):
        """Return why a node that only debug builds have can do more than stop the program, or None."""
        text, types = node.text, self.graph.types
        if node.writes:
            base = LOCAL.search(node.writes)
            if (
                base is None
                or "(*" in node.writes
                or self.reads_after(int(base[1]), node)
            ):
                return f"writes {node.writes}"
        elif text.startswith("drop("):
            if int(LOCAL.search(text)[1]) in self.given:
                return f"does {text}"
        elif not re.match(
            r"(?:switchInt|assert)\(|return$|unreachable$|loop|stop", text
        ):
            return f"does {text[:40]}"
        for behind, local in BORROWED.findall(text):
            if (
                int(local) in self.given
                if behind
                else self.reads_after(int(local), node)
            ):
                return f"borrows {text.partition(' = ')[2]}"
        for local in map(int, MOVED.findall(text)):
            if local in self.given and not COPIED.match(types.get(local, "")):
                return f"moves a {types.get(local)}"
        if node.calls and node.next:
            if step < CALLS:
                return "calls a function"
            call = text.partition(" = ")[2]
            for kind in (types.get(n, "") for n in node.reads):
                if (
                    SHARED_CHANGE.search(kind)
                    and not ONLY_READS.match(call)
                    and not self.graph.printed.only_reads(call)
                ):
                    return f"passes a {kind}"
        return None


class Difference(NamedTuple):
    """Code of one build that the other build of a function does not have."""

    kani: tuple
    shipped: tuple
    why: str
    # The nodes that make the difference, where the others only lead to them.
    causes: tuple = ()


def matched(ours, theirs):
    """Pair the nodes of two builds that have the same source position and text."""
    numbers = {}
    a, b = (
        [numbers.setdefault(node.key, len(numbers)) for node in nodes]
        for nodes in (ours, theirs)
    )
    start = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    end = 0
    while end < min(len(a), len(b)) - start and a[-1 - end] == b[-1 - end]:
        end += 1
    pairs = [(i, i) for i in range(start)]
    pairs += [(len(a) - 1 - i, len(b) - 1 - i) for i in range(end)]
    middle = SequenceMatcher(
        None, a[start : len(a) - end], b[start : len(b) - end], autojunk=False
    )
    for one, other, size in middle.get_matching_blocks():
        pairs += [(start + one + i, start + other + i) for i in range(size)]
    # Code can also move, because a block that two others enter is printed after both.
    left = defaultdict(list)
    for j in sorted(set(range(len(b))) - {j for _, j in pairs}, reverse=True):
        left[b[j]].append(j)
    for i in sorted(set(range(len(a))) - {i for i, _ in pairs}):
        if left[a[i]]:
            pairs.append((i, left[a[i]].pop()))
    # The arm that no value takes says nothing about where a path goes on.
    return [(i, j) for i, j in pairs if ours[i].text != "unreachable"]


def onward(node, between):
    """Return for each label of a node the common nodes that follow, and the nodes on the way that count.

    Between holds the nodes that a path goes through, each with whether it counts as code of this build alone.
    """
    found = {}
    for label, after in node.next:
        reached, own, seen, pending = set(), {}, set(), [after]
        while pending:
            each = pending.pop()
            if id(each) in seen:
                continue
            seen.add(id(each))
            if id(each) in between:
                if between[id(each)]:
                    own[id(each)] = each
                pending += [following for _, following in each.next]
            else:
                reached.add(id(each))
        found[label] = reached, own
    return found


def differences(ours, theirs, step, only_checks):
    """Return where Kani's build of a function differs from one that ships.

    With only_checks, Kani's build may have code that can only stop the program, because a failed check says so.
    """
    only_checks = only_checks and step >= CHECKS
    pairs = [
        (ours.nodes[i], theirs.nodes[j]) for i, j in matched(ours.nodes, theirs.nodes)
    ]
    # A value that nothing reads in one of the builds says nothing about the other.
    used = [(one, other) for one, other in pairs if not one.dead and not other.dead]
    between = []
    for side, graph in enumerate((ours, theirs)):
        paired, both = (
            {id(pair[side]) for pair in pairs},
            {id(pair[side]) for pair in used},
        )
        between.append(
            {
                id(node): not (
                    id(node) in paired or node.dead or node.text == "unreachable"
                )
                for node in graph.nodes
                if id(node) not in both
            }
        )
    to_kani = {id(other): id(one) for one, other in used}
    common = Common(ours, [one for one, _ in used], [one for one, _ in pairs])
    start = [
        Node("start", following=[("", node) for node in graph.nodes[:1]])
        for graph in (ours, theirs)
    ]
    paths = []
    for one, other in [start, *used]:
        ours_next, theirs_next = onward(one, between[0]), onward(other, between[1])
        for label in {**ours_next, **theirs_next}:
            (reached, own), (reached_shipped, own_shipped) = (
                each.get(label, each.get("otherwise", (set(), {})))
                for each in (ours_next, theirs_next)
            )
            ends = {to_kani[each] for each in reached_shipped}
            if only_checks and not reached:
                # Kani's build always stops here.
                ends, own_shipped = set(), {}
            why, causes = None, ()
            if reached != ends or own_shipped:
                why = (
                    "both builds have code"
                    if own and own_shipped
                    else "goes on elsewhere"
                )
                causes = [
                    node
                    for node in own.values()
                    if any(id(after) in reached - ends for _, after in node.next)
                ]
                causes += own_shipped.values()
            elif only_checks:
                found = [
                    (each, node)
                    for node in own.values()
                    if (each := common.changed_by(node, step))
                ]
                if found:
                    why, causes = found[0][0], [node for _, node in found]
            elif own:
                why, causes = "code", own.values()
            if why:
                paths.append((one, other, own, own_shipped, why, causes))
    return joined(paths)


def joined(paths):
    """Make one difference of the paths that start at the same node or that share code of one build."""
    parent = {}

    def root(x):
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x

    for one, _, own, own_shipped, *_ in paths:
        for each in (*own, *own_shipped):
            parent[root(each)] = root(id(one))
    gathered = defaultdict(list)
    for path in paths:
        gathered[root(id(path[0]))].append(path)
    found = []
    for group in gathered.values():
        kani, shipped, causes = {}, {}, []
        for _, _, own, own_shipped, _, each in group:
            kani |= own
            shipped |= own_shipped
            causes += each
        one, other, *_, why, _ = group[0]
        if not kani and not shipped:
            found.append(Difference((one,), (other,), why, (one,)))
        else:
            found.append(
                Difference(
                    tuple(kani.values()), tuple(shipped.values()), why, tuple(causes)
                )
            )
    return found
