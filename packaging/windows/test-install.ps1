<#
.SYNOPSIS
  Install a built Headstart-Setup-<version>.exe silently, check it end to end, then uninstall it.

.DESCRIPTION
  Used by GitHub Actions after every build, and safe to run on a spare Windows PC or VM:

    powershell -ExecutionPolicy Bypass -File packaging\windows\test-install.ps1 -Setup dist\Headstart-Setup-0.3.0.exe

  It refuses to run where Headstart is already installed (it would uninstall it at the end). The program
  is pointed at a scratch data folder, so a real %LOCALAPPDATA%\Headstart is never read or changed.

  Checks: files and shortcut; the sign-in entry is exactly what the tray app writes; the uninstall entry;
  the engine starts, serves the bundled pages in UTF-8 mode, and cleans up (engine --smoke); the support
  tool runs; the tray app starts, its engine answers /health, and --quit stops both; a silent reinstall
  over a running copy quits it and starts it again; a silent uninstall removes the program, the sign-in
  entry and the uninstall entry but keeps the person's data.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Setup
)
$ErrorActionPreference = "Stop"
Set-StrictMode -Version 3.0

$Setup = (Resolve-Path $Setup).Path
[Console]::OutputEncoding = [Text.Encoding]::UTF8     # the packaged programs write UTF-8
$App = Join-Path $env:LOCALAPPDATA "Programs\Headstart"
$Exe = Join-Path $App "Headstart.exe"
$Cli = Join-Path $App "headstart-cli.exe"
$Uninstaller = Join-Path $App "unins000.exe"
$RealData = Join-Path $env:LOCALAPPDATA "Headstart"
$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$UninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{A3D288C2-5025-45ED-B3DB-C46B844E18F4}_is1"
$Shortcut = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Headstart.lnk"
$Scratch = Join-Path ([IO.Path]::GetTempPath()) ("headstart-test-" + [guid]::NewGuid().ToString("N"))
$Home1 = Join-Path $Scratch "home"
$Logs = Join-Path $Scratch "logs"
New-Item -ItemType Directory -Force $Logs | Out-Null

function Step([string]$m) { Write-Host "==> $m" }
function Fail([string]$m) { throw "INSTALL TEST FAILED: $m" }
function Quote([string]$s) { return '"' + $s + '"' }

function Start-Waited([string]$File, [string[]]$ArgumentList, [int]$TimeoutSeconds = 300) {
    $p = Start-Process -FilePath $File -ArgumentList $ArgumentList -PassThru
    $null = $p.Handle                                 # without this, ExitCode can come back empty
    if (-not $p.WaitForExit($TimeoutSeconds * 1000)) {
        try { $p.Kill() } catch { }
        Fail "$File $($ArgumentList -join ' ') did not finish within $TimeoutSeconds s"
    }
    return $p.ExitCode
}

function Wait-Until([scriptblock]$Condition, [int]$TimeoutSeconds, [string]$What) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (& $Condition) { return }
        Start-Sleep -Milliseconds 500
    }
    Fail "timed out after $TimeoutSeconds s waiting for: $What"
}

function Read-Runtime {
    $f = Join-Path $Home1 "data\runtime.json"
    if (-not (Test-Path $f)) { return $null }
    try { return Get-Content $f -Raw | ConvertFrom-Json } catch { return $null }
}

function Get-Health($rt) {
    # WebClient with no proxy works the same in Windows PowerShell 5.1 and PowerShell 7.
    $wc = New-Object System.Net.WebClient
    $wc.Proxy = $null
    try { return ($wc.DownloadString("http://127.0.0.1:$($rt.port)/health") | ConvertFrom-Json) }
    catch { return $null }
    finally { $wc.Dispose() }
}

function Test-Healthy {
    try {
        $rt = Read-Runtime
        if (-not $rt) { return $false }
        $h = Get-Health $rt
        return [bool]($h -and $h.instance -eq $rt.instance)
    } catch { return $false }                         # a half-written file or a missing field: not yet
}

function Get-HeadstartProcesses {   # callers wrap it in @(): PowerShell returns an empty list as $null
    return @(Get-CimInstance Win32_Process -Filter "Name = 'Headstart.exe'" |
             Where-Object { $_.ExecutablePath -eq $Exe })
}

function Install-Silently([string]$LogName) {
    $code = Start-Waited $Setup @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                                  ("/LOG=" + (Quote (Join-Path $Logs $LogName))))
    if ($code -ne 0) { Fail "installer exit code $code (log: $Logs\$LogName)" }
}

