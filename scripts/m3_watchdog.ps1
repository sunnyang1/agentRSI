# Watchdog: start the detached M3 supervisor if it is not running.
# Alive detection lives in m3_alive.sh (PID file + cmdline check), so neither
# this script nor the check can match itself.
$ErrorActionPreference = "SilentlyContinue"
$repo = "C:\Users\allen\Documents\kimi\Workspaces\agentRSI\FIDES"
if (Test-Path "$repo\experiments\m3\m3_verdict.json") { exit 0 }
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
$env:WSLENV = "DEEPSEEK_API_KEY/u"
$alive = & wsl.exe -d Ubuntu -- bash /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES/scripts/m3_alive.sh
if ($alive -ne "alive") {
    & wsl.exe -d Ubuntu -- bash /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES/scripts/m3_detach.sh
}
