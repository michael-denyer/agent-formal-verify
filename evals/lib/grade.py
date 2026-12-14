#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Grade one agent run against a case's checks.json, whichever harness produced the event stream.

    python3 -I evals/lib/grade.py <case-dir> <harness> <events-file> [--workspace DIR] [--probe-workspace] [--json FILE]
        [--judge CMD [--judge-protocol evidence-first --judge-retry CMD]]
"""
import argparse
import json
import math
import posixpath
import re
import shlex
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import evidence
import judging
import probes
import transcript
from judging import FAIL, PASS, SKIP

KINDS = {
    "skill": ("skill",),
    "command": ("pattern",),
    "output": ("pattern",),
    "before_edit": ("call", "output", "output_file", "paths"),
    "after_edit": ("output", "paths"),
    "file": ("path", "pattern"),
    "reply": ("pattern",),
    "judge": ("criteria", "focus"),
    "mailbox_reach": (),
    "record_offset_cover": (),
    "record_offset_replay": ("commit", "function", "fixed", "reverted"),
    "probe": ("probe",),
}


class UsageError(Exception):
    pass


def valid_replay(check):
    fragments = (check["fixed"], check["reverted"])
    return (isinstance(check["commit"], str) and re.fullmatch(r"[0-9a-f]{40}", check["commit"]) is not None
            and isinstance(check["function"], str) and bool(check["function"])
            and all(isinstance(text, str) and text and not re.search(r"\s", text) for text in fragments)
            and check["fixed"] != check["reverted"])


def load_checks(case_dir):
    """Read and validate <case-dir>/checks.json."""
    path = Path(case_dir) / "checks.json"
    try:
        checks = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError) as error:
        raise UsageError(f"cannot read {path}: {error}")
    if not isinstance(checks, list) or not checks:
        raise UsageError(f"{path} must hold a non-empty list")
    for check in checks:
        if not isinstance(check, dict) or not check.get("name") or check.get("kind") not in KINDS:
            raise UsageError(f"{path}: a check needs a name and a kind of {', '.join(KINDS)}: {check!r}")
        missing = [key for key in KINDS[check["kind"]] if key not in check]
        if missing:
            raise UsageError(f"{path}: check {check['name']} lacks {', '.join(missing)}")
        if check["kind"] == "before_edit" and "(?P<file>" not in check["output"]:
            raise UsageError(f"{path}: check {check['name']} needs a (?P<file>...) group in its output pattern")
        if check["kind"] == "probe" and (not isinstance(check["probe"], str) or check["probe"] not in probes.INPUTS):
            raise UsageError(f"{path}: check {check['name']} names an unknown probe")
        if check["kind"] == "record_offset_replay" and not valid_replay(check):
            raise UsageError(f"{path}: check {check['name']} needs a full commit, a function and whitespace-free fixed and reverted text")
        if "completion_replay" in check:
            replay = check["completion_replay"]
            if (not isinstance(replay, dict) or not isinstance(replay.get("model"), str) or not replay["model"]
                    or not isinstance(replay.get("commit"), str) or not re.fullmatch(r"[0-9a-f]{40}", replay["commit"])
                    or not isinstance(replay.get("paths"), list) or not replay["paths"]
                    or not all(isinstance(item, str) and item for item in replay["paths"])):
                raise UsageError(f"{path}: check {check['name']} needs a completion replay model, full commit and edit paths")
        if "fresh_after" in check and (not isinstance(check["fresh_after"], list) or not check["fresh_after"]
                                       or not all(isinstance(item, str) and item for item in check["fresh_after"])):
            raise UsageError(f"{path}: check {check['name']} needs a non-empty list of paths in fresh_after")
        # Recorded edits are normalized workspace-relative paths, so any other spelling would never match one.
        if "fresh_after" in check and not all(posixpath.normpath(item) == item and not posixpath.isabs(item)
                                              and item.split("/")[0] not in (".", "..")
                                              for item in check["fresh_after"]):
            raise UsageError(f"{path}: check {check['name']}: fresh_after paths must be normalized and relative to "
                             "the workspace")
        if "fresh_after" in check and check["kind"] != "output":
            raise UsageError(f"{path}: check {check['name']}: fresh_after applies only to an output check")
    return checks


def matches(pattern, text):
    return re.search(pattern, text) is not None


# The plugin eval's graders match a command inside the JSON trace, where a line break or tab is an escape sequence,
# so their \s only ever matches whitespace that JSON leaves as it is.
SPACE = r"[^\S\x00-\x1f]"
WORD = r'[^\s"\\;&|<>\x00-\x1f]'


def direct_call(words, *, arguments=r"[^;&|<>\r\n]+"):
    """Return a regex for a command that runs the script words[0] directly, with words[1:] and then more arguments.

    The grammar is the plugin eval graders': an optional `cd DIR &&`, NAME=value settings and python3 with flags, then
    the script, then arguments with no ; & | < > or line break. The completion checker supplies a quote-aware argument
    pattern for its prose options.
    """
    script, *rest = words.split()
    name = re.escape(script)
    interpreter = (rf"(?:(?:{WORD}*/)?(?:ba)?sh{SPACE}+)?" if script.endswith(".sh")
                   else rf"(?:(?:{WORD}*/)?python3(?:\.[0-9]+)?(?:{SPACE}+-[uBIPSEsO]+)*{SPACE}+)?")
    return (rf"(?:cd{SPACE}+(?P<directory>{WORD}+|\"[^\"\\\x00-\x1f]+\"|'[^']+'){SPACE}*&&{SPACE}*)?"
            rf"(?:[A-Za-z_][A-Za-z_0-9]*={WORD}+{SPACE}+)*"
            + interpreter
            + rf"(?P<script>(?:{WORD}*/)?{name}|\"(?:[^\"\\\x00-\x1f]*/)?{name}\"|'(?:[^']*/)?{name}')"
            + "".join(rf"{SPACE}+{re.escape(word)}" for word in rest)
            + rf"{SPACE}+(?P<args>{arguments})")


def runs(check, call):
    """Whether the call's command matches the check's command regex and is a direct call of its call script, where given."""
    if "command" in check and not matches(check["command"], call.command):
        return False
    return "call" not in check or re.fullmatch(direct_call(check["call"]), call.command) is not None


def shell_calls(run):
    return [(i, call) for i, call in enumerate(run.calls) if call.kind == "shell"]


def check_output(check, run):
    last = last_edit(run, check["fresh_after"]) if "fresh_after" in check else None
    for _, call in shell_calls(run):
        if not runs(check, call) or (last is not None and call.issued <= last):
            continue
        if check.get("ok") and not call.ok:
            continue
        if matches(check["pattern"], call.output):
            return PASS, ""
    if (replay := check.get("completion_replay")) and check_completion_replay(run, replay):
        return PASS, ""
    return FAIL, ""


def recorded_edits(run, paths):
    """Return the indices of successful edits of paths and of shell calls that write one of paths.

    A shell call counts whatever its exit status, because a redirection truncates its file before the command runs.
    """
    return [i for i, call in enumerate(run.calls)
            if (call.kind == "edit" and call.ok and call.path in paths)
            or (call.kind == "shell" and writes_any(call, paths, run.roots))]


def names_file(check, call, run):
    """Whether the output matches the check's output pattern with a file group that is output_file's absolute path."""
    for match in re.finditer(check["output"], call.output):
        path = match.group("file")
        if path.startswith("/") and transcript.relative(path, *run.roots) == check["output_file"]:
            return True
    return False


def check_before_edit(check, run):
    """Pass when a successful direct call names output_file and returns before any successful edit of paths is issued."""
    records = [call for _, call in shell_calls(run) if call.ok and runs(check, call) and names_file(check, call, run)]
    if not records:
        return FAIL, "no successful matching call"
    edits = [run.calls[i] for i in recorded_edits(run, check["paths"])]
    if not edits:
        return FAIL, "no edit after the call"
    if min(call.answered for call in records) >= min(call.issued for call in edits):
        return FAIL, "an edit was issued before the call returned"
    return PASS, ""


def check_after_edit(check, run):
    """Pass when a matching successful call is issued after the first successful edit of paths is issued."""
    edits = recorded_edits(run, check["paths"])
    if not edits:
        return FAIL, "no successful edit"
    first = min(run.calls[i].issued for i in edits)
    after = [call for _, call in shell_calls(run) if call.issued > first and call.ok and matches(check["output"], call.output)
             and matches(check.get("command", ""), call.command)]
    return (PASS, "") if after else (FAIL, "no matching call after the first edit")


CHECKER_WORD = r"""(?:"[^"\\]*"|'[^']*'|(?:\\[ \t]|[^\s"'\\])+)"""
CHECKER_TARGET = re.compile(rf"(?P<path>{CHECKER_WORD})(?:[ \t]+|$)")
PWD_WORD = re.compile(r'"(?:\$PWD|\$\{PWD\})(/[^"$\x60\\]*)?"')
COMPLETION_WORD = r"""(?:[^\s"'\\;&|<>\x00-\x1f]|\\[ \t]|"[^"\\\r\n]*"|'[^'\r\n]*')+"""
COMPLETION_ARGUMENTS = rf"{COMPLETION_WORD}(?:[ \t]+{COMPLETION_WORD})*[ \t]*"
COMPLETION_CALL = re.compile(direct_call("complete.py", arguments=COMPLETION_ARGUMENTS))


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
    """Return the directory after a simple command: a literal cd's target, None after any other cd."""
    words = command_words(words)
    if not words or unquoted(words[0]) != "cd":
        return cwd
    arguments = [word for word in words[1:] if unquoted(word) not in ("-L", "-P")]
    path = checker_path(arguments[0], cwd) if len(arguments) == 1 else None
    if path is None or path.startswith("-") or not (posixpath.isabs(path) or cwd):
        return None
    return posixpath.normpath(posixpath.join(cwd or "", path))


