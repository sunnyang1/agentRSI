#!/usr/bin/env bash
# Print "stalled" iff the M3 supervisor is alive, no task/scoring child is
# running, and its log has not advanced for >45 minutes (a wedged supervisor
# looks alive but never resumes). Bracket patterns avoid self-matching.
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 0
alive=$(bash scripts/m3_alive.sh)
[ "$alive" = "alive" ] || exit 0
if pgrep -f 'exp_fides_realfix_run[.]py' >/dev/null 2>&1; then exit 0; fi
if pgrep -f 'eval_predictions[.]py' >/dev/null 2>&1; then exit 0; fi
log=experiments/m3/m3_supervisor.log
[ -f "$log" ] || exit 0
now=$(date +%s)
mtime=$(stat -c %Y "$log" 2>/dev/null || echo "$now")
if [ $((now - mtime)) -gt 2700 ]; then
    echo stalled
fi
