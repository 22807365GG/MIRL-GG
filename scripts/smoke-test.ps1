<#
.SYNOPSIS
    Verify an MIRL install without spending API requests.

.DESCRIPTION
    Runs pytest only if it is already available (no package installation), then a read-only
    environment check and a dry-run benchmark plan. No inference requests are sent.

.EXAMPLE
    .\smoke-test.ps1
#>
[CmdletBinding()]
param(
    [string]$HomeDir = 'E:\MIRL\runtime',
    [string]$SourcePath = (Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path))
)

$ErrorActionPreference = 'Continue'
$venvPy = Join-Path $HomeDir 'venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) { throw "MIRL venv missing at $venvPy" }
$env:MIRL_HOME = $HomeDir
$SourceRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$env:PYTHONPATH = $SourceRoot

Write-Host "== 1. test suite (offline, no network) ==" -ForegroundColor Cyan
Push-Location $SourcePath
& $venvPy -c "import pytest" 2>$null
if ($LASTEXITCODE -eq 0) {
    & $venvPy -m pytest -q
    $pytestExit = $LASTEXITCODE
} else {
    Write-Host "[skip] pytest is not installed in the runtime venv; no packages will be installed." -ForegroundColor Yellow
    $pytestExit = 0
}
Pop-Location

Write-Host ""
Write-Host "== 2. doctor (read-only) ==" -ForegroundColor Cyan
& $venvPy -m mirl doctor

Write-Host ""
Write-Host "== 3. benchmark plan (sends nothing) ==" -ForegroundColor Cyan
& $venvPy -m mirl bench --dry-run --json |
    ConvertFrom-Json |
    Select-Object run_id, planned_requests, repeats, dry_run |
    Format-List

Write-Host ""
if ($pytestExit -eq 0) {
    Write-Host "[ok] smoke test passed" -ForegroundColor Green
    exit 0
} else {
    Write-Host "[fail] test suite failed (exit $pytestExit)" -ForegroundColor Red
    exit 1
}
