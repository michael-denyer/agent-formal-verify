# AGENTS.md

Instructions for coding agents working in this repository. [CONTRIBUTING.md](CONTRIBUTING.md) explains the same workflow for people; this file lists the steps an agent runs without being asked.

## Commands

- `prek run --all-files` runs every lint and the metadata tests. CI runs the same checks.
- `node --test 'tests/*.test.mjs'` runs the helper and metadata tests alone.
- `bash tests/models.sh` runs the bundled examples and their mutations through TLC, Lean and Kani and checks bounded Lean search. CI runs the jobs `Examples with TLC, Lean and Kani`, `Lean mutation regressions`, `Lean bounded search` and `Lean search evaluation fixtures` in parallel. `python3 -I tests/lean-search-pair.py` runs the fixtures locally; `bash tests/models.sh` does not. The required `Example models` check requires all four jobs to pass.

## Release

Before you write the release notes, list what has shipped since the last tag:

```shell
git log --first-parent --merges --format='%h %s%n  %b' v<previous>..origin/main -- skills opencode.mjs package.json
```

In the release pull request, name each merge in that list as covered by the notes or as having no effect that a user can see.

A release is a version bump and a tag, and a bump without the tag publishes nothing. When a change raises the version in `package.json`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `.codex-plugin/plugin.json`, `.antigravity-plugin/plugin.json` and `CHANGES.md`, then after it merges to `main`:

1. Tag the merge commit and push the tag:

   ```shell
   git fetch origin
   git tag -a v<version> origin/main -m "agent-formal-verify <version>"
   git push origin v<version>
   ```

2. Confirm that the `Publish` workflow run for the tag succeeded. It publishes to npm with provenance and skips a version that is already on npm. The registry can list the new version a few minutes after the run ends.

The Claude directory scans `main` after each push and refuses the version, because it accepts scripts only from Verified organizations. Do not change a release to get past this. [Claude directory validation](CONTRIBUTING.md#claude-directory-validation) explains the rule and what else would need fixing.

## Rules

Each rule names what fails when you break it. When a mistake comes back, make it impossible or add a check, then update this table. Remove a rule once its mistake cannot happen. A check has no exceptions by default. An exception goes on the line that needs it, with a reason, an expiry date and the approval of a person.

| Rule | Enforced by |
| --- | --- |
| Start every program in `skills/formal-verify/scripts` and directly in `evals/lib` through `processes.py`, so that a limit stops it and everything it started. In the shipped scripts and in the evaluator's `run.py` and `compare.py`, a signal does too. | `ruff check (programs)` hook |
| Make every command work under each host condition, such as a full disk, an ASCII locale, a closed stdout or a link. | `tests/host-conditions.test.mjs`, which also fails for a script without a row in `tests/commands.mjs` |
| End a checker command that a case copies into its workspace with `INCONCLUSIVE` and exit 4 when its helper gives no verdict. | `tests/eval-case-commands.test.mjs`, which also fails for a command without a row in its table |
| In a test, assert the exact exit status and the message, never just a failure. | `tests/suite.test.mjs` for the status, nothing for the message |
| Ask whether a process has stopped only through `tests/helpers.mjs`. | `tests/suite.test.mjs` |
| Import `tests/helpers.mjs` in every test file. It clears the settings of the shell and of a git hook. | `tests/suite.test.mjs` |
| Give a program that a test starts with `run` at least 3 seconds, or start it with `runAfterStart`. | `run` in `tests/helpers.mjs` |
| Pass `-B` with `-I` when a test starts Python, so that it leaves no caches in the source folders. | `tests/suite.test.mjs` for `.mjs` files, and a step after the tests in the CI job `check` for every other start |
| Keep every skill reference, helper and template under `skills/`, so that copied installations work. | `tests/plugin.test.mjs` |
| Keep the version the same in every manifest and in `CHANGES.md`. | `tests/plugin.test.mjs` |
| Describe directory-scanner triggers in words in release notes and guides. The scanner reads prose as it reads code. | `tests/plugin.test.mjs`, for the constructs that it lists |
| Name the jobs that `Example models` needs in this file and in `CONTRIBUTING.md`. | `tests/workflows.test.mjs` |
| Judge what Lean made by its content, never by how its name looks. | `tests/lean-mutations.sh`, for the forms that it lists |
| Name every shipped change in the release notes. | Nothing. Use the list in [Release](#release) |
| Use an unprefixed kebab-case branch name and keep one problem per pull request. | Nothing |
| Do not add a project `CLAUDE.md`. Claude Code reads this file. | Nothing |
