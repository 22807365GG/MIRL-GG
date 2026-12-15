<#
.SYNOPSIS
    Print the MIRL provider settings for Hermes. This script never edits Hermes config.
.DESCRIPTION
    Hermes custom-provider configuration is stored in config.yaml for this installation.
    The exact YAML structure must be inspected before automated edits are safe.
    This helper prints the endpoint and model alias only.
#>
[CmdletBinding()]
param(
    [int]$Port = 11435,
    [string]$ModelAlias = 'mirl:auto'
)
$ErrorActionPreference = 'Stop'
$baseUrl = "http://127.0.0.1:$Port/v1"
Write-Host 'MIRL Hermes provider settings (manual update only; no file changed):' -ForegroundColor Cyan
Write-Host "  Base URL : $baseUrl"
Write-Host "  Model    : $ModelAlias"
Write-Host ''
Write-Host 'Use Hermes custom provider setup to update the existing provider.'
Write-Host 'Do not edit config.yaml by regex. Preserve the current model/provider structure.'
Write-Host 'Keep the previous Local provider at 127.0.0.1:11436 as the rollback target.'
Write-Host ''
Write-Host 'MIRL must pass its local smoke test before changing Hermes.' -ForegroundColor Yellow
