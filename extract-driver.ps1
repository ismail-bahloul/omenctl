param(
    [string]$Exe = (Join-Path $env:USERPROFILE "Documents\OmenMon\OmenMon.exe"),
    [string]$Out = (Join-Path $env:ProgramData "omenctl\WinRing0.sys")
)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.IO.Compression

if (-not (Test-Path $Exe)) { throw "OmenMon.exe not found: $Exe" }
New-Item -ItemType Directory -Force -Path (Split-Path $Out) | Out-Null

$asm = [System.Reflection.Assembly]::LoadFile($Exe)
$names = $asm.GetManifestResourceNames()
$name = $names | Where-Object { $_ -like "*Driver*.gz" } | Select-Object -First 1
if (-not $name) { throw ("no driver resource; resources: " + ($names -join ", ")) }

$stream = $asm.GetManifestResourceStream($name)
$ms = New-Object System.IO.MemoryStream
$stream.CopyTo($ms)
$bytes = $ms.ToArray()

# OmenMon skips the first byte before gunzipping (see Driver/Ring0.cs)
$skipped = New-Object System.IO.MemoryStream
$skipped.Write($bytes, 1, $bytes.Length - 1)
$skipped.Position = 0
$gz = New-Object System.IO.Compression.GZipStream($skipped, [System.IO.Compression.CompressionMode]::Decompress)
$outMs = New-Object System.IO.MemoryStream
$gz.CopyTo($outMs)
[System.IO.File]::WriteAllBytes($Out, $outMs.ToArray())

Write-Output ("wrote " + $Out + " (" + (Get-Item $Out).Length + " bytes) from " + $name)
