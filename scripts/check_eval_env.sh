#!/usr/bin/env bash
# Verify the Linux side of the RealFix evaluation stack.
# Run from Windows: wsl.exe -d Ubuntu -- bash /mnt/c/.../FIDES/scripts/check_eval_env.sh
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1

echo "== docker =="
docker version --format 'client={{.Client.Version}} server={{.Server.Version}}' || echo "DOCKER_UNAVAILABLE"

echo "== python =="
if [ -x .venv-linux/bin/python ]; then
  .venv-linux/bin/python - <<'PY'
import sys
print("python", sys.version.split()[0])
for mod in ("swebench", "unidiff"):
    try:
        m = __import__(mod)
        print(mod, getattr(m, "__version__", "ok"))
    except Exception as exc:
        print(mod, "MISSING", exc)
PY
else
  echo "NO_VENV"
fi

echo "== images =="
docker images --format '{{.Repository}}:{{.Tag}}' | grep -cE 'swebench|logicstar' || true
echo "== crlf check on sandbox scripts =="
file experiments/realfix_heldout_sandbox.py experiments/realfix_swebench_sandbox.py
