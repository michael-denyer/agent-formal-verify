# Agent formal verify

![Banner for Agent formal verify. The plugin finds hidden bugs, proves critical rules and adds lasting checks.](assets/formal-verify-header.png)

<!-- Proportional badge widths use 93.25%; nine equal gaps fill the remaining 6.75%. Keep the row contiguous to avoid extra whitespace. -->
<p>
<a href="https://github.com/michael-denyer/agent-formal-verify/actions/workflows/ci.yml"><img src="https://github.com/michael-denyer/agent-formal-verify/actions/workflows/ci.yml/badge.svg" alt="CI" width="8.91%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="CHANGES.md"><img src="https://img.shields.io/github/package-json/v/michael-denyer/agent-formal-verify?color=0969DA" alt="Version" width="9.5%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--only-6B7280" alt="License: GPL-3.0-only" width="12.87%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="#claude-code"><img src="https://img.shields.io/badge/Claude%20Code-plugin-D97757" alt="Claude Code plugin" width="12.07%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="#codex"><img src="https://img.shields.io/badge/Codex-plugin-10A37F" alt="Codex plugin" width="8.71%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="#pi"><img src="https://img.shields.io/badge/Pi-package-7C3AED" alt="Pi package" width="7.33%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="#opencode"><img src="https://img.shields.io/badge/OpenCode-plugin-211E1E" alt="OpenCode plugin" width="10.89%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="https://github.com/tlaplus/tlaplus"><img src="https://img.shields.io/badge/TLA%2B-TLC-2E6DB4" alt="TLA+ and TLC" width="6.93%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="https://lean-lang.org"><img src="https://img.shields.io/badge/Lean%204-proofs-0F9D9A" alt="Lean 4" width="9.11%"><img src="assets/badge-gap.svg" alt="" width="0.75%"></a><a href="https://github.com/model-checking/kani"><img src="https://img.shields.io/badge/Kani-Rust-B7410E" alt="Kani" width="6.93%"></a>
</p>

