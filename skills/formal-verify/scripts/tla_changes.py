# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Find the places of a TLA+ model where one small change can give a different model."""

from __future__ import annotations

import re
from dataclasses import dataclass
from textwrap import shorten
from typing import NamedTuple

from surface import STRING
from tla_source import DEFINITION, IDENTIFIER, SYMBOLIC_INFIX, read_module
from tlc_matrix import RESERVED_WORDS

JUNCTIONS = ("/\\", "\\/")
# The words that give a variable its next value.
PRIMING = {"'", "UNCHANGED"}
FAIRNESS = ("WF_", "SF_")
TEMPORAL = {"[]", "<>", *FAIRNESS}
BRACKETS = {")": "(", "]": "[", "]_": "[", "}": "{", ">>": "<<", ">>_": "<<"}
QUANTIFIERS = {
    "\\E",
    "\\A",
    "\\EE",
    "\\AA",
    "\\exists",
    "\\forall",
    "CHOOSE",
    "LAMBDA",
}
# The expressions whose end the text marks. Any other one reaches as far as the expression around it.
MARKED = {*BRACKETS.values(), *QUANTIFIERS, "IF", "THEN", "LET", "CASE"}
# The operators that bind looser than /\ and \/, each with its precedence. What follows one is an expression of its own.
LOOSER = {"=>": 1, "<=>": 2, "\\equiv": 2, "~>": 2, "-+->": 2}
SEPARATORS = {",", "->", "|->", "<-"}
# Each bound moved by one.
BOUNDS = {
    "<": "=<",
    "=<": "<",
    "<=": "<",
    "\\leq": "<",
    ">": ">=",
    ">=": ">",
    "\\geq": ">",
}
# The words that an expression follows, so a /\ after one starts a list.
PREFIXES = {
    *QUANTIFIERS,
    "IF",
    "THEN",
    "ELSE",
    "LET",
    "IN",
    "CASE",
    "DOMAIN",
    "SUBSET",
    "UNION",
    "ENABLED",
    "UNCHANGED",
    *FAIRNESS,
}
POSTFIXES = {"'", "@", "^+", "^*", "^#", ")", "]", "}", ">>"}
SYMBOLS = {
    *SYMBOLIC_INFIX,
    *JUNCTIONS,
    *LOOSER,
    *SEPARATORS,
    *POSTFIXES,
    *BRACKETS,
    *BRACKETS.values(),
    "==",
    "/=",
    "[]",
    "<>",
    "::",
}
TOKEN = re.compile(
    "|".join(
        [
            STRING.pattern,
            r"\\[A-Za-z]+",
            "[WS]F_",
            r"\w+",
            # The longest first, so that <=> is not read as <= and >.
            *map(re.escape, sorted(SYMBOLS, key=len, reverse=True)),
            r"\S",
        ]
    ),
    re.DOTALL,
)


class _Token(NamedTuple):
    text: str
    start: int
    end: int
    column: int


class _Part(NamedTuple):
    """A part of a definition that a change can replace, with its first and last token.

    The role is /\\ or \\/ for an operand of that operator, written as a bullet or not, IF for a condition, => for
    what a => or ~> implies, premise for an operand of /\\ in what implies it, or bound. operator is the /\\ or \\/
    that goes when the operand goes.
    """

    role: str
    first: int
    last: int
    operator: int | None = None


@dataclass
class _Reading:
    """An expression that has not ended yet.

    kind is the token that opened it, or "" for one that ends with the expression around it. alone says whether an
    item is the only one of its list. first is the first token of the operand being read, and operator the /\\ or
    \\/ before that operand. path says, inside an EXCEPT, whether the ![x] = before a value is being read.
    """

    kind: str
    start: int
    column: int = 0
    alone: bool = True
    first: int = 0
    operator: str = ""
    path: bool | None = None

    def __post_init__(self):
        self.first = self.start


