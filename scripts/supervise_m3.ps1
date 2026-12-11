# Scheduled-task wrapper: M3 five-arm interleaved rounds inside WSL.
$ErrorActionPreference = "Continue"
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
$env:M3_TASK_WORKERS = "2"
$env:WSLENV = "DEEPSEEK_API_KEY/u:M3_TASK_WORKERS/u"
Set-Location "C:\Users\allen\Documents\kimi\Workspaces\agentRSI\FIDES"
powercfg /change standby-timeout-ac 0 2>$null
& wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES && .venv-linux/bin/python scripts/supervise_m3.py --rounds 3' *> "artifacts\logs\m3-supervisor.log"
