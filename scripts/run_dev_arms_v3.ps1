# Run the RealFix dev arms on the hosted DeepSeek baseline.
#
# Baseline: deepseek-flash, scaffold v3, thinking(low), 32768 output tokens,
# token budget 400k per task. Each candidate is evaluated by the official
# SWE-bench harness through the Windows->WSL adapter.
#
# Usage:
#   pwsh -File scripts/run_dev_arms_v3.ps1
#   pwsh -File scripts/run_dev_arms_v3.ps1 -Arms iterative -InstanceIds pytest-dev__pytest-7432
param(
    [string[]]$Arms = @("iterative", "greedy", "fides_single_line", "fides_full_archive"),
    [string[]]$InstanceIds = @(
        "sympy__sympy-13798",
        "sphinx-doc__sphinx-9230",
        "astropy__astropy-8707",
        "pylint-dev__pylint-7080",
        "matplotlib__matplotlib-25332",
        "pytest-dev__pytest-7432"
    ),
    [string]$PredictionsRoot = "artifacts/predictions/deepseek-v3-arms",
    [string]$WorkRoot = "artifacts/deepseek-v3-arms",
    [string]$SandboxRoot = "artifacts/sandbox-dev"
)

$ErrorActionPreference = "Stop"
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
if (-not $env:DEEPSEEK_API_KEY) { throw "DEEPSEEK_API_KEY is not set for this user" }
New-Item -ItemType Directory -Force -Path $PredictionsRoot | Out-Null

$failed = @()
foreach ($arm in $Arms) {
    Write-Output "=== ARM $arm start $(Get-Date -Format o) ==="
    $sandbox = "cd /mnt/c/Users/allen/Documents/Kimi/Workspaces/agentRSI/FIDES && " +
        ".venv-linux/bin/python experiments/realfix_swebench_sandbox.py " +
        "--dataset data/SWE-bench_Verified.jsonl --model-name deepseek-flash " +
        "--work-root $SandboxRoot/$arm --timeout 1800"
    $cliArgs = @(
        "experiments/exp_fides_realfix_run.py", "run",
        "--manifest", "experiments/realfix_30_manifest.json",
        "--plan", "experiments/realfix_30_plan_v3_think.json",
        "--arm", $arm
    )
    foreach ($id in $InstanceIds) { $cliArgs += @("--instance-id", $id) }
    $cliArgs += @(
        "--base-url", "https://api.deepseek.com",
        "--api-key-env", "DEEPSEEK_API_KEY",
        "--max-output-tokens", "32768",
        "--reasoning-effort", "low",
        "--model-timeout", "900",
        "--repository-cache", "artifacts/repositories",
        "--predictions", "$PredictionsRoot/$arm.jsonl",
        "--work-dir", $WorkRoot,
        "--sandbox-command", "wsl.exe", "-d", "Ubuntu", "bash", "-lc", $sandbox
    )
    & .\.venv\Scripts\python.exe @cliArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Output "=== ARM $arm FAILED exit=$LASTEXITCODE $(Get-Date -Format o) ==="
        $failed += $arm
    }
    else {
        Write-Output "=== ARM $arm done $(Get-Date -Format o) ==="
    }
}

if ($failed.Count -gt 0) {
    Write-Output "FAILED ARMS: $($failed -join ', ')"
    exit 1
}
Write-Output "ALL ARMS COMPLETE"
