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
    """Return the directory after a simple command: a literal cd's target, None after any other cd, pushd or popd."""
    words = command_words(words)
    name = unquoted(words[0]) if words else None
    if name in ("pushd", "popd"):
        return None
    if name != "cd":
        return cwd
    arguments = [word for word in words[1:] if unquoted(word) not in ("-L", "-P")]
    path = checker_path(arguments[0], cwd) if len(arguments) == 1 else None
    if path is None or path.startswith("-") or not (posixpath.isabs(path) or cwd):
        return None
    return posixpath.normpath(posixpath.join(cwd or "", path))


def shell_writes(command, cwd):
    """Yield (word, suffix, directory) for each file the command writes in a form the grader recognises.

    Return the directory the command ends in, None when a cd in it can fail with a later command still run, or runs in a
    pipeline or a background list, which may not move the shell.
    """
    words, redirect, heredocs, outer = [], None, [], []
    # a cd ran; a list separator followed it; a command ran after that; the last operator was a pipe
    moved = unsure = doubted = piped = False
    position = 0
    while position < len(command):
        token = SHELL_TOKEN.match(command, position)
        if token is None:  # an unterminated quote
            position += 1
            continue
        position, kind, text = token.end(), token.lastgroup, token[0]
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
            changed = changed_directory(words, cwd)
            pipe = text in ("|", "|&")
            doubted = doubted or bool(unsure and words) or (changed != cwd and (piped or pipe))
            moved, cwd, piped = moved or changed != cwd, changed, pipe
            doubted = doubted or (moved and text == "&")
            unsure = unsure or (moved and (text in (";", "||") or (text == "\n" and bool(words))))
            words = []
            if text == "(":
                outer.append((cwd, moved, unsure, doubted))
            elif text == ")" and outer:
                cwd, moved, unsure, doubted = outer.pop()
                doubted = doubted or unsure
            elif text == "\n" and heredocs:
                position, heredocs = heredoc_end(command, position, heredocs), []
    yield from ((word, suffix, cwd) for word, suffix in command_writes(words))
    changed = changed_directory(words, cwd)
    return None if doubted or (unsure and words) or (changed != cwd and piped) else changed


def end_directory(command, cwd):
    """Return the directory the command ends in when it starts in cwd, None after a cd the grader cannot follow."""
    walk = shell_writes(command, cwd)
    while True:
        try:
            next(walk)
        except StopIteration as stop:
            return stop.value
