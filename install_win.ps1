param(
    [string]$Source = $PSScriptRoot,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "Programs\omenctl"),
    [string]$Python,
    [switch]$KeepOmenMon,
    [switch]$NoStart,
    [string]$RyzenAdj,          # folder of the RyzenAdj Windows release (ryzenadj.exe + its DLLs/driver)
    [switch]$NoProfileGuard,
    [switch]$NoTui              # skip windows-curses (tui and curve then refuse to start)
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
    # Verify the interpreter before expanding and running it: ~15 MB of
    # native code. Same .NET digest as the windows-curses wheel below
    # (Get-FileHash is unreliable on some 5.1 installs, see there).
    $sha = [System.BitConverter]::ToString(
        [System.Security.Cryptography.SHA256]::Create().ComputeHash(
            [System.IO.File]::ReadAllBytes($zip))).Replace("-", "").ToLower()
    if ($sha -ne "8d3f33be9eb810f23c102f08475af2854e50484b8e4e06275e937be61ce3d2fb") {
        throw "python embed zip: SHA-256 mismatch (got $sha)"
    }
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

# TUI: the Windows Python has no _curses; the windows-curses package provides it.
# Windows PowerShell turns a native command's stderr into errors under "Stop".
function Test-Python([string]$code) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { & $Python -c $code *> $null; return ($LASTEXITCODE -eq 0) }
    finally { $ErrorActionPreference = $old }
}
if (-not $NoTui -and -not (Test-Python "import curses")) {
    if (Test-Python "import pip") {
        & $Python -m pip install --quiet windows-curses
    } else {
        # Embeddable Python: no pip. A wheel is a zip whose top level belongs on
        # sys.path, and the directory of python.exe is on it.
        $tag = (& $Python -c "import sys; print('cp%d%d' % sys.version_info[:2])").Trim()
        $meta = Invoke-RestMethod "https://pypi.org/pypi/windows-curses/json"
        $whl = $meta.urls | Where-Object { $_.filename -like "*-$tag-$tag-win_amd64.whl" } |
            Select-Object -First 1
        if ($whl) {
            $tmp = Join-Path $env:TEMP "omenctl-windows-curses.zip"
            Invoke-WebRequest -Uri $whl.url -OutFile $tmp
            # Get-FileHash is missing from some 5.1 installs (a PowerShell 7
            # Microsoft.PowerShell.Utility in PSModulePath shadows the 5.1 one),
            # so the digest comes straight from .NET.
            $sha = [System.BitConverter]::ToString(
                [System.Security.Cryptography.SHA256]::Create().ComputeHash(
                    [System.IO.File]::ReadAllBytes($tmp))).Replace("-", "").ToLower()
            if ($sha -ne $whl.digests.sha256.ToLower()) {
                throw "windows-curses: SHA-256 mismatch on $($whl.filename)"
            }
            # Expand-Archive is the same story (the 7.x Microsoft.PowerShell.
            # Archive calls a .NET overload a 5.1 host does not have), so unzip
            # with .NET and copy over whatever is already there.
            $stage = Join-Path $env:TEMP "omenctl-windows-curses"
            Remove-Item -Recurse -Force $stage -ErrorAction SilentlyContinue
            try { Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction Stop }
            catch { }
            [System.IO.Compression.ZipFile]::ExtractToDirectory($tmp, $stage)
            Copy-Item (Join-Path $stage "*") (Split-Path $Python) -Recurse -Force
            Remove-Item -Recurse -Force $stage
            Remove-Item $tmp
        } else {
            Write-Warning "windows-curses has no wheel for $tag"
        }
    }
    if (Test-Python "import curses") {
        Write-Output "curses:    windows-curses (omenctl tui, omenctl curve)"
    } else {
        Write-Warning "curses unavailable: 'omenctl tui' and 'omenctl curve' will not start (-NoTui to skip)"
    }
}

