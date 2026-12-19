# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Load the scheduled criteria and their fingerprint from the same inputs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import evidence
import grade
import matched


def execution_block(yaml_text):
    """Return the lines of the case's top-level execution: mapping."""
    lines = yaml_text.splitlines()
    for start, line in enumerate(lines):
        if line.rstrip() == "execution:":
            block = []
            for row in lines[start + 1 :]:
                if row.strip() and not row.startswith(" "):
                    break
                block.append(row)
            return block
    raise ValueError("case.yaml has no execution: block")


def case_prompt(yaml_text):
    """Return execution.prompt, a `|` block scalar, with its common indent removed and one trailing newline."""
    block = execution_block(yaml_text)
    key_indent = min(
        (
            len(row) - len(row.lstrip())
            for row in block
            if row.strip() and not row.lstrip().startswith("#")
        ),
        default=0,
    )
    for i, row in enumerate(block):
        if not re.fullmatch(" " * key_indent + r"prompt: *\| *", row):
            continue
        body = []
        for line in block[i + 1 :]:
            if line.strip() and len(line) - len(line.lstrip()) <= key_indent:
                break
            body.append(line)
        indents = [len(line) - len(line.lstrip()) for line in body if line.strip()]
        if not indents:
            break
        width = indents[0]
        if min(indents) != width:
            raise ValueError("case.yaml has inconsistent execution.prompt indentation")
        return "\n".join(line[width:] for line in body).rstrip("\n") + "\n"
    raise ValueError("case.yaml has no execution.prompt block scalar")


def case_timeout(yaml_text):
    for row in execution_block(yaml_text):
        match = re.match(r"^\s+timeout_seconds:\s*(\d+)\s*$", row)
        if match:
            return int(match.group(1))
    raise ValueError("case.yaml has no execution.timeout_seconds")


def yaml_fields(lines, indent):
    """Read direct mapping fields in the repository's block-style case format."""
    values = {}
    for line in lines:
        text = line.lstrip()
        if not text or text.startswith("#") or len(line) - len(text) != indent:
            continue
        field = re.fullmatch(r"([a-z][a-z0-9_]*):(?: +(.+))?", text.rstrip())
        if not field or field[1] in values:
            raise ValueError(f"unsupported or duplicate case field: {text[:80]}")
        values[field[1]] = field[2] or ""
    return values


def yaml_section(lines, key):
    try:
        first = lines.index(key + ":") + 1
    except ValueError as error:
        raise ValueError(f"case.yaml needs its {key} block") from error
    end = next(
        (
            i
            for i in range(first, len(lines))
            if lines[i] and not lines[i][0].isspace() and not lines[i].startswith("#")
        ),
        len(lines),
    )
    return lines[first:end]


def yaml_text_value(value):
    if re.fullmatch(r"(?:'(?:[^']|'')+'|\"(?:[^\"\\]|\\.)+\")(?:\s+#.*)?", value):
        return True
    plain = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
    numeric = r"[+-]?(?:[0-9][0-9_]*(?:\.[0-9_]*)?|\.[0-9_]+)(?:[eE][+-]?[0-9]+)?"
    base_prefixed = r"[+-]?0(?:[xX][0-9a-fA-F_]+|[oO][0-7_]+|[bB][01_]+)"
    return (
        bool(plain)
        and plain[0] not in "#[{&*!|>@`'\""
        and not re.search(r":(?:\s|$)", plain)
        and plain.lower()
        not in {
            "null",
            "~",
            "true",
            "false",
            "yes",
            "no",
            "on",
            "off",
            ".inf",
            "+.inf",
            "-.inf",
            ".nan",
        }
        and re.fullmatch(rf"{numeric}|{base_prefixed}", plain) is None
    )


def yaml_text_field(fields, key, lines, indent):
    value = fields.get(key, "")
    if value not in (">", "|", ">-", "|-", ">+", "|+"):
        return yaml_text_value(value)
    prefix = " " * indent + key + ":"
    marker = next(i for i, line in enumerate(lines) if line.startswith(prefix))
    first_text = next((line for line in lines[marker + 1 :] if line.strip()), "")
    return first_text.startswith(" " * (indent + 1))


def yaml_inline_list(value, label, pattern):
    sequence = re.fullmatch(r"\[([^\n]*)\](?:\s+#.*)?", value)
    if sequence is None:
        raise ValueError(f"{label} needs an inline list")
    tokens = []
    for token in sequence[1].split(",") if sequence[1].strip() else ():
        value = token.strip()
        match = re.fullmatch(rf"(['\"]?)({pattern})\1", value)
        if not match or not yaml_text_value(value) or match[2] in tokens:
            raise ValueError(f"{label} has an invalid or duplicate value")
        tokens.append(match[2])
    return tokens


def yaml_scope(value):
    scalar = re.fullmatch(r"(['\"]?)(trace|last_message|reply)\1", value)
    if scalar is not None:
        return scalar[2], None
    flow = re.fullmatch(r"\{\s*(.*?)\s*\}", value)
    if flow is None:
        return None
    fields = yaml_fields([segment.strip() for segment in flow[1].split(",")], 0)
    if (
        set(fields) != {"source", "path"}
        or not re.fullmatch(r"(['\"]?)file\1", fields["source"])
        or not yaml_text_value(fields["path"])
    ):
        return None
    target = re.fullmatch(r"(['\"]?)([^'\"]+)\1", fields["path"])
    if target is None or not grade.valid_relative_path(target[2]):
        return None
    return "file", target[2]


