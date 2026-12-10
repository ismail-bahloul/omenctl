param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "Programs\omenctl"),
    [switch]$KeepData       # keep %ProgramData%\omenctl (mode, fan curve, log, driver copy)
)
$ErrorActionPreference = "Stop"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this from an elevated PowerShell."
}

# Stop the daemon first, through omenctl itself: `stop` sets the stop event
# and the supervisor writes the 255s, so the fans return to the EC curve.
$script = Join-Path $InstallDir "omenctl.py"
$python = Join-Path $InstallDir "py\python.exe"
if (-not (Test-Path $python)) {
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $python = $cmd.Source }
}
if ((Test-Path $script) -and (Test-Path $python)) {
    try {
        & $python "$script" stop 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "the daemon did not stop cleanly; it may keep running until logoff (run 'omenctl reset --raw' from an elevated prompt, then rerun this)"
        }
    } catch {
        Write-Warning "could not stop the daemon ($($_.Exception.Message)); it may keep running until logoff"
    }
}

# Logon task (fans) and profile guard task.
foreach ($t in @("omenctl", "omenctl-profile")) {
    $task = Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
    if ($task) {
        Unregister-ScheduledTask -TaskName $t -Confirm:$false
        Write-Output "task:      $t removed"
    }
}

# The WinRing0 service omenctl_winrt creates on demand (removed on clean
# exit; this catches an abnormal one). Other tools load the same driver
# under their own service names, which are not touched.
Stop-Service -Name "R0OmenCtl" -ErrorAction SilentlyContinue
& sc.exe delete R0OmenCtl *> $null
Write-Output "service:   R0OmenCtl deleted (if present)"

# The user PATH entry (kind preserved, as in install_win.ps1).
$envKey = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $true)
$rawPath = $envKey.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
$pathKind = [Microsoft.Win32.RegistryValueKind]::String
try { $pathKind = $envKey.GetValueKind("Path") } catch { }
$pathParts = @($rawPath -split ";" | Where-Object { $_ -and $_ -ne $InstallDir })
$envKey.SetValue("Path", ($pathParts -join ";"), $pathKind)
$envKey.Close()
Write-Output "path:      $InstallDir removed from the user PATH (open a new terminal)"

if (Test-Path $InstallDir) {
    Remove-Item -Recurse -Force $InstallDir
    Write-Output "removed:   $InstallDir"
}

$dataDir = Join-Path $env:ProgramData "omenctl"
if (-not $KeepData -and (Test-Path $dataDir)) {
    Remove-Item -Recurse -Force $dataDir
    Write-Output "removed:   $dataDir"
}

Write-Output ""
Write-Output "omenctl removed. The fans are on the EC's own curve (255/255)."
Write-Output "note: if the installer disabled the OmenMon logon task, re-enable it in"
Write-Output "      Task Scheduler if you want OmenMon back."