if (Test-Path $App) { Fail "Headstart is already installed in $App; run this on a PC without it" }
$dataExisted = Test-Path $RealData
$env:HEADSTART_HOME = $Home1                          # every Headstart started below uses the scratch folder
$ok = $false
try {
    Step "Silent install"
    Install-Silently "install.log"
    foreach ($f in @($Exe, $Cli, $Uninstaller, $Shortcut, (Join-Path $App "LICENSE.txt"))) { if (-not (Test-Path $f)) { Fail "missing $f" } }

    Step "Sign-in entry matches what the tray app writes"
    $run = (Get-ItemProperty -Path $RunKey -Name "Headstart" -ErrorAction SilentlyContinue).Headstart
    $want = (Quote $Exe) + " --background"
    if ($run -ne $want) { Fail "Run value is [$run], expected [$want]" }

    Step "Uninstall entry"
    $u = Get-ItemProperty -Path $UninstallKey -ErrorAction SilentlyContinue
    if (-not $u) { Fail "no uninstall entry under HKCU" }
    $expected = [regex]::Match((Split-Path $Setup -Leaf), '\d+\.\d+\.\d+').Value
    if ($u.DisplayVersion -ne $expected) { Fail "DisplayVersion [$($u.DisplayVersion)], expected [$expected]" }

    Step "Engine smoke test (bundled pages, UTF-8 mode, clean exit)"
    $code = Start-Waited $Exe @("--engine", "--smoke") 180
    if ($code -ne 0) {
        Get-Content (Join-Path $Home1 "data\headstart.log") -Tail 60 -ErrorAction SilentlyContinue
        Fail "engine --smoke exit code $code"
    }
    if (-not (Test-Path (Join-Path $Home1 "config\config.yaml"))) { Fail "first-run settings were not written" }
    if (Test-Path (Join-Path $Home1 "data\runtime.json")) { Fail "runtime.json left behind after the engine stopped" }

    Step "Support tool runs (headstart-cli doctor)"
    # doctor exits 1 on a fresh install (nothing set up yet); 2 or more, or a crash, is a failure. Lines on
    # stderr must not abort the script (Windows PowerShell 5.1 turns them into errors under "Stop").
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { $out = & $Cli doctor --no-ai 2>&1 | Out-String; $doctorCode = $LASTEXITCODE }
    finally { $ErrorActionPreference = $prevEap }
    $out | Set-Content (Join-Path $Logs "doctor.txt") -Encoding utf8
    if ($doctorCode -gt 1) { Write-Host $out; Fail "doctor exit code $doctorCode" }
    if ($out -match "Traceback") { Write-Host $out; Fail "doctor crashed" }
    if ($out -notmatch "Settings file") { Write-Host $out; Fail "doctor output looks wrong" }

    Step "Tray app starts in the background and its engine answers"
    Start-Process -FilePath $Exe -ArgumentList @("--background") | Out-Null
    Wait-Until { Test-Healthy } 150 "the engine started by the tray app to answer /health"
    $firstPid = (Read-Runtime).pid

    Step "Silent reinstall over the running copy (quits it, then starts it again)"
    Install-Silently "reinstall.log"
    Wait-Until { $rt = Read-Runtime; $rt -and $rt.pid -ne $firstPid -and (Test-Healthy) } 150 `
        "a new engine after the reinstall"
    if ((Get-Process -Id $firstPid -ErrorAction SilentlyContinue)) { Fail "the old engine ($firstPid) is still running" }

    Step "Headstart.exe --quit stops the tray app and its engine"
    $code = Start-Waited $Exe @("--quit") 60
    if ($code -ne 0) { Fail "--quit exit code $code" }
    Wait-Until { @(Get-HeadstartProcesses).Count -eq 0 } 30 "every Headstart.exe process to exit"
    if (Test-Path (Join-Path $Home1 "data\runtime.json")) { Fail "runtime.json left behind after --quit" }

    Step "Silent uninstall keeps the person's data"
    $marker = $null
    if (-not $dataExisted) {
        New-Item -ItemType Directory -Force (Join-Path $RealData "data") | Out-Null
        $marker = Join-Path $RealData "data\install-test-marker.txt"
        Set-Content $marker "kept by a silent uninstall" -Encoding ascii
    }
    $code = Start-Waited $Uninstaller @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                                        ("/LOG=" + (Quote (Join-Path $Logs "uninstall.log"))))
    if ($code -ne 0) { Fail "uninstaller exit code $code" }
    # The uninstaller hands over to a copy of itself in %TEMP%; wait for that to finish.
    Wait-Until { -not (Test-Path $Exe) -and -not (Test-Path $UninstallKey) } 120 "the uninstall to finish"
    if (Test-Path $Shortcut) { Fail "Start menu shortcut left behind" }
    if ((Get-ItemProperty -Path $RunKey -Name "Headstart" -ErrorAction SilentlyContinue)) { Fail "Run value left behind" }
    if ($marker -and -not (Test-Path $marker)) { Fail "the silent uninstall deleted the data folder" }
    if ($dataExisted -and -not (Test-Path $RealData)) { Fail "the silent uninstall deleted the data folder" }
    if ($marker) { Remove-Item -Recurse -Force $RealData }

    $ok = $true
    Step "All install checks passed"
}
finally {
    Remove-Item Env:\HEADSTART_HOME -ErrorAction SilentlyContinue
    if (-not $ok) {
        foreach ($f in @("install.log", "reinstall.log", "uninstall.log", "doctor.txt")) {
            $p = Join-Path $Logs $f
            if (Test-Path $p) { Write-Host "----- $f (last 40 lines)"; Get-Content $p -Tail 40 }
        }
        foreach ($f in @("data\app.log", "data\headstart.log")) {
            $p = Join-Path $Home1 $f
            if (Test-Path $p) { Write-Host "----- $f (last 60 lines)"; Get-Content $p -Tail 60 }
        }
        # Leave no stray copy running on a test machine.
        Get-HeadstartProcesses | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    }
}
# Reached only when every check passed (a failure throws). Say so explicitly: the runner otherwise takes the exit
# code of the last program run, which is doctor's 1 for "nothing set up yet".
exit 0