@dataclass(frozen=True)
class Change:
    """One edit of a model, which puts new in place of the text from start to end.

    line and definition say where the part stands that the edit changes, and what says how.
    """

    line: int
    definition: str
    what: str
    start: int
    end: int
    new: str

    def apply(self, text):
        return text[: self.start] + self.new + text[self.end :]


def _blank(text):
    return re.sub(r"\S", " ", text)


def _tokens(code, start, end):
    """Return the tokens of a definition with the columns that TLA+ gives them, a tab reaching the next eighth one."""
    found = []
    for match in TOKEN.finditer(code, start, end):
        line = code.rfind("\n", 0, match.start()) + 1
        column = len(code[line : match.start()].expandtabs(8))
        found.append(_Token(match[0], match.start(), match.end(), column))
    return found


def _names(words):
    return set(filter(IDENTIFIER.fullmatch, words)) - RESERVED_WORDS - {"TRUE", "FALSE"}


def _spaced(words):
    return f" {' '.join(words)} "


def _group_end(words, at):
    """Return the place after a word, or after the brackets that it opens."""
    depth = 0
    for end, word in enumerate(words[at:], at + 1):
        depth += (word in BRACKETS.values()) - (word in BRACKETS)
        if depth <= 0:
            return end
    return len(words)


def _call_end(words, at):
    """Return the place after the operator at a word and after its arguments."""
    return _group_end(words, at + 1) if words[at + 1 : at + 2] == ["("] else at + 1


def _in_fairness(words):
    """Return the places of the words that belong to a WF_ or SF_ formula."""
    places = set()
    for at, word in enumerate(words):
        if word in FAIRNESS:
            subscript = _group_end(words, at + 1)
            places.update(range(at, _group_end(words, subscript)))
    return places


def _after_expression(tokens, at):
    """Whether an expression ends right before a token, so that a /\\ there joins two operands and starts no list."""
    if not at:
        return False
    word = tokens[at - 1].text
    return word in POSTFIXES or (
        word not in PREFIXES and (word[0] in '"_' or word[0].isalnum())
    )


