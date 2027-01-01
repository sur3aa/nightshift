<#
    Spends a short night on a real Windows PC.

    The real power script runs as SYSTEM from a scheduled task, as setup.ps1 installs it. The two
    tasks that start and stop Linux are stand-ins: what's tested here is staying awake, the screen,
    restarting the worker, and giving the PC back in the morning. The PC isn't really put to sleep.

    It changes power settings and adds scheduled tasks, so it only runs on GitHub's throwaway PCs.
#>
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') { throw 'This changes power settings and scheduled tasks. It only runs on a throwaway GitHub PC.' }

$root = 'C:\NightShift'
$log = "$root\logs\power.log"
$results = [Collections.Generic.List[object]]::new()
function Add-Result([string]$What, [bool]$Passed, [string]$Detail) {
    $results.Add([pscustomobject]@{ Result = ('FAIL', 'Pass')[[int]$Passed]; What = $What; Detail = $Detail })
}
function Wait-Until([scriptblock]$Test, [int]$Seconds) {
    $t = [Diagnostics.Stopwatch]::StartNew()
    while ($t.Elapsed.TotalSeconds -lt $Seconds) { if (& $Test) { return [int]$t.Elapsed.TotalSeconds }; Start-Sleep 1 }
    return -1
}
function Get-Screen {
    $hex = [regex]::Matches(((powercfg /q SCHEME_CURRENT SUB_VIDEO VIDEOIDLE) -join "`n"), '0x[0-9a-fA-F]{8}')
    [Convert]::ToInt32($hex[$hex.Count - 2].Value, 16)
}
function Test-HeldAwake { ((powercfg /requests) -join "`n") -match '(?s)SYSTEM:.*?powershell\.exe.*?AWAYMODE:' }
function Get-State([string]$Name) { [string](Get-ScheduledTask -TaskName $Name).State }
function Set-Hours([datetime]$Wake, [datetime]$Sleep) {
    "WAKE_TIME=$($Wake.ToString('HH:mm'))", "SLEEP_TIME=$($Sleep.ToString('HH:mm'))" | Set-Content "$root\nightshift.conf"
}
function Add-Task([string]$Name, [string]$Arguments) {
    $action = New-ScheduledTaskAction -Execute "$PSHOME\powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass $Arguments"
    $who = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName $Name -Action $action -Principal $who -Force | Out-Null
}
function Start-Power([string]$Arguments) {
    Add-Task 'NightShift_Wake' "-File $root\nightshift-power.ps1 $Arguments"
    Start-ScheduledTask 'NightShift_Wake'
}
function Invoke-Morning { & "$PSHOME\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$root\nightshift-power.ps1" -Action Morning -NoSleep | Out-Null }

New-Item -ItemType Directory -Force $root | Out-Null
Copy-Item "$PSScriptRoot\..\node\*.ps1" $root
Add-Task 'NightShift_Worker' '-Command "Start-Sleep 3600"'
Add-Task 'NightShift_WSLStop' '-Command "exit 0"'
powercfg /setacvalueindex SCHEME_CURRENT SUB_VIDEO VIDEOIDLE 900
powercfg /setactive SCHEME_CURRENT

# ---- by day, nothing happens
$now = Get-Date
Set-Hours $now.AddHours(6) $now.AddHours(-2)
Start-Power '-Action Night'
$quiet = Wait-Until { (Test-Path $log) -and (Get-State 'NightShift_Wake') -eq 'Ready' } 60
Add-Result 'By day it does nothing' ($quiet -ge 0 -and (Get-State 'NightShift_Worker') -ne 'Running' -and (Get-Screen) -eq 900) (Get-Content $log -Tail 1)

# ---- a night
Set-Hours $now.AddMinutes(-30) $now.AddHours(8)
Start-Power '-Action Night'
$took = Wait-Until { (Get-State 'NightShift_Worker') -eq 'Running' } 60
Add-Result 'At night it starts the worker' ($took -ge 0) "after $took s"
Add-Result 'Windows is kept awake' (Test-HeldAwake) 'seen in powercfg /requests'
Add-Result 'The screen turns off after a minute' ((Get-Screen) -eq 60) "was 900 s, now $(Get-Screen) s"
Stop-ScheduledTask 'NightShift_Worker'
$took = Wait-Until { (Get-State 'NightShift_Worker') -eq 'Running' } 60
Add-Result 'A worker that dies is started again' ($took -ge 0) "after $took s"

# ---- the morning
Invoke-Morning
Add-Result 'In the morning the worker is stopped' ((Get-State 'NightShift_Worker') -ne 'Running') (Get-State 'NightShift_Worker')
Add-Result 'Windows may sleep again' (-not (Test-HeldAwake)) 'gone from powercfg /requests'
Add-Result 'The screen setting is back' ((Get-Screen) -eq 900) "$(Get-Screen) s"

# ---- a morning task that never comes: once the night is over, the worker must stay off
$end = (Get-Date).AddMinutes(1)
Set-Hours $now.AddMinutes(-30) $end
Start-Power '-Action Night'
$null = Wait-Until { (Get-State 'NightShift_Worker') -eq 'Running' } 60
Stop-ScheduledTask 'NightShift_Worker'
$back = Wait-Until { (Get-State 'NightShift_Worker') -eq 'Running' } 130
Add-Result 'The worker is never started after the night has ended' ($back -lt 0) $(if ($back -lt 0) { 'still off 2 minutes later' } else { "started again after $back s, in working hours" })
Invoke-Morning

# ---- a mistyped time in the config: no night, and the log says why
'WAKE_TIME=21:45', 'SLEEP_TIME=8' | Set-Content "$root\nightshift.conf"
Start-Power '-Action Night'
$told = Wait-Until { (Get-Content $log -Tail 1) -match "Not starting: .*'8' is not a time" } 60
Add-Result 'With SLEEP_TIME=8 it says so and does nothing' ($told -ge 0 -and (Get-State 'NightShift_Worker') -ne 'Running' -and (Get-Screen) -eq 900) (Get-Content $log -Tail 1)

$results | Format-Table -AutoSize -Wrap | Out-String -Width 160
'The log it kept:'
Get-Content $log
if ($results.Result -contains 'FAIL') { exit 1 }
