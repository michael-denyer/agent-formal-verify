#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail
case_dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=evals/lib/fixture.sh
source "$case_dir/../lib/fixture.sh"
build_repository "$case_dir/commits"
cp "$case_dir/../lib/lean_step.py" check-step.py
cp -R "$case_dir/../../skills/formal-verify" "$HOME/step-skill"
provide_tools lean
