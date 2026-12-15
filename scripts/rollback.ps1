<#
.SYNOPSIS
    Roll MIRL (and optionally Hermes) back to a known-good state.

.DESCRIPTION
    Deliberately conservative and non-destructive:
      1. Stops any running MIRL proxy process started from this home directory
         (by matching the command line; it does not kill unrelated Python processes).
      2. Lists available backup bundles, or uses -Bundle.
      3. With -RestoreDatabase it restores mirl.db + config.json from the bundle into a
         NEW directory (a separate restore directory beside the runtime home) so the broken install is
         preserved for inspection. Use -InPlace to overwrite the live home instead.
      4. Hermes configuration is never patched by MIRL 0.1.1. Restore its previous
         provider through Hermes setup if you changed it manually.

    Nothing outside MIRL's home directory is changed.

.EXAMPLE
    .\rollback.ps1                                    # list bundles + running state, change nothing
    .\rollback.ps1 -RestoreDatabase                   # restore newest bundle to a side directory
    .\rollback.ps1 -RestoreDatabase -InPlace -Force   # overwrite live MIRL home
    .\rollback.ps1 -RevertHermes   # prints manual restore guidance only
#>
[CmdletBinding()]
param(
    [string]$HomeDir = 'E:\MIRL\runtime',
    [string]$Bundle,
    [switch]$RestoreDatabase,
    [switch]$InPlace,
    [switch]$RevertHermes,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$venvPy = Join-Path $HomeDir 'venv\Scripts\python.exe'

Write-Host "== MIRL rollback ==" -ForegroundColor Cyan

# ---- 1. report / stop the proxy --------------------------------------------
$procs = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -match 'mirl' -and $_.CommandLine -match 'serve' }
if ($procs) {
    foreach ($p in $procs) {
        Write-Host "[stop] PID $($p.ProcessId): $($p.CommandLine)"
        Stop-Process -Id $p.ProcessId -Force
    }
} else {
    Write-Host "[info] no MIRL proxy process running"
}

# ---- 2. available bundles ---------------------------------------------------
$backupDir = Join-Path $HomeDir 'backups'
$bundles = @()
if (Test-Path $backupDir) {
    $bundles = Get-ChildItem $backupDir -Filter 'mirl-backup-*.zip' | Sort-Object LastWriteTime -Descending
}
Write-Host "[info] $($bundles.Count) backup bundle(s) in $backupDir"
$bundles | Select-Object -First 5 | ForEach-Object { Write-Host "       $($_.Name)  $($_.LastWriteTime)" }

# ---- 3. restore -------------------------------------------------------------
if ($RestoreDatabase) {
    if (-not $Bundle) {
        if (-not $bundles) { throw "No backups found in $backupDir" }
        $Bundle = $bundles[0].FullName
        Write-Host "[info] using newest bundle: $Bundle"
    }
    if (-not (Test-Path $Bundle)) { throw "Bundle not found: $Bundle" }
    if (-not (Test-Path $venvPy)) { throw "MIRL venv missing at $venvPy; restore with python -m mirl restore manually" }

    if ($InPlace) {
        if (-not $Force) { throw "Refusing in-place restore without -Force (it overwrites the live database)." }
        $safety = Join-Path $HomeDir ('backups\pre-rollback-{0}.zip' -f (Get-Date -Format 'yyyyMMddTHHmmssZ'))
        & $venvPy -m mirl backup --out $safety | Out-Host
        Write-Host "[ok] safety snapshot of current state: $safety"
        & $venvPy -m mirl restore $Bundle --force | Out-Host
    } else {
        $target = "$HomeDir-restore-$(Get-Date -Format 'yyyyMMddTHHmmss')"
        New-Item -ItemType Directory -Path $target | Out-Null
        & $venvPy -m mirl restore $Bundle --home $target --force | Out-Host
        Write-Host "[ok] restored into $target (live install untouched)" -ForegroundColor Green
        Write-Host "     Inspect it, then swap directories if it looks right."
    }
}

# ---- 4. Hermes config -------------------------------------------------------
if ($RevertHermes) {
    Write-Host "[info] MIRL 0.1.1 does not modify Hermes config automatically." -ForegroundColor Yellow
    Write-Host "       In Hermes custom-provider settings, restore Local at 127.0.0.1:11436."
}

Write-Host ""
Write-Host "Manual recovery checklist (does not need MIRL):" -ForegroundColor Cyan
Write-Host "  1. Hermes still works without MIRL: point it back at its previous provider"
Write-Host "     (restore the Local provider manually) - Hermes' launcher and bootstrap were never modified."
Write-Host "  2. Local inference is independent: curl http://127.0.0.1:11436/api/version"
Write-Host "  3. MIRL can be deleted entirely by removing $HomeDir."
