# Removes the program, icons and links. Boards, results and settings stay in the data folder.
param([string]$Root)
. (Join-Path $PSScriptRoot 'common.ps1')
if (-not $Root) { $Root = $DefaultRoot }
Set-Location $env:TEMP
Stop-Station $Root
foreach ($d in 'Desktop', 'Startup') { $l = Join-Path ([Environment]::GetFolderPath($d)) 'Poka-Yoke Station.lnk'; if (Test-Path $l) { Remove-Item $l -Force } }
if (Test-Path 'HKCU:\Software\Classes\pokayoke') { Remove-Item 'HKCU:\Software\Classes\pokayoke' -Recurse -Force }
foreach ($d in 'app', 'app.old', 'app.new', 'venv', 'python', 'tools') { $p = Join-Path $Root $d; if (Test-Path $p) { Remove-Item $p -Recurse -Force -ErrorAction SilentlyContinue } }
Say "Removed. Boards, results and settings are still in $(Join-Path $Root 'data')"
