<#
.SYNOPSIS
    Register (or remove) the daily MIRL maintenance task with Task Scheduler.

.DESCRIPTION
    Runs as the CURRENT user, no elevation, no network beyond the maintenance script's own
    calls. Default schedule: daily at 03:15 local, missed runs allowed, no wake.

.EXAMPLE
    .\register-maintenance-task.ps1
    .\register-maintenance-task.ps1 -Time 06:00 -Canaries 0
    .\register-maintenance-task.ps1 -Remove
#>
[CmdletBinding()]
param(
    [string]$TaskName = 'MIRL Daily Maintenance',
    [string]$Time     = '03:15',
    [int]$Canaries    = 0,
    [string]$HomeDir  = 'E:\MIRL\runtime',
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'

if ($Remove) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[ok] removed scheduled task '$TaskName'" -ForegroundColor Green
    } else {
        Write-Host "[info] no such task: $TaskName"
    }
    return
}

$script = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) 'daily-maintenance.ps1'
if (-not (Test-Path $script)) { throw "maintenance script not found: $script" }

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`" -HomeDir `"$HomeDir`" -Canaries $Canaries"
$trigger  = New-ScheduledTaskTrigger -Daily -At $Time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Description 'MIRL discovery, health, ranking and backup' |
    Out-Null

Write-Host "[ok] registered '$TaskName' daily at $Time" -ForegroundColor Green
Write-Host "     Verify: Get-ScheduledTask -TaskName '$TaskName' | Get-ScheduledTaskInfo"
Write-Host "     Remove: .\register-maintenance-task.ps1 -Remove"
