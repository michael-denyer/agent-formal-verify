# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Read a shell command without running it: its literal paths, the files it writes and the directories it moves to."""
import posixpath
import re
import shlex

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


# The grader reads a shell command without running it. The command writes a file through an output redirection,
# with or without a heredoc, through tee, through sed in place, or by copying or moving onto the file.
SHELL_TOKEN = re.compile(r"""
    (?P<space>[ \t]+|\\\n)
  | (?P<comment>\#[^\n]*)
  | (?P<redirect>[0-9]*(?:>>|>\||>&|<<<|<<-|<<|<>|<&|[<>])|&>>?)
  | (?P<operator>&&|\|\||\|&|[;&|()\n])
  | (?P<word>(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|\$\((?:[^()]|\([^()]*\))*\)|`[^`]*`|[^\s;&|()<>'"\\`])+)
""", re.VERBOSE | re.DOTALL)
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*=")
PREFIXES = {"{", "!", "if", "then", "else", "elif", "do", "while", "until", "time", "command", "builtin", "exec",
            "nohup", "sudo", "env"}
COMPOUND_OPENERS = {"if", "case", "for", "select", "while", "until", "{"}
COMPOUND_CLOSERS = {"fi", "esac", "done", "}"}
MAY_SKIP_CD = {"|", "|&", "||"}  # operators after which a cd may run in a subshell or not at all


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


def command_writes(words):
    """Return (word, suffix) for each file a simple command writes as tee, sed in place, cp or mv.

    A cp or mv destination can be a directory, so the destination with each source's name added counts too.
    """
    words = command_words(words)
    name = posixpath.basename(unquoted(words[0])) if words else ""
    if name not in ("tee", "sed", "gsed", "cp", "mv"):
        return []
    arguments = words[1:]
    values = [unquoted(word) for word in arguments]
    if name == "tee":
        return [(word, "") for word in operands(arguments)]
    if name in ("sed", "gsed"):
        in_place = any(value == "--in-place" or value.startswith("--in-place=")
                       or (re.match(r"-[^-]", value) and "i" in value) for value in values)
        return [(word, "") for word in operands(arguments)] if in_place else []
    target = None
    for index, value in enumerate(values):
        if value == "--target-directory" and index + 1 < len(arguments):
            target = arguments[index + 1]
        elif value.startswith("--target-directory="):
            target = value.removeprefix("--target-directory=")
        elif flag := re.match(r"-[A-Za-z]*?t(.*)", value):
            target = flag[1] or (arguments[index + 1] if index + 1 < len(arguments) else None)
    sources = [word for word in operands(arguments) if word != target]
    if target is None:
        if len(sources) < 2:
            return []
        target, sources = sources[-1], sources[:-1]
    names = [posixpath.basename(unquoted(word).rstrip("/")) for word in sources]
    return [(target, ""), *((target, "/" + name) for name in names if name)]


def changed_directory(words, cwd):
    """Return the directory after a simple command: a literal cd's target, None after any other cd, pushd, popd or eval."""
    named = command_words(words)
    name = unquoted(named[0]) if named else None
    negated = "!" in (unquoted(word) for word in words[:len(words) - len(named)])
    if name in ("pushd", "popd", "eval") or (name == "cd" and negated):
        return None
    if name != "cd":
        return cwd
    arguments = [word for word in named[1:] if unquoted(word) not in ("-L", "-P")]
    path = checker_path(arguments[0], cwd) if len(arguments) == 1 else None
    if path is None or path.startswith("-") or not (posixpath.isabs(path) or cwd):
        return None
    return posixpath.normpath(posixpath.join(cwd or "", path))


def shell_writes(command, cwd):
    """Yield (word, suffix, directory) for each file the command writes in a form the grader recognises.

    Each write's directory is None where the grader cannot tell it. Return the directory the command ends in when it exits
    0, or None.
    """
    words, redirect, heredocs, levels = [], None, [], []
    # cwd is where the next command runs. A cd holds for the commands that && joins after it, pipelines included, and
    # for the rest of a { } list around it. After ;, a line break or || the next command runs whether or not the cd
    # worked, so the directory is unknown once one starts, unless it is the exit of `cd x || exit`. A cd in a pipeline
    # element or a background list may run in a subshell, and one after || or in an if, case or loop may not run.
    after_cd, previous = False, None  # a cd ran at this level since its last separator; the last operator
    pending = None  # the separator after a cd, until the next command starts
    joined, start = True, cwd  # the last token continues the list; the directory the pipeline element starts in
    position = 0
    while position < len(command):
        token = SHELL_TOKEN.match(command, position)
        if token is None:  # an unterminated quote
            position += 1
            continue
        position, kind, text = token.end(), token.lastgroup, token[0]
        if kind in ("space", "comment"):
            continue
        name = unquoted(text) if kind == "word" and redirect is None and not command_words(words) else None
        if name in COMPOUND_CLOSERS and levels and levels[-1][0] != "(":
            opener, before, outer_after_cd, start, previous = levels.pop()
            moved = cwd != before
            cwd = None if moved and opener != "{" else cwd
            after_cd, pending = outer_after_cd or moved, None
        elif pending and (kind in ("redirect", "word") or text == "("):
            if not (pending == "||" and name in ("exit", "return")):
                cwd = start = None
            pending = None
        if name in COMPOUND_OPENERS:
            levels.append((name, cwd, after_cd, start, previous))
            after_cd = False
        if kind == "redirect":
            redirect = text
        elif kind == "word" and redirect is None:
            words.append(text)
        elif kind == "word":
            if redirect.lstrip("0123456789") in ("<<", "<<-"):
                heredocs.append((re.sub(r"[\"'\\]", "", text), redirect.endswith("-")))
            elif ">" in redirect and not (redirect.endswith(">&") and re.fullmatch(r"[0-9]*-?", text)):
                yield text, "", cwd
            redirect = None
        elif kind == "operator":
            redirect = None
            yield from ((word, suffix, cwd) for word, suffix in command_writes(words))
            directory = changed_directory(words, cwd)
            if directory != start and (previous in MAY_SKIP_CD or text in ("|", "|&")):
                directory = None
            after_cd, cwd, previous = after_cd or directory != cwd, directory, text
            if after_cd and text == "&":
                after_cd, cwd = False, None
            elif after_cd and (text in (";", "||") or (text == "\n" and not joined)):
                after_cd, pending = False, text
            words, start = [], cwd
            if text == "(":
                levels.append(("(", cwd, after_cd, start, previous))
                after_cd = False
            elif text == ")" and levels and levels[-1][0] == "(":
                _, cwd, after_cd, start, previous = levels.pop()
                pending = None
            elif text == "\n" and heredocs:
                position, heredocs = heredoc_end(command, position, heredocs), []
        joined = kind == "operator" and text != ")"
    yield from ((word, suffix, cwd) for word, suffix in command_writes(words))
    directory = changed_directory(words, cwd)
    return None if directory != start and previous in MAY_SKIP_CD else directory


def end_directory(command, cwd):
    """Return the directory the command ends in when it starts in cwd and exits 0, None when the grader cannot tell."""
    walk = shell_writes(command, cwd)
    while True:
        try:
            next(walk)
        except StopIteration as stop:
            return stop.value
