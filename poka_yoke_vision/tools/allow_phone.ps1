# Lets paired phones on the workshop network reach the phone page. One inbound rule, private and work networks only.
. (Join-Path $PSScriptRoot 'common.ps1')
$me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Say 'Windows will ask for an admin.'
    try { Start-Process powershell -Verb RunAs -Wait -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`"" }
    catch { Say 'Not changed: an admin has to approve it.'; exit 1 }
    if (Get-NetFirewallRule -DisplayName 'Poka-Yoke Station phone page' -ErrorAction SilentlyContinue) { Say 'Done. Paired phones can connect.' } else { Say 'Not changed.' }
    exit 0
}
Get-NetFirewallRule -DisplayName 'Poka-Yoke Station phone page' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName 'Poka-Yoke Station phone page' -Direction Inbound -Action Allow -Protocol TCP -LocalPort $PhonePort -Profile Private, Domain | Out-Null
$public = @(Get-NetConnectionProfile | Where-Object { $_.NetworkCategory -eq 'Public' })
if ($public.Count) { Say "Network '$($public[0].Name)' is set to Public, so phones are still blocked. Settings > Network > this network > Private."; Start-Sleep 12 }
