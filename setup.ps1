# Headstart setup for Windows. Safe to run again; it never overwrites your settings.
#   Double-click setup.cmd in this folder (it runs this script without changing PowerShell's settings), or
#   in a terminal here:   powershell -ExecutionPolicy Bypass -File setup.ps1
# This script was written from Windows documentation and has not been run on a Windows computer by
# Headstart's authors. If a step fails, the message says which command to try by hand.
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Find-Python {
    foreach ($cand in @("py -3.13", "py -3.12", "py -3.11", "python")) {
        $parts = $cand.Split(" ")
        $exe = $parts[0]
        $rest = @()
        if ($parts.Length -gt 1) { $rest = $parts[1..($parts.Length - 1)] }
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        & $exe @rest -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) { return ,@($exe) + $rest }
    }
    return $null
}

$py = Find-Python
if (-not $py) {
    Write-Host "Headstart needs Python 3.11 or newer, and none was found."
    Write-Host "Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then run this again."
    exit 1
}
$pyExe = $py[0]
$pyArgs = @()
if ($py.Length -gt 1) { $pyArgs = $py[1..($py.Length - 1)] }

Write-Host "== Python environment"
if (-not (Test-Path ".venv")) { & $pyExe @pyArgs -m venv .venv }
$venv = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
& $venv -m pip install --quiet --upgrade pip
& $venv -m pip install --quiet -e .

Write-Host "== Chromium (builds the PDFs and fills in application forms)"
try { & $venv -m playwright install chromium | Out-Null }
catch { Write-Host "   Chromium did not install. Headstart still runs; PDFs and form prefill will not work until it does." }

Write-Host "== Settings"
New-Item -ItemType Directory -Force -Path "config", "data" | Out-Null
& $venv -m headstart init

Write-Host "== Start at log on"
try { & $venv -m headstart service install }
catch { Write-Host "   Could not set up the background service; you can still run  .venv\Scripts\python -m headstart run  by hand." }

Write-Host ""
Write-Host "== Setup in your browser"
Start-Sleep -Seconds 4
& $venv -m headstart setup

Write-Host ""
Write-Host "Installed. Useful later:"
Write-Host "  .venv\Scripts\python -m headstart doctor            check everything"
Write-Host "  .venv\Scripts\python -m headstart setup             open the browser setup again"
Write-Host "  .venv\Scripts\python -m headstart service restart   after changing config\config.yaml"
Write-Host "  Logs: data\headstart.log"
