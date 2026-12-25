#!/usr/bin/env python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Run the text reader and the comparison of MIR on whole crates, where Cargo and imports decide what a build has."""

import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "skills/formal-verify/scripts"))
import kani_swaps

PACKAGE = """[package]
name = "{name}"
version = "0.1.0"
edition = "2021"
"""

# The files of each crate. In every one `top()` is 200 in the crate that ships and 100 in Kani's build.
CRATES = {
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
    "an item of Kani's own hides one from a glob import": {
        "Cargo.toml": PACKAGE.format(name="app"),
        "src/lib.rs": """\
mod shipped { pub fn limit() -> u8 { 200 } }
#[cfg(kani)]
mod model { pub fn limit() -> u8 { 100 } }
#[allow(unused_imports)]
use shipped::*;
#[cfg(kani)]
use model::limit;

pub fn top() -> u8 { limit() }
""",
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
        "src/lib.rs": """\
#[cfg(not(model))]
pub fn limit() -> u8 { 200 }
#[cfg(model)]
pub fn limit() -> u8 { 100 }

pub fn top() -> u8 { limit() }
""",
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


def printed(script, crate, *arguments):
    """Return what a script beside this one prints for a crate."""
    done = subprocess.run(
        [sys.executable, str(HERE / script), str(crate), *arguments],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.splitlines() + done.stderr.splitlines()[-3:]


def run(files):
    """Return what the reader and the comparison print for the files of a crate."""
    with tempfile.TemporaryDirectory() as temporary:
        crate = Path(temporary).resolve()
        for file, text in files.items():
            path = crate / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        swaps = kani_swaps.find(
            [crate / file for file in files if file.endswith(".rs")]
        )
        shown = {
            "the reader": [
                f"{swap.path.relative_to(crate)}:{swap.line}: {swap.shown}"
                for swap in swaps
            ]
        }
        for how in "check", "builds":
            shown[f"compare.py --from {how}"] = printed(
                "compare.py", crate, "--from", how
            )
            shown[f"kani_only.py {how}"] = printed("kani_only.py", crate, how)
        return shown


def main():
    with ThreadPoolExecutor() as pool:
        for title, shown in zip(CRATES, pool.map(run, CRATES.values())):
            print(title)
            for source, found in shown.items():
                for line in found or ["nothing"]:
                    print(f"    {source:24} {line}")


if __name__ == "__main__":
    main()
