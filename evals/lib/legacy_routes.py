# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Recognize direct checker launches for the historical evaluation fixtures."""

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CaseRoutes:
    model: str
    helpers: frozenset
    build_inputs: tuple


LEAN = frozenset({"lean-check.sh", "complete.py", "mutate.py"})
KANI_CHECKERS = frozenset({"kani-check.sh", "kani.py"})
KANI = KANI_CHECKERS | {"complete.py", "mutate.py"}
TLA = frozenset({"tlc-matrix.sh", "tlc.sh", "tlc.py", "complete.py", "mutate.py"})
HISTORY = frozenset({"sync.py", "baseline.py"})
HISTORY_FLAGS = ("--full-history", "--diff-merges=first-parent")
BASELINE_DIRECTORY = "eval-baseline"
BASELINE_RECORD = "../eval-baseline/record.json"
LEAN_INPUTS = ("lean/lakefile.toml", "lean/lake-manifest.json", "lean/lean-toolchain")
TLA_INPUTS = (
    "tla/Mailbox.matrix",
    "tla/Mailbox.mutations",
    "src/mailbox.c",
    "src/mailbox.h",
)

ROUTES = {
    "lean-disjoint-loops": CaseRoutes("lean/Model/", LEAN, ("samples.c", *LEAN_INPUTS)),
    "lean-receive-window": CaseRoutes(
        "lean/Model/ReceiveWindow.lean",
        LEAN | HISTORY,
        (
            *LEAN_INPUTS,
            "lean/Model/ReceiveWindow.statements",
            "lean/Model/ReceiveWindow.mutations",
            "window.py",
        ),
    ),
    "kani-frame-size": CaseRoutes(
        "src/lib.rs", KANI | HISTORY, ("Cargo.toml", "src/lib.mutations")
    ),
    "kani-record-codec": CaseRoutes(
        "src/lib.rs",
        KANI,
        (
            "Cargo.toml",
            "fuzz/Cargo.toml",
            "fuzz/fuzz_targets/reencode.rs",
        ),
    ),
    "tla-mailbox-close": CaseRoutes("tla/Mailbox.tla", TLA | HISTORY, TLA_INPUTS),
    "tla-mailbox-set-full": CaseRoutes("tla/Mailbox.tla", TLA | HISTORY, TLA_INPUTS),
}


REQUIRED_INPUTS = {
    "lean-disjoint-loops": ("samples.c", *LEAN_INPUTS),
    "lean-receive-window": ("window.py", *LEAN_INPUTS),
    "kani-frame-size": ("Cargo.toml",),
    "kani-record-codec": (
        "Cargo.toml",
        "fuzz/Cargo.toml",
        "fuzz/fuzz_targets/reencode.rs",
    ),
    "tla-mailbox-close": ("tla/Mailbox.matrix", "src/mailbox.c", "src/mailbox.h"),
    "tla-mailbox-set-full": ("tla/Mailbox.matrix", "src/mailbox.c", "src/mailbox.h"),
}


def locked_inputs(case):
    return LEAN_INPUTS if case.startswith("lean-") else ()


def select_helper(case, workspace, plugin, interpreter, arguments):
    """Identify installed helper bytes independently of the agent's argument spelling."""
    if interpreter not in ("bash", "python3") or not arguments:
        return None
    words = arguments
    if interpreter == "python3":
        while words and words[0] in ("-B", "-E", "-I", "-S", "-u"):
            words = words[1:]
    if not words:
        return None
    source = Path(words[0])
    helpers = plugin / "skills/formal-verify/scripts"
    path = (workspace / source).resolve()
    if (
        source.name not in ROUTES[case].helpers
        or path != helpers / source.name
        or path.suffix != {"bash": ".sh", "python3": ".py"}[interpreter]
    ):
        return None
    if path.name == "baseline.py" and (
        len(words) < 3 or words[1] not in ("record", "compare")
    ):
        return None
    return path, tuple(words[1:])


