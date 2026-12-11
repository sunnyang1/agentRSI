# Watchdog: restart the M3 supervisor if it is not running (task aborts on WSL restarts).
$ErrorActionPreference = "SilentlyContinue"
$repo = "C:\Users\allen\Documents\kimi\Workspaces\agentRSI\FIDES"
if (Test-Path "$repo\experiments\m3\m3_verdict.json") { exit 0 }
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
$env:WSLENV = "DEEPSEEK_API_KEY/u"
$alive = & wsl.exe -d Ubuntu -- bash -lc "pgrep -f 'scripts/supervise_m3.py' | head -1"
if (-not $alive) {
    Start-ScheduledTask -TaskName "AgentRSIM3"
}
