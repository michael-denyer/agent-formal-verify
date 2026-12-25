# Reference

This reference covers host commands, local installations, installing only the skills, plugin updates, shared tool setup, helper exit codes and data handling. For an overview, see [README.md](../README.md). For the architecture, verification engines, integrity checks and trust model, see [How it works](how-it-works.md).

![Architecture diagram showing hosts, shared local tools and your repository. Claude Code, Codex, Pi, OpenCode and Antigravity load the setup and formal-verify skills with no MCP servers, hooks or telemetry. Shared local tools include JDK with pinned tla2tools.jar or everystate, elan with pinned Lean toolchains, and Rust with pinned Kani. Each repository stores its own TLA+, Lean and Rust verification files and optional CI.](../assets/formal-verify-setup-architecture.png)

## Skills and slash commands

| Skill | Claude Code command | Purpose |
| --- | --- | --- |
| `setup` | `/agent-formal-verify:setup` | Prepare the shared tools once |
| `formal-verify` | `/agent-formal-verify:formal-verify` | Check protocols with TLA+, prove invariants with Lean 4 and check bounded Rust functions with Kani |

In Codex, type `$` and pick the skill, run `/skills`, or request the skill by name. The plugin includes no Codex prompts or slash commands. Parallel targets use the host's agent tools and your configured models. Hosts without delegation check targets one at a time.

In Pi, run `/skill:setup` and `/skill:formal-verify`, or request a skill by name. The plugin includes no Pi extensions, prompts or themes.

In OpenCode, request `setup` or `formal-verify` by name so the agent loads it through the `skill` tool. The plugin's `opencode.mjs` registers the two skills from `skills/` and leaves any existing skill with the same name in place. It adds no tools, commands, agents or MCP servers. It requires OpenCode 2.2 or later. On older versions, install only the skills.

In Antigravity, request `setup` or `formal-verify` by name. The `.antigravity-plugin/plugin.json` manifest declares both skills from `skills/` and the plugin icon from the assets folder. It adds no hooks or MCP servers.

## Shared installation

Run this command to test a local checkout in Claude Code:

```shell
claude --plugin-dir /absolute/path/to/agent-formal-verify
```

Run these commands to test a local checkout in Antigravity:

```shell
agy plugin validate /absolute/path/to/agent-formal-verify
agy plugin install /absolute/path/to/agent-formal-verify
```

Run this command to test a local checkout in Pi:

```shell
pi -e /absolute/path/to/agent-formal-verify
```

To test a local checkout in OpenCode, add the checkout path to `plugins` in a project's `opencode.json`:

```json
{
  "plugins": ["/absolute/path/to/agent-formal-verify"]
}
```

To install only the skills, copy the `skills/` directory. All skill references, helpers and templates are inside that directory so copied installations work without the rest of the repository. Copy both `setup` and `formal-verify` so links between them resolve.

Installing the plugin adds only skill files and helper scripts. Run `setup` once to prepare the verification tools. The plugin configures no automatic hooks.

## Runtime setup and tool pins

The [setup skill](../skills/setup/SKILL.md) prepares a JDK, Python 3.9 or later, elan, Lean, Rust, Kani and the pinned TLC JAR. It reuses existing prerequisites and installs missing ones through your package manager or the documented upstream installer, within your installation constraints. It prepares all three verification tools once and needs no target repository.

[Tool setup](../skills/formal-verify/references/setup.md) covers setup after that initial run:

- The verification helpers install a repository's changed Lean pin without rerunning full setup.
- Setting `TLC_ENGINE=everystate` and `EVERYSTATE` selects the optional native TLA+ engine.
- Storage checks compare `TMPDIR` free space against `FORMAL_MIN_FREE_GIB`. Runners terminate child processes on exit.
- That guide lists the exact version pins, cache paths, optional `TLC_HTML_REPORT` output and timeout settings `TLC_TIMEOUT`, `KANI_HARNESS_TIMEOUT` and `LEAN_MUTATION_TIMEOUT`.
- CI jobs check out `michael-denyer/agent-formal-verify` at a pinned commit to run the helper scripts.

## Plugin updates

For Claude Code, run this command in your terminal:

```shell
claude plugin update agent-formal-verify@agent-formal-verify
```

