# Fallback config: same code/model, larger output cap (131k) and max reasoning.
$ErrorActionPreference = "Continue"
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
$env:G1_MAX_OUTPUT = "131072"
$env:G1_EFFORT = "max"
$env:G1_SUFFIX = "-out131k"
$env:G1_MODEL_TIMEOUT = "300"
$env:WSLENV = "DEEPSEEK_API_KEY/u:G1_MAX_OUTPUT/u:G1_EFFORT/u:G1_SUFFIX/u:G1_MODEL_TIMEOUT/u"
Set-Location "C:\Users\allen\Documents\kimi\Workspaces\agentRSI\FIDES"
powercfg /change standby-timeout-ac 0 2>$null
& wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES && .venv-linux/bin/python scripts/supervise_g1.py' *> "artifacts\logs\g1-supervisor-out131k.log"
