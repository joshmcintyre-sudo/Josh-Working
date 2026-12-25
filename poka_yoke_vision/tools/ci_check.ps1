# Run by GitHub Actions after the installer: is the station really usable on this Windows PC?
. (Join-Path $PSScriptRoot 'common.ps1')
$Root = $DefaultRoot
function Must($ok, [string]$what) { if ($ok) { Say "OK    $what" } else { throw "FAILED: $what" } }
Must (Test-Station 8080) 'the station answers'
Must (Test-Path (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Poka-Yoke Station.lnk')) 'desktop icon'
Must (Test-Path (Join-Path ([Environment]::GetFolderPath('Startup')) 'Poka-Yoke Station.lnk')) 'starts with Windows'
$cmd = (Get-Item 'HKCU:\Software\Classes\pokayoke\shell\open\command').GetValue('')
Must ($cmd -like '*pythonw.exe*station.pyw*%1*') "links open the station: $cmd"
$h = @{ 'Content-Type' = 'application/json' }
Invoke-RestMethod http://127.0.0.1:8080/api/setup -Method Post -Headers $h -Body '{"station_name":"CI-1","phone_enabled":true}' | Out-Null
$r = Invoke-RestMethod http://127.0.0.1:8080/api/setup/key -Method Post -Headers $h -Body '{"key":"ci-not-a-real-key"}'
Must (-not (Select-String -Path (Join-Path $Root 'data\*.json') -Pattern 'ci-not-a-real-key' -Quiet)) 'saved key is not readable on disk'
Must (Invoke-RestMethod http://127.0.0.1:8080/api/setup).has_key 'saved key can be used'
Start-Sleep 1
(Invoke-RestMethod http://127.0.0.1:8080/api/health).checks | ForEach-Object { Say "      $($_.name): $($_.ok) $($_.what) $($_.why)" }
$c = New-Object Net.Sockets.TcpClient; $c.Connect('127.0.0.1', 8443); Must $c.Connected 'phone page listens on 8443'; $c.Close()
$cam = Invoke-RestMethod http://127.0.0.1:8080/api/setup/cameras -Method Post -Headers $h -Body '{}'
Must ($cam.why) "no camera on this PC is explained: $($cam.why)"
# started from cold by a link, the way Ops Hub does it
Stop-Station $Root
Start-Process 'pokayoke://launch?order=W234566&operator=CI'
for ($i = 0; $i -lt 90; $i++) { if (Test-Station 8080) { break }; Start-Sleep -Milliseconds 500 }
Must (Test-Station 8080) 'a pokayoke:// link starts the station'