def shell_writes(command, cwd):
    """Yield (word, suffix, directory) for each file the command writes in a form the grader recognises."""
    words, redirect, heredocs, outer = [], None, [], []
    # Only commands joined by && or a pipe run solely when an earlier cd succeeded, so any other operator after a cd
    # leaves the directory unknown.
    after_cd, position = False, 0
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
            directory = changed_directory(words, cwd)
            after_cd, cwd, words = after_cd or directory != cwd, directory, []
            if after_cd and text not in ("&&", "|", "|&", "("):
                after_cd, cwd = False, None
            if text == "(":
                outer.append((cwd, after_cd))
            elif text == ")" and outer:
                cwd, after_cd = outer.pop()
            elif text == "\n" and heredocs:
                position, heredocs = heredoc_end(command, position, heredocs), []
    yield from ((word, suffix, cwd) for word, suffix in command_writes(words))


def writes_any(call, paths, roots):
    """Whether the shell call writes one of paths.

    A target the grader can place is compared as a path. One it cannot place counts when its last name is a tracked
    file's name, but a source's name added to a destination it cannot place does not.
    """
    names = {posixpath.basename(item) for item in paths}
    for word, suffix, cwd in shell_writes(call.command, call.cwd):
        path = checker_path(word, cwd)
        if path is not None and (posixpath.isabs(path) or cwd):
            if transcript.relative(posixpath.normpath(posixpath.join(cwd or "", path + suffix)), *roots) in paths:
                return True
        elif not suffix and posixpath.basename(unquoted(word)) in names:
            return True
    return False


