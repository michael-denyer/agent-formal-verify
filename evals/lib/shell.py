# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read a shell command without running it: its literal paths, the files it writes and the directories it moves to."""

from __future__ import annotations

import functools
import posixpath
import re
import shlex
from typing import NamedTuple

CHECKER_WORD = r"""(?:"[^"\\]*"|'[^']*'|(?:\\[ \t]|[^\s"'\\])+)"""
PWD_WORD = re.compile(r'"(?:\$PWD|\$\{PWD\})(/[^"$\x60\\]*)?"')


def checker_path(word, cwd):
    """Read a single literal shell path or a double-quoted PWD reference without evaluating the command."""
    if match := PWD_WORD.fullmatch(word):
        if cwd and posixpath.isabs(cwd):
            return posixpath.join(cwd, (match[1] or "").lstrip("/"))
        return None
    if not re.fullmatch(CHECKER_WORD, word) or "$" in word or "\x60" in word:
        return None
    if word[0] not in ("'", '"') and any(char in word for char in "~*?[]{}()#!"):
        return None
    return shlex.split(word)[0] or None


# Agents often type one registered command with its directory in a variable, a cd before it or tail after it. Only
# plain words count, so that no quoting or expansion can change which command runs.
PLAIN = r"[A-Za-z0-9_./:=@%+,-]"
TYPED_COMMAND = re.compile(
    rf"(?:(?P<name>[A-Za-z_][A-Za-z_0-9]*)=(?P<value>{PLAIN}+);[ ]+)?"
    rf"(?:cd[ ]+(?P<directory>(?!-){PLAIN}+)[ ]+&&[ ]+)?"
    rf"(?P<command>(?:{PLAIN}|[ ]|\$(?:\{{(?P=name)\}}|(?P=name)(?![A-Za-z_0-9])))+?)"
    r"(?:(?:[ ]+2>&1)?[ ]*\|[ ]*tail[ ]+(?:-n[ ]*|-)(?P<lines>[1-9][0-9]*))?"
)


class Typed(NamedTuple):
    """A command without the variable, cd and tail typed around it, which leave a directory and a limit on its lines."""

    command: str
    directory: str | None = None
    lines: int | None = None


def typed_command(command):
    """Read `NAME=WORD; cd DIR && COMMAND 2>&1 | tail -N`, where every part around COMMAND is optional.

    Any other command comes back whole.
    """
    typed = TYPED_COMMAND.fullmatch(command.strip())
    if typed is None:
        return Typed(command)
    return Typed(
        re.sub(r"\$(?:\w+|\{\w+\})", lambda _: typed["value"], typed["command"]),
        typed["directory"],
        int(typed["lines"]) if typed["lines"] else None,
    )


# The grader reads a shell command without running it. The command writes a file through an output redirection,
# with or without a heredoc, through tee, through sed in place, or by copying or moving onto the file.
SHELL_TOKEN = re.compile(
    r"""
    (?P<space>[ \t]+|\\\n)
  | (?P<comment>\#[^\n]*)
  | (?P<redirect>[0-9]*(?:>>|>\||>&|<<<|<<-|<<|<>|<&|[<>])|&>>?)
  | (?P<operator>&&|\|\||\|&|[;&|()\n])
  | (?P<word>(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|\$\((?:[^()]|\([^()]*\))*\)|`[^`]*`|[^\s;&|()<>'"\\`])+)
""",
    re.VERBOSE | re.DOTALL,
)
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*=")
PREFIXES = {
    "{",
    "!",
    "if",
    "then",
    "else",
    "elif",
    "do",
    "while",
    "until",
    "time",
    "command",
    "builtin",
    "exec",
    "nohup",
    "sudo",
    "env",
}
COMPOUND_OPENERS = {"if", "case", "for", "select", "while", "until", "{"}
COMPOUND_CLOSERS = {"fi", "esac", "done", "}"}
LOOPS = {"for", "select", "while", "until"}
# In bash, coproc NAME followed by a compound command names the coprocess, which runs that command. A word that opens a
# compound command is never the name, so coproc while (( i < 3 )) is a loop.
OPENER = "|".join(map(re.escape, COMPOUND_OPENERS))
COPROC_NAME = re.compile(
    rf"[ \t]+(?!(?:{OPENER})\b)[A-Za-z_][A-Za-z_0-9]*(?=[ \t]+(?:\(|(?:{OPENER})(?:\s|$)))"
)
PIPELINE_ENDS = {
    ";",
    "&",
    "&&",
    "||",
    ")",
}  # operators that end a pipeline, as an unjoined line break does
MAY_SKIP_CD = {
    "|",
    "|&",
    "||",
}  # operators after which a cd may run in a subshell or not at all
SUBSHELL_BEFORE = {
    "|",
    "|&",
    "&",
}  # operators after which the command before them may have run in a subshell


