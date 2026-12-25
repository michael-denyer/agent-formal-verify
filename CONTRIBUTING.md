# Contributing

Use [GitHub issues](https://github.com/michael-denyer/agent-formal-verify/issues) for bugs and proposals, and pull requests for changes.

## Develop locally

Clone the repository and install Node.js 22 or later and [prek](https://prek.j178.dev/installation/). Enable the commit hooks once per clone, then run all checks from the repository root:

```shell
prek install
prek run --all-files
```

prek prepares the pinned lint tools in its own cache. The hooks check plugin metadata, skill references, helper tests, shell scripts, Python, Markdown, JSON, YAML and GitHub Actions workflows. CI runs the same checks and also copies the skills into an isolated installation to check that their files match. It runs the helper and metadata tests again with GNU Bash 3.2, the version a Mac runs for the helpers' `#!/bin/bash`, so keep the shell helpers to Bash 3.2 features. Keep every skill reference, helper and template within `skills/` so copied installations work. ty checks the Python under `skills/`, `evals/` and `.github/` against Python 3.9, the oldest release the skill supports, with the settings in `ty.toml`. `tests/` is left out.

`tests/host-conditions.test.mjs` runs every command under each condition of the host in its list, such as a closed output stream, an ASCII locale or a path through a link, and compares the result with a plain run. A new script needs a row in `tests/commands.mjs`, and the test fails until it has one. When a command fails because of the host, add that condition to the list instead of a test for that command alone.

`tests/tool-endings.test.mjs` runs every command of that table again for each tool call it makes. In each run that one call is killed or fails with a message, or the tool is missing. The command must then fail and say how the tool ended. The test lists the few calls whose answer holds or is not needed even then.

CI also checks local documentation links and heading anchors with lychee in offline mode and audits workflow security with zizmor. A separate workflow scans the lockfiles for known vulnerabilities with OSV-Scanner on every pull request, on every push to `main` and once a week. Dependency review fails a pull request that adds a dependency with a known vulnerability. OpenSSF Scorecard scores the repository on every push to `main`, once a week and when branch protection changes, and publishes the score to api.scorecard.dev. To run the link and workflow checks locally, install lychee 0.24.2 and zizmor 1.29.0, then run:

```shell
lychee --offline --no-progress --include-fragments \
  --exclude-path .git --exclude-path .agents/skills \
  --exclude-path node_modules --exclude-path .lake '**/*.md'
zizmor --offline --persona pedantic --min-severity low .github/workflows/
```

The security workflow also uses Atheris to generate TLC traces (checking that the reducer reports every changed variable exactly once per step and agrees with the HTML report parser) and adversarial matrix directives (checking cfg-injection validation). Run the same checks in a Python 3.12 virtual environment on x86-64 Linux, or run `--smoke` locally without Atheris:

```shell
python -m pip install --only-binary=:all: --require-hashes -r .github/requirements-fuzz.txt
python tests/fuzz_tlc_trace.py -runs=10000 -max_len=64
python tests/fuzz_tlc_matrix.py -runs=10000 -max_len=128
```

Test the plugin in Claude Code with `claude --plugin-dir /absolute/path/to/agent-formal-verify`, in Antigravity with `agy plugin install /absolute/path/to/agent-formal-verify`, in Pi with `pi -e /absolute/path/to/agent-formal-verify`, and in OpenCode by adding the checkout's absolute path to `plugins` in a project's `opencode.json`. To test model runners, prepare their tools using [tool setup](skills/formal-verify/references/setup.md). Runner changes should demonstrate a valid model passing and a broken property failing: `bash tests/models.sh` runs the checkers and the mutation runner on the bundled examples and on broken copies of them that they must reject. CI runs the jobs `Examples with TLC, Lean and Kani`, `Lean mutation regressions`, `Lean bounded search` and `Lean search evaluation fixtures` in parallel. `python3 -I tests/lean-search-pair.py` runs the fixtures locally; `bash tests/models.sh` does not. The required `Example models` check requires all four jobs to pass. It uses only the template's Lean pin, so after changing how `lean-check.sh` handles `sorry`, axioms, witnesses or kernel replay, run the checker once by hand on a project pinned to Lean 4.20.0, the oldest supported version. Verification runners must report missing tools without downloading them; preparation belongs in `setup.sh`.

The end-to-end suite under [`evals/`](evals/README.md) shows how an agent uses the skill. When you change the instructions for when or how to use a feature, run an affected case three times, as [Approving a new feature](#approving-a-new-feature) describes. The suite's four model-update cases grade checker selection, sync and baseline helpers, non-vacuous witnesses, fix replay and source citations. One of them has no planted bug and grades that the agent reports none. A target-selection case grades which arithmetic an agent chooses to prove in data-parallel code, and another grades whether an agent builds a Kani harness from a Rust crate's fuzz target. Each run costs API usage, so CI does not run it. Also check a realistic request of your own against the instructions. Confirm that the agent chooses suitable targets, preserves the source behaviour, and reports assumptions and proof gaps. Keep prose direct and remove slogans and unsupported claims.

`bash tests/lean-mutations.sh` checks qualified theorem coverage, multiline replacements, guard and example attribution, and the limits of proof sensitivity with real Lean. It uses the template's prepared pin; pass `leanprover/lean4:v4.20.0` to exercise the oldest supported toolchain once that pin is installed. CI runs it that way as the `lean-oldest` job, so declaration discovery, freezing and mutation coverage are checked on both pins.

`python3 -B tests/verifier-decisions.py` checks the completion and history-search decisions in the `examples` job using the prepared Lean pin. Lean proves that completion requires passing evidence for every required stage and that a failed, unavailable or unchecked stage blocks success. For a history whose compatible prefixes end at a single cutoff, Lean proves that the diagnostic interval contains the first incompatible operation and narrows after every conclusive probe. The tests compare the proved functions with the Python decision and search helpers, including interrupted searches, and exercise text and JSON with stubbed stage returns. The completion proof assumes the aggregate receives every required stage, with correct classifications and trustworthy outcomes. The history proof assumes trustworthy prefix answers. Real-engine tests check how the helpers obtain those inputs.

## Submit a change

Use an unprefixed branch name. Keep each pull request focused on one problem. Describe the problem, resulting behaviour and validation. Include a small reproduction for bug fixes and relevant tests for changed tool behaviour. Avoid including caches, generated build files or unrelated edits.

### Approving a new feature

A new command or checker needs four yes answers in its GitHub issue before anyone builds it. One no drops it. Fixes, guidance and examples are ordinary pull requests and skip this section.

1. A named user or a real project hit the problem.
2. Someone solved that case once by hand, and the answer changed what they did.
3. A fix, a paragraph of guidance or an example would not be enough.
4. It adds no compiler or toolchain to keep pinned, takes at most five days to build, and needs at most 200 lines of evaluation code.

Approval then takes five steps:

1. Test the feature from an installed copy with an input that must pass, one that must fail and a missing tool. Then run every bundled example with the old and the new package and compare exit codes and output. Include a broken model that must fail, which proves that the checkers ran. Ignore times, paths and output that also varies between two runs of the old package. Fix every other difference or list it in the pull request as intended. Allow two hours.
2. Show that the evaluation case's checker passes a good input and fails a bad one in the environment the agent will use.
3. Run one realistic task three times with [the approval command](evals/README.md#run-a-feature-approval). The task must not name the new command. Score only the files the agent leaves and its final answer. The feature passes with two right answers and no false claim in any run. A run that cannot be scored counts as a miss and is not repeated. Allow one hour.
4. After a fail, change the feature or its instructions once and run three more. A second fail drops the feature.
5. Get one independent review of the diff, the comparison and the agents' answers. A fix after the review repeats steps 1 and 2 only.

The limits for one feature are six agent runs, $5 and one working day. Runs not finished by then are misses. The maintainer decides twice: whether to build the feature, and whether to merge it. If the scoring itself is at fault, open an issue and do not repair it during an approval.

The pull request holds the evidence. A later change to an approved feature is an ordinary pull request with step 1. Repeat steps 2 to 4 only when the instructions for when or how to use the feature change.

The files in `.github/promotions/` record approvals made under an earlier process. They do not restrict changes to the files they name, and a test keeps their bytes unchanged. To verify one, use `.github/check-promotion.py` from the `v0.5.1` tag at the commit it approved.

## Release

Update the three plugin manifests, `package.json`, the Claude marketplace entry and `CHANGES.md` together. `node --test tests/plugin.test.mjs` checks that the versions, descriptions and license declarations agree. Document changes to setup requirements or pinned tools so users know what an update requires.

After the release merges, tag the merge commit `v<version>` and push the tag. The verification job requires the tagged commit on the first-parent history of `main`. It checks the version, the installed skills and the archive before the separate job publishes to npm with provenance. A new file that the Pi package or the OpenCode plugin loads at runtime belongs in the `files` list of `package.json` and in the package contents that the metadata test expects, which fails on any other difference from `npm pack`.

### Checking the package

The required `skills-only` job compares the copied skills, the offline npm listing and the extracted npm archive with the committed files. To run it locally:

```shell
npm ci --ignore-scripts --prefix tests/skills-cli
bash .github/rehearse-release-inventories.sh
```

### Claude directory validation

Validate both the plugin manifest and the marketplace; validating the repository root alone selects the marketplace:

```shell
claude plugin validate .claude-plugin/plugin.json --strict
claude plugin validate .claude-plugin/marketplace.json --strict
```

The [directory checklist](https://claude.com/docs/plugins/pre-submission-checklist) adds checks that the CLI does not run. Use Markdown image syntax for bundled artwork and keep image and font paths out of backticks and code blocks, including historical release notes. The metadata tests check this and guard against adding automatic hooks or servers without a policy review.

The Claude directory refuses new versions of this plugin, and its listing stays at 0.3.2. The directory accepts scripts only from organizations that Anthropic has marked Verified, and this plugin's publisher does not have that status. A request for it needs a paid plan, a proven domain, and a legal name and website that match the domain. [Publish to the directory](https://claude.com/docs/directory/publish#prepare-for-review) says how to send one from the portal's **Help and appeals** page. The directory still scans every push to `main`, and a refused version needs no action. The GitHub marketplace and npm releases do not depend on the directory.

While the plugin ships scripts, no change to the repository clears that refusal. Two more findings would remain if the publisher became Verified: the plugin has more than 512 files, and the scan reports credential use. The portal says that each of these stops a version and cannot be left for a reviewer. Expand a finding on the plugin's **Versions** tab to see the files it names. The scan covers every tracked file, including the CI workflow, the tests and this file, and it matches tokens in prose as in code. The metadata tests refuse the constructs that earlier scans reported, but they do not cover every current finding. To test a fix without a release, push the tree to a throwaway public repository, open **Submit new** in the portal, validate one branch per hypothesis and never submit it. CLI validation does not report directory policy findings.

Generated artwork can carry a signed C2PA manifest in a PNG `caBX` chunk, which the directory's image check reports. The metadata tests reject that chunk and other text chunks, so strip them before committing an image.

## Dependency updates

Dependabot opens weekly update PRs for GitHub Actions, the pinned lint hooks, prek and the isolated-installation `skills` CLI. Updates wait seven days after release and must pass CI before review; they are not merged automatically.

Update the lychee and OSV-Scanner image tags and digests, the Bash 3.2 job's Node image digest, Bash checksum and bison version, the `everystate` job's release version and checksum, and zizmor tool version manually in CI. When Dependabot updates the `gitleaks` pre-commit hook in `.pre-commit-config.yaml`, update the release version and SHA-256 checksum in `.github/workflows/gitleaks.yml` in the same pull request so they stay in step. Lean pins, TLC's version and checksum, and `everystate`'s minimum version also need deliberate updates: run a valid model and a failing property with the new tools before changing their pins.

## License

Submit contributions under [GPL-3.0-only](LICENSE), the repository's license. Identify any third-party material and preserve its required notices.
