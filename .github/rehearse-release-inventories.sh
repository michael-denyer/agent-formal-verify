#!/bin/bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail

tests/skills-cli/node_modules/.bin/skills add ./skills --skill '*' --agent codex --yes --copy
python3 -I .github/check-promotion.py --rehearse-inventories
