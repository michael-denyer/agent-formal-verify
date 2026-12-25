#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
# Real Kani regressions for harnesses and mutation builds.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
scripts=$ROOT/skills/formal-verify/scripts
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# shellcheck source=tests/lib.sh
source "$ROOT/tests/lib.sh"

for layout in standalone workspace; do
  p=$work/$layout/project
  mkdir -p "$p/proof/src" "$p/logic/src" "$p/../shared/src" "$p/../optional/src"
  mkdir -p "$p/.cargo" "$p/proof/.cargo"
  printf '[env]\nAFV_WORKSPACE_CONFIG="workspace"\n' > "$p/.cargo/config.toml"
  printf 'AFV_CONFIG_FILE={value="../resource.txt", relative=true}\n' >> "$p/.cargo/config.toml"
  printf 'resource outside every copied package\n' > "$p/../resource.txt"
  printf '[env]\nAFV_CRATE_CONFIG="crate"\n' > "$p/proof/.cargo/config.toml"
  if [ "$layout" = workspace ]; then
    cat > "$p/Cargo.toml" <<'EOF'
[workspace]
members = ["proof", "logic"]
resolver = "2"
[workspace.package]
version = "0.1.0"
edition = "2021"
[workspace.dependencies]
logic = { path = "logic" }
EOF
    cat > "$p/proof/Cargo.toml" <<'EOF'
[package]
name = "proof"
version.workspace = true
edition.workspace = true
[dependencies]
logic.workspace = true
EOF
  else
    cat > "$p/proof/Cargo.toml" <<'EOF'
[package]
name = "proof"
version = "0.1.0"
edition = "2021"
[dependencies]
logic = { path = "../logic" }
EOF
  fi
  printf 'optional = { path = "../../optional", optional = true }\n' >> "$p/proof/Cargo.toml"
  cat > "$p/logic/Cargo.toml" <<'EOF'
[package]
name = "logic"
version = "0.1.0"
edition = "2021"
[dependencies]
shared = { path = "../../shared" }
EOF
  printf '[package]\nname="shared"\nversion="0.1.0"\nedition="2021"\n' > "$p/../shared/Cargo.toml"
  printf 'pub fn step(n: u8) -> u8 { n.saturating_add(1) }\n' > "$p/../shared/src/lib.rs"
  printf '[package]\nname="optional"\nversion="0.1.0"\n' > "$p/../optional/Cargo.toml"
  touch "$p/../optional/src/lib.rs"
  printf 'pub fn step(n: u8) -> u8 { shared::step(n) }\n' > "$p/logic/src/lib.rs"
  mkdir -p "$p/proof/src/target"
  printf 'pub use logic::step;\n' > "$p/proof/src/target/mod.rs"
  cat > "$p/proof/src/lib.rs" <<'EOF'
const _: &str = env!("AFV_WORKSPACE_CONFIG");
const _: &str = env!("AFV_CRATE_CONFIG");
const _: &str = include_str!(env!("AFV_CONFIG_FILE"));
#[cfg(kani)]
mod unrelated;
mod target;
pub fn step(n: u8) -> u8 { target::step(n) }
#[cfg(kani)]
mod proofs {
    #[kani::proof]
    #[kani::unwind(2)]
    fn increments() {
        let n: u8 = kani::any();
        kani::assume(n < 255);
        assert!(super::step(n) > n);
        kani::cover!(n == 254);
    }
}
EOF
  cat > "$p/proof/src/unrelated.rs" <<'EOF'
#[kani::proof]
#[kani::unwind(2)]
fn another_file() {
    let n: u8 = kani::any();
    kani::assume(n < 255);
    assert!(n + 1 > n);
    kani::cover!(n == 254);
}
EOF
  printf 'mutation no increment\ndetects proofs::increments\n- target::step(n)\n+ n\n' > "$p/proof/src/lib.mutations"
  printf 'existing list report\n' > "$p/proof/kani-list.json"
  bash "$scripts/kani-check.sh" "$p/proof" > "$work/check-one" &
  first=$!
  bash "$scripts/kani-check.sh" "$p/proof" > "$work/check-two" &
  second=$!
  wait "$first"
  wait "$second"
  grep -q '^SUMMARY 2 of 2 harnesses passed$' "$work/check-one"
  grep -q '^SUMMARY 2 of 2 harnesses passed$' "$work/check-two"
  python3 "$scripts/mutate.py" "$p/proof/src/lib.mutations" | tee "$work/result"
  grep -q '^DETECTED no increment: assertion Failure:' "$work/result"
  grep -q '^SUMMARY 1 of 1 mutations detected$' "$work/result"
  grep -qF 'target::step(n)' "$p/proof/src/lib.rs"
  grep -qx 'existing list report' "$p/proof/kani-list.json"
  if [ -f "$p/../shared/Cargo.lock" ] || [ -f "$p/../optional/Cargo.lock" ]; then
    echo 'FAIL mutation discovery wrote a lockfile into a dependency'
    exit 1
  fi
  # A second harness in this file still requires its own mutation.
  cat >> "$p/proof/src/lib.rs" <<'EOF'