# RyzenAdj: the whole release folder (ryzenadj.exe needs its DLLs and driver next to it).
if (-not $RyzenAdj -and (Test-Path (Join-Path $Source "ryzenadj\ryzenadj.exe"))) {
    $RyzenAdj = Join-Path $Source "ryzenadj"
}
$raDir = Join-Path $InstallDir "ryzenadj"
if ($RyzenAdj) {
    if (-not (Test-Path (Join-Path $RyzenAdj "ryzenadj.exe"))) { throw "no ryzenadj.exe in $RyzenAdj" }
    New-Item -ItemType Directory -Force -Path $raDir | Out-Null
    Copy-Item (Join-Path $RyzenAdj "*") $raDir -Recurse -Force
    Write-Output "ryzenadj:  $raDir"
} elseif (-not (Test-Path (Join-Path $raDir "ryzenadj.exe"))) {
    Write-Warning "no RyzenAdj: fans work, but 'omenctl profile' cannot set the SMU limits (rerun with -RyzenAdj <folder>)"
}

# WinRing0: the RyzenAdj release ships the same driver, so the port does not
# need OmenMon; extracting it from OmenMon.exe is the last resort.
$drvOut = Join-Path $env:ProgramData "omenctl\WinRing0.sys"
$raDrv = Join-Path $raDir "WinRing0x64.sys"
if (-not (Test-Path $drvOut)) {
    if (Test-Path $raDrv) {
        New-Item -ItemType Directory -Force -Path (Split-Path $drvOut) | Out-Null
        Copy-Item $raDrv $drvOut -Force
        Write-Output "driver:    $drvOut (from RyzenAdj)"
    } else {
        & (Join-Path $InstallDir "extract_driver.ps1")
    }
}

# A daemon from an older copy may still hold the lock: stop it first.
& $Python (Join-Path $InstallDir "omenctl.py") stop | Out-Null

& $Python (Join-Path $InstallDir "omenctl.py") enable
if ($NoStart) {
    & $Python (Join-Path $InstallDir "omenctl.py") stop
}

# Profile guard: re-apply the stored mode at logon, on AC/battery switches, after
# resume and every 5 min (the firmware puts its own limits back). It is a no-op
# when the limits are already on target, so it does not wake the dGPU for nothing.
if (-not $NoProfileGuard -and (Test-Path (Join-Path $raDir "ryzenadj.exe"))) {
    $pyw = Join-Path (Split-Path $Python) "pythonw.exe"
    if (-not (Test-Path $pyw)) { $pyw = $Python }
    $action = New-ScheduledTaskAction -Execute $pyw `
        -Argument ('"{0}" profile guard' -f (Join-Path $InstallDir "omenctl.py"))
    $evClass = Get-CimClass -Namespace Root/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskEventTrigger
    function New-EventTrigger([string]$query) {
        $t = New-CimInstance -CimClass $evClass -ClientOnly
        $t.Enabled = $true
        $t.Delay = "PT5S"
        $t.Subscription = '<QueryList><Query Id="0" Path="System"><Select Path="System">' + $query + '</Select></Query></QueryList>'
        $t
    }
    $triggers = @(
        (New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"),
        (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)),
        (New-EventTrigger "*[System[Provider[@Name='Microsoft-Windows-Kernel-Power'] and EventID=105]]"),
        (New-EventTrigger "*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]")
    )
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
        -LogonType Interactive -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
    Register-ScheduledTask -TaskName "omenctl-profile" -Action $action -Trigger $triggers `
        -Principal $principal -Settings $settings -Force | Out-Null
    Write-Output "task:      omenctl-profile (logon, AC/battery, resume, every 5 min)"
}

# `omenctl` should be a command, not a path. The value's kind is preserved, so
# a REG_EXPAND_SZ PATH (%USERPROFILE%\...) is not turned into a literal one.
$envKey = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $true)
$rawPath = $envKey.GetValue("Path", "",
    [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
$pathKind = [Microsoft.Win32.RegistryValueKind]::String
try { $pathKind = $envKey.GetValueKind("Path") } catch { }
$pathParts = @($rawPath -split ";" | Where-Object { $_ })
if ($pathParts -notcontains $InstallDir) {
    $envKey.SetValue("Path", (($pathParts + $InstallDir) -join ";"), $pathKind)
    Write-Output "path:      $InstallDir added to the user PATH (open a new terminal)"
}
$envKey.Close()

Write-Output ""
Write-Output "installed: $InstallDir"
Write-Output "python:    $Python"
Write-Output "driver:    $drvOut"
Write-Output "task:      omenctl (logon, HighestAvailable)"
Write-Output "commands:  & '$Python' '$InstallDir\omenctl.py' status"
