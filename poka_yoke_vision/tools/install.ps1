# Installs or updates the station on this PC. No admin rights needed. Safe to run again at any time.
#   app      the program (replaced on every install; the previous one comes back if the new one fails its self-check)
#   data     boards, results, settings, keys (never touched)
param([string]$Root, [switch]$NoShortcuts, [switch]$NoStart)
. (Join-Path $PSScriptRoot 'common.ps1')
if (-not $Root) { $Root = $DefaultRoot }

$UvVersion = '0.14.0'
$UvHash = '4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f'
$Source = Split-Path $PSScriptRoot -Parent
$App = Join-Path $Root 'app'; $Venv = Join-Path $Root 'venv'; $Uv = Join-Path $Root "tools\uv-$UvVersion.exe"
$Python = Join-Path $Venv 'Scripts\python.exe'; $PythonW = Join-Path $Venv 'Scripts\pythonw.exe'
$log = Join-Path $env:TEMP 'pokayoke-install.log'
$undo = $false

function Install-Shortcuts {
    $sh = New-Object -ComObject WScript.Shell
    foreach ($l in @(@([Environment]::GetFolderPath('Desktop'), ''), @([Environment]::GetFolderPath('Startup'), ' --background'))) {
        if (-not $l[0]) { continue }
        $s = $sh.CreateShortcut((Join-Path $l[0] 'Poka-Yoke Station.lnk'))
        $s.TargetPath = $PythonW; $s.Arguments = "`"$App\station.pyw`"$($l[1])"; $s.WorkingDirectory = $App
        $s.Description = 'Utemaster kit board check'; $s.Save()
    }
    # pokayoke:// links from Ops Hub and Production Controls open this station
    $k = 'HKCU:\Software\Classes\pokayoke'
    New-Item "$k\shell\open\command" -Force | Out-Null
    Set-Item $k 'URL:Poka-Yoke Station'
    New-ItemProperty $k 'URL Protocol' -Value '' -Force | Out-Null
    Set-Item "$k\shell\open\command" "`"$PythonW`" `"$App\station.pyw`" `"%1`""
    Say 'Desktop icon, start with Windows, and links from Ops Hub / Production Controls are set for this Windows user'
}

function Start-Station {
    $port = Get-StationPort $Root
    Start-Process $PythonW -ArgumentList "`"$App\station.pyw`"$(if ($NoShortcuts) { ' --background' })" -WorkingDirectory $App
    for ($i = 0; $i -lt 90; $i++) { if (Test-Station $port) { break }; Start-Sleep -Milliseconds 500 }
    if (-not (Test-Station $port)) {
        $l = Join-Path $Root 'data\logs\station.log'
        $tail = if (Test-Path $l) { (Get-Content $l -Tail 8) -join "`n" } else { 'nothing was logged' }
        throw "The station was installed but didn't answer on port $port.`n$tail"
    }
    Say "Running at http://127.0.0.1:$port/"
}

try { Start-Transcript -Path $log -Force | Out-Null } catch { }
try {
    $version = (Get-Content (Join-Path $Source 'VERSION') -TotalCount 1).Trim()
    Write-Host "Poka-Yoke Station $version" -ForegroundColor White
    if (-not [Environment]::Is64BitOperatingSystem) { throw 'This PC runs 32-bit Windows. The station needs 64-bit Windows 10 or 11.' }
    $free = [math]::Round((Get-PSDrive ($Root.Substring(0, 1))).Free / 1GB, 1)
    if ($free -lt 2) { throw "Only $free GB is free on drive $($Root.Substring(0, 2)). The station needs 2 GB. Free some space and run INSTALL again." }

    # A second Windows user on a PC that already has this version only needs the icon and links
    if (Test-Path $App) {
        $probe = Join-Path $Root ('.probe-' + [guid]::NewGuid().ToString('N').Substring(0, 6))
        try { [IO.File]::WriteAllText($probe, 'x'); Remove-Item $probe -Force; $owner = $true } catch { $owner = $false }
        if (-not $owner) {
            $have = (Get-Content (Join-Path $App 'VERSION') -TotalCount 1).Trim()
            if ($have -ne $version) { throw "Version $have was installed by another Windows user. Ask them (or an admin) to run INSTALL for $version." }
            Step 'Already installed by another user of this PC. Adding your icon and links'
            if (-not $NoShortcuts) { Install-Shortcuts }
            if (-not $NoStart) { Start-Station }
            exit 0
        }
    }

    Step '1 of 5  Folders'
    foreach ($d in 'app', 'data', 'data\boards', 'data\logs', 'tools', 'python') { New-Item -ItemType Directory -Force (Join-Path $Root $d) | Out-Null }
    Set-Content (Join-Path $Root 'data\.pokayoke-data') 'Boards, results and settings of this station. Back this folder up.' -Encoding ASCII
    # every Windows user of this PC can run checks and save results; only the installer's account can change the program
    Invoke-Tool 'icacls.exe' @((Join-Path $Root 'data'), '/grant', '*S-1-5-32-545:(OI)(CI)M', '/Q') 'Setting folder access' | Out-Null
    Say $Root

    Step '2 of 5  Python (own copy, nothing else on this PC is changed)'
    if (-not (Test-Path $Uv)) {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $zip = Join-Path $env:TEMP "uv-$UvVersion.zip"; $dir = Join-Path $env:TEMP "uv-$UvVersion"
        $url = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip"
        try { Invoke-WebRequest $url -OutFile $zip -UseBasicParsing }
        catch { throw "Couldn't download from github.com: $($_.Exception.Message) Check this PC is on the internet and github.com isn't blocked, then run INSTALL again." }
        $got = (Get-FileHash $zip -Algorithm SHA256).Hash
        if ($got -ne $UvHash) { throw "The download from github.com was damaged or changed on the way (checksum $got). Run INSTALL again; if it repeats, tell IT." }
        Expand-Archive $zip $dir -Force
        Copy-Item (Join-Path $dir 'uv.exe') $Uv -Force
        Remove-Item $zip, $dir -Recurse -Force
    }
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $Root 'python'; $env:UV_CACHE_DIR = Join-Path $Root 'tools\cache'
    $env:UV_PYTHON_PREFERENCE = 'only-managed'; $env:UV_NO_CONFIG = '1'; $env:UV_LINK_MODE = 'copy'
    $env:VIRTUAL_ENV = $null; $env:PYTHONPATH = $null; $env:PYTHONHOME = $null
    $want = (Get-Content (Join-Path $Source '.python-version') -TotalCount 1).Trim()
    Stop-Station $Root
    Invoke-Tool $Uv @('python', 'install', $want, '--no-bin') 'Downloading Python' | Out-Null
    $have = if (Test-Path $Python) { try { (& $Python -c 'import platform; print(platform.python_version())') } catch { '' } } else { '' }
    if ($have -ne $want) { Invoke-Tool $Uv @('venv', $Venv, '--python', $want, '--clear') 'Preparing Python' | Out-Null }
    Say "Python $want"

    Step '3 of 5  Vision packages (about 70 MB the first time)'
    Invoke-Tool $Uv @('pip', 'sync', (Join-Path $Source 'requirements.txt'), '--python', $Python, '--require-hashes') 'Installing packages' | Out-Null
    Say 'Installed, every file checked against its recorded hash'

    Step '4 of 5  Program and self-check'
    $new = Join-Path $Root 'app.new'; $old = Join-Path $Root 'app.old'
    if (Test-Path $new) { Remove-Item $new -Recurse -Force }
    New-Item -ItemType Directory -Force $new | Out-Null
    foreach ($i in 'pokayoke', 'static', 'templates', 'tools', 'docs', 'station.pyw', 'settings.json', 'requirements.txt', '.python-version', 'VERSION',
                   'README.md', 'INSTALL.bat', 'ALLOW_PHONE.bat', 'RESTORE.bat', 'UNINSTALL.bat') {
        $from = Join-Path $Source $i
        if (Test-Path $from) { Copy-Item $from $new -Recurse -Force }
    }
    Get-ChildItem $new -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force
    Get-ChildItem $new -Recurse -File | Unblock-File
    if (Test-Path $old) { Remove-Item $old -Recurse -Force }
    if (Test-Path (Join-Path $App 'VERSION')) { Move-Item $App $old } elseif (Test-Path $App) { Remove-Item $App -Recurse -Force }
    Move-Item $new $App
    $undo = $true
    Push-Location $App
    try { Invoke-Tool $Python @('-m', 'compileall', '-q', 'pokayoke') 'Preparing the program' | Out-Null
          Invoke-Tool $Python @('-m', 'pokayoke.selfcheck') 'The self-check' | ForEach-Object { Write-Host $_ } }
    finally { Pop-Location }
    $undo = $false

    Step '5 of 5  Icon and start'
    if (-not $NoShortcuts) { Install-Shortcuts }
    if (-not $NoStart) { Start-Station }
    if (Test-Path $old) { Remove-Item $old -Recurse -Force -ErrorAction SilentlyContinue }
    Write-Host ''
    Write-Host 'Done. Next: the browser shows Setup. Name the station, press Find cameras, click the picture of the board.' -ForegroundColor White
    $rc = 0
} catch {
    Write-Host ''
    Write-Host 'NOT INSTALLED' -ForegroundColor Red
    Write-Host "Why: $($_.Exception.Message)"
    $old = Join-Path $Root 'app.old'
    if ($undo -and (Test-Path $old)) {
        Remove-Item $App -Recurse -Force -ErrorAction SilentlyContinue
        Move-Item $old $App
        try { Invoke-Tool $Uv @('pip', 'sync', (Join-Path $App 'requirements.txt'), '--python', $Python, '--require-hashes') 'Restoring packages' | Out-Null
              if (-not $NoStart) { Start-Station }
              Write-Host 'The previous version is back and still works.' } catch { Write-Host "Putting the previous version back also failed: $($_.Exception.Message)" }
    }
    Write-Host "Full log: $log"
    $rc = 1
} finally { try { Stop-Transcript | Out-Null } catch { } }
exit $rc