#[cfg(kani)]
#[kani::proof]
#[kani::unwind(2)]
fn same_file() {
    let n: u8 = kani::any();
    kani::assume(n < 255);
    assert!(n + 1 > n);
    kani::cover!(n == 254);
}
EOF
  rejected python3 "$scripts/mutate.py" "$p/proof/src/lib.mutations" > "$work/coverage"
  grep -q '^UNCOVERED same_file$' "$work/coverage"
  if grep -q '^UNCOVERED unrelated::' "$work/coverage"; then
    echo 'FAIL unrelated files contributed to coverage'
    exit 1
  fi
done
echo 'ok: Rust mutations preserve dependencies and Cargo config; coverage belongs to its source file'

p=$work/verdicts
mkdir -p "$p/src"
printf '[package]\nname="verdicts"\nversion="0.1.0"\nedition="2021"\n' > "$p/Cargo.toml"
cat > "$p/src/lib.rs" <<'EOF'
#[cfg(kani)]
mod proofs {
    fn external() -> u8 { panic!("must be stubbed") }
    fn replacement() -> u8 { 1 }

    #[kani::proof]
    #[kani::unwind(2)]
    #[kani::stub(external, replacement)]
    fn stubbed() {
        assert_eq!(external(), 1);
        kani::cover!(true);
    }

    #[kani::proof]
    #[kani::unwind(2)]
    fn vacuous() {
        let n: u8 = kani::any();
        kani::assume(n < 255);
        let next = n + 1;
        kani::assume(n > 10);
        kani::assume(n < 5);
        assert!(next > 0);
    }

    #[kani::proof]
    #[kani::unwind(2)]
    fn already_broken() {
        let n: u8 = kani::any();
        assert!(n == 7);
    }
}
EOF
bash "$scripts/kani-check.sh" "$p" proofs::stubbed
# A harness whose every check is unreachable must not pass.
rejected bash "$scripts/kani-check.sh" "$p" proofs::vacuous > "$work/vacuous"
grep -q 'no satisfied kani::cover! witness' "$work/vacuous"
# A mutation of implementation code cannot get credit from a harness that already fails.
cat > "$p/src/lib.mutations" <<'EOF'
mutation change the replacement value
detects proofs::already_broken
- fn replacement() -> u8 { 1 }
+ fn replacement() -> u8 { 2 }
EOF
rejected python3 "$scripts/mutate.py" "$p/src/lib.mutations" > "$work/baseline"
grep -q "unmutated Rust harness 'proofs::already_broken' did not pass" "$work/baseline"
if grep -q '^DETECTED ' "$work/baseline"; then
  echo 'FAIL mutation ran before its baseline passed'
  exit 1
fi
echo 'ok: Kani supports stubs and rejects vacuous harnesses and broken mutation baselines'

p=$work/switch
mkdir -p "$p/src"
printf '[package]\nname="switch-harness"\nversion="0.1.0"\nedition="2021"\n' > "$p/Cargo.toml"
cat > "$p/src/lib.rs" <<'EOF'
fn step(x: u8) -> u8 { x + 1 }
#[cfg(kani)]
mod checks {
    #[kani::proof]
    #[kani::unwind(2)]
    fn check() {
        assert_eq!(super::step(1), 2);
        kani::cover!(true);
    }
}
#[cfg(not(kani))]
mod checks {
    #[kani::proof]
    #[kani::unwind(2)]
    fn check() {
        assert_eq!(super::step(1), 3);
        kani::cover!(true);
    }
}
EOF
# Switch which proof compiles by changing its parent guards without touching either proof body.
sed -e 's/#\[cfg(kani)\]/#[cfg(any())]/' -e 's/#\[cfg(not(kani))\]/#[cfg(kani)]/' "$p/src/lib.rs" > "$work/switched.rs"
{
  printf 'mutation switch guards\ndetects checks::check\n'
  sed 's/^/- /' "$p/src/lib.rs"
  sed 's/^/+ /' "$work/switched.rs"
} > "$p/src/lib.mutations"
rejected python3 "$scripts/mutate.py" "$p/src/lib.mutations" > "$work/switch-result"
grep -qx "FAIL mutation 'switch guards' changes Rust harness 'checks::check'" "$work/switch-result"
cat > "$p/src/lib.mutations" <<'MUTATIONS'
mutation skip the addition
detects checks::check
- fn step(x: u8) -> u8 { x + 1 }
+ fn step(x: u8) -> u8 { x }
MUTATIONS
python3 "$scripts/mutate.py" "$p/src/lib.mutations" | tee "$work/switch-control"
grep -q '^DETECTED skip the addition: assertion Failure:' "$work/switch-control"

