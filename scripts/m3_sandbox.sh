#!/usr/bin/env bash
# Sandbox entry used by the M3 supervisor. Pins cwd and PYTHONPATH so the
# sandbox can import the `experiments` package when the CLI spawns it.
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1
export PYTHONPATH="/mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES${PYTHONPATH:+:$PYTHONPATH}"
exec .venv-linux/bin/python experiments/realfix_swebench_sandbox.py "$@"