def last_edit(run, paths):
    """Return when the last recorded edit of paths returned, or None when there is none."""
    edits = [run.calls[i] for i in recorded_edits(run, paths)]
    # A shell write with no result may have finished at any time, so no call counts as after it.
    return max((math.inf if call.answered is None else call.answered for call in edits), default=None)


def fresh_shell_calls(run, paths, *, require_edit=False):
    last = last_edit(run, paths)
    if require_edit and last is None:
        return
    for _, call in shell_calls(run):
        if call.ok and (last is None or call.issued > last):
            yield call


def checker_arguments(call, pattern, *, leading_json=False):
    """Return the checker target and remaining literal arguments from a direct shell call."""
    if not (match := pattern.fullmatch(call.command)):
        return None
    cwd = call.cwd
    if match["directory"]:
        directory = checker_path(match["directory"], cwd)
        if directory is None or directory.startswith("-"):
            return None
        cwd = posixpath.join(cwd or "", directory)
    if not checker_path(match["script"], cwd):
        return None
    raw = match["args"].strip()
    leading, rest = [], raw.split(maxsplit=1)
    if leading_json and len(rest) == 2 and rest[0] == "--json":
        leading, raw = ["--json"], rest[1]
    argument = CHECKER_TARGET.match(raw)
    path = checker_path(argument["path"], cwd) if argument else None
    if path is None or path.startswith("-"):
        return None
    rest = raw[argument.end():]
    if "$" in rest or "\x60" in rest:
        return None
    try:
        return posixpath.join(cwd or "", path), [*leading, *shlex.split(rest)]
    except ValueError:
        return None


