<#
.SYNOPSIS
  Build Headstart for Windows: dist\Headstart\ (the program) and dist\Headstart-Setup-<version>.exe with
  dist\SHA256SUMS.txt.

.DESCRIPTION
  Needs Python 3.12 with packaging\windows\requirements.lock installed, and Inno Setup 6.3 or later.
  A fresh build environment, from the repository root:

    py -3.12 -m venv .venv-build
    .venv-build\Scripts\python -m pip install --require-hashes --no-deps -r packaging\windows\build-tools.lock
    .venv-build\Scripts\python -m pip install --require-hashes --no-deps --no-build-isolation -r packaging\windows\requirements.lock
    powershell -ExecutionPolicy Bypass -File packaging\windows\build.ps1 -Python .venv-build\Scripts\python.exe

  -Repo owner/name turns on the update check (which GitHub releases page the tray app looks at);
  -Commit records the commit in the build. GitHub Actions passes both.
#>
[CmdletBinding()]
param(
    [string]$Repo = "",
    [string]$Commit = "",
    [string]$Python = "python",
    [switch]$SkipInstaller
)
$ErrorActionPreference = "Stop"
Set-StrictMode -Version 3.0

function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($Arguments -join ' ') failed (exit code $LASTEXITCODE)" }
}

function Find-Iscc {
    $found = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    $candidates = @(
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    )
    foreach ($c in $candidates) { if ($c -and (Test-Path $c)) { return $c } }
    throw "Inno Setup 6 not found. Install it from jrsoftware.org (6.3 or later), or pass -SkipInstaller."
}

$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (Test-Path $Python) { $Python = (Resolve-Path $Python).Path }   # a relative path, before changing folder
Push-Location $Root
try {
    $pyVersion = (& $Python -c "import sys; print('%d.%d' % sys.version_info[:2])").Trim()
    if ($pyVersion -ne "3.12") { throw "Build with Python 3.12 (requirements.lock is for 3.12); $Python is $pyVersion" }

    Write-Host "==> Stamping version and build info"
    # Flags only when given: Windows PowerShell drops empty-string arguments to programs.
    $stampArgs = @("packaging\windows\stamp.py")
    if ($Repo) { $stampArgs += @("--repo", $Repo) }
    if ($Commit) { $stampArgs += @("--commit", $Commit) }
    Invoke-Checked $Python $stampArgs
    $version = (& $Python -c "import headstart; print(headstart.__version__)").Trim()
    if ($version -notmatch '^\d+\.\d+\.\d+$') { throw "odd version '$version'" }

    Write-Host "==> PyInstaller"
    foreach ($old in @("dist\Headstart", "build\pyinstaller")) {
        if (Test-Path $old) { Remove-Item -Recurse -Force $old }
    }
    Invoke-Checked $Python @("-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", "dist",
                             "--workpath", "build\pyinstaller", "packaging\windows\headstart.spec")
    foreach ($exe in @("Headstart.exe", "headstart-cli.exe")) {
        if (-not (Test-Path "dist\Headstart\$exe")) { throw "PyInstaller did not produce $exe" }
    }

    if ($SkipInstaller) { return }

    Write-Host "==> Inno Setup"
    $iscc = Find-Iscc
    $isccArgs = @("/Qp", "/DAppVersion=$version", "/DSourceDir=$Root\dist\Headstart", "/O$Root\dist")
    if ($Repo) { $isccArgs += "/DAppRepo=$Repo" }        # stamp.py has already refused an odd name
    $isccArgs += "packaging\windows\headstart.iss"
    Invoke-Checked $iscc $isccArgs

    $setupName = "Headstart-Setup-$version.exe"
    if (-not (Test-Path "dist\$setupName")) { throw "Inno Setup did not produce $setupName" }
    $hash = (Get-FileHash "dist\$setupName" -Algorithm SHA256).Hash.ToLowerInvariant()
    # The format `sha256sum -c` reads: hash, two spaces, file name.
    [IO.File]::WriteAllText((Join-Path $Root "dist\SHA256SUMS.txt"), "$hash  $setupName`n",
                            [Text.Encoding]::ASCII)
    Write-Host "==> Built dist\$setupName"
    Write-Host "    SHA-256 $hash"
}
finally {
    Pop-Location
}
