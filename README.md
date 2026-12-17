# Agent formal verify

![Agent formal verify: model protocols with TLA+ and TLC, prove invariants with Lean 4, and check bounded Rust with Kani.](assets/formal-verify-header.png)

<!-- Proportional badge widths use 93.25%; nine equal gaps fill the remaining 6.75%. Keep the row contiguous to avoid extra whitespace. -->
<p>
<a href="https://github.com/michael-denyer/agent-formal-verify/actions/workflows/ci.yml"><img src="https://github.com/michael-denyer/agent-formal-verify/actions/workflows/ci.yml/badge.svg" alt="CI" width="8.91%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="CHANGES.md"><img src="https://img.shields.io/github/package-json/v/michael-denyer/agent-formal-verify?color=0969DA" alt="Version" width="9.5%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--only-6B7280" alt="License: GPL-3.0-only" width="12.87%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="#claude-code"><img src="https://img.shields.io/badge/Claude%20Code-plugin-D97757" alt="Claude Code plugin" width="12.07%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="#codex"><img src="https://img.shields.io/badge/Codex-plugin-10A37F" alt="Codex plugin" width="8.71%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="#pi"><img src="https://img.shields.io/badge/Pi-package-7C3AED" alt="Pi package" width="7.33%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="#opencode"><img src="https://img.shields.io/badge/OpenCode-plugin-211E1E" alt="OpenCode plugin" width="10.89%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="https://github.com/tlaplus/tlaplus"><img src="https://img.shields.io/badge/TLA%2B-TLC-2E6DB4" alt="TLA+ and TLC" width="6.93%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="https://lean-lang.org"><img src="https://img.shields.io/badge/Lean%204-proofs-0F9D9A" alt="Lean 4" width="9.11%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="https://github.com/model-checking/kani"><img src="https://img.shields.io/badge/Kani-Rust-B7410E" alt="Kani" width="6.93%"></a>
</p>