Run `/reload-plugins` in an existing session to load the update. Enable automatic marketplace updates through `/plugin`. See [Claude Code plugin updates](https://code.claude.com/docs/en/discover-plugins#keep-plugins-updated).

For Codex, run this command in your terminal:

```shell
codex plugin marketplace upgrade agent-formal-verify
```

Start a new session to use the updated plugin. See [Codex marketplace management](https://developers.openai.com/plugins/build/plugins#add-a-marketplace-from-the-cli).

For Pi, run this command in your terminal:

```shell
pi update --extensions
```

Pin a release by installing `npm:agent-formal-verify@<version>` or `git:github.com/michael-denyer/agent-formal-verify@v<version>`. A pinned package does not change on update.

For OpenCode, `opencode plugin check` reports a newer release on npm, or a newer commit on the default branch for a Git install. To install it, pass the specifier you installed:

```shell
opencode plugin update agent-formal-verify
opencode plugin update 'git+https://github.com/michael-denyer/agent-formal-verify.git'
```

Pin a release in OpenCode by installing `agent-formal-verify@<version>`.

Antigravity has no plugin update command. Pull the checkout you installed from, then uninstall and reinstall the plugin:

```shell
git -C /absolute/path/to/agent-formal-verify pull
agy plugin uninstall agent-formal-verify
agy plugin install /absolute/path/to/agent-formal-verify
```

Plugin updates keep shared tool caches intact. Run `setup` again only if a release introduces a new system prerequisite.

## Helper exit codes

Verification helpers use consistent exit codes so scripts, agents and CI jobs distinguish failed checks from missing tools or invalid arguments.

| Exit code | Meaning in `complete.py` and checkers | Meaning in `trace-check.py` | Meaning in `contract.py` |
| --- | --- | --- | --- |
| `0` | Passed or `COMPLETE` | `MATCH` | `PASS` |
| `1` | Check failed or `INCOMPLETE` | `MISMATCH` | `CONTRADICTION` |
| `2` | Usage or input error | Usage error | `INVALID` input or changed digest |
| `3` | `UNAVAILABLE` tool or prerequisite | `INCONCLUSIVE` because the engine is unavailable | `INCONCLUSIVE` probe start, error or timeout, or an unexpected error in the helper |
| `4` | `INCONCLUSIVE` because of an unexpected error in the helper, or because `compare-steps.py`, `refute.py` or `search-lean.py` could not decide | `INCONCLUSIVE` for another reason such as a timeout | `MISSING` case file or observation |

Report any helper that prints `UNAVAILABLE` and exits 3 as not checked with its printed remedy, never as a pass or a model failure. Do the same for a helper stopped by an unexpected error. It prints its traceback and an `INCONCLUSIVE` line to stderr. A check that failed before either of them still counts as failed. `baseline.py`, `complete.py` and `sync.py` print some errors of the run itself as `FAIL` with the error text and exit 1. Standalone `refute.py` exits 0 on `counterexample_checked`, 1 on `candidate_rejected`, 2 on invalid input, 3 when tools are unavailable and 4 when a check is unsupported or unfinished.

## Data handling

The plugin configures no MCP servers or hooks, requires no credentials and collects no telemetry. Its OpenCode entry point, `opencode.mjs`, reads and registers the bundled skills. It runs no commands and makes no network requests.

Verification runs on your machine. The coding agent sends selected source excerpts, models and results to its configured model provider.

During tool preparation, `setup.sh` does not download the TLC JAR. It verifies the SHA-256 checksum of the JAR you provide from the pinned TLA+ release. It uses `elan` to install a missing pinned Lean toolchain and verifies a pinned Kani installation from Cargo. Verification runners never download tools. When a tool is missing, the runner prints setup instructions and exits 3. See [tool setup](../skills/formal-verify/references/setup.md).

## First run

The [bounded queue walkthrough](../skills/formal-verify/references/first-run.md) uses a writable scratch project and an installed skill. It checks the queue's claim guard and shows which files to keep. It then reruns with a single character guard change and with a missing checker. Its [deliverables table](../skills/formal-verify/references/first-run.md#what-you-receive) covers TLA+, Lean and Rust projects and the evidence you keep from each run.

## Scope and evidence

See [How it works](how-it-works.md) for what each checker proves and how the agent syncs models against Git history. That guide covers baselines, mutations, Lean audits, caller contracts, independent reviews, counterexample verdicts and fix equivalence checks. For the exact wording to use in agent replies and pull requests, see [evidence meanings](../skills/formal-verify/references/evidence.md).