def unquoted(word):
    try:
        return " ".join(shlex.split(word))
    except ValueError:
        return word


def heredoc_end(command, position, heredocs):
    """Return the position after the bodies of the heredocs opened on the line that ends at position."""
    for delimiter, strip_tabs in heredocs:
        while position < len(command):
            end = command.find("\n", position)
            end = len(command) if end < 0 else end
            line, position = command[position:end].removesuffix("\r"), end + 1
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
    return position


def operands(words):
    """Return the words that are not options, and every word after `--`."""
    found, ended = [], False
    for word in words:
        value = unquoted(word)
        if ended or not value.startswith("-") or value == "-":
            found.append(word)
        ended = ended or value == "--"
    return found


def command_words(words):
    """Return the words from the command name on, without leading assignments, keywords and wrappers."""
    while words and (ASSIGNMENT.match(words[0]) or unquoted(words[0]) in PREFIXES):
        words = words[1:]
    return words


class Write(NamedTuple):
    """A file a command may write.

    It holds the word, the directory the word resolves from, the /name that a cp or mv into a directory adds, and
    whether a background job, an & list or a coprocess, writes the file.
    """

    word: str
    cwd: str | None
    suffix: str = ""
    job: bool = False


def command_writes(words, cwd):
    """Return the files a simple command writes as tee, sed in place, cp or mv, and those that may establish an edit.

    A cp or mv destination can be a directory, so the destination with each source's name added counts too. Only the
    plainest forms may establish an edit: tee with known options and literal files, sed in place with one script and
    one file, and cp or mv with two operands and a literal source. The grader still credits only a target it can
    place, and every write can invalidate earlier results.
    """
    name = posixpath.basename(unquoted(words[0])) if words else ""
    if name not in ("tee", "sed", "gsed", "cp", "mv"):
        return [], []
    arguments = words[1:]
    values = [unquoted(word) for word in arguments]
    if name == "tee":
        flags = {"-a", "-i", "--append", "--ignore-interrupts", "--"}
        writes = [Write(word, cwd) for word in operands(arguments)]
        direct = all(
            value in flags
            or (not value.startswith("-") and checker_path(word, cwd) is not None)
            for word, value in zip(arguments, values)
        )
        return writes, writes if direct else []
    if name in ("sed", "gsed"):
        in_place = any(
            value == "--in-place"
            or value.startswith("--in-place=")
            or (re.match(r"-[^-]", value) and "i" in value)
            for value in values
        )
        if not in_place:
            return [], []
        # One script and one file, with either GNU or BSD spelling of an empty backup suffix.
        direct = (
            values[0] in ("-i", "--in-place")
            and (len(values) == 3 or len(values) == 4 and values[1] == "")
            and not values[-2].startswith(("-", "$", "\x60"))
            and not values[-1].startswith("-")
        )
        return [Write(word, cwd) for word in operands(arguments)], [
            Write(arguments[-1], cwd)
        ] if direct else []
    target = None
    for index, value in enumerate(values):
        if value == "--target-directory" and index + 1 < len(arguments):
            target = arguments[index + 1]
        elif value.startswith("--target-directory="):
            target = value.removeprefix("--target-directory=")
        elif flag := re.match(r"-[A-Za-z]*?t(.*)", value):
            target = flag[1] or (
                arguments[index + 1] if index + 1 < len(arguments) else None
            )
    sources = [word for word in operands(arguments) if word != target]
    if target is None:
        if len(sources) < 2:
            return [], []
        target, sources = sources[-1], sources[:-1]
    names = [posixpath.basename(unquoted(word).rstrip("/")) for word in sources]
    writes = [
        Write(target, cwd),
        *(Write(target, cwd, "/" + name) for name in names if name),
    ]
    direct = (
        len(arguments) == 2
        and not values[0].startswith("-")
        and checker_path(arguments[0], cwd) is not None
    )
    return writes, writes[:1] if direct else []