def yaml_grader_blocks(lines):
    """Read every item of the native block sequence, including a bare dash."""
    blocks = []
    for line in lines:
        marker = re.fullmatch(r"  -(?: +(.+))?", line.rstrip())
        if marker:
            initial = marker[1]
            blocks.append(
                [] if not initial or initial.startswith("#") else ["    " + initial]
            )
        elif not line.strip() or line.lstrip().startswith("#"):
            if blocks:
                blocks[-1].append(line)
        elif blocks and line.startswith("    "):
            blocks[-1].append(line)
        else:
            raise ValueError("unsupported native grader list layout")
    return blocks


def case_metadata(case, checks, data):
    if len(data) > evidence.SOURCE_LIMIT or any(
        "\t" in row[: len(row) - len(row.lstrip())] for row in data.splitlines()
    ):
        raise ValueError(f"invalid case.yaml size or indentation for {case.name}")
    lines = data.splitlines()
    top = yaml_fields(lines, 0)
    if (
        top.get("schema_version") not in {'"1.1"', "'1.1'"}
        or top.get("name", "").strip("'\"") != case.name
    ):
        raise ValueError(f"unsupported schema version or case name for {case.name}")
    if "runs" in top and not re.fullmatch(r"[1-9][0-9]*(?:\s+#.*)?", top["runs"]):
        raise ValueError(f"case {case.name} has an invalid runs count")
    for key in ("description", "expected_outcome"):
        if key in top and not yaml_text_field(top, key, lines, 0):
            raise ValueError(f"case {case.name} has an invalid {key}")
    execution = yaml_fields(execution_block(data), 2)
    timeout = case_timeout(data)
    if execution.get("prompt") != "|" or not case_prompt(data).strip():
        raise ValueError(
            f"case {case.name} needs a direct execution.prompt literal block"
        )
    if (
        timeout < 1
        or execution.get("timeout_seconds") != str(timeout)
        or not re.fullmatch(r"[1-9][0-9]*", execution.get("max_turns", ""))
    ):
        raise ValueError(f"invalid execution timeout or turn limit for {case.name}")
    for key in ("allowed_tools", "disallowed_tools"):
        yaml_inline_list(
            execution.get(key, ""), f"{case.name} {key}", r"[A-Za-z][a-zA-Z0-9_:-]*"
        )
    context = yaml_fields(yaml_section(lines, "context"), 2)
    if (
        context.get("scaffold_script", "").strip("'\"") != "scaffold.sh"
        or not (case / "scaffold.sh").is_file()
    ):
        raise ValueError(f"unsupported scaffold for {case.name}")
    names = []
    native_judges = 0
    for block in yaml_grader_blocks(yaml_section(lines, "graders")):
        fields = yaml_fields(block, 4)
        names.append(fields.get("name", "").strip("'\""))
        kind = fields.get("type", "").strip("'\"")
        required = {"llm": "criteria", "regex": "pattern", "tool_used": "tool"}.get(
            kind
        )
        if required is None or not yaml_text_field(fields, required, block, 4):
            raise ValueError(
                f"invalid native grader type or required field for {case.name}"
            )
        native_judges += kind == "llm"
        for key in ("target", "focus"):
            if key in fields and not yaml_scope(fields[key]):
                raise ValueError(f"invalid native grader {key} in {case.name}")
    if names != [check["name"] for check in checks] or len(names) != len(set(names)):
        raise ValueError(f"native and portable grading criteria differ for {case.name}")
    tags = yaml_inline_list(
        top.get("tags", "[]"), f"{case.name} tags", r"[a-z0-9]+(?:-[a-z0-9]+)*"
    )
    return timeout, tags, native_judges


@dataclass(frozen=True)
class CaseDefinition:
    row: matched.Case
    checks: list
    tags: tuple
    history: Path | None
    directory: Path
    prompt: str
    inputs: tuple

    def validate_launch(self, directory):
        """Pin the scheduled criteria and check the on-disk fixture used at launch."""
        if (
            self.row.name != directory.name
            or self.directory != directory.resolve()
            or matched.digest(self.checks) != self.row.checks_digest
            or evidence.case_sha256(
                directory, history=self.history, inputs=dict(self.inputs)
            )
            != self.row.digest
        ):
            raise ValueError("scheduled criteria or fixture changed before launch")


def scheduled_case(case, common=None, repeats=1):
    inputs = {name: (case / name).read_bytes() for name in ("case.yaml", "checks.json")}
    data = inputs["case.yaml"].decode("utf8")
    checks = grade.load_checks(
        case, strict=True, raw=inputs["checks.json"].decode("utf8")
    )
    timeout, tags, native_judges = case_metadata(case, checks, data)
    history = evidence.fixture_history(case)
    row = matched.Case(
        case.name,
        evidence.case_sha256(case, shared=common, history=history, inputs=inputs),
        repeats,
        sum(check["kind"] == "judge" for check in checks),
        native_judges,
        timeout,
        matched.digest(checks),
    )
    return CaseDefinition(
        row,
        checks,
        tuple(tags),
        history,
        case.resolve(),
        case_prompt(data).rstrip("\n"),
        tuple(inputs.items()),
    )
