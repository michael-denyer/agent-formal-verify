#!/bin/bash
# Builds the mailbox repository of tla-mailbox-close as it is after its first two commits, and gives the run TLC.
set -euo pipefail
case_dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=evals/lib/fixture.sh
source "$case_dir/../lib/fixture.sh"
commits=$(mktemp -d)
trap 'rm -rf "$commits"' EXIT
cp -R "$case_dir"/../tla-mailbox-close/commits/[12]-* "$commits"
build_repository "$commits"
provide_tools tla