Agent formal verify is a coding-agent skill for Claude Code, Codex, Pi, OpenCode and Antigravity. It runs local verification tools on risky parts of your codebase to find bugs that unit tests miss and prove that critical code rules hold. It implements the targeted formal-verification method [promoted by Boris Cherny](https://x.com/bcherny/status/2102543349102338309).

You do not need to know formal verification tools to use it. The agent reads your code, picks the right local checker, explains every finding in your code's own terms and gives you commands to run the checks again.

## What it does

![What agent-formal-verify does: find hidden bugs, prove critical rules, test fixes safely and add lasting checks. Outputs include exact file and line locations, a reproducible bug test, repeatable recheck commands and listed assumptions.](assets/formal-verify-what-it-does.png)

- **Find bugs that unit tests miss.** The agent checks for deadlocks, lost wakeups, shutdown races, double-frees, off-by-one errors, integer overflows, panics and broken parsers or state machines. In Rust crates, it can also turn existing fuzz and property tests into exhaustive bounded checks that reach branches behind magic headers or checksums.
- **Prove that critical rules hold.** The agent checks every thread ordering at small sizes, checks every input up to a size limit on compiled Rust code or proves an arithmetic or state rule for every valid input. It plants deliberate bugs and replays past bug fixes from Git history to confirm each check catches mistakes.
- **Trace failures and test fixes on a copy.** When a check fails, the agent maps each step to source lines, checks whether shipped settings can reach the bug and tries to reproduce it. It tests any proposed fix on a temporary copy. For Lean and Rust, it also checks that the fix keeps the same output on valid inputs outside the bug. It edits production code only when you ask.
- **Add lasting tests, checks and optional CI.** Each run leaves runnable verification files and bug-regression checks in your repository. When you request a fix, the agent adds a reproducing test and keeps the code and model in sync. It updates existing testing docs and adds CI jobs on request or where CI already runs models. On later runs, it reads Git commits to keep existing checks aligned with changed code.

## What kinds of code it checks

| Problem in your code | What the agent checks | Tool used |
| --- | --- | --- |
| Concurrent code, locks, queues, shutdown, retries, leases or multi-process messaging | Every ordering of steps at configured small sizes for deadlocks, lost wakeups and resource ownership bugs | TLA+ with TLC or everystate |
| Tricky arithmetic, window bounds, offsets, encoders or sequential state transitions in any language | A mathematical proof that the rule holds for every valid input under stated hypotheses | Lean 4 |
| Rust functions with overflow risk, slicing, panics, `unsafe` blocks or fuzz targets | Compiled production Rust code for every input within stated input and loop limits | Kani |
| A real run recorded from your program | Whether your protocol model permits the exact sequence of operations your program produced | TLA+ trace check |

Code that combines concurrency with non-trivial arithmetic can use TLA+ for the thread orderings and Lean 4 for the arithmetic.

## How a run works

![Workflow overview: recheck existing models against source changes, choose targets and tools across TLA+, Lean 4 and Kani, rerun checks and mutations, compare recorded guarantees, trace failures to source, reproduce reachable bugs, fix on request and output recheck commands and optional model CI.](assets/formal-verify-overview-v4.png)

1. **Pick what to check.** If the repository already has models or Rust proofs, the agent reads the Git commits since the last check and records what those checks guarantee before editing anything. For new areas, it scans your codebase for hand-written protocols, risky arithmetic and bounded Rust functions.
2. **Check the code and test the checks.** The agent writes or updates the checks and reruns every checker itself. It plants deliberate bugs to confirm each property catches mistakes and compares the result against recorded guarantees. You can also opt in to a separate reviewer agent that reads the code without the modelling report and looks for bugs that still pass.
3. **Follow failures back to the code.** For any failure, the agent reports the exact `file:line` sequence, checks whether shipped settings can reach the bug and tries to reproduce it. It checks proposed fixes on a temporary copy and leaves production code untouched unless you ask for fixes.
4. **Report in plain terms and leave rerun commands.** The agent writes every report for a developer who knows the codebase and has never used TLA+, Lean or Kani. It leads with what goes wrong in the code and states what a pass proves. It lists all sizes, assumptions and unchecked areas, and ends with commands to rerun the checks.

### What it does not do

- It does not prove an entire program bug-free. A passing check establishes only its stated properties under the reported sizes and assumptions.
- It does not check weak memory ordering below a mutex. Keep ThreadSanitizer or your language's race detector alongside these checks.
- It does not edit production code, commit changes or open pull requests unless you ask.

For the technical architecture, integrity gates, evidence audits and trust boundaries, see [How it works](docs/how-it-works.md).

## Install

### Claude Code

Run in Claude Code:

```text
/plugin marketplace add michael-denyer/agent-formal-verify
/plugin install agent-formal-verify@agent-formal-verify
```

### Codex

Run in your terminal:

```shell
codex plugin marketplace add michael-denyer/agent-formal-verify
codex plugin add agent-formal-verify@agent-formal-verify
```

### Pi

Run in your terminal:

```shell
pi install npm:agent-formal-verify
```

To install from Git instead, run `pi install git:github.com/michael-denyer/agent-formal-verify`.

### OpenCode

OpenCode requires version 2.2 or later. Run in your terminal:

```shell
opencode plugin add agent-formal-verify
```

To install from Git instead, run `opencode plugin add 'git+https://github.com/michael-denyer/agent-formal-verify.git'`.

### Antigravity

Clone or check out the repository, then run in your terminal:

```shell
agy plugin install /absolute/path/to/agent-formal-verify
```

### One-time tool setup

Run `setup` once to prepare Java, Python, TLC, elan, Lean, Rust and Kani. In Claude Code, run `/agent-formal-verify:setup`. In Codex, request the plugin's `setup` skill. In Pi, run `/skill:setup`. In OpenCode or Antigravity, request the `setup` skill. Setup reuses installed prerequisites and needs no target repository.

For local checkouts, skills-only installations and plugin updates, see [the reference guide](docs/reference.md#shared-installation).

## Try it

Invoke `formal-verify` in any repository. In Claude Code, run `/agent-formal-verify:formal-verify`. In Codex, type `$formal-verify` or request the plugin's `formal-verify` skill. In Pi, run `/skill:formal-verify`. In OpenCode or Antigravity, request the `formal-verify` skill.

Example requests on your own codebase:

- "Use formal-verify to check our worker queue shutdown for deadlocks or lost wakeups."
- "Use formal-verify to check this Rust frame decoder for panics, overflows and out-of-bounds slices."
- "Use formal-verify to recheck our existing models against commits since the last run."

To try the bundled bounded queue in a scratch directory before running on your own code, follow the [first-run walkthrough](skills/formal-verify/references/first-run.md). It walks through checking a queue claim guard, confirming that deliberate bugs fail, testing a missing tool and inspecting the [deliverables](skills/formal-verify/references/first-run.md#what-you-receive) that stay in your project.

## Privacy and local execution

All verification runs locally on your machine. The plugin configures no MCP servers or automatic hooks, requires no credentials and collects no telemetry. The coding agent sends selected source excerpts, models and check results to your configured model provider. See [data handling](docs/reference.md#data-handling) and [tool setup](skills/formal-verify/references/setup.md) for how setup verifies and caches each tool.

## Documentation

| Document | What it covers |
| --- | --- |
| [How it works](docs/how-it-works.md) | Verification engines, integrity gates, mutation and baseline checks, Lean audits, counter-examples, fix equivalence and trust boundaries |
| [Reference](docs/reference.md) | Host commands, local and skills-only installs, updates, tool pins, helper exit codes, data handling and CI |
| [First-run walkthrough](skills/formal-verify/references/first-run.md) | Hands-on bounded-queue example, direct helper commands and project deliverables |
| [Glossary](GLOSSARY.md) | Definitions of verification and plugin terms |
| [Verification workflow](skills/formal-verify/SKILL.md) | Operational instructions the agent follows |
| [Release history](CHANGES.md) | Version changelog |
| [Contributing](CONTRIBUTING.md) | Local development checks, test suites and pull request rules |
| [Agent instructions](AGENTS.md) | Automated commands and release rules for coding agents |

## Contributing

Bug reports, documentation fixes and runtime improvements are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for development checks and pull requests.

## License

Copyright (c) 2026 Michael Denyer. Licensed under the [GNU General Public License, version 3](LICENSE), SPDX identifier `GPL-3.0-only`.
