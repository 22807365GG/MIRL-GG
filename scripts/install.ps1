<#
.SYNOPSIS
    Install MIRL runtime state under E:\MIRL WITHOUT touching Hermes, Ollama,
    or any existing installation.

.DESCRIPTION
    Creates:
      E:\MIRL\runtime\                 (MIRL_HOME: config, database, logs, reports, backups)
      E:\MIRL\runtime\venv\            (isolated venv; the runtime is stdlib-only)
    The release source remains in the folder from which this script is run.
    Then runs `mirl init` and `mirl doctor`.

.NOTES
    Nothing is installed machine-wide. No registry keys. No PATH changes.
    No provider credentials are requested or written. Uninstall = delete the folder.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install.ps1
#>
[CmdletBinding()]
param(
    [string]$SourcePath = (Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)),
    [string]$HomeDir    = 'E:\MIRL\runtime',
    [string]$PythonExe  = 'python'
)

$ErrorActionPreference = 'Stop'
Write-Host "== MIRL install ==" -ForegroundColor Cyan
Write-Host "source : $SourcePath"
Write-Host "home   : $HomeDir"

# ---- 1. Python version gate -------------------------------------------------
$pyVersion = & $PythonExe -c "import sys; print('.'.join(map(str, sys.version_info[:2])))"
if ($LASTEXITCODE -ne 0) { throw "Python not found on PATH. Install Python 3.10+ and re-run." }
$pyMajor, $pyMinor = $pyVersion.Split('.')
if ([int]$pyMajor -lt 3 -or ([int]$pyMajor -eq 3 -and [int]$pyMinor -lt 10)) {
    throw "Python $pyVersion found; MIRL needs >= 3.10."
}
Write-Host "[ok] python $pyVersion"

# ---- 2. Never overwrite an existing install without consent -----------------
if (Test-Path $HomeDir) {
    $existing = Get-ChildItem $HomeDir -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Host "[warn] $HomeDir already exists and is not empty." -ForegroundColor Yellow
        Write-Host "       Re-running is safe (config is preserved unless -Force). Data: mirl.db, logs, backups."
    }
} else {
    New-Item -ItemType Directory -Path $HomeDir | Out-Null
}

# ---- 3. Isolated venv -------------------------------------------------------
$venv = Join-Path $HomeDir 'venv'
if (-not (Test-Path (Join-Path $venv 'Scripts\python.exe'))) {
    Write-Host "[..] creating venv"
    & $PythonExe -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
}
$venvPy = Join-Path $venv 'Scripts\python.exe'

# MIRL is stdlib-only. Do not upgrade pip or install packages during runtime setup.
# Import directly from the extracted source tree; this keeps installation offline.
$env:PYTHONPATH = $SourcePath

# ---- 4. Initialise ----------------------------------------------------------
$env:MIRL_HOME = $HomeDir
& $venvPy -m mirl init
if ($LASTEXITCODE -ne 0) { throw "mirl init failed" }

Write-Host ""
Write-Host "[..] diagnostics (network calls: OpenRouter catalogue + local Ollama only)" -ForegroundColor Cyan
& $venvPy -m mirl doctor

Write-Host ""
Write-Host "== done ==" -ForegroundColor Green
Write-Host "Home     : $HomeDir"
Write-Host "Config   : $HomeDir\config.json      (edit budgets, ports, thresholds)"
Write-Host "Start    : powershell -ExecutionPolicy Bypass -File `"$SourcePath\scripts\start-mirl.ps1`""
Write-Host "Cloud    : optional. Without OPENROUTER_API_KEY, cloud inference is blocked and local routing remains available."
Write-Host ""
Write-Host "Hermes is untouched. After smoke tests, update its custom provider manually using the printed endpoint settings."
