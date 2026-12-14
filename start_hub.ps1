<#
.SYNOPSIS
    Launch the DGZX 东莞中学莞城本部 (2025 baseline) Central Collaboration Hub.
.DESCRIPTION
    Windows PowerShell 5.1 launcher that starts uvicorn on a configurable host/port
    (default 127.0.0.1:18780), ensures a local dev token if DGZX_TOKEN is unset,
    and prints the Hub URL and active token for alumni workers.
#>
param(
    [string]$BindHost = $(if ($env:DGZX_HUB_HOST) { $env:DGZX_HUB_HOST } else { "127.0.0.1" }),
    [int]$Port = $(if ($env:DGZX_HUB_PORT) { [int]$env:DGZX_HUB_PORT } else { 18780 }),
    [string]$PythonExe = "",
    [switch]$Reload
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $RepoRoot

if (-not $PythonExe) {
    $PreferredPy = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe" } else { "" }
    if ($PreferredPy -and (Test-Path -LiteralPath $PreferredPy)) {
        $PythonExe = $PreferredPy
    } else {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd) {
            $PythonExe = $cmd.Source
        } else {
            throw "Python 3.12 not found. Pass -PythonExe <path\to\python.exe>."
        }
    }
}

$env:DGZX_REPO_ROOT = $RepoRoot
$env:DGZX_HUB_HOST = $BindHost
$env:DGZX_HUB_PORT = "$Port"
if (-not $env:DGZX_ALLOW_LOCAL_DASHBOARD) {
    $env:DGZX_ALLOW_LOCAL_DASHBOARD = "1"
}

$TokenDisplay = & $PythonExe -c "from dgzx_hub.config import get_settings; s = get_settings(); print(s.token + '|' + ('DEV' if s.is_dev_token else 'ENV'))"
if ($LASTEXITCODE -ne 0) {
    throw "Failed to initialize dgzx_hub.config using $PythonExe"
}
$Parts = ($TokenDisplay | Select-Object -Last 1).Trim().Split("|")
$ActiveToken = $Parts[0]
$TokenSource = if ($Parts.Length -gt 1) { $Parts[1] } else { "UNKNOWN" }

$HubUrl = "http://${BindHost}:${Port}"

Write-Host ""
Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host " DGZX 东莞中学莞城本部 · 2025 多智能体三维重建协作中枢 (Hub)" -ForegroundColor Cyan
Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host " Hub URL     : $HubUrl" -ForegroundColor Green
Write-Host " Health API  : $HubUrl/api/health" -ForegroundColor Gray
Write-Host " API Docs    : $HubUrl/docs" -ForegroundColor Gray
Write-Host " WebSocket   : ws://${BindHost}:${Port}/ws/live" -ForegroundColor Gray
Write-Host " Token ($TokenSource) : $ActiveToken" -ForegroundColor Yellow
Write-Host " Python      : $PythonExe" -ForegroundColor Gray
Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host ""

$UvicornArgs = @("-m", "uvicorn", "dgzx_hub.server:app", "--host", $BindHost, "--port", "$Port")
if ($Reload) {
    $UvicornArgs += "--reload"
}

& $PythonExe @UvicornArgs