def writes_target(redirect, word):
    """Whether a redirection writes its word: any > form except a duplication such as 2>&1 or a close such as >&-."""
    return ">" in redirect and not (
        redirect.endswith(">&") and re.fullmatch(r"[0-9]*-?", word)
    )


@functools.lru_cache(maxsize=256)
def direct_writes(command, cwd):
    """Return the writes that may establish an edit: those of one foreground simple command.

    The command may end in ; or a line break and carry heredocs. The target of a redirection that writes_target accepts
    counts, except <>, which opens the file without truncating it. An unterminated quote, any other operator, a
    compound command, a function definition, a coprocess, a wrapper or a leading assignment counts for nothing here,
    though read_shell still reads its possible writes. The grader credits only a target it can place.
    """
    words, found, heredocs, redirect, position = [], [], [], None, 0
    while position < len(command):
        token = SHELL_TOKEN.match(command, position)
        if token is None:  # an unterminated quote
            return ()
        position, kind, text = token.end(), token.lastgroup, token[0]
        if kind in ("space", "comment"):
            continue
        if kind == "redirect":
            redirect = text
        elif kind == "word" and redirect is None:
            words.append(text)
        elif kind == "word" and redirect is not None:
            operator = redirect.lstrip("0123456789")
            if operator in ("<<", "<<-"):
                heredocs.append((re.sub(r"[\"'\\]", "", text), redirect.endswith("-")))
            elif writes_target(redirect, text) and operator != "<>":
                found.append(Write(text, cwd))
            redirect = None
        else:
            if text == "\n" and heredocs:
                position = heredoc_end(command, position, heredocs)
            if text not in (";", "\n") or command[position:].strip():
                return ()
            break
    if command_words(words) != words or (
        words and unquoted(words[0]) in COMPOUND_OPENERS | {"[[", "function", "coproc"}
    ):
        return ()
    _, direct = command_writes(words, cwd)
    return tuple(dict.fromkeys([*found, *direct]))


def changed_directory(words, cwd):
    """Return the directory after a simple command: a literal cd's target, None after any other cd, pushd, popd or eval.

    env, nohup and sudo run the external cd, which leaves the shell where it was. zsh's command runs it too, and exec
    replaces the shell with it.
    """
    named = command_words(words)
    name = unquoted(named[0]) if named else None
    prefixes = {unquoted(word) for word in words[: len(words) - len(named)]}
    if name == "cd" and prefixes & {"env", "nohup", "sudo"}:
        return cwd
    if name in ("pushd", "popd", "eval") or (
        name == "cd" and prefixes & {"!", "command", "exec"}
    ):
        return None
    if name != "cd":
        return cwd
    arguments = [word for word in named[1:] if unquoted(word) not in ("-L", "-P")]
    path = checker_path(arguments[0], cwd) if len(arguments) == 1 else None
    if path is None or path.startswith("-") or not (posixpath.isabs(path) or cwd):
        return None
    return posixpath.normpath(posixpath.join(cwd or "", path))


def may_exit_zero(words, previous):
    """Whether a simple command is an exit or return that may end the shell with status 0."""
    named = [unquoted(word) for word in command_words(words)]
    if not named or named[0] not in ("exit", "return"):
        return False
    if len(named) == 1:
        return (
            previous != "||"
        )  # a bare exit after || passes on the failed command's status
    return not (re.fullmatch(r"[0-9]+", named[1]) and int(named[1]) % 256)


