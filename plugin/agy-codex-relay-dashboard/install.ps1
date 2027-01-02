param(
  [string]$TargetDir = "$env:USERPROFILE\.gemini\config\plugins\agy-codex-relay-dashboard",
  [switch]$NoAutostart
)
$ErrorActionPreference = 'Stop'
$srcDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "[install] Source: $srcDir"
Write-Host "[install] Target: $TargetDir"

New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

Copy-Item -LiteralPath (Join-Path $srcDir 'plugin.json') -Destination $TargetDir -Force
$vbsSrc = Join-Path $srcDir 'start_dashboard_hidden.vbs'
if (Test-Path -LiteralPath $vbsSrc) {
  Copy-Item -LiteralPath $vbsSrc -Destination $TargetDir -Force
}
$dstSidecar = Join-Path $TargetDir 'sidecars\relay_dashboard'
New-Item -ItemType Directory -Force -Path $dstSidecar | Out-Null

$srcSidecar = Join-Path $srcDir 'sidecars\relay_dashboard'
Get-ChildItem -Path $srcSidecar -File | Where-Object { $_.Name -notlike '*.test.mjs' } | ForEach-Object {
  Copy-Item -LiteralPath $_.FullName -Destination $dstSidecar -Force
}

if (-not $NoAutostart -and (Test-Path -LiteralPath (Join-Path $TargetDir 'start_dashboard_hidden.vbs'))) {
  $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
  $vbsDst = Join-Path $TargetDir 'start_dashboard_hidden.vbs'
  $val = "wscript.exe `"$vbsDst`""
  Set-ItemProperty -Path $runKey -Name 'CodexRelayDashboard' -Value $val
  Write-Host "[install] Autostart registered: HKCU Run\CodexRelayDashboard -> $val"
}

Write-Host "[install] OK: Installed agy-codex-relay-dashboard to $TargetDir"
