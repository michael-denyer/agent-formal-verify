#!/usr/bin/env bash
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
set -eu

mkdir -p "$BASH_TARBALL_DIR"
cd "$BASH_TARBALL_DIR"
tmp=bash-3.2.57.tar.gz.tmp
trap 'rm -f "$tmp"' EXIT

check() {
  printf '%s  %s\n' "$BASH_TARBALL_SHA256" "$1" | sha256sum -c -
}

fetch() {
  rm -f "$tmp"
  curl -fL --proto '=https' --tlsv1.2 --no-progress-meter --connect-timeout 30 --max-time 45 --retry 2 --retry-max-time 90 -o "$tmp" "$1" &&
    check "$tmp" &&
    mv -f "$tmp" bash-3.2.57.tar.gz
}

if [ -f bash-3.2.57.tar.gz ]; then
  if check bash-3.2.57.tar.gz; then
    exit 0
  fi
  rm -f bash-3.2.57.tar.gz
fi
fetch https://ftpmirror.gnu.org/bash/bash-3.2.57.tar.gz ||
  fetch https://ftp.gnu.org/gnu/bash/bash-3.2.57.tar.gz