class _Parts:
    """Read the body of a definition and collect the parts of it that a change can replace.

    TLA+ reads a /\\ or \\/ as a bullet where an expression has to start. The bullet's item ends at the first token
    that is not to the right of the bullet, or where the expression around the list ends.
    """

    def __init__(self, tokens):
        self.tokens = tokens
        self.found = []
        self.open = [_Reading("", 0)]
        for at in range(len(tokens)):
            self._read(at)
        while self.open:
            self._close(len(tokens) - 1)

    def _note(self, role, first, last, operator=None):
        # An operand that is itself a list of the same operator adds nothing to the items of that list.
        if self.tokens[first].text != role:
            self.found.append(_Part(role, first, last, operator))

    def _operand(self, last, following):
        """End the operand of the innermost expression at last, and start the next one at following."""
        inner = self.open[-1]
        if inner.operator:
            self._note(inner.operator, inner.first, last, inner.first - 1)
        inner.operator, inner.first = "", following

    def _close(self, last):
        inner = self.open[-1]
        # Nor does an item that is a chain of the same operator to the operands of that chain.
        chain = inner.operator == inner.kind
        self._operand(last, last)
        # Without its only item there is no list.
        if (
            inner.kind in JUNCTIONS
            and not chain
            and (inner.kind, inner.alone) != ("\\/", True)
        ):
            self._note(inner.kind, inner.start, last, inner.start - 1)
        elif inner.kind in ("=>", "~>"):
            self._note("=>", inner.start, last)
        self.open.pop()

    def _take_as_premise(self, start):
        for at, part in enumerate(self.found):
            if part.role == "/\\" and part.first >= start:
                self.found[at] = part._replace(role="premise")

    def _back_to(self, kinds, last):
        """End every expression inside the innermost one of these kinds, and return that one."""
        while len(self.open) > 1 and self.open[-1].kind not in kinds:
            self._close(last)
        return self.open[-1]

    def _listed(self, at):
        """End the items that the token's column ends, and say whether the token is the next bullet of a list."""
        token = self.tokens[at]
        while True:
            lists = [inner for inner in self.open if inner.kind in JUNCTIONS]
            if not lists or token.column > lists[-1].column:
                return False
            innermost = lists[-1]
            while self.open[-1] is not innermost:
                self._close(at - 1)
            following = (token.text, token.column) == (innermost.kind, innermost.column)
            innermost.alone &= not following
            self._close(at - 1)
            if following:
                self.open.append(
                    _Reading(token.text, at + 1, token.column, alone=False)
                )
                return True

    def _read(self, at):
        if self._listed(at):
            return
        token, last = self.tokens[at], at - 1
        word = token.text
        after_expression = _after_expression(self.tokens, at)
        inner = self.open[-1]
        if word in JUNCTIONS and not after_expression:
            self.open.append(_Reading(word, at + 1, token.column))
        elif word in JUNCTIONS:
            self._note(word, inner.first, last, at)
            inner.operator, inner.first = word, at + 1
        elif word in LOOSER:
            while LOOSER.get(self.open[-1].kind, 0) >= LOOSER[word]:
                self._close(last)
            self._operand(last, at + 1)
            if word in ("=>", "~>"):
                self._take_as_premise(self.open[-1].start)
            self.open.append(_Reading(word, at + 1))
        elif word in BRACKETS:
            self._back_to({BRACKETS[word]}, last)
            self._close(last)
        elif word == "THEN":
            condition = self._back_to({"IF"}, last)
            self._note("IF", condition.start, last)
            self._close(last)
            self.open.append(_Reading(word, at + 1))
        elif word in ("ELSE", "IN"):
            self._back_to({"THEN" if word == "ELSE" else "LET"}, last)
            self._close(last)
            self.open.append(_Reading("", at + 1))
        elif word in MARKED:
            self.open.append(_Reading(word, at + 1))
        elif word == ":" and self._back_to(MARKED, last).kind in QUANTIFIERS:
            self._close(last)
            self.open.append(_Reading("", at + 1))
        elif word == ":" or word in SEPARATORS or word == "EXCEPT":
            inner = self._back_to(MARKED, last)
            self._operand(last, at + 1)
            if word == "EXCEPT" or inner.path is not None:
                inner.path = True
        elif word == "=" and inner.path:
            self._operand(last, at + 1)
            inner.path = False
        elif word == "[]" and after_expression:
            self._back_to({"CASE"}, last)
            self._operand(last, at + 1)
        elif word == "==":
            header = self._header(last)
            self._back_to({"LET"}, header - 1)
            self._operand(header - 1, at + 1)
        elif word in BOUNDS:
            self._note("bound", at, at)

    def _header(self, last):
        """Return the first token of the LET definition whose name and parameters end at last."""
        depth = 0
        while depth or self.tokens[last].text in (")", "]"):
            depth += self.tokens[last].text in (")", "]")
            depth -= self.tokens[last].text in ("(", "[")
            last -= 1
        return last


