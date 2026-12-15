<#
.SYNOPSIS
    Start the MIRL proxy that Hermes talks to.

.DESCRIPTION
    * Reads OPENROUTER_API_KEY from the process env, else from the User environment
      (it is never written to MIRL's config or logs).
    * Runs a cheap pre-flight: `mirl recover` then `mirl doctor` (no canary calls).
    * Then serves http://127.0.0.1:11435/v1 in the foreground. Ctrl+C to stop.

.EXAMPLE
    .\start-mirl.ps1
    .\start-mirl.ps1 -HomeDir D:\ai\MIRL -Port 11440
#>
[CmdletBinding()]
param(
    [string]$HomeDir = 'E:\MIRL\runtime',
    [int]$Port = 11435,
    [switch]$SkipDoctor
)

$ErrorActionPreference = 'Stop'
$venvPy = Join-Path $HomeDir 'venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) { throw "MIRL venv not found at $venvPy. Run scripts\install.ps1 first." }

$env:MIRL_HOME = $HomeDir
$SourceRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$env:PYTHONPATH = $SourceRoot

if (-not $env:OPENROUTER_API_KEY) {
    $fromUser = [Environment]::GetEnvironmentVariable('OPENROUTER_API_KEY', 'User')
    if ($fromUser) {
        $env:OPENROUTER_API_KEY = $fromUser
        Write-Host "[ok] OPENROUTER_API_KEY loaded from User environment (not printed)" -ForegroundColor Green
    } else {
        Write-Host "[info] No OPENROUTER_API_KEY. Cloud routing is blocked; local Heretic remains available." -ForegroundColor Yellow
    }
}

Write-Host "[..] recover"
& $venvPy -m mirl recover | Out-Host

if (-not $SkipDoctor) {
    Write-Host "[..] doctor (read-only checks)"
    & $venvPy -m mirl doctor | Out-Host
}

Write-Host ""
Write-Host "Serving OpenAI-compatible endpoint on http://127.0.0.1:$Port/v1" -ForegroundColor Cyan
Write-Host "Health : http://127.0.0.1:$Port/healthz"
Write-Host "Models : http://127.0.0.1:$Port/v1/models"
Write-Host "Stop   : Ctrl+C"
Write-Host ""
& $venvPy -m mirl serve --port $Port
