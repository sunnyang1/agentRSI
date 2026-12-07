#!/usr/bin/env bash
set -u
cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES || exit 1
.venv-linux/bin/pip install --quiet --timeout 30 \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    networkx pydantic pyyaml 2>&1 | tail -3
.venv-linux/bin/python -c "import networkx, pydantic, yaml, openai, unidiff, cryptography; print('deps-ok')"
