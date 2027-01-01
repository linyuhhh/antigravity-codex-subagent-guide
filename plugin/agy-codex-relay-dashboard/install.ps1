param(
  [string]$TargetDir = "$env:USERPROFILE\.gemini\config\plugins\agy-codex-relay-dashboard"
)
$ErrorActionPreference = 'Stop'
$srcDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "[install] Source: $srcDir"
Write-Host "[install] Target: $TargetDir"

if (Test-Path $TargetDir) {
  Remove-Item -Recurse -Force $TargetDir
}
New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

Copy-Item -LiteralPath (Join-Path $srcDir 'plugin.json') -Destination $TargetDir
$dstSidecar = Join-Path $TargetDir 'sidecars\relay_dashboard'
New-Item -ItemType Directory -Force -Path $dstSidecar | Out-Null

$srcSidecar = Join-Path $srcDir 'sidecars\relay_dashboard'
Get-ChildItem -Path $srcSidecar -File | Where-Object { $_.Name -notlike '*.test.mjs' } | ForEach-Object {
  Copy-Item -LiteralPath $_.FullName -Destination $dstSidecar
}

Write-Host "[install] OK: Installed agy-codex-relay-dashboard to $TargetDir"