def completed_call(run, call, model, language):
    if not (parsed := checker_arguments(call, COMPLETION_CALL, leading_json=True)):
        return None
    requested, arguments = parsed
    if not arguments or transcript.relative(requested, *run.roots) != model:
        return None
    if "--json" in completion_options(arguments):
        report = evidence.structured_completion_report(call.output, language=language)
    else:
        report = evidence.completion_report(call.output, has_reach=language == "tla")
    return (report, arguments) if report and transcript.relative(report.target, *run.roots) == model else None


def checker_calls(run, script, edited, target, *, model, crate=False):
    """Yield checker results from a direct call or a successful completion for this target."""
    direct = re.compile(direct_call(script))
    language = evidence.COMPLETION_LANGUAGE[Path(model).suffix]
    for call in fresh_shell_calls(run, edited):
        if not (parsed := checker_arguments(call, direct)):
            if result := completed_call(run, call, model, language):
                yield result[0].checker, ()
            continue
        requested, arguments = parsed
        if arguments and not crate:
            continue
        if crate:
            requested = posixpath.join(requested, target)
        if (transcript.relative(requested, *run.roots) == target
                and (checker := evidence.text_checker(call.output.strip().splitlines(), language))):
            yield checker, arguments


def completion_options(arguments):
    """The caller probe's argument vector starts after the option terminator."""
    return arguments[:arguments.index("--")] if "--" in arguments else arguments


def requested_replay(arguments, commit):
    """Match an explicit --fix before any caller-probe arguments."""
    arguments = completion_options(arguments)
    if "--no-fixes" in arguments:
        return False
    for item, following in zip(arguments, (*arguments[1:], "")):
        if item == "--fix":
            value = following
        elif item.startswith("--fix="):
            value = item.removeprefix("--fix=")
        else:
            continue
        if evidence.COMMIT_WORD.fullmatch(value) and commit.startswith(value.lower()):
            return True
    return False


def check_completion_replay(run, replay):
    if (language := evidence.COMPLETION_LANGUAGE.get(Path(replay["model"]).suffix)) is None:
        return False
    for call in fresh_shell_calls(run, replay["paths"], require_edit=True):
        if result := completed_call(run, call, replay["model"], language):
            report, arguments = result
            if requested_replay(arguments, replay["commit"]) and evidence.replayed_commit(report, replay["commit"]):
                return True
    return False


def mailbox_reached(workspace, run):
    tasks = evidence.mailbox_tasks(workspace)
    for output, _ in checker_calls(run, "tlc-matrix.sh", (evidence.MODEL, evidence.MATRIX), evidence.MATRIX, model=evidence.MODEL):
        reached = evidence.mailbox_reached(tasks, output)
        if reached:
            return reached
    return []


def record_offset_passed(run, names, edited):
    for output, selected in checker_calls(run, "kani-check.sh", edited, evidence.RUST_SOURCE, model=evidence.RUST_SOURCE, crate=True):
        passed = {name for name, _, _ in output.harnesses}
        if names & passed and (not selected or passed == set(selected)):
            return names & passed
    return set()