# A proof about a function that Kani compiles in place of the shipped one says nothing about the shipped one.
p=$work/versions
mkdir -p "$p/src" "$p/.cargo" "$work/shared/src"
printf '[package]\nname="versions"\nversion="0.1.0"\nedition="2021"\n[dependencies]\nshared={path="../shared"}\n' > "$p/Cargo.toml"
# A project can make Cargo leave the project's folder out of the paths in its records, which the checker reads.
printf '[build]\ndep-info-basedir="."\n' > "$p/.cargo/config.toml"
printf '[package]\nname="shared"\nversion="0.1.0"\nedition="2021"\n' > "$work/shared/Cargo.toml"
cat > "$work/shared/src/lib.rs" <<'EOF'
#[cfg(kani)]
pub fn size() -> u8 { 1 }
#[cfg(not(kani))]
pub fn size() -> u8 { 2 }
EOF
cat > "$p/build.rs" <<'EOF'
fn main() {
    if std::env::var_os("CARGO_CFG_KANI").is_some() { println!("cargo::rustc-env=MODEL=1"); }
}
macro_rules! cfg_aliases { ($($names:tt)*) => {}; }
cfg_aliases! {
    model: {
        any(kani, loom)
    }
}
EOF
printf 'pub fn read() -> u8 { 1 }\n' > "$p/src/disk_model.rs"
printf 'pub fn read() -> u8 { 2 }\n' > "$p/src/disk.rs"
cat > "$p/src/lib.rs" <<'EOF'
#![cfg_attr(not(kani), forbid(unsafe_code))]
#[cfg(kani)]
const LIMIT: usize = 4;
#[cfg(not(kani))]
const LIMIT: usize = 1024;
#[cfg(kani)]
pub fn clamp(i: usize, len: usize) -> usize { if i < len { i } else { 0 } }
#[cfg(not(kani))]
pub fn clamp(i: usize, _len: usize) -> usize { i }
pub fn last(len: usize) -> usize { clamp(len, len) }
pub struct Counter(pub u8);
#[cfg(kani)]
impl Counter { pub fn next(&self) -> u8 { self.0 | 1 } }
#[cfg(not(kani))]
impl Counter { pub fn next(&self) -> u8 { self.0 } }
#[cfg_attr(kani, path = "disk_model.rs")]
pub mod disk;
pub fn bounded(i: usize) -> usize { i.min(LIMIT) }
#[cfg(kani)]
fn bounded_stub(_: usize) -> usize { 3 }
#[cfg(debug_assertions)]
pub fn step(x: u8) -> u8 { x.saturating_add(1) }
#[cfg(not(debug_assertions))]
pub fn step(x: u8) -> u8 { x.wrapping_add(1) }
#[cfg(any(windows, all(unix, not(kani))))]
pub fn page() -> u8 { 2 }
#[cfg(all(unix, kani))]
pub fn page() -> u8 { 1 }
#[cfg(kani)]
mod proofs {
    use super::*;
EOF
for proof in 'function|clamp(kani::any(), 3) < 3|' 'caller|last(3) < 3|' 'method|Counter(kani::any()).next() > 0|' \
  'module|disk::read() == 1|' 'dependency|shared::size() == 1|' 'constant|bounded(kani::any()) <= 4|' \
  'stubbed|bounded(kani::any()) == 3|#[kani::stub(bounded, bounded_stub)]' 'debug|step(kani::any()) > 0|' \
  'target|page() == 1|'; do
  IFS='|' read -r name claim stub <<< "$proof"
  printf '    #[kani::proof]\n    #[kani::unwind(2)]\n    %s\n    fn %s() { assert!(%s); kani::cover!(true); }\n' "$stub" "$name" "$claim"
done >> "$p/src/lib.rs"
echo '}' >> "$p/src/lib.rs"
bash "$scripts/kani-check.sh" "$p" proofs::constant proofs::stubbed proofs::debug | tee "$work/versions-result"
diff <(grep '^DIFFERS\|^SUMMARY' "$work/versions-result") - <<'EOF'
DIFFERS ../shared/src/lib.rs:4 under Kani: #[cfg(not(kani))] pub fn size() -> u8 { 2 }
DIFFERS build.rs:2 under Kani: if std::env::var_os("CARGO_CFG_KANI").is_some() { println!("cargo::rustc-env=MODEL=1"); }
DIFFERS build.rs:6 under Kani: model: { any(kani, loom) }
DIFFERS src/lib.rs:5 under Kani: #[cfg(not(kani))] const LIMIT: usize = 1024;
DIFFERS src/lib.rs:9 under Kani: #[cfg(not(kani))] pub fn clamp(i: usize, _len: usize) -> usize { i }
DIFFERS src/lib.rs:15 under Kani: #[cfg(not(kani))] impl Counter { pub fn next(&self) -> u8 { self.0 } }
DIFFERS src/lib.rs:17 under Kani: #[cfg_attr(kani, path = "disk_model.rs")] pub mod disk;
DIFFERS src/lib.rs:24 under Kani: #[cfg(not(debug_assertions))] pub fn step(x: u8) -> u8 { x.wrapping_add(1) }
DIFFERS src/lib.rs:26 under Kani: #[cfg(any(windows, all(unix, not(kani))))] pub fn page() -> u8 { 2 }
SUMMARY 3 of 3 harnesses passed
EOF
for refused in 'function|clamp at src/lib.rs:7|src/lib.rs:9' 'caller|clamp at src/lib.rs:7|src/lib.rs:9' \
  'method|<impl Counter>::next at src/lib.rs:13|src/lib.rs:15' 'module|disk at src/disk_model.rs:1|src/lib.rs:17' \
  'dependency|size at ../shared/src/lib.rs:2|../shared/src/lib.rs:4' 'target|page at src/lib.rs:28|src/lib.rs:26'; do
  IFS='|' read -r name checked shipped <<< "$refused"
  rejected bash "$scripts/kani-check.sh" "$p" "proofs::$name" | tee "$work/versions-result"
  grep -Fq "FAIL proofs::$name checks $checked, which Kani compiles in place of the code that ships at $shipped: " "$work/versions-result"
done
cat > "$p/src/lib.mutations" <<'EOF'
mutation skip the bound
detects proofs::function
- if i < len { i } else { 0 }
+ i
EOF
rejected python3 "$scripts/mutate.py" "$p/src/lib.mutations" > "$work/versions-result"
grep -q '^FAIL proofs::function checks clamp at src/lib.rs:7, which Kani compiles in place of' "$work/versions-result"
echo 'ok: a harness fails when Kani compiles other code for it than the crate ships'

p=$work/order
mkdir -p "$p/src"
printf '[package]\nname="order"\nversion="0.1.0"\nedition="2021"\n' > "$p/Cargo.toml"
cat > "$p/src/lib.rs" <<'EOF'
pub fn next(n: u8) -> u8 { n + 1 }

#[cfg(kani)]
mod proofs {
    #[kani::proof]
    #[kani::unwind(2)]
    fn increments() {
        let n: u8 = kani::any();
        kani::assume(n < 200);
        assert!(super::next(n) > n);
        kani::cover!(n == 199);
    }
}
EOF
cat > "$p/src/lib.mutations" <<'EOF'
mutation no increment
detects proofs::increments
- pub fn next(n: u8) -> u8 { n + 1 }
+ pub fn next(n: u8) -> u8 { n }

mutation same increment
detects proofs::increments
- pub fn next(n: u8) -> u8 { n + 1 }
+ pub fn next(n: u8) -> u8 { 1 + n }

mutation decrement
detects proofs::increments
- pub fn next(n: u8) -> u8 { n + 1 }
+ pub fn next(n: u8) -> u8 { n.wrapping_sub(1) }
EOF
# Every mutation builds in one target directory, so a verdict that reused the previous mutant's build would flip.
rejected python3 "$scripts/mutate.py" "$p/src/lib.mutations" > "$work/order-result"
cut -d: -f1 "$work/order-result" > "$work/order-verdicts"
printf 'DETECTED no increment\nMISSED same increment\nDETECTED decrement\nSUMMARY 2 of 3 mutations detected\n' |
  diff - "$work/order-verdicts"
echo 'ok: each Rust mutation builds its own copy in the shared target directory'

cp "$p/src/lib.mutations" "$work/implementation.mutations"
cat > "$p/src/lib.mutations" <<'EOF'
mutation change the expected result
detects proofs::increments
- super::next(n) > n
+ super::next(n) < n
EOF
rejected python3 "$scripts/mutate.py" "$p/src/lib.mutations" > "$work/detector-result"
grep -qx "FAIL mutation 'change the expected result' changes Rust harness 'proofs::increments'" "$work/detector-result"
mv "$work/implementation.mutations" "$p/src/lib.mutations"
echo 'ok: a compiled Kani harness cannot earn credit by changing its assertion'

# A copy staged after a mutant's build keeps the original's older modification times and must still be rebuilt.
python3 - "$scripts" "$work/order" "$work/freshness" <<'PY'
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import kani

crate, work = Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve()
verifier = kani.Kani()
bounds = kani.discover(crate, work, verifier)
sources = verifier.crate_sources(crate)
name = "proofs::increments"
copies = {}
for label in ("mutant", "original"):
    (work / label).mkdir()
    copies[label] = sources.stage(crate, work / label)
source = copies["mutant"] / "src/lib.rs"
source.write_text(source.read_text().replace("{ n + 1 }", "{ n }"))
assert kani.verify(copies["mutant"], work, verifier, name, bounds[name].unwind).verdict is kani.Verdict.REFUTED
outcome = kani.verify(copies["original"], work, verifier, name, bounds[name].unwind)
assert outcome.verdict is kani.Verdict.PASS, outcome
print("ok: a staged copy older than the last build in its target directory is rebuilt")
PY

# A build script can export an absolute path into its Cargo package and generate sources in that directory.
# Both must name this copy throughout discovery, the baseline and all three mutations.
mv "$p/src/lib.rs" "$p/src/implementation.rs"
mv "$p/src/lib.mutations" "$p/src/implementation.mutations"
cat >> "$p/Cargo.toml" <<'EOF'
build="prepare.rs"
EOF
cat > "$p/prepare.rs" <<'EOF'
fn main() {
    println!("cargo:rerun-if-changed=prepare.rs");
    println!("cargo:rustc-env=IMPLEMENTATION={}/src/implementation.rs", env!("CARGO_MANIFEST_DIR"));
    std::fs::write("src/generated.rs", r#"include!(env!("IMPLEMENTATION"));"#).unwrap();
}
EOF
printf 'include!("generated.rs");\n' > "$p/src/lib.rs"
rejected python3 "$scripts/mutate.py" "$p/src/implementation.mutations" > "$work/build-script-result"
cut -d: -f1 "$work/build-script-result" | diff "$work/order-verdicts" -
test ! -e "$p/src/generated.rs"
echo 'ok: cached build-script paths and generated sources check the current mutation'

# Codegen must select the same standard harnesses as Kani list across Cargo targets.
python3 - "$scripts" "$work/discovery" <<'PY'
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import kani

work = Path(sys.argv[2]).resolve()
crate, dependency = work / "crate", work / "dependency"
for package in (crate, dependency):
    (package / "src").mkdir(parents=True)
    (package / "Cargo.toml").write_text(f'[package]\nname="{package.name}"\nversion="0.1.0"\nedition="2021"\n')
with (crate / "Cargo.toml").open("a") as manifest:
    manifest.write('[dependencies]\ndependency={path="../dependency"}\n')
for package, filename, name in [
    (crate, "src/lib.rs", "library"), (crate, "src/main.rs", "binary"),
    (crate, "src/bin/extra.rs", "extra_binary"), (crate, "tests/integration.rs", "integration"),
    (crate, "examples/demo.rs", "example"), (dependency, "src/lib.rs", "dependency"),
]:
    source = package / filename
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(f'#[cfg(kani)]\n#[kani::proof]\n#[kani::unwind(2)]\nfn {name}() {{ kani::cover!(true); }}\nfn main() {{}}\n')
verifier = kani.Kani()
listed = verifier.run("--manifest-path", str(crate / "Cargo.toml"), "--target-dir", str(work / "list-target"),
                      "list", "--format", "json", cwd=crate)
assert listed.returncode == 0, listed.stdout + listed.stderr
report = json.loads((crate / "kani-list.json").read_text())
expected = {name for names in report["standard-harnesses"].values() for name in names}
assert expected == {"library", "binary", "extra_binary"}, expected
assert set(kani.discover(crate, work / "codegen", verifier)) == expected
print("ok: codegen discovery preserves standard harnesses across targets and dependencies")
PY

# Check the exact companion harness and stub shipped with the solver guide.
p=$ROOT/skills/formal-verify/examples/kani-memchr
bash "$scripts/kani-check.sh" "$p" proofs::memchr_first_match
python3 "$scripts/mutate.py" "$p/src/lib.mutations" | tee "$work/memchr"
grep -Eq '^DETECTED skip the final byte: assertion Failure: "stub agrees with slice membership" at [^;]+$' "$work/memchr"
grep -Eq '^DETECTED return zero for every hit: assertion Failure: "returned byte equals the needle" at [^;]+$' "$work/memchr"
grep -Eq '^DETECTED return the last match: assertion Failure: "no earlier byte matches" at [^;]+$' "$work/memchr"
grep -qx 'SUMMARY 3 of 3 mutations detected' "$work/memchr"

# One bug, two fixes. Before the fix, `claim` accepted a claim on a full window
# (`<=` for `<`). The second fix also refuses a claim with one slot left.
# A harness that compares the fixed `claim`
# with the pre-fix one wherever the window is not full passes on the exact fix
# and fails on the broad one.
p=$work/fix-scope
cp -R "$ROOT/skills/formal-verify/examples/kani-template" "$p"
cat >> "$p/src/lib.rs" <<'EOF'

#[cfg(kani)]
mod fix_scope {
    use super::*;

    fn claim_before_fix(window: u16, state: State) -> Option<State> {
        if state.next <= state.consumed + window {
            Some(State { next: state.next + 1, ..state })
        } else {
            None
        }
    }

    #[kani::proof]
    #[kani::unwind(2)]
    fn claim_changes_only_full_window() {
        let window: u16 = kani::any();
        let state = State { next: kani::any(), consumed: kani::any() };
        kani::assume(window > 0 && window <= 2);
        kani::assume(state.next <= 6 && state.consumed <= 6);
        kani::assume(invariant(window, state));
        kani::assume(!(state.next == state.consumed + window));
        kani::cover!(state.next + 1 == state.consumed + window, "one slot left");
        let fields = |result: Option<State>| result.map(|s| (s.next, s.consumed));
        assert_eq!(fields(claim(window, state)), fields(claim_before_fix(window, state)), "fix changes only a full window");
    }
}
EOF
bash "$scripts/kani-check.sh" "$p" fix_scope::claim_changes_only_full_window
sed -i.orig 's|if state.next < state.consumed + window {|if state.next + 1 < state.consumed + window {|' "$p/src/lib.rs"
grep -qF 'if state.next + 1 < state.consumed + window {' "$p/src/lib.rs"
rejected bash "$scripts/kani-check.sh" "$p" proofs::claim_keeps_invariant > "$work/fix-scope-enabled.out"
grep -Eq '^FAIL proofs::claim_keeps_invariant .*: assertion Failure: "claim enabledness" at [^;]+$' "$work/fix-scope-enabled.out"
rejected bash "$scripts/kani-check.sh" "$p" fix_scope::claim_changes_only_full_window > "$work/fix-scope.out"
grep -Eq '^FAIL fix_scope::claim_changes_only_full_window .*: assertion Failure: "fix changes only a full window" at [^;]+$' "$work/fix-scope.out"
echo 'ok: comparing a fix with the pre-fix function finds a valid input that only an over-broad fix changes'

# Exercise caller substitution and unstubbed result checks, including negative controls.
python3 -B "$ROOT/tests/kani-callers.py"
p=$ROOT/skills/formal-verify/examples/kani-caller
python3 "$scripts/mutate.py" "$p/src/lib.mutations" | tee "$work/caller-mutations"
grep -q '^DETECTED remove frame limit: .*assertion Failure: "callee argument at most 1024"' "$work/caller-mutations"
grep -q '^DETECTED remove offset count limit: .*assertion Failure: "callee argument at most 1024"' "$work/caller-mutations"
grep -q '^DETECTED omit frame header: assertion Failure: "frame exact result and refusal"' "$work/caller-mutations"
grep -q '^DETECTED accept index at count: assertion Failure: "offset exact result and refusal"' "$work/caller-mutations"
grep -qx 'SUMMARY 4 of 4 mutations detected' "$work/caller-mutations"