Agent formal verify is a plugin for Claude Code, Codex, Pi, OpenCode and Antigravity. It runs TLA+, Lean 4 and Kani on risky parts of your codebase. Those local tools find bugs that unit tests miss and prove that critical rules hold. The plugin implements the targeted formal verification method [that Boris Cherny promoted](https://x.com/bcherny/status/2102543349102338309).

You do not need to know formal verification tools to use it. The agent reads your code and picks the right local checker. It explains every finding with names from your code and gives you commands to run the checks again.

## What it does

![Overview of what Agent formal verify does. It finds hidden bugs, proves critical rules, tests fixes on a copy and adds lasting checks. Outputs include exact file and line locations, a reproducible bug test, repeatable recheck commands and listed assumptions.](assets/formal-verify-what-it-does.png)

- **Find bugs that unit tests miss.** The agent checks for deadlocks, lost wakeups, shutdown races, double frees, index boundary errors, integer overflows, panics and broken parsers or state machines. In Rust crates, it copies assertions from existing fuzz and property tests into bounded Kani checks that reach branches behind fixed headers or checksums.
- **Prove critical rules.** The agent checks every thread ordering at small sizes in TLA+ and every input within stated bounds on compiled Rust code with Kani. In Lean 4, it proves an arithmetic or state rule for every valid input. It inserts deliberate bugs and replays past bug fixes from Git history to confirm each check fails on broken code.
- **Investigate failures.** When a check fails, the agent maps each step to source lines. It checks whether shipped settings reach the bug and tries to reproduce the failure. It tests proposed fixes on a temporary copy. For Lean and Rust, it checks that the fix returns the same output on valid inputs outside the bug. The agent edits production code only when you ask.
- **Maintain checks over time.** Each run saves runnable verification files and regression checks in your repository. When you request a fix, the agent adds a reproducing test and updates both the code and the model. It updates existing testing docs and adds CI jobs on request or where CI runs models. On later runs, it reads Git commits to update existing checks for changed code.

## What kinds of code it checks

| Problem in your code | What the agent checks | Tool used |
| --- | --- | --- |
| Concurrent code, locks, queues, shutdown, retries, leases or messaging between processes | Every ordering of steps at configured small sizes for deadlocks, lost wakeups and resource ownership bugs | TLA+ with TLC or everystate |
| Integer arithmetic, window bounds, offsets, encoders or sequential state transitions in any language | A mathematical proof that the rule holds for every valid input under stated hypotheses | Lean 4 |
| Rust functions with overflow risk, slicing, panics, `unsafe` blocks or fuzz targets | Compiled production Rust code for every input within stated input and loop limits | Kani |
| A recorded run from your program | Whether your protocol model permits the exact sequence of operations your program produced | TLA+ trace check |

Code that combines concurrency with complex arithmetic uses TLA+ for thread orderings and Lean 4 for arithmetic.

## How a run works

![Workflow diagram of a verification run. The agent rechecks existing models against source changes, chooses targets across TLA+, Lean 4 and Kani, reruns checks and mutations and compares recorded guarantees. It maps failures to source lines, reproduces reachable bugs, applies fixes on request and prints rerun commands with optional CI.](assets/formal-verify-overview-v4.png)

1. **Pick what to check.** If the repository has models or Rust proofs, the agent reads the Git commits since the last check. It records what those checks guarantee before editing any file. For new areas, it scans your codebase for custom protocols, complex arithmetic and bounded Rust functions.
2. **Run checks and mutations.** The agent writes or updates the checks and reruns every checker. It inserts deliberate bugs to confirm each property detects faults. It then compares the result against recorded guarantees. An optional reviewer agent reads the code without the modelling report and searches for bugs that still pass.
3. **Map failures to source lines.** For any failure, the agent reports the exact `file:line` sequence. It checks whether shipped settings reach the bug and tries to reproduce the failure. It tests proposed fixes on a temporary copy. The agent edits production code only when you ask.
4. **Write a plain report.** The agent writes every report for a developer who knows the codebase and has never used TLA+, Lean or Kani. It starts with what fails in the code and states what a pass proves. It lists every size limit, assumption and unchecked area. Each report ends with commands to rerun the checks.

### What it does not do

- It does not prove an entire program free of bugs. A passing check establishes only its stated properties under the reported sizes and assumptions.
- It does not check weak memory ordering below a mutex. Keep ThreadSanitizer or your language's race detector alongside these checks.
- It does not edit production code, commit changes or open pull requests unless you ask.

For the architecture, integrity checks, evidence audits and trust model, see [How it works](docs/how-it-works.md).

## Install

### Claude Code

Run these commands in Claude Code:

```text
/plugin marketplace add michael-denyer/agent-formal-verify
/plugin install agent-formal-verify@agent-formal-verify
```

These commands install the current version from GitHub. The Claude plugin directory lists version 0.3.2 and refuses newer ones, because it accepts scripts only from organizations that Anthropic has marked Verified. If claude.ai also syncs the directory copy to your machine, a Claude Code terminal session loads the GitHub version and reports the synced copy as not loaded. Cloud sessions do not use plugins installed on your machine, so they load the directory copy.

### Codex

Run these commands in your terminal:

```shell
codex plugin marketplace add michael-denyer/agent-formal-verify
codex plugin add agent-formal-verify@agent-formal-verify
```

### Pi

Run this command in your terminal:

```shell
pi install npm:agent-formal-verify
```

To install from Git instead, run `pi install git:github.com/michael-denyer/agent-formal-verify`.

### OpenCode

OpenCode requires version 2.2 or later. Run this command in your terminal:

```shell
opencode plugin add agent-formal-verify
```

To install from Git instead, run `opencode plugin add 'git+https://github.com/michael-denyer/agent-formal-verify.git'`.

### Antigravity

Clone or check out the repository, then run this command in your terminal:

```shell
agy plugin install /absolute/path/to/agent-formal-verify
```

### Initial tool setup

Run `setup` once to prepare Java, Python, TLC, elan, Lean, Rust and Kani. In Claude Code, run `/agent-formal-verify:setup`. In Codex, request the plugin's `setup` skill. In Pi, run `/skill:setup`. In OpenCode or Antigravity, request the `setup` skill. Setup reuses installed prerequisites and needs no target repository.

For local checkouts, plugin updates and installing only the skills, see [the reference guide](docs/reference.md#shared-installation).

## Try it

Run `formal-verify` in any repository. In Claude Code, run `/agent-formal-verify:formal-verify`. In Codex, type `$formal-verify` or request the plugin's `formal-verify` skill. In Pi, run `/skill:formal-verify`. In OpenCode or Antigravity, request the `formal-verify` skill.

Use requests like these on your own codebase:

- "Use formal-verify to check our worker queue shutdown for deadlocks or lost wakeups."
- "Use formal-verify to check this Rust frame decoder for panics, overflows and invalid slice access."
- "Use formal-verify to recheck our existing models against commits since the last run."

To try the bundled bounded queue in a scratch directory before running on your own code, follow the [first run walkthrough](skills/formal-verify/references/first-run.md). The guide checks a queue claim guard, confirms that deliberate bugs fail and tests a missing tool. It then lists the [deliverables](skills/formal-verify/references/first-run.md#what-you-receive) that stay in your project.

## Privacy and local execution

All verification runs on your machine. The plugin configures no MCP servers or automatic hooks, requires no credentials and collects no telemetry. The coding agent sends selected source excerpts, models and check results to your configured model provider. See [data handling](docs/reference.md#data-handling) and [tool setup](skills/formal-verify/references/setup.md) for how setup verifies and caches each tool.

## Documentation

| Document | What it covers |
| --- | --- |
| [How it works](docs/how-it-works.md) | Verification engines, integrity checks, mutation and baseline checks, Lean audits, counterexamples, fix equivalence and trust model |
| [Reference](docs/reference.md) | Host commands, local installs, installing only the skills, updates, tool pins, helper exit codes, data handling and CI |
| [First run walkthrough](skills/formal-verify/references/first-run.md) | Guided bounded queue example, direct helper commands and project deliverables |
| [Glossary](GLOSSARY.md) | Definitions of verification and plugin terms |
| [Verification workflow](skills/formal-verify/SKILL.md) | Operational instructions the agent follows |
| [Release history](CHANGES.md) | Version changelog |
| [Contributing](CONTRIBUTING.md) | Local development checks, test suites and pull request rules |
| [Agent instructions](AGENTS.md) | Automated commands and release rules for coding agents |

## Contributing

Open an issue for bugs or documentation fixes, or send a pull request for runtime changes. See [CONTRIBUTING.md](CONTRIBUTING.md) for local checks and pull request rules.

## License

Copyright 2026 Michael Denyer. This project uses the [GNU General Public License, version 3](LICENSE) with SPDX identifier `GPL-3.0-only`.
