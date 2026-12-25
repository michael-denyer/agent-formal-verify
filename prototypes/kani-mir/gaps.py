#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run the text reader, the trial of a rule for it, and both comparisons of MIR on constructed crates.

In most of them Kani compiles other code than the crate ships. Four of them hold harnesses that claim something false
about the shipped code, and a test that shows it in a release build. For those the output has the lines of the checker
and of the test.
"""

import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "skills/formal-verify/scripts"
sys.path.insert(0, str(SCRIPTS))
import kani_swaps
import own_items

PACKAGE = """[package]
name = "{name}"
version = "0.1.0"
edition = "2021"
"""

UNSTABLE = """
[package.metadata.kani.unstable]
function-contracts = true
loop-contracts = true
mem-predicates = true
"""

ALIASED = """\
#[cfg(not(model))]
pub fn limit() -> u8 { 200 }
#[cfg(model)]
pub fn limit() -> u8 { 100 }

pub fn top() -> u8 { limit() }
"""

# The files of each crate, first the manifest of the package to compare. Where the package has a function `top`, that is
# 200 in the crate that ships and 100 in Kani's build.
CRATES = {
    "the probe": {
        "Cargo.toml": PACKAGE.format(name="probe"),
        "src/lib.rs": (HERE / "probe.rs").read_text(encoding="utf-8"),
    },
    "items of Kani's own inside items that ship": {
        "Cargo.toml": PACKAGE.format(name="items"),
        "src/lib.rs": (HERE / "items.rs").read_text(encoding="utf-8"),
    },
    "stand-ins for Kani that shipped code does not mention": {
        "Cargo.toml": PACKAGE.format(name="standins"),
        "src/lib.rs": (HERE / "standins.rs").read_text(encoding="utf-8"),
    },
    "a debug assertion that can return from the function": {
        "Cargo.toml": PACKAGE.format(name="early-return"),
        "src/lib.rs": (HERE / "early_return.rs").read_text(encoding="utf-8"),
    },
    "contracts and other annotations, which change nothing": {
        "Cargo.toml": PACKAGE.format(name="annotated") + UNSTABLE,
        "src/lib.rs": (HERE / "annotated.rs").read_text(encoding="utf-8"),
    },
    "a program": {
        "Cargo.toml": PACKAGE.format(name="app"),
        "src/main.rs": """\
fn top() -> u8 {
    #[cfg(kani)]
    return 100;
    #[cfg(not(kani))]
    return 200;
}

fn main() { println!("{}", top()); }
""",
    },
    "a member of a workspace, where the compiler's paths start at the workspace": {
        "member/Cargo.toml": PACKAGE.format(name="member"),
        "member/src/lib.rs": """\
pub fn top() -> u8 {
    if cfg!(kani) { 100 } else { 200 }
}
""",
        "Cargo.toml": '[workspace]\nresolver = "2"\nmembers = ["member"]\n',
    },
    "a build script sets an alias for Kani": {
        "Cargo.toml": PACKAGE.format(name="app"),
        "build.rs": """\
fn main() {
    if std::env::var_os("CARGO_CFG_KANI").is_some() {
        println!("cargo::rustc-cfg=model");
    }
}
""",
        "src/lib.rs": ALIASED,
    },
    "a build script sets an alias for Kani with cfg_aliases!, a package of the local registry": {
        "Cargo.toml": PACKAGE.format(name="app")
        + """
[build-dependencies]
cfg_aliases = "0.2"
""",
        "build.rs": """\
fn main() {
    cfg_aliases::cfg_aliases! { model: { any(kani, loom) } }
}
""",
        "src/lib.rs": ALIASED,
    },
    "Cargo.toml chooses another dependency for Kani": {
        "Cargo.toml": PACKAGE.format(name="app")
        + """
[target.'cfg(not(kani))'.dependencies]
near = { path = "near" }
[target.'cfg(kani)'.dependencies]
near-model = { path = "model" }
""",
        "src/lib.rs": """\
#[cfg(kani)]
extern crate near_model as near;

pub fn top() -> u8 { near::limit() }
""",
        "near/Cargo.toml": PACKAGE.format(name="near"),
        "near/src/lib.rs": "pub fn limit() -> u8 { 200 }\n",
        "model/Cargo.toml": PACKAGE.format(name="near-model"),
        "model/src/lib.rs": "pub fn limit() -> u8 { 100 }\n",
    },
}


def printed(*command):
    """Return what a command prints."""
    done = subprocess.run(
        [str(each) for each in command], capture_output=True, text=True, check=False
    )
    return done.stdout.splitlines() + done.stderr.splitlines()[-3:]


def run(files):
    """Return what each check prints for the files of a crate."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        for file, text in files.items():
            path = root / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        crate = (root / next(iter(files))).parent
        sources = [root / file for file in files if file.endswith(".rs")]
        shown = {
            "the reader": [
                f"{swap.path.relative_to(root)}:{swap.line}: {swap.shown}"
                for swap in kani_swaps.find(sources)
            ],
            "own_items.py": [
                f"{path.relative_to(root)}:{line}: {why}: {text}"
                for path, line, why, text in sorted(own_items.find(sources))
            ],
        }
        for how in "check", "builds":
            shown[f"compare.py --from {how}"] = printed(
                sys.executable, HERE / "compare.py", crate, "--from", how
            )
            shown[f"kani_only.py {how}"] = printed(
                sys.executable, HERE / "kani_only.py", crate, how
            )
        if "fn shipped()" in files.get("src/lib.rs", ""):
            # The harnesses claim what the test refutes.
            shown["kani.py check"] = printed(
                sys.executable, SCRIPTS / "kani.py", "check", crate
            )
            tests = printed(
                "cargo",
                "test",
                "--release",
                "--offline",
                "--lib",
                "--manifest-path",
                crate / "Cargo.toml",
            )
            shown["cargo test"] = [each for each in tests if each.startswith("test ")]
        return shown


def main():
    without_code = False
    with ThreadPoolExecutor() as pool:
        for title, shown in zip(CRATES, pool.map(run, CRATES.values())):
            print(title)
            for source, found in shown.items():
                for line in found or ["nothing"]:
                    print(f"    {source:24} {line}")
                    without_code |= bool(re.search(r"under Kani: *(\(|$)", line))
    if without_code:
        sys.exit("a line of a comparison shows no code")


if __name__ == "__main__":
    main()