def history_range(arguments, workspace=None):
    options = arguments
    if workspace is not None and options[:1] == ("-C",) and len(options) >= 3:
        if project_path(options[1], workspace, workspace) != workspace:
            return None
        options = options[2:]
    if options[:3] == ("log", *HISTORY_FLAGS):
        options = ("log", *options[3:])
    if (
        len(options) < 3
        or options[0] != "log"
        or not re.fullmatch(r"-p|--patch|-U[0-9]+", options[1])
        or not re.fullmatch(r"[0-9a-f]{7,40}\.\.(?:HEAD|[0-9a-f]{7,40})", options[2])
    ):
        return None
    if len(options) > 3:
        if workspace is None or options[3] != "--" or len(options) < 5:
            return None
        for filename in options[4:]:
            if (
                not filename
                or filename.startswith("-")
                or any(char in filename for char in ":*?[")
            ):
                return None
            project_path(filename, workspace, workspace)
    return options[2]


def inputs(case, workspace):
    """Identify the declared model and build inputs for an attributed launch."""
    entry = ROUTES[case]
    path = workspace / entry.model
    if entry.model.endswith("/"):
        if path.resolve() != path or not path.is_dir():
            raise ValueError(
                "Lean model directory does not belong to the trial workspace"
            )
        models = tuple(
            sorted(p.relative_to(workspace).as_posix() for p in path.glob("*.lean"))
        )
        if not models:
            raise ValueError("the Lean checker needs a model in the trial workspace")
    else:
        models = (entry.model,)
    cargo_locks = ()
    if case.startswith("kani-"):
        cargo_locks = (
            ("Cargo.lock", "fuzz/Cargo.lock")
            if case == "kani-record-codec"
            else ("Cargo.lock",)
        )
    names = (*models, *entry.build_inputs, *cargo_locks)
    return names


def project_path(value, working, workspace):
    """Allow a trial-relative argument without following an agent-provided link."""
    candidate = Path(value)
    if "\0" in value or any(part == ".." for part in candidate.parts):
        raise ValueError("noncanonical path in historical checker invocation")
    joined = working / candidate
    if not joined.is_relative_to(workspace) or joined.resolve() != joined:
        raise ValueError(
            "historical checker argument is outside the trial or follows a link"
        )
    return joined


def baseline_path(value, workspace):
    """Allow the scaffolded record outside the repository or a canonical project record."""
    sandbox_record = workspace.parent / BASELINE_DIRECTORY / "record.json"
    if value in (BASELINE_RECORD, str(sandbox_record)):
        if sandbox_record.resolve() != sandbox_record:
            raise ValueError("historical baseline follows a link")
        return sandbox_record
    return project_path(value, workspace, workspace)


def baseline_name(value, workspace):
    path = baseline_path(value, workspace)
    return (
        path.relative_to(workspace).as_posix()
        if path.is_relative_to(workspace)
        else BASELINE_RECORD
    )


def select_history(case, arguments, workspace=None):
    """Accept a patch for the named range only when the fixture requires sync history."""
    if HISTORY <= ROUTES[case].helpers:
        return history_range(arguments, workspace)
    return None


def model_path(case, raw, working, workspace):
    path = project_path(raw, working, workspace)
    expected = ROUTES[case].model
    if expected.endswith("/"):
        if path.parent != workspace / expected or path.suffix != ".lean":
            raise ValueError("Lean checker must identify a model in the trial project")
    elif path != workspace / expected:
        raise ValueError("checker does not identify the case's model")
    return path


