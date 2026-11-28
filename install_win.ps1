param(
    [string]$Source = $PSScriptRoot,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "Programs\omenctl"),
    [string]$Python,
    [switch]$KeepOmenMon,
    [switch]$NoStart
)
$ErrorActionPreference = "Stop"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this from an elevated PowerShell: the EC driver is kernel-mode."
}

foreach ($f in @("omenctl.py", "omenctl_winrt.py", "extract_driver.ps1")) {
    if (-not (Test-Path (Join-Path $Source $f))) { throw "missing $f in $Source" }
}

# OmenMon writes the same EC registers: stop it, and by default keep it off at logon.
$om = Get-Process OmenMon -ErrorAction SilentlyContinue
if ($om) { $om | Stop-Process -Force; Write-Output "stopped OmenMon" }
if (-not $KeepOmenMon) {
    $task = Get-ScheduledTask -TaskName "OmenMon" -ErrorAction SilentlyContinue
    if ($task) {
        Disable-ScheduledTask -TaskName "OmenMon" | Out-Null
        Write-Output "disabled the OmenMon logon task (use -KeepOmenMon to keep it)"
    }
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Copy-Item (Join-Path $Source "omenctl.py") $InstallDir -Force
Copy-Item (Join-Path $Source "omenctl_winrt.py") $InstallDir -Force
Copy-Item (Join-Path $Source "extract_driver.ps1") $InstallDir -Force
if (Test-Path (Join-Path $Source "omenctl.cmd")) {
    Copy-Item (Join-Path $Source "omenctl.cmd") $InstallDir -Force
}

$pyDir = Join-Path $InstallDir "py"
if (-not $Python) {
    $bundled = Join-Path $Source "py\python.exe"
    if (Test-Path $bundled) {
        New-Item -ItemType Directory -Force -Path $pyDir | Out-Null
        Copy-Item (Join-Path $Source "py\*") $pyDir -Recurse -Force
        $Python = Join-Path $pyDir "python.exe"
    } else {
        $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $Python = $cmd.Source }
    }
}
if (-not $Python) {
    $zip = Join-Path $env:TEMP "omenctl-python-embed.zip"
    $url = "https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip"
    Write-Output "downloading $url"
    Invoke-WebRequest -Uri $url -OutFile $zip
    New-Item -ItemType Directory -Force -Path $pyDir | Out-Null
    Expand-Archive -Path $zip -DestinationPath $pyDir -Force
    $Python = Join-Path $pyDir "python.exe"
}
if (-not (Test-Path $Python)) { throw "python.exe not found: $Python" }

# The embeddable distribution needs the script directory on sys.path.
$pth = Get-ChildItem $pyDir -Filter "python*._pth" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($pth) {
    $lines = Get-Content $pth.FullName
    if ($lines -notcontains "..") { Add-Content $pth.FullName ".." }
}

$drvOut = Join-Path $env:ProgramData "omenctl\WinRing0.sys"
if (-not (Test-Path $drvOut)) {
    & (Join-Path $InstallDir "extract_driver.ps1")
}

# A daemon from an older copy may still hold the lock: stop it first.
& $Python (Join-Path $InstallDir "omenctl.py") stop | Out-Null

& $Python (Join-Path $InstallDir "omenctl.py") enable
if ($NoStart) {
    & $Python (Join-Path $InstallDir "omenctl.py") stop
}

Write-Output ""
Write-Output "installed: $InstallDir"
Write-Output "python:    $Python"
Write-Output "driver:    $drvOut"
Write-Output "task:      omenctl (logon, HighestAvailable)"
Write-Output "commands:  & '$Python' '$InstallDir\omenctl.py' status"
