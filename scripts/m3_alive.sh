#!/usr/bin/env bash
# Print "alive" iff the M3 supervisor PID from experiments/m3/m3.pid is running
# and is actually supervise_m3.py (guards against stale/reused PIDs).
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 0
pid=$(cat experiments/m3/m3.pid 2>/dev/null || true)
if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null \
    && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q 'supervise_m3[.]py'; then
    echo alive
fi
