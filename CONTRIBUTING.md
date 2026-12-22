# Contributing

Use [GitHub issues](https://github.com/michael-denyer/agent-formal-verify/issues) for bugs and proposals, and pull requests for changes.

## Develop locally

Clone the repository and install Node.js 22 or later and [prek](https://prek.j178.dev/installation/). Enable the commit hooks once per clone, then run all checks from the repository root:

```shell
prek install
prek run --all-files
```

prek prepares the pinned lint tools in its own cache. The hooks check plugin metadata, skill references, helper tests, shell scripts, Python, Markdown, JSON, YAML and GitHub Actions workflows. CI runs the same checks and also copies the skills into an isolated installation to check that their files match. It runs the helper and metadata tests again with GNU Bash 3.2, the version a Mac runs for the helpers' `#!/bin/bash`, so keep the shell helpers to Bash 3.2 features. Keep every skill reference, helper and template within `skills/` so copied installations work. ty checks the Python under `skills/`, `evals/` and `.github/` against Python 3.9, the oldest release the skill supports, with the settings in `ty.toml`. `tests/` is left out.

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

For skill changes, run the end-to-end suite under [`evals/`](evals/README.md) before and after the change. Its four model-update cases grade checker selection, sync and baseline helpers, non-vacuous witnesses, fix replay and source citations. One of them has no planted bug and grades that the agent reports none. A target-selection case grades which arithmetic an agent chooses to prove in data-parallel code, and another grades whether an agent builds a Kani harness from a Rust crate's fuzz target. Each run costs API usage, so CI does not run it. Also check a realistic request of your own against the instructions. Confirm that the agent chooses suitable targets, preserves the source behaviour, and reports assumptions and proof gaps. Keep prose direct and remove slogans and unsupported claims.

`bash tests/lean-mutations.sh` checks qualified theorem coverage, multiline replacements, guard and example attribution, and the limits of proof sensitivity with real Lean. It uses the template's prepared pin; pass `leanprover/lean4:v4.20.0` to exercise the oldest supported toolchain once that pin is installed. CI runs it that way as the `lean-oldest` job, so declaration discovery, freezing and mutation coverage are checked on both pins.

`python3 -B tests/verifier-decisions.py` checks the completion and history-search decisions in the `examples` job using the prepared Lean pin. Lean proves that completion requires passing evidence for every required stage and that a failed, unavailable or unchecked stage blocks success. For a history whose compatible prefixes end at a single cutoff, Lean proves that the diagnostic interval contains the first incompatible operation and narrows after every conclusive probe. The tests compare the proved functions with the Python decision and search helpers, including interrupted searches, and exercise text and JSON with stubbed stage returns. The completion proof assumes the aggregate receives every required stage, with correct classifications and trustworthy outcomes. The history proof assumes trustworthy prefix answers. Real-engine tests check how the helpers obtain those inputs.

## Submit a change

Use an unprefixed branch name. Keep each pull request focused on one problem. Describe the problem, resulting behaviour and validation. Include a small reproduction for bug fixes and relevant tests for changed tool behaviour. Avoid including caches, generated build files or unrelated edits.

## Release

Update the three plugin manifests, `package.json`, the Claude marketplace entry and `CHANGES.md` together. `node --test tests/plugin.test.mjs` checks that the versions, descriptions and license declarations agree. Document changes to setup requirements or pinned tools so users know what an update requires.

After the release merges, tag the merge commit `v<version>` and push the tag. The verification job requires the tagged commit on the first-parent history of `main`. It checks the version, installed skills, eligibility against the tagged commit's own first parent and the archive before the separate job publishes to npm with provenance. A new file that the Pi package or the OpenCode plugin loads at runtime belongs in the `files` list of `package.json` and in the package contents that the metadata test expects, which fails on any other difference from `npm pack`.

### Promoting a gated feature

Keep the work for each gated feature on an integration branch. The required `skills-only` job compares the copied skills, offline npm listing and extracted npm archive with the committed files. It takes the base from the first parent of GitHub's test merge, the `main` commit GitHub merged the pull request onto for that run. It holds a feature until its review and paired checks pass, even if its helper was already on the base and the proposed change only bumps the version. If a check fails late, leave that feature off the release branch. If it has reached `main`, qualify it or revert the files, case registrations and links to it together. Rerun the job on the new candidate.

Register required files, command names, import aliases, exposed example paths and paired cases in [the promotion check](.github/check-promotion.py). The checker searches for registered names in shipped files, shared launchers, host manifests, guides and evaluation registrations. Reviewers trace new names and indirect entry points and compare evidence with the retained bundle.

For a first promotion, use a clean checkout containing the proposed merge and the release metadata. Run the same installation rehearsal as CI after installing the locked CLI in `tests/skills-cli`. Set `base` to the full commit of `main` used to assemble the candidate.

```shell
npm ci --ignore-scripts --prefix tests/skills-cli
bash .github/rehearse-release-inventories.sh
python3 -I .github/check-promotion.py "$base"
```

Identify each approval affected by changed files, dependencies, case registrations and entry points. Review the full candidate and add a version 2 record at `.github/promotions/<feature>.json` for each affected feature. All records written together bind the same base, group and candidate. The group consists of the changed registered record paths in the first-parent diff, sorted in path order. A single-feature approval uses a one-member group. Existing legacy records keep their original tree digest until renewed.

| Field | Required value |
| --- | --- |
| `version`, `feature`, `status` | Integer `2`, the registered feature ID from the filename, and `active` |
| `base`, `group`, `candidate` | First parent, sorted changed record paths, and the version 2 tree digest defined below |
| `added` | Sorted list of all new paths under `skills/` relative to the repository root, counting a rename as a removal and addition |
| `owned`, `protected` | Sorted paths exclusively owned by the feature, including its registered required files, and sorted paths the approval protects, including its own files and named shared dependencies. A renewal carries forward prior ownership and protection. Each added skill path must have one owner in the group. |
| `evidence` | SHA-256 of the retained evidence bundle that the reviewer checked |
| `checks`, `review` | `passed` for the deterministic checks and regression comparison, and `approved` for the review |
| `cases` | Object mapping each paired case name to its three scored outcomes. At least two per case must be `correct`. A `partial` result requires complete mandatory checks and no incorrect claim. A skipped check, unsupported claim or unresolved regression blocks promotion. |

Compute the candidate SHA-256 over the UTF-8 label `agent-formal-verify:promotion:v2` followed by a NUL, the group count as an unsigned eight-byte big-endian integer, and each UTF-8 path prefixed by its byte length in the same integer format. Append the bytes of `git ls-tree -rz` for the reviewed tree, in Git order, omitting only those exact group paths. The checker exposes `group_digest(tree_at(commit), group)` for this calculation before writing the records. Keep every unchanged approval record in the tree listing.

Commit the group, then rerun the check. Have an independent reviewer compare each evidence digest with the retained bundle and record the comparison before merge. CI checks the digest's format and the approval's tree binding. Check the base is still current and compare the merge tree with the reviewed tree. Use a merge commit or squash the promotion so its first parent is the reviewed base on `main`. Replaying the commits individually would put a preparation commit in that position and invalidate the record.

A previous approval stays valid for unrelated changes. The check uses the full history of `main` to compare the feature files, paired cases and lines that name registered entry points with the tree that introduced the approval. If one changes, repeat the review and replace the record for the new candidate. A version 2 approval protects the required files of each registered feature named by its owned source or paired cases. Check aliases and indirect dependencies during review.

Use a separately reviewed rollback PR to retire an active feature. Keep its record path and write `status: retired` with empty `owned` and `protected` lists. Replace `cases` with a `rollback` object containing the SHA-256 of the prior record's exact bytes in `previous`, a `reason`, the sorted inverse inventory in `removed` and sorted affected survivor IDs in `survivors`. The inverse inventory includes all owned files and all files in its paired case directories. Remove its entry points and links from the Git tree, including host manifests, docs and the glossary. Review the copied installation and the actual npm archive and retain their inventories with the rollback evidence. Renew affected survivors in the same group and verify their named dependencies and copied commands still work. A historical note can describe the withdrawal in prose. Restoring a retired entry point requires a fresh full promotion.

### Claude directory validation

Validate both the plugin manifest and the marketplace; validating the repository root alone selects the marketplace:

```shell
claude plugin validate .claude-plugin/plugin.json --strict
claude plugin validate .claude-plugin/marketplace.json --strict
```

The [directory checklist](https://claude.com/docs/plugins/pre-submission-checklist) adds checks that the CLI does not run. Use Markdown image syntax for bundled artwork and keep image and font paths out of backticks and code blocks, including historical release notes. The metadata tests check this and guard against adding automatic hooks or servers without a policy review.

For a credential or download-and-run finding, expand the hold in the portal: its explanation names the file it read as the credential reader and the file it read as the sender. The scan covers every tracked file, including the CI workflow, the tests and this file, and it matches tokens in prose as in code, so a release note or guideline that quotes a trigger trips the same rule. The credential rule has matched a parameter named for a credential, an environment lookup whose variable name was computed, and environment values collected into a dict and written out; reads of one named variable, and spreading the environment into a child process, have not. The download-and-run rule matches the name of Lean's evaluation command in a skill or reference file. To test a fix without a release, push the tree to a throwaway public repository, open **Submit new** in the portal, validate one branch per hypothesis and never submit it. Generated artwork can carry a signed C2PA manifest in a PNG `caBX` chunk, which held the image check; the metadata tests reject that chunk and other text chunks, so strip them before committing an image. After pushing a fix, re-validate in the portal: an existing report describes only the commit it read, and CLI validation does not report directory policy holds.

## Dependency updates

Dependabot opens weekly update PRs for GitHub Actions, the pinned lint hooks, prek and the isolated-installation `skills` CLI. Updates wait seven days after release and must pass CI before review; they are not merged automatically.

Update the lychee and OSV-Scanner image tags and digests, the Bash 3.2 job's Node image digest, Bash checksum and bison version, the `everystate` job's release version and checksum, and zizmor tool version manually in CI. When Dependabot updates the `gitleaks` pre-commit hook in `.pre-commit-config.yaml`, update the release version and SHA-256 checksum in `.github/workflows/gitleaks.yml` in the same pull request so they stay in step. Lean pins, TLC's version and checksum, and `everystate`'s minimum version also need deliberate updates: run a valid model and a failing property with the new tools before changing their pins.

## License

Submit contributions under [GPL-3.0-only](LICENSE), the repository's license. Identify any third-party material and preserve its required notices.
