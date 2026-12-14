<#
.SYNOPSIS
    Start a DGZX (东莞中学莞城本部 2025) Alumni Resident Worker Daemon on Windows PowerShell 5.1.

.DESCRIPTION
    Connects an alumnus workstation to the central DGZX Collaboration Hub (`http://127.0.0.1:18780`
    or over an authorized SSH/VPN tunnel). Automatically discovers local Python 3.12, Blender 5.3,
    and Codex CLI (`gpt-6.3-astra`).

    SECURITY & SANDBOXING NOTES:
    - Do NOT expose the Hub port directly to the public internet; use SSH port forwarding
      (`ssh -N -L 127.0.0.1:18780:127.0.0.1:18780 user@hub-host`) or a private tailnet.
    - `dgzx_hub.astra.codex_driver` strips `DGZX_TOKEN` and GitHub secrets from all child
      `codex exec` processes and enforces `-s workspace-write` (Builder) / `-s read-only` (Blind Critic).
    - For untrusted third-party PR code or multi-tenant machines, prefer running the worker
      inside `Dockerfile.worker` (`docker run --read-only --cap-drop=ALL ...`) so OS-level
      filesystem and network isolation backstop Codex's sandbox.
    - Never mount the raw un-desensitized alumni photo archive into a worker container.

.EXAMPLE
    .\start_worker.ps1 -HubUrl "http://127.0.0.1:18780" -WorkerName "alum-rtx5070" -Token $env:DGZX_TOKEN
.EXAMPLE
    .\start_worker.ps1 -WorkerName "alum-live" -UseCodex
#>
param(
    [string]$HubUrl = $(if ($env:DGZX_HUB_URL) { $env:DGZX_HUB_URL } else { "http://127.0.0.1:18780" }),
    [string]$Token = $env:DGZX_TOKEN,
    [string]$WorkerName = $(if ($env:DGZX_WORKER_NAME) { $env:DGZX_WORKER_NAME } else { "alum-$($env:COMPUTERNAME.ToLower())" }),
    [string]$WorkDir = $env:DGZX_WORK_DIR,
    [string]$PilotBlend = $env:DGZX_PILOT_BLEND,
    [string]$Capabilities = "",
    [switch]$UseCodex,
    [switch]$DryRun,
    [switch]$Once,
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $RepoRoot

if (-not $PythonExe) {
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Get-Command python -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue)
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath $c)) {
            $PythonExe = $c
            break
        }
    }
}
if (-not $PythonExe) {
    throw "Python 3.12 executable not found. Pass -PythonExe <path>."
}

if (-not $Token) {
    $devTokenFile = Join-Path $RepoRoot "runtime\.dev_token"
    if (Test-Path -LiteralPath $devTokenFile) {
        $Token = (Get-Content -LiteralPath $devTokenFile -Raw).Trim()
        Write-Host "[worker] Loaded local dev token from runtime\.dev_token" -ForegroundColor Yellow
    }
}
if (-not $Token) {
    throw "No Hub token supplied. Set `$env:DGZX_TOKEN or pass -Token <token>."
}

$cliArgs = @(
    "-m", "dgzx_hub.worker_cli",
    "--hub", $HubUrl,
    "--token", $Token,
    "--worker-name", $WorkerName
)
if ($WorkDir) { $cliArgs += @("--work", $WorkDir) }
if ($PilotBlend) { $cliArgs += @("--blend", $PilotBlend) }
if ($Capabilities) { $cliArgs += @("--capabilities", $Capabilities) }
if ($UseCodex) { $cliArgs += "--use-codex" }
if ($DryRun) { $cliArgs += "--dry-run" }
if ($Once) { $cliArgs += "--once" }

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " DGZX 2025 Alumni Resident Worker ($WorkerName)" -ForegroundColor Cyan
Write-Host " Hub: $HubUrl | Codex Live: $UseCodex | DryRun: $DryRun" -ForegroundColor Gray
Write-Host "==========================================================" -ForegroundColor Cyan

& $PythonExe @cliArgs
exit $LASTEXITCODE
