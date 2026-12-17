# Reference

This reference covers host commands, local and skills-only installations, plugin updates, shared tool setup, helper exit codes and data handling. For a plain-English overview, see [README.md](../README.md). For the technical architecture, verification engines, integrity gates and trust model, see [How it works](how-it-works.md).

![Hosts, shared local tools and your repository: Claude Code, Codex, Pi, OpenCode and Antigravity load read-only setup and formal-verify skills with no MCP servers, hooks or telemetry; shared local tools include JDK and pinned tla2tools.jar or everystate, elan and pinned Lean toolchains, and Rust and pinned Kani; each repository keeps its own tla, lean and Rust verification files and optional CI.](../assets/formal-verify-setup-architecture.png)

## Skills and slash commands

| Skill | Claude Code command | Purpose |
| --- | --- | --- |
| `setup` | `/agent-formal-verify:setup` | Prepare the complete shared toolset once |
| `formal-verify` | `/agent-formal-verify:formal-verify` | Model-check protocols, prove invariants and check bounded Rust functions |

In Codex, type `$` and pick the skill, run `/skills`, or request the skill by name. The plugin ships no Codex prompts or slash commands. Parallel targets use the host's agent tools and your configured models. Hosts without delegation process targets sequentially.

In Pi, run `/skill:setup` and `/skill:formal-verify`, or request a skill by name. The package ships no Pi extensions, prompts or themes.

In OpenCode, request `setup` or `formal-verify` by name so the agent loads it through the `skill` tool. The plugin's `opencode.mjs` registers the two skills from `skills/` and leaves any existing skill with the same name in place. It adds no tools, commands, agents or MCP servers. It needs OpenCode 2.2 or later; with an older version, use a skills-only installation.

In Antigravity, request `setup` or `formal-verify` by name. The `.antigravity-plugin/plugin.json` manifest exposes both skills from `skills/` and the plugin icon from the assets folder. It adds no hooks or MCP servers.

## Shared installation

To test a local checkout in Claude Code:

```shell
claude --plugin-dir /absolute/path/to/agent-formal-verify
```

To test a local checkout in Antigravity:

```shell
agy plugin validate /absolute/path/to/agent-formal-verify
agy plugin install /absolute/path/to/agent-formal-verify
```

To test a local checkout in Pi:

```shell
pi -e /absolute/path/to/agent-formal-verify
```

To test a local checkout in OpenCode, add the checkout path to `plugins` in a project's `opencode.json`:

```json
{
  "plugins": ["/absolute/path/to/agent-formal-verify"]
}
```

For a skills-only installation, copy the `skills/` tree. All skill references, helpers and templates stay inside that tree so copied installations work without the rest of the repository. Copy both `setup` and `formal-verify` so their cross-references resolve.

Installing the plugin adds read-only skills and helper scripts. Run `setup` once to prepare the verification tools. The plugin configures no automatic hooks.

## Runtime setup and tool pins

The [setup skill](../skills/setup/SKILL.md) prepares a working JDK, Python 3.9 or later, elan, Lean, Rust, Kani and the pinned TLC JAR. It reuses existing prerequisites and installs missing ones through your package manager or the upstream documented installer, within your installation constraints. It prepares all three verification tools once and needs no target repository.

[Tool setup](../skills/formal-verify/references/setup.md) documents everything after that initial run:

- How verification prepares a repository's changed Lean pin without rerunning full setup.
- Configuring the optional native `everystate` TLA+ engine with `TLC_ENGINE=everystate` and `EVERYSTATE`.
- Temporary storage checks via `TMPDIR` and `FORMAL_MIN_FREE_GIB`, plus process cleanup rules.
- Version pins, cache paths, the `TLC_TIMEOUT`, `KANI_HARNESS_TIMEOUT` and `LEAN_MUTATION_TIMEOUT` variables, and optional `TLC_HTML_REPORT` output.
- Running the pinned helper scripts in CI by checking out `michael-denyer/agent-formal-verify` at a pinned commit.

## Plugin updates

For Claude Code, run in your terminal:

```shell
claude plugin update agent-formal-verify@agent-formal-verify
```

Run `/reload-plugins` in an existing session to load the update. You can enable marketplace auto-updates through `/plugin`. See [Claude Code plugin updates](https://code.claude.com/docs/en/discover-plugins#keep-plugins-updated).

For Codex:

```shell
codex plugin marketplace upgrade agent-formal-verify
```

Start a new session to use the refreshed plugin. See [Codex marketplace management](https://developers.openai.com/plugins/build/plugins#add-a-marketplace-from-the-cli).

For Pi:

```shell
pi update --extensions
```

Pin a release by installing `npm:agent-formal-verify@<version>` or `git:github.com/michael-denyer/agent-formal-verify@v<version>`. A pinned package does not move on update.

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

Shared tool caches survive plugin updates. Run `setup` again only if a release introduces a new system prerequisite.

## Helper exit codes

Verification helpers use consistent exit codes so scripts, agents and CI jobs can distinguish failed checks from missing tools or invalid arguments.

| Exit code | Meaning in `complete.py` and checkers | Meaning in `trace-check.py` | Meaning in `contract.py` |
| --- | --- | --- | --- |
| `0` | Passed or `COMPLETE` | `MATCH` | `PASS` |
| `1` | Check failed or `INCOMPLETE` | `MISMATCH` | `CONTRADICTION` |
| `2` | Usage or input error | Usage error | `INVALID` input or changed digest |
| `3` | `UNAVAILABLE` tool or prerequisite | `INCONCLUSIVE` because engine is unavailable | `INCONCLUSIVE` probe start, error or timeout |
| `4` | Not used by `complete.py` | `INCONCLUSIVE` for another reason such as timeout | `MISSING` case file or observation |

Report any helper that prints `UNAVAILABLE` and exits 3 as not checked with its printed remedy, never as a pass or a model failure. Standalone `refute.py` exits 0 on `counterexample_checked`, 1 on `candidate_rejected`, 2 on invalid input, 3 when tools are unavailable and 4 when a check is unsupported or unfinished.

## Data handling

The plugin configures no MCP servers or hooks, requires no credentials and collects no telemetry. Its OpenCode entry point, `opencode.mjs`, reads and registers the bundled skills without running commands or making network requests.

Verification runs locally on your machine. The coding agent sends selected source excerpts, models and results to its configured model provider.

During tool preparation, `setup.sh` verifies the SHA-256 checksum of a TLC JAR you obtain from the pinned TLA+ release without downloading it itself, uses `elan` to install a missing pinned Lean toolchain and verifies a pinned Kani installation prepared through Cargo. Verification runners never download tools; missing tools exit 3 with instructions. See [tool setup](../skills/formal-verify/references/setup.md).

## First run

The [bounded queue walkthrough](../skills/formal-verify/references/first-run.md) uses a writable scratch project and an installed skill. It checks the queue's claim guard, shows which files to keep, then reruns with a one-character guard change and with a missing checker. Its [deliverables table](../skills/formal-verify/references/first-run.md#what-you-receive) covers TLA+, Lean and Rust projects and the evidence you can retain from each run.

## Scope and evidence

Detailed explanations of what each checker proves, how models are synced against Git history, how baselines, mutations, Lean audits, caller contracts and independent reviews work, and what counter-example verdicts and fix-equivalence checks establish now live in [How it works](how-it-works.md). For the exact wording required in agent replies and pull requests, see [evidence meanings](../skills/formal-verify/references/evidence.md).
