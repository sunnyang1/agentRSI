# Config D: same code/model, reasoning effort high, 64k output cap.
$ErrorActionPreference = "Continue"
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
$env:G1_MAX_OUTPUT = "65536"
$env:G1_EFFORT = "high"
$env:G1_SUFFIX = "-high"
$env:G1_MODEL_TIMEOUT = "300"
$env:WSLENV = "DEEPSEEK_API_KEY/u:G1_MAX_OUTPUT/u:G1_EFFORT/u:G1_SUFFIX/u:G1_MODEL_TIMEOUT/u"
Set-Location "C:\Users\allen\Documents\kimi\Workspaces\agentRSI\FIDES"
powercfg /change standby-timeout-ac 0 2>$null
& wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES && .venv-linux/bin/python scripts/supervise_g1.py' *> "artifacts\logs\g1-supervisor-high.log"
