# Downloads the newest station from GitHub and installs it. Paste this one line into Windows PowerShell:
#   irm https://raw.githubusercontent.com/joshmcintyre-sudo/Josh-Working/ccr-22c8396c-o54ml4/poka_yoke_vision/tools/get.ps1 | iex
& {
    $ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'
    $branch = if ($env:POKAYOKE_BRANCH) { $env:POKAYOKE_BRANCH } else { 'ccr-22c8396c-o54ml4' }
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $dir = Join-Path $env:TEMP ('pokayoke-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory $dir | Out-Null
    try {
        Write-Host 'Downloading the station...'
        Invoke-WebRequest "https://codeload.github.com/joshmcintyre-sudo/Josh-Working/zip/refs/heads/$branch" -OutFile "$dir\s.zip" -UseBasicParsing
        Expand-Archive "$dir\s.zip" "$dir\x"
        $app = (Get-ChildItem "$dir\x" -Directory | Select-Object -First 1).FullName + '\poka_yoke_vision'
        powershell -NoProfile -ExecutionPolicy Bypass -File "$app\tools\install.ps1"
    } catch { Write-Host "Not installed: $($_.Exception.Message)" -ForegroundColor Red }
    finally { Remove-Item $dir -Recurse -Force -ErrorAction SilentlyContinue }
}
