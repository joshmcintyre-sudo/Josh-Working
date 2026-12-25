# Shared by the install, uninstall and phone scripts. Windows PowerShell 5.1, plain ASCII.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'                       # the progress bar makes downloads ten times slower
$DefaultRoot = Join-Path $env:ProgramData 'UtemasterPokaYoke'
$PhonePort = 8443

function Say([string]$t) { Write-Host "  $t" }
function Step([string]$t) { Write-Host ''; Write-Host "$t" -ForegroundColor White }

function Invoke-Tool([string]$exe, [string[]]$arguments, [string]$what) {
    # Native tools write progress to the error stream. In PowerShell 5.1 that would stop the script, so run it relaxed.
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    try { $out = & $exe @arguments 2>&1 | ForEach-Object { "$_" }; $code = $LASTEXITCODE } finally { $ErrorActionPreference = $old }
    if ($code -ne 0) { throw "$what failed (code $code).`n$(($out | Select-Object -Last 12) -join "`n")" }
    return $out
}

function Stop-Station([string]$root) {
    # Only programs that run from this station's own folder.
    $mine = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($root, [StringComparison]::OrdinalIgnoreCase) })
    foreach ($p in $mine) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    if ($mine.Count) { Start-Sleep -Seconds 2; Say "Stopped the running station" }
}

function Get-StationPort([string]$root) {
    foreach ($f in @((Join-Path $root 'data\station.json'), (Join-Path $root 'app\settings.json'))) {
        if (Test-Path $f) { try { $p = (Get-Content $f -Raw -Encoding UTF8 | ConvertFrom-Json).port; if ($p) { return [int]$p } } catch { } }
    }
    return 8080
}

function Test-Station([int]$port) {
    try {
        $r = [Net.HttpWebRequest]::Create("http://127.0.0.1:$port/api/ping"); $r.Proxy = $null; $r.Timeout = 2000
        $s = $r.GetResponse(); $t = (New-Object IO.StreamReader($s.GetResponseStream())).ReadToEnd(); $s.Close()
        return ($t | ConvertFrom-Json).app -eq 'pokayoke'
    } catch { return $false }
}
