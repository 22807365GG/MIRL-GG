<#
.SYNOPSIS
    The periodic loop: discover -> health -> (optional bench) -> rank -> backup.

.DESCRIPTION
    Designed for a scheduled task. Costs zero requests for discovery and health telemetry;
    inference canaries and benchmarks are disabled by default. Discovery, ranking, and
    backups run without model inference requests.

    Exit codes: 0 ok, 1 warnings, 2 hard failure (the task scheduler logs this).

.EXAMPLE
    .\daily-maintenance.ps1
    .\daily-maintenance.ps1 -Canaries 0 -SkipBackup
#>
[CmdletBinding()]
param(
    [string]$HomeDir  = 'E:\MIRL\runtime',
    [int]$Canaries    = 0,
    [switch]$SkipBackup,
    [switch]$RunBench,
    [int]$BenchModels = 3
)

$ErrorActionPreference = 'Continue'

function Get-EligiblePks {
    param([string]$HomeDir, [int]$Limit)
    $json = & (Join-Path $HomeDir 'venv\Scripts\python.exe') -m mirl rank --json 2>$null
    try { $rows = $json | ConvertFrom-Json } catch { return '' }
    ($rows | Where-Object { $_.provider -ne 'ollama' } | Select-Object -First $Limit |
        ForEach-Object { $_.pk }) -join ','
}

$venvPy = Join-Path $HomeDir 'venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) { Write-Error "MIRL venv missing at $venvPy"; exit 2 }
$env:MIRL_HOME = $HomeDir
$SourceRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$env:PYTHONPATH = $SourceRoot

$log = Join-Path $HomeDir ('logs\maintenance-{0}.log' -f (Get-Date -Format 'yyyyMMdd'))
function Write-Log([string]$msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format 's'), $msg
    Write-Host $line
    Add-Content -Path $log -Value $line
}

Write-Log "== maintenance start =="
$exit = 0

Write-Log "discover"
& $venvPy -m mirl discover 2>&1 | Tee-Object -FilePath $log -Append | Out-Null
if ($LASTEXITCODE -ne 0) { Write-Log "discover FAILED"; $exit = 2 }

if ($Canaries -gt 0) {
    Write-Log "health --canary $Canaries"
    & $venvPy -m mirl health --canary $Canaries 2>&1 | Tee-Object -FilePath $log -Append | Out-Null
    if ($LASTEXITCODE -ne 0) { Write-Log "health WARN"; if ($exit -eq 0) { $exit = 1 } }
}

if ($RunBench) {
    # Benchmarking is capped by config (quota.max_bench_requests_per_day) and stops
    # cleanly when the budget is exhausted; it never eats the routing reserve.
    $modelPks = Get-EligiblePks -HomeDir $HomeDir -Limit $BenchModels
    if ($modelPks) {
        Write-Log "bench (max $BenchModels models)"
        & $venvPy -m mirl bench --models $modelPks 2>&1 |
            Tee-Object -FilePath $log -Append | Out-Null
        if ($LASTEXITCODE -ne 0) { Write-Log "bench WARN"; if ($exit -eq 0) { $exit = 1 } }
    } else {
        Write-Log "bench skipped: no eligible remote models"
    }
}

Write-Log "rank (writes reports)"
foreach ($cls in @('chat','complex_reasoning','code_python','code_powershell','debug','long_context','tool_calling','instruction_following')) {
    & $venvPy -m mirl rank --task-class $cls 2>&1 | Out-Null
}

if (-not $SkipBackup) {
    Write-Log "backup"
    & $venvPy -m mirl backup 2>&1 | Tee-Object -FilePath $log -Append | Out-Null
    if ($LASTEXITCODE -ne 0) { Write-Log "backup FAILED"; $exit = 2 }

    # Keep the 14 most recent bundles; delete older ones only inside MIRL's own folder.
    $backups = Get-ChildItem (Join-Path $HomeDir 'backups') -Filter 'mirl-backup-*.zip' |
               Sort-Object LastWriteTime -Descending
    if ($backups.Count -gt 14) {
        $backups | Select-Object -Skip 14 | ForEach-Object {
            Write-Log "prune $($_.Name)"
            Remove-Item $_.FullName -Force
        }
    }
}

Write-Log "== maintenance end (exit $exit) =="
exit $exit

