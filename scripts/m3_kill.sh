#!/usr/bin/env bash
# Force-stop the M3 supervisor and any leftover CLI child (stall recovery).
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 0
pid=$(cat experiments/m3/m3.pid 2>/dev/null || true)
if [ -n "${pid:-}" ]; then kill -9 "$pid" 2>/dev/null || true; fi
pkill -9 -f 'supervise_m3[.]py' 2>/dev/null || true
pkill -9 -f 'exp_fides_realfix_run[.]py' 2>/dev/null || true
rm -f experiments/m3/m3.pid
echo killed