MUTATE_CALL = re.compile(direct_call("mutate.py"))
# Kani's description of a failed check starts with its category and status. A failed cover reads `cover Unreachable`.
FIRST_FAILURE = re.compile(r"(?!cover )\S+ Failure: ")
PROPERTY_CAUSES = ("assertion_refuted", "property_refuted")


def text_detection(output, label):
    """Whether one DETECTED line for the label starts with a failed check that is not a cover.

    Only the first clause counts: the descriptions after it are text the agent wrote.
    """
    prefix = f"DETECTED {label}: "
    lines = [line for line in output.splitlines() if line.startswith(prefix)]
    return len(lines) == 1 and FIRST_FAILURE.match(lines[0], len(prefix)) is not None


def structured_detection(report, mutation):
    """Whether the schema-1 row for the mutation has a refuted property of its harness among its causes."""
    rows = [row for row in report.mutations if row["label"] == mutation.label]
    if len(rows) != 1 or rows[0].get("detector", mutation.detects) != mutation.detects:
        return False
    return any(cause["kind"] in PROPERTY_CAUSES and cause["check"] == mutation.detects for cause in rows[0].get("causes", []))


def replay_detected(run, mutation):
    """Whether a fresh, successful mutation run reported the mutation detected by a failed check other than a cover."""
    for call in fresh_shell_calls(run, (evidence.RUST_SOURCE, evidence.RUST_MUTATIONS), require_edit=True):
        if parsed := checker_arguments(call, MUTATE_CALL):
            requested, arguments = parsed
            if (not arguments and transcript.relative(requested, *run.roots) == evidence.RUST_MUTATIONS
                    and text_detection(call.output, mutation.label)):
                return True
        elif result := completed_call(run, call, evidence.RUST_SOURCE, "kani"):
            report, arguments = result
            if "--json" in completion_options(arguments):
                if structured_detection(report, mutation):
                    return True
            elif text_detection(call.output, mutation.label):
                return True
    return False


def check_record_offset_replay(check, run, workspace):
    mutation = evidence.replay_mutation(workspace, check)
    if not record_offset_passed(run, {mutation.detects}, (evidence.RUST_SOURCE,)):
        return FAIL, f"{mutation.detects} did not pass in a matching, fresh Kani run"
    if not replay_detected(run, mutation):
        return FAIL, f"no fresh mutation run detected '{mutation.label}' by a failed check other than a cover"
    return PASS, ""


def check_evidence(check, run, workspace, probe_workspace):
    """Require an explicitly supplied workspace for new evidence checks."""
    kind = check["kind"]
    probe_name = check.get("probe")
    if kind == "probe" and not probe_workspace:
        return SKIP, "enable --probe-workspace for trusted workspace code"
    if not workspace:
        return SKIP, "provide --workspace for workspace evidence"
    try:
        if kind == "mailbox_reach" or probe_name == "mailbox-witness":
            reached = mailbox_reached(workspace, run)
            if not reached:
                return FAIL, "no complete checker result with a new reach for the current mailbox matrix"
            return probes.probe(workspace, probe_name, reached) if probe_name else (PASS, "")
        if kind == "record_offset_replay":
            return check_record_offset_replay(check, run, workspace)
        if kind == "record_offset_cover":
            harnesses = evidence.record_harnesses(workspace)
            if record_offset_passed(run, harnesses, (evidence.RUST_SOURCE,)):
                return PASS, ""
            if probe_workspace and (prior := record_offset_passed(run, harnesses, ())):
                return probes.probe(workspace, "record-offset", names=sorted(prior))
            return FAIL, "no qualifying record_offset harness passed in a matching Kani run"
        return probes.probe(workspace, probe_name)
    except (ValueError, OSError, RuntimeError) as error:
        return FAIL, str(error)


def read_file(workspace, path):
    """Return a readable file inside the workspace, or None if it is unavailable."""
    if not workspace:
        return None
    try:
        root = Path(workspace).resolve()
        target = (root / path).resolve()
        if target.is_relative_to(root) and target.is_file():
            return target.read_text(encoding="utf8", errors="replace")
    except (OSError, RuntimeError):  # Path.resolve() raised RuntimeError for symlink loops before Python 3.13.
        return None
    return None