class Model:
    """The definitions of a model's module, and the changes to those that its behaviour or its checks use.

    behaviour holds the definitions that Spec uses, and promises those that the checked names use. A definition can
    be in both, or in neither, such as an operator that only a reach line names.
    """

    def __init__(self, text, checked):
        """Read the module in text; raise ValueError when its definitions cannot be told apart."""
        module = read_module(text)
        self._module = module
        self._before = len(text) - len(module.source)
        self._line = 1 + text.count("\n", 0, self._before)
        self._bodies = {}
        self._variables, self._constants = set(), set()
        for declaration in module.declarations:
            tokens = _tokens(module.code, declaration.start, declaration.end)
            words = [token.text for token in tokens]
            if declaration.name in ("VARIABLE", "VARIABLES"):
                self._variables.update(words[1:])
            elif declaration.name in ("CONSTANT", "CONSTANTS"):
                self._constants.update(words[1:])
            elif declaration.definition and declaration.depth == 1:
                sign = next(at for at, word in enumerate(words) if word in DEFINITION)
                self._bodies[declaration.name] = tokens[sign + 1 :]
        self._words = {
            name: [token.text for token in body] for name, body in self._bodies.items()
        }
        # Where a list starts. The items on later lines have to stand below its first bullet.
        self._lists = {
            token.start
            for body in self._bodies.values()
            for at, token in enumerate(body)
            if token.text in JUNCTIONS and not _after_expression(body, at)
        }
        self.behaviour = self.uses(["Spec"])
        self.promises = self.uses(checked)
        # Leaving out an operand that takes a step leaves variables without a next value, which no engine runs.
        self._steps = {
            name
            for name in self._bodies
            if any(PRIMING & {*self._words[used]} for used in self.uses([name]))
        }
        self._fair = {name: _in_fairness(words) for name, words in self._words.items()}
        # The definitions that Spec uses outside its fairness.
        self._moving = self._reached(["Spec"], self._unfair)
        # Those that only say where a run starts, which Spec names outside its temporal formulas.
        start = self._reached(["Spec"], self._untimed)
        timed = {name: self._words[name][len(self._untimed(name)) :] for name in start}
        later = self.uses(word for words in timed.values() for word in words)
        self._initial = {name for name in start - later if not timed[name]}

    def uses(self, names):
        """Return the definitions among names, and those that they use."""
        return self._reached(names, self._words.get)

    def _reached(self, names, follow):
        reached, pending = set(), [*names]
        while pending:
            name = pending.pop()
            if name in self._bodies and name not in reached:
                reached.add(name)
                pending += follow(name)
        return frozenset(reached)

    def _untimed(self, name):
        """Return the words of a definition before its first temporal formula."""
        words, tokens = self._words[name], self._bodies[name]
        # After an expression, [] separates two cases of a CASE.
        timed = (
            at
            for at, word in enumerate(words)
            if word in TEMPORAL and not _after_expression(tokens, at)
        )
        return words[: next(timed, len(words))]

    def _unfair(self, name, left_out=()):
        """Return the words of a definition outside its WF_ and SF_ formulas and outside the places left_out."""
        return [
            word
            for at, word in enumerate(self._words[name])
            if at not in self._fair[name] and at not in left_out
        ]

    def _fairness(self, name):
        """Return the places of a definition's words that belong to fairness: all when nothing else in Spec uses it."""
        if name in self._moving:
            return self._fair[name]
        return range(len(self._words[name]))

    def changes(self):
        """Return the changes in the order of the text."""
        return [
            change
            for name in self._bodies
            if name in self.behaviour | self.promises
            for change in self._changes_in(name)
        ]

    def _changes_in(self, name):
        tokens, texts = self._bodies[name], self._words[name]
        parts = sorted(_Parts(tokens).found, key=lambda part: part[1:3])
        left_alone = [
            (first, last)
            for role, first, last, _ in [_Part("", 0, len(tokens) - 1), *parts]
            if self._is_setting(texts[first : last + 1])
            or (role == "/\\" and self._gives_type(name, texts[first : last + 1]))
        ]
        for role, first, last, operator in parts:
            if any(low <= first and last <= high for low, high in left_alone):
                continue
            words = texts[first : last + 1]
            place = tokens[first].start, tokens[last].end
            shown = shorten(self._module.code[slice(*place)], 100, placeholder=" ...")
            if role == "\\/":
                # Its operator goes with it. An engine lists a FALSE left in its place as a step that never fires.
                fair = [(*step, "FALSE") for step in self._promised(name, first, last)]
                what = (
                    f"leave out the alternative {shown}"
                    + " and its fairness" * bool(fair)
                )
                start, end = min(first, operator), max(last, operator)
                gone = tokens[start].start, tokens[end].end, ""
                yield self._change(name, what, gone, *fair)
            for what, new in self._replacements(role, name, words):
                yield self._change(name, what.format(shown), (*place, new))

    def _change(self, name, what, *edits):
        """Return the change to the first edit's place that makes all the edits, each a start, an end and a new text."""
        source, new = self._module.source, ""
        line = self._line + source.count("\n", 0, edits[0][0])
        start = end = min(edits)[0]
        for first, last, text in sorted(edits):
            new += source[end:first] + self._in_place(first, last, text)
            end = last
        return Change(line, name, what, self._before + start, self._before + end, new)

    def _in_place(self, first, last, new):
        """Return new with blanks for the rest of the text from first to last, so that what follows keeps its column.

        A longer text moves the rest of its line. When a list starts there, a line break after new keeps the column.
        """
        source = self._module.source
        blank = _blank(source[first:last])
        line_end = (source + "\n").index("\n", last)
        if len(new) > len(blank) and any(last <= at < line_end for at in self._lists):
            line = source[source.rfind("\n", 0, last) + 1 : last]
            return f"{new}\n{_blank(line)}"
        return new + blank[min(len(new), len(blank.partition("\n")[0])) :]

    def _promised(self, name, first, last):
        """Yield where Spec's fairness names a step that no longer happens without the words from first to last in name.

        A model cannot keep a promise about such a step. It would rule out every behaviour that waits for the step, so
        that a property about what comes after it holds.
        """
        words = self._words[name][first : last + 1]
        if first in self._fairness(name) or not self._takes_step(words):
            return

        def left(used):
            return self._unfair(used, range(first, last + 1) if used == name else ())

        reached = self._reached(["Spec"], left)
        if any(_spaced(words) in _spaced(left(used)) for used in reached):
            return
        gone = self._steps & self._moving - reached
        for used in self.behaviour:
            tokens, texts, end = self._bodies[used], self._words[used], 0
            for at in sorted(self._fairness(used)):
                if at < end:
                    continue
                if texts[at] in gone:
                    end = _call_end(texts, at)
                elif texts[at : at + len(words)] == words:
                    end = at + len(words)
                else:
                    continue
                yield tokens[at].start, tokens[end - 1].end

    def _is_setting(self, words):
        """Whether an expression uses constants alone, so that it has one value in all of a run."""
        named = _names(words)
        for used in self.uses(named):
            named |= _names(self._words[used])
        return bool(named) and named <= self._constants | {*self._bodies}

    def _gives_type(self, name, words):
        """Whether an operand only says which values a variable has, in a property or in the initial states."""
        relations = ("\\in", "\\subseteq")
        if name in self._initial:
            relations = ("\\in", "=")
        elif name in self.behaviour:
            return False
        return len(words) > 2 and words[0] in self._variables and words[1] in relations

    def _replacements(self, role, name, words):
        """Yield what each change to a part does, with {} for the part, and the text to put in its place."""
        if role == "premise":
            # Without a condition in its premise a property only promises more.
            role = "/\\" if name in self.behaviour else ""
        if role == "/\\" and name in self.behaviour and self._takes_step(words):
            if words[1:3] in (["'", "="], ["'", "\\in"]) and words[3:] != words[:1]:
                yield f"skip the update of {words[0]}", f"UNCHANGED {words[0]}"
        elif role == "/\\" and words != ["TRUE"]:
            yield "leave out the condition {}", "TRUE"
        elif role == "IF":
            yield "always take THEN, whatever {}", "TRUE"
            yield "always take ELSE, whatever {}", "FALSE"
        elif role == "=>" and words != ["FALSE"]:
            yield "imply FALSE in place of {}", "FALSE"
        elif role == "bound":
            yield f"{words[0]} becomes {BOUNDS[words[0]]}", BOUNDS[words[0]]

    def _takes_step(self, words):
        return not {*FAIRNESS} & set(words) and any(
            word in PRIMING or word in self._steps for word in words
        )
