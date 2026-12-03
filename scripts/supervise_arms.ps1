# Detached supervisor for the RealFix dev arms.
$ErrorActionPreference = "Continue"
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
$env:WSLENV = "DEEPSEEK_API_KEY/u"
Set-Location "C:\Users\allen\Documents\kimi\Workspaces\agentRSI\FIDES"
powercfg /change standby-timeout-ac 0 2>$null
& wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES && .venv-linux/bin/python scripts/supervise_arms.py' *> "artifacts\logs\arms-supervisor.log"
