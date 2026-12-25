# Puts a backup back: boards, order log, audit log and station settings. What is there now is moved aside, not deleted.
param([string]$Zip, [string]$Root)
. (Join-Path $PSScriptRoot 'common.ps1')
if (-not $Root) { $Root = $DefaultRoot }
$data = Join-Path $Root 'data'
try {
    if (-not $Zip) { throw 'Drag a backup zip onto RESTORE. They are in the shared folder: backup > station name > Mon.zip to Sun.zip.' }
    if (-not (Test-Path -LiteralPath $Zip)) { throw "Can't find $Zip" }
    if (-not (Test-Path (Join-Path $Root 'app\station.pyw'))) { throw 'Run INSTALL on this PC first, then restore.' }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $names = @()
    try { $z = [IO.Compression.ZipFile]::OpenRead($Zip); $names = @($z.Entries | ForEach-Object { $_.FullName }); $z.Dispose() } catch { }
    if (-not ($names -contains 'results/order_log.db')) { throw "$(Split-Path $Zip -Leaf) isn't a station backup, or it is damaged. Nothing was changed. Try another day's zip." }
    Stop-Station $Root
    $aside = Join-Path $data ('before-restore-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
    New-Item -ItemType Directory $aside | Out-Null
    foreach ($n in 'boards', 'results', 'station.json') { $p = Join-Path $data $n; if (Test-Path $p) { Move-Item $p $aside } }
    try { Expand-Archive -LiteralPath $Zip -DestinationPath $data -Force }
    catch {
        foreach ($n in 'boards', 'results', 'station.json') {
            $p = Join-Path $data $n; $q = Join-Path $aside $n
            if (Test-Path $q) { if (Test-Path $p) { Remove-Item $p -Recurse -Force }; Move-Item $q $p }
        }
        throw "The backup couldn't be unpacked, so nothing was changed. $($_.Exception.Message)"
    }
    Start-Process (Join-Path $Root 'venv\Scripts\pythonw.exe') -ArgumentList "`"$(Join-Path $Root 'app\station.pyw')`"" -WorkingDirectory (Join-Path $Root 'app')
    $port = Get-StationPort $Root
    for ($i = 0; $i -lt 90; $i++) { if (Test-Station $port) { break }; Start-Sleep -Milliseconds 500 }
    if (-not (Test-Station $port)) { throw "Restored, but the station didn't start. Restart this PC." }
    $boards = @(Get-ChildItem (Join-Path $data 'boards') -Directory -ErrorAction SilentlyContinue).Count
    Say "Restored $boards board(s), the order log and the settings from $(Split-Path $Zip -Leaf)."
    Say "What was there before is kept in $aside"
    Say 'The Ops Hub key and phone pairings stay with each PC. On a new PC, enter the key and pair phones again on Setup.'
    exit 0
} catch {
    Write-Host "  Not restored. $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
