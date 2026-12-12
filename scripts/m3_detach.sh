#!/usr/bin/env bash
# Start the M3 supervisor fully detached inside WSL.
# The supervisor's stdout/stderr go to a file inside the repo, never to the
# Windows scheduled-task pipe, so a wrapper/task abort cannot break it.
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1
mkdir -p artifacts/logs experiments/m3
if [ -f experiments/m3/m3.pid ]; then
    pid=$(cat experiments/m3/m3.pid 2>/dev/null || true)
    if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null \
        && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q 'supervise_m3[.]py'; then
        echo "already-running $pid"
        exit 0
    fi
fi
nohup setsid .venv-linux/bin/python scripts/supervise_m3.py --rounds 3 \
    >> artifacts/logs/m3-detached.log 2>&1 < /dev/null &
pid=$!
echo "$pid" > experiments/m3/m3.pid
sleep 2
if kill -0 "$pid" 2>/dev/null; then
    echo "started $pid"
else
    echo "failed-to-start"
    exit 1
fi
