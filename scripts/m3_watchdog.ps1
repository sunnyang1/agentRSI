# Watchdog: start the detached M3 supervisor if it is dead or wedged.
# m3_alive.sh checks PID+cmdline; m3_stalled.sh detects "alive but no log for
# 45 min and no task child" and this script then kills and restarts it.
$ErrorActionPreference = "SilentlyContinue"
$repo = "C:\Users\allen\Documents\kimi\Workspaces\agentRSI\FIDES"
if (Test-Path "$repo\experiments\m3\m3_verdict.json") { exit 0 }
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
$env:WSLENV = "DEEPSEEK_API_KEY/u"
$scripts = "/mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES/scripts"
$alive = & wsl.exe -d Ubuntu -- bash "$scripts/m3_alive.sh"
$stalled = & wsl.exe -d Ubuntu -- bash "$scripts/m3_stalled.sh"
if ($stalled -eq "stalled") {
    & wsl.exe -d Ubuntu -- bash "$scripts/m3_kill.sh"
    Start-Sleep -Seconds 3
    & wsl.exe -d Ubuntu -- bash "$scripts/m3_detach.sh"
} elseif ($alive -ne "alive") {
    & wsl.exe -d Ubuntu -- bash "$scripts/m3_detach.sh"
}