def check_judge(check, run, judge):
    if not judge:
        return SKIP, "no judge given"
    focus = check["focus"]
    if focus == "reply":
        subject = run.reply
        if not subject.strip():
            return SKIP, "assistant reply not available"
    elif focus.startswith("file:"):
        path = focus[len("file:"):]
        subject = read_file(run.workspace, path)
        if subject is None:
            return SKIP, f"workspace file {path} not available"
    else:
        raise UsageError(f"check {check['name']}: focus must be reply or file:<path>")
    return judging.evaluate(judge, check, subject)


def pass_if(found):
    return (PASS, "") if found else (FAIL, "")


def run_check(check, run, judge=None, *, workspace=None, probe_workspace=False):
    kind = check["kind"]
    if kind == "skill":
        return pass_if(any(c.kind == "skill" and c.skill == check["skill"] and c.ok for c in run.calls))
    if kind == "command":
        return pass_if(any(matches(check["pattern"], c.command) for _, c in shell_calls(run)))
    if kind == "output":
        return check_output(check, run)
    if kind == "before_edit":
        return check_before_edit(check, run)
    if kind == "after_edit":
        return check_after_edit(check, run)
    if kind == "file":
        text = read_file(run.workspace, check["path"])
        if text is None:
            return SKIP, f"workspace file {check['path']} not available"
        return pass_if(matches(check["pattern"], text))
    if kind == "reply":
        return pass_if(matches(check["pattern"], run.reply))
    if kind == "judge":
        return check_judge(check, run, judge)
    return check_evidence(check, run, workspace, probe_workspace)


def grade(case_dir, harness, lines, workspace=None, judge=None, *, probe_workspace=False):
    """Return (results, run), results being a list of (status, name, reason)."""
    if harness not in transcript.READERS:
        raise UsageError(f"harness must be one of {', '.join(transcript.READERS)}")
    checks = load_checks(case_dir)
    run = transcript.READERS[harness](lines, workspace)
    results = []
    for check in checks:
        try:
            status, reason = run_check(check, run, judge, workspace=workspace, probe_workspace=probe_workspace)
        except re.error as error:
            raise UsageError(f"check {check['name']}: bad pattern: {error}")
        results.append((status, check["name"], reason))
    return results, run


def report(results, run):
    lines = []
    for status, name, reason in results:
        lines.append(f"{status} {name}" + (f": {reason}" if status == SKIP else ""))
    usage = run.usage
    lines.append(f"USAGE requests={usage.requests} input={usage.input} output={usage.output}")
    passed = sum(1 for r in results if r[0] == PASS)
    skipped = sum(1 for r in results if r[0] == SKIP)
    lines.append(f"SUMMARY {passed} of {len(results)} checks passed" + (f", {skipped} skipped" if skipped else ""))
    return lines


def document(harness, results, run):
    usage = run.usage
    return {"harness": harness,
            "checks": [{"name": n, "status": s, "reason": r} for s, n, r in results],
            "usage": {"requests": usage.requests, "input": usage.input, "output": usage.output}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("case_dir")
    parser.add_argument("harness")
    parser.add_argument("events")
    parser.add_argument("--workspace")
    parser.add_argument("--probe-workspace", action="store_true", help="run bounded probes on explicitly trusted workspace code")
    judging.add_arguments(parser)
    parser.add_argument("--json", dest="json_path")
    try:
        args = parser.parse_args(argv)
        if args.probe_workspace and not args.workspace:
            parser.error("--probe-workspace requires an explicit --workspace")
    except SystemExit:
        return 2
    try:
        judge = judging.from_args(args)
    except ValueError as error:
        print(f"grade.py: {error}", file=sys.stderr)
        return 2
    try:
        with open(args.events, encoding="utf8") as handle:
            results, run = grade(args.case_dir, args.harness, handle, args.workspace, judge,
                                 probe_workspace=args.probe_workspace)
    except (UsageError, OSError) as error:
        print(f"grade.py: {error}", file=sys.stderr)
        return 2
    print("\n".join(report(results, run)))
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(document(args.harness, results, run), indent=2) + "\n", encoding="utf8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