def simple_command(words, cwd, bodies, active):
    """Return the writes of a simple command run in cwd, with those of the function it calls, and the directory it leaves.

    A call reads each body the command gives the function again, from cwd and with the functions defined when it runs,
    as a shell resolves them, and takes the writes of every one, because a definition the grader reads may not have run.
    For the same reason the directory is None after it when any of those bodies changes the directory at any point, even
    back to cwd, as a command that fails after one cd can skip the next, and when the command would change it without a
    function, as cd does. active holds the bodies being read: a call reads none of them again, adds no writes for them
    and leaves the directory unknown.
    """
    named = command_words(words)
    called = unquoted(named[0]) if named else None
    writes, _ = command_writes(named, cwd)
    if called not in bodies:
        return writes, changed_directory(words, cwd)
    functions = frozenset(bodies.items())
    reads = [
        body_read(body, cwd, active & reach(body, functions), functions)
        for body in bodies[called]
        if body not in active
    ]
    moves = (
        len(reads) < len(bodies[called])
        or changed_directory(words, cwd) != cwd
        or any(read.moves for read in reads)
    )
    return writes + [
        write for read in reads for write in read.writes
    ], None if moves else cwd


@functools.lru_cache(maxsize=1024)
def body_read(body, cwd, active, functions):
    """Return what read_shell returns for a function body run from cwd while the bodies in active are being read."""
    return read_shell(body, cwd, dict(functions), active | {body})


@functools.lru_cache(maxsize=1024)
def reach(body, functions):
    """Return every body a call in the body may read: those of each function named in its text, and so on in theirs.

    A name counts wherever it appears once quotes are removed, so this holds every body that body_read checks against
    active, and a read keyed on the active bodies it may reach gives the same result under any others.
    """
    table, found, texts = dict(functions), set(), [body]
    while texts:
        text = re.sub(r"[\"'\\]", "", texts.pop())
        for name, definitions in table.items():
            new = set(definitions) - found if name in text else set()
            found |= new
            texts.extend(new)
    return frozenset(found)


def in_shell(levels):
    """Whether a command at these levels runs in the shell itself, outside a ( ) subshell and a function's body."""
    return all(
        opener != "(" and not opener.startswith("function ") for opener, *_ in levels
    )


def function_header(words):
    """Return the name of the function that the words before a ( define, as NAME ( ) or function NAME ( ) do, or None."""
    named = [unquoted(word) for word in command_words(words)]
    if (len(named) == 1 and named[0] not in COMPOUND_OPENERS | {"in"}) or (
        len(named) == 2 and named[0] == "function"
    ):
        return named[-1]
    return None


class Effects(NamedTuple):
    """Distinct writes and directory effects for a command or function body."""

    writes: tuple[Write, ...]
    directory: str | None
    moves: bool


@functools.lru_cache(maxsize=256)
def effects(command, cwd):
    """Share the immutable analysis between directory tracking and all checks on the same call."""
    return read_shell(command, cwd, {}, frozenset())


