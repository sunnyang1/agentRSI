# Run the G1 three-repeat sample: base arm, six dev tasks, recommended config.
# Scheduled task driver; survives session end. Logs to artifacts/logs/g1-3x.log.
$ErrorActionPreference = "Continue"
$repo = "C:\Users\allen\Documents\kimi\Workspaces\agentRSI\FIDES"
Set-Location $repo
$env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
New-Item -ItemType Directory -Force artifacts\logs | Out-Null
Start-Transcript -Path (Join-Path $repo "artifacts\logs\g1-3x.log") -Force | Out-Null

function Wait-Docker {
    for ($i = 1; $i -le 24; $i++) {
        & docker version --format "{{.Server.Version}}" *> $null
        if ($LASTEXITCODE -eq 0) { return $true }
        Start-Sleep -Seconds 10
    }
    return $false
}
if (-not (Wait-Docker)) { Write-Output "DOCKER_UNAVAILABLE"; Stop-Transcript; exit 1 }

$ids = @(
    "sympy__sympy-13798",
    "sphinx-doc__sphinx-9230",
    "astropy__astropy-8707",
    "pylint-dev__pylint-7080",
    "matplotlib__matplotlib-25332",
    "pytest-dev__pytest-7432"
)
$root = "artifacts/g1-head-20261208"
New-Item -ItemType Directory -Force $root | Out-Null

for ($r = 1; $r -le 3; $r++) {
    $runDir = "$root/run$r"
    $predFile = "$root/run$r-base.jsonl"
    New-Item -ItemType Directory -Force (Split-Path $predFile) | Out-Null
    Write-Output "=== RUN $r start $(Get-Date -Format o) ==="
    $args = @(
        "experiments/exp_fides_realfix_run.py", "run",
        "--manifest", "experiments/realfix_30_manifest.json",
        "--plan", "experiments/realfix_30_plan_v3_recommended.json",
        "--arm", "base",
        "--base-url", "https://api.deepseek.com/v1",
        "--api-key-env", "DEEPSEEK_API_KEY",
        "--max-output-tokens", "65536",
        "--reasoning-effort", "max",
        "--model-timeout", "1800",
        "--repository-cache", "artifacts/repositories",
        "--predictions", $predFile,
        "--work-dir", $runDir
    )
    foreach ($id in $ids) { $args += @("--instance-id", $id) }
    & .\.venv\Scripts\python.exe @args
    if ($LASTEXITCODE -ne 0) {
        Write-Output "=== RUN $r generation FAILED exit=$LASTEXITCODE ==="
        continue
    }
    $sha = (Get-FileHash $predFile -Algorithm SHA256).Hash.Substring(0, 8).ToLower()
    $runId = "g1head-r$r-$sha"
    Write-Output "=== RUN $r eval $runId ==="
    & wsl.exe -d Ubuntu -- bash scripts/eval_one_run.sh $predFile $runId
    if ($LASTEXITCODE -ne 0) { Write-Output "=== RUN $r eval FAILED exit=$LASTEXITCODE ===" }
    Write-Output "=== RUN $r done $(Get-Date -Format o) ==="
}

Write-Output "=== SUMMARY ==="
& .\.venv\Scripts\python.exe scripts/g1_summary.py "logs/evaluation/g1head-*/results.json"
Write-Output "=== G1 DRIVER DONE $(Get-Date -Format o) ==="
Stop-Transcript | Out-Null
