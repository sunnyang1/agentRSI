# Detached driver for the six-call dev arm run (console-bearing process).
$ErrorActionPreference = "Continue"
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
$env:ARMS = "iterative greedy fides_single_line fides_full_archive"
$env:PLAN = "experiments/realfix_30_plan_v3_think6.json"
$env:WSLENV = "DEEPSEEK_API_KEY/u:ARMS/u:PLAN/u"
Set-Location "C:\Users\allen\Documents\kimi\Workspaces\agentRSI\FIDES"
& wsl.exe -d Ubuntu -- bash scripts/run_dev_arms_v3_linux.sh *> "artifacts\logs\arms-v3-6.log"