def read_shell(command, cwd, bodies, active):
    """Read the files a command may write and the directory changes it makes.

    bodies maps each function defined before the command to the texts of its bodies in the order they were defined, and
    the command adds its own definitions to it. active holds the functions whose bodies are being read.
    """
    found, words, redirect, heredocs, levels = [], [], None, [], []
    jobs = [
        0
    ]  # where in found the current list of each open level starts, so a closing & marks the writes in it
    # A coprocess runs its pipeline in a ( ) subshell in the background, as zsh does: coproc opens a ( level, the end of
    # the pipeline closes it, and closing it marks the writes in it as an & does. coprocs holds the depth of each one.
    coprocs = []
    # cwd is where the next command runs. A cd holds for the commands that && joins after it, pipelines included, and
    # for the rest of a { } list around it. After ;, a line break or || the next command runs whether or not the cd
    # worked, so the directory is unknown once one starts, unless it is the exit of `cd x || exit`. A cd in a pipeline
    # element or a background list may run in a subshell, and one after || or in an if, case or loop may not run.
    after_cd, previous = (
        False,
        None,
    )  # a cd ran at this level since its last separator; the last operator
    pending = None  # the separator after a cd, until the next command starts
    joined, start = (
        True,
        cwd,
    )  # the last token continues the list; the directory the pipeline element starts in
    held = False  # this command is the exit of `cd x || exit`, which holds unless it runs in a subshell
    # defining is "header" after NAME ( and "body" after NAME ( ): the next compound command is the body of the function
    # defined, which runs only when it is called. Its writes count here too, read from where it is defined.
    defining, defined = None, None
    closed = ()  # where a compound command that just closed started, which is where its own redirects open
    exits = False  # an exit or return that may end the shell with status 0 runs outside a subshell
    moves = False  # a command outside a ( ) subshell and a function's body changed the directory
    changes, seen = (
        0,
        cwd,
    )  # how often cwd has changed, so a loop knows whether its next pass starts elsewhere
    position = 0
    while position < len(command):
        token = SHELL_TOKEN.match(command, position)
        if token is None:  # an unterminated quote
            position += 1
            continue
        position, kind, text = token.end(), token.lastgroup, token[0]
        if kind in ("space", "comment"):
            continue
        name = (
            unquoted(text)
            if kind == "word" and redirect is None and not command_words(words)
            else None
        )
        if (
            kind == "word"
            and redirect is None
            and unquoted(text) in COMPOUND_OPENERS
            and len(named := [unquoted(word) for word in command_words(words)]) == 2
            and named[0] == "function"
        ):
            defining, defined, words, name = (
                "body",
                named[1],
                [],
                unquoted(text),
            )  # function NAME { with no ( )
        if defining == "body" and text != "\n" and name not in COMPOUND_OPENERS:
            defining = None
        if name in COMPOUND_CLOSERS and levels and levels[-1][0] != "(":
            opener, before, outer_after_cd, start, previous, mark, count, begin = (
                levels.pop()
            )
            jobs.pop()
            moved = (
                cwd != before or after_cd or pending is not None
            )  # even back, as a failure can skip the cd back
            if opener.startswith(
                "function "
            ):  # defining a function runs none of its body
                function = opener.removeprefix("function ")
                known, body = bodies.get(function, ()), command[begin:position]
                bodies[function] = (
                    known if body in known else known + (body,)
                )  # a body read again defines it again
                cwd, moved, changes, seen = before, False, count, before
            elif moved and opener != "{":
                cwd = None
            if opener.lstrip("!") in LOOPS and changes != count:
                found[mark:] = [write._replace(cwd=None) for write in found[mark:]]
            after_cd, pending, closed = outer_after_cd or moved, None, (before,)
        elif pending and (kind in ("redirect", "word") or text == "("):
            held = pending == "||" and name == "exit"
            if not held:
                cwd = start = None
            pending = None
        if name in COMPOUND_OPENERS:
            if cwd != seen:
                changes, seen = changes + 1, cwd
            negated = "!" in (unquoted(word) for word in words)
            opener = (
                f"function {defined}"
                if defining == "body"
                else "!" + name
                if negated
                else name
            )
            levels.append(
                (
                    opener,
                    cwd,
                    after_cd,
                    start,
                    previous,
                    len(found),
                    changes,
                    token.start(),
                )
            )
            jobs.append(len(found))
            after_cd, defining = False, None
        if name == text == "coproc":  # a quoted coproc is not the reserved word
            levels.append(
                (
                    "(",
                    cwd,
                    after_cd,
                    start,
                    previous,
                    len(found),
                    changes,
                    token.start(),
                )
            )
            jobs.append(len(found))
            coprocs.append(len(levels))
            after_cd, words = False, []
            if named := COPROC_NAME.match(command, position):
                position = named.end()
        elif kind == "redirect":
            redirect = text
        elif kind == "word" and redirect is None:
            words.append(text)
        elif kind == "word" and redirect is not None:
            if redirect.lstrip("0123456789") in ("<<", "<<-"):
                heredocs.append((re.sub(r"[\"'\\]", "", text), redirect.endswith("-")))
            elif writes_target(redirect, text):
                found.append(Write(text, closed[0] if closed else cwd))
            redirect = None
        elif kind == "operator":
            if (
                coprocs
                and coprocs[-1] == len(levels)
                and (text in PIPELINE_ENDS or (text == "\n" and not joined))
            ):
                position, text = (
                    token.start(),
                    ")",
                )  # close the coprocess, then read the operator again
            redirect, closed = None, ()
            header = function_header(words) if text == "(" else None
            writes, directory = (
                ([], cwd) if header else simple_command(words, cwd, bodies, active)
            )  # NAME ( calls nothing
            found.extend(writes)
            if text == "&":
                found[jobs[-1] :] = [
                    write._replace(job=True) for write in found[jobs[-1] :]
                ]
            if text in (";", "&") or (text == "\n" and not joined):
                jobs[-1] = len(found)
            exits = exits or (
                may_exit_zero(words, previous)
                and text not in SUBSHELL_BEFORE
                and previous not in ("|", "|&")
                and all(level[0] != "(" for level in levels)
            )
            if directory != start and (previous in MAY_SKIP_CD or text in ("|", "|&")):
                directory = None
            if held and text in SUBSHELL_BEFORE:
                directory = None
            moves = moves or (directory != cwd and in_shell(levels))
            after_cd, cwd, previous, held = (
                after_cd or directory != cwd,
                directory,
                text,
                False,
            )
            if after_cd and text == "&":
                after_cd, cwd = False, None
            elif after_cd and (text in (";", "||") or (text == "\n" and not joined)):
                after_cd, pending = False, text
            words, start = [], cwd
            if header:
                defining, defined = "header", header
            elif text == "(":
                levels.append(
                    (
                        "(",
                        cwd,
                        after_cd,
                        start,
                        previous,
                        len(found),
                        changes,
                        token.start(),
                    )
                )
                jobs.append(len(found))
                after_cd = False
            elif text == ")" and defining == "header":
                defining = "body"
            elif text == ")" and levels and levels[-1][0] == "(":
                _, cwd, after_cd, start, previous, mark, _, _ = levels.pop()
                jobs.pop()
                pending = None
                if coprocs and coprocs[-1] > len(levels):
                    coprocs.pop()
                    found[mark:] = [write._replace(job=True) for write in found[mark:]]
            elif text == "\n" and heredocs:
                position, heredocs = heredoc_end(command, position, heredocs), []
        joined = kind == "operator" and text != ")"
        if cwd != seen:
            changes, seen = changes + 1, cwd
    writes, directory = simple_command(words, cwd, bodies, active)
    found.extend(writes)
    if coprocs:  # the command ends a coprocess still open, which leaves the shell where it started
        _, directory, _, start, previous, mark, _, _ = levels[coprocs[0] - 1]
        found[mark:] = [write._replace(job=True) for write in found[mark:]]
    moves = moves or (directory != cwd and in_shell(levels))
    exits = exits or (
        may_exit_zero(words, previous)
        and previous not in ("|", "|&")
        and all(level[0] != "(" for level in levels)
    )
    # } closes only as a command's first word here, so a body still open may have closed, as with a } right after fi.
    opens = [
        mark
        for opener, _, _, _, _, mark, _, _ in levels
        if opener.startswith("function ")
    ]
    if opens:
        found[opens[0] :] = [write._replace(cwd=None) for write in found[opens[0] :]]
    if exits or opens or (directory != start and previous in MAY_SKIP_CD):
        directory = None
    # Union at each function boundary, before a parent can expand repeated calls again.
    return Effects(tuple(dict.fromkeys(found)), directory, moves)