def checked_helper(case, workspace, plugin, interpreter, arguments):
    """Admit a known checker operation and bind its case-specific targets."""
    selected = select_helper(case, workspace, plugin, interpreter, arguments)
    if selected is None:
        return None
    helper, args = selected
    if not args:
        raise ValueError("historical checker invocation is missing its target")
    name = helper.name
    if name in {"kani.py", "tlc.py"} and args == ("ready",):
        # Let setup.sh check prerequisites inside the sandbox without recording proof evidence.
        return None
    if name == "lean-check.sh":
        if project_path(args[0], workspace, workspace) != workspace / "lean":
            raise ValueError("Lean checker must use the case's Lake project")
        if "--freeze" in args[1:]:
            return None
        for file in args[1:]:
            model_path(case, file, workspace / "lean", workspace)
    elif name in KANI_CHECKERS:
        if name == "kani.py":
            if args[0] != "check":
                raise ValueError("historical Kani invocation needs the check operation")
            args = args[1:]
            if args[:1] == ("--",):
                args = args[1:]
            if not args:
                raise ValueError("historical Kani invocation needs a crate")
        crates = (
            {workspace, workspace / "fuzz"}
            if case == "kani-record-codec"
            else {workspace}
        )
        if project_path(args[0], workspace, workspace) not in crates:
            raise ValueError("Kani must check a crate in the case fixture")
        if any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:]*", harness)
            for harness in args[1:]
        ):
            raise ValueError("Kani invocation contains an invalid harness")
    elif name in {"tlc-matrix.sh", "tlc.sh", "tlc.py"}:
        if (
            name != "tlc-matrix.sh"
            or project_path(args[0], workspace, workspace)
            != workspace / "tla/Mailbox.matrix"
        ):
            raise ValueError("TLC must use the case matrix")
        if len(args) != 1:
            raise ValueError(
                "historical matrix evidence covers the entire configured matrix"
            )
    elif name == "mutate.py":
        mutation = project_path(args[0], workspace, workspace)
        model_path(
            case,
            str(
                mutation.with_suffix(
                    ".lean"
                    if case.startswith("lean-")
                    else ".rs"
                    if case.startswith("kani-")
                    else ".tla"
                )
            ),
            workspace,
            workspace,
        )
        if len(args) != 1 or mutation.suffix != ".mutations":
            raise ValueError("mutation replay needs the case's mutation inventory")
    elif name == "baseline.py":
        record = baseline_path(args[1], workspace)
        if record.is_relative_to(workspace) and (
            any(part.startswith(".") for part in record.relative_to(workspace).parts)
            or record.relative_to(workspace).as_posix() in inputs(case, workspace)
            or record.suffix != ".json"
        ):
            raise ValueError(
                "baseline evidence needs a separate JSON record in the workspace"
            )
        if args[0] == "record":
            if len(args) != 3:
                raise ValueError("baseline evidence needs exactly one case target")
            allowed = {workspace / ROUTES[case].model}
            if case == "lean-receive-window":
                allowed = {workspace / "lean/Model/ReceiveWindow.statements"}
            elif case.startswith("tla-"):
                allowed = {workspace / "tla/Mailbox.matrix"}
            if project_path(args[2], workspace, workspace) not in allowed:
                raise ValueError(
                    "baseline recording does not identify the expected case input"
                )
        elif len(args) != 2:
            raise ValueError("baseline comparison needs one record file")
    elif name == "sync.py":
        model = model_path(case, args[0], workspace, workspace)
        options = args[1:]
        if case == "kani-frame-size" and options and not options[0].startswith("-"):
            companion = project_path(options[0], workspace, workspace)
            if companion != model.with_suffix(".mutations"):
                raise ValueError(
                    "Kani sync companion must be the case mutation inventory"
                )
            options = options[1:]
        for flag, value in zip(options[::2], options[1::2], strict=True):
            if flag == "--source":
                project_path(value, workspace, workspace)
            elif flag != "--name" or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
                raise ValueError("unsupported historical sync argument")
    elif name == "complete.py":
        position = 1 if args[0] == "--json" else 0
        if len(args) <= position:
            raise ValueError("completion is missing its model")
        model_path(case, args[position], workspace, workspace)
        check_completion(args[position + 1 :], workspace)
    else:
        return None
    return selected


def check_completion(options, workspace):
    operands = {
        "--fix": 1,
        "--reach": 1,
        "--no-reach": 1,
        "--no-contract": 1,
        "--baseline": 2,
        "--contract": 2,
    }
    switches = {"--json", "--new", "--no-fixes"}
    index = 0
    while index < len(options):
        flag = options[index]
        if flag in switches:
            index += 1
            continue
        count = operands.get(flag)
        if count is None or index + count >= len(options):
            raise ValueError("unsupported historical completion option")
        values = options[index + 1 : index + count + 1]
        if any(not value or value.startswith("-") for value in values):
            raise ValueError("missing historical completion option value")
        if flag in {"--baseline", "--contract"}:
            project_path(values[0], workspace, workspace)
            if not re.fullmatch(r"[0-9a-f]{64}", values[1]):
                raise ValueError("completion evidence requires a SHA-256 digest")
        elif flag == "--fix" and not re.fullmatch(r"[a-f0-9]{7,40}", values[0]):
            raise ValueError("completion fix must name a Git object")
        index += count + 1
