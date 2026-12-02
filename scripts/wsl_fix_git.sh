#!/usr/bin/env bash
# Allow Git inside WSL to read the Windows-owned repository cache.
set -u
git config --global --add safe.directory '*'
git config --global --get-all safe.directory
git --version
