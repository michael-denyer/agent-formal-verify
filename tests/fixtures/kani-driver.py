import json
import os
import pathlib
import re
import sys

args = sys.argv[1:]
trace = os.environ.get("TASK_TRACE")
base = pathlib.Path(trace).parent
config = json.loads((base / "driver.json").read_text())
with open(trace, "a") as log:
    log.write(" ".join(args) + "\n")
if args[0] == "metadata":
    manifest = pathlib.Path(args[args.index("--manifest-path") + 1])
    print(
        json.dumps(
            config.get(
                "cargoMetadata",
                {
                    "version": 1,
                    "workspace_root": str(manifest.parent),
                    "target_directory": str(manifest.parent / "target"),
                    "packages": [
                        {
                            "source": None,
                            "manifest_path": str(manifest),
                            "dependencies": [],
                            "targets": [{"kind": ["lib"]}],
                        }
                    ],
                },
            )
        )
    )
    sys.exit(config.get("cargoMetadataStatus", 0))
kani_home = os.environ.get("KANI_HOME")
bundle_home = pathlib.Path(__file__).resolve().parents[2]
if config.get("expectResolvedHome") and kani_home != str(bundle_home):
    sys.exit(f"KANI_HOME is {kani_home!r}, expected the resolved {bundle_home}")
library_path = (
    os.environ.get("DYLD_FALLBACK_LIBRARY_PATH")
    if sys.platform == "darwin"
    else os.environ.get("LD_LIBRARY_PATH")
)
if "expectLibraryPath" in config and library_path != config["expectLibraryPath"]:
    sys.exit(
        f"loader path is {library_path!r}, expected {config['expectLibraryPath']!r}"
    )
if args == ["--version"]:
    print(f"Kani Rust Verifier {config['version']} (cargo plugin)\nCBMC 6.11.0")
    sys.exit()
target = pathlib.Path(args[args.index("--target-dir") + 1])
crate = pathlib.Path(args[args.index("--manifest-path") + 1]).parent
if "--only-codegen" in args:
    if "listError" in config:
        sys.exit(config["listError"])
    if config.get("deleteDriverAfterList"):
        (pathlib.Path(kani_home) / f"kani-{config['version']}/bin/kani-driver").unlink()
    target.mkdir(parents=True, exist_ok=True)
    harnesses = config["harnesses"]

    def start_line(name, source):
        # Kani names the line where the harness's item starts; the fixture takes the line of `fn <name>`.
        path = crate / source
        leaf = name.rsplit("::", 1)[-1]
        lines = path.read_bytes().decode().split("\n") if path.is_file() else []
        return next(
            (
                number
                for number, line in enumerate(lines, 1)
                if re.search(rf"\bfn\s+{re.escape(leaf)}\b", line)
            ),
            1,
        )

    if config.get("record", True):
        record = target / "kani/fixture/debug/libfixture.d"
        record.parent.mkdir(parents=True, exist_ok=True)
        # Cargo always records a source, and a fixture's crate can have none of its own.
        generated = target / "generated.rs"
        generated.touch()
        # An editor's lock link names no file, so rustc cannot have read one.
        sources = [
            generated,
            *(p for p in (crate / "src").rglob("*.rs") if p.is_file()),
        ]
        record.write_text(
            f"{record.with_suffix('.rlib')}: "
            + " ".join(str(path).replace(" ", "\\ ") for path in sources)
            + "\n"
        )

    # Kani compiles one program for each harness. The fixture's is the table that goto-instrument would print for it.
    def program(name):
        path = target / f"{name.replace('::', '.')}.symtab.out"
        path.write_text(
            "".join(
                f"Symbol......: _RN{line}\nLocation....: file {file} line {line} column 1 function f\n"
                for file, line in config.get("reaches", {}).get(name, [])
            )
        )
        return str(path)

    metadata = config.get(
        "metadata",
        {
            "proof_harnesses": [
                {
                    "pretty_name": name,
                    "original_file": (
                        source := config.get("harnessSources", {}).get(
                            name, "src/lib.rs"
                        )
                    ),
                    "original_start_line": start_line(name, source),
                    "goto_file": program(name),
                    "attributes": {"kind": "Proof", "unwind_value": bound},
                }
                # A file that two module declarations or two targets load compiles each harness once for each.
                for name, bound in harnesses.items()
                for _ in range(config.get("harnessCopies", {}).get(name, 1))
            ]
        },
    )
    (target / "crate.kani-metadata.json").write_text(json.dumps(metadata))
else:
    playback = "--concrete-playback" in args
    mutated = (crate / "src/lib.rs").is_file() and (
        crate / "src/lib.rs"
    ).read_text().startswith("const STEP: u8 = 2;")
    if config.get("compileError") and mutated:
        print("error: compilation failed")
        sys.exit(1)
    if mutated and any(
        (crate / path).exists() for path in config.get("excludedCrateFiles", [])
    ):
        sys.exit("Cargo build output was copied")
    for relative, contents in (
        config.get("requiredCrateFiles", {}) if mutated else {}
    ).items():
        path = crate / relative
        if not path.is_file() or path.read_text() != contents:
            sys.exit(f"missing or changed crate input: {relative}")
    report_file = base / (
        "baseline.json"
        if not mutated and (base / "baseline.json").is_file()
        else "report.json"
    )
    report = json.loads(report_file.read_text())
    if report_file.name == "baseline.json":
        report["verification_results"]["results"][0]["harness_id"] = args[
            args.index("--harness") + 1
        ]
    if "--export-json" in args:
        pathlib.Path(args[args.index("--export-json") + 1]).write_text(
            json.dumps(report)
        )
    if "log" in config:
        print(pathlib.Path(config["log"]).read_text(), end="")
    print(f"Kani fixture check {'with' if playback else 'without'} concrete playback")
    if config.get("deleteDriverAfterCheck"):
        (pathlib.Path(kani_home) / f"kani-{config['version']}/bin/kani-driver").unlink()
    if playback and "playbackExit" in config:
        sys.exit(config["playbackExit"])
    if playback:
        print("Concrete playback unit test fixture")
    sys.exit(
        1 if report["verification_results"]["results"][0]["status"] == "Failure" else 0
    )
