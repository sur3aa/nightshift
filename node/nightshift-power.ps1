<#
=======================================================================
 nightshift-power.ps1 - runs as SYSTEM from the scheduled tasks.

   -Action Night    (NightShift_Wake, WAKE_TIME, wakes the PC from Sleep)
       * keeps Windows awake with SetThreadExecutionState(ES_SYSTEM_REQUIRED)
         - without this, a PC woken by a timer goes back to sleep after
           ~2 minutes ("unattended wake")
       * turns the display off (SendMessage SC_MONITORPOWER) and sets the
         display timeout to 1 minute for the night (restored in the morning).
         Note: SYSTEM tasks run in session 0, so SendMessage cannot always
         reach the visible desktop; the 1-minute timeout is what guarantees
         the screen goes dark.
       * starts NightShift_Worker (boots WSL2: sshd + Tailscale + worker)
       * stays running (holding the PC awake) until the morning task
         signals it, re-starting the worker task if it dies.

   -Action Morning  (NightShift_Sleep, SLEEP_TIME, wakes the PC if asleep)
       * runs NightShift_WSLStop (stop worker, wsl --shutdown -> RAM freed)
       * stops the night loop, restores the display timeout
       * puts Windows to Sleep with SetSuspendState - unless somebody is
         signed in with an UNLOCKED screen (an early staff member).

   -Action Evening  (optional NightShift_EveningSleep) - Sleep now unless
                    somebody is actively using the PC.

   -Force    allow -Action Night outside the night window (for testing)
   -NoSleep  with -Action Morning: do everything except sleeping (testing)
=======================================================================
#>
param(
    [Parameter(Mandatory)][ValidateSet('Night', 'Morning', 'Evening')][string]$Action,
    [switch]$Force,
    [switch]$NoSleep
)

$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'nightshift-common.ps1')
Initialize-NSNative

$Cfg       = Read-NSConfig (Join-Path $PSScriptRoot 'nightshift.conf')

$StateDir        = Join-Path $script:NSRoot 'state'
$StopFlag        = Join-Path $StateDir 'stop.flag'
$MonitorFile     = Join-Path $StateDir 'monitor-timeout-ac.txt'
$AllowDaytime    = Join-Path $StateDir 'allow-daytime.flag'   # create to test with real Sleep/Wake during the day
New-Item -ItemType Directory -Force -Path $StateDir | Out-Null

$TaskWorker  = 'NightShift_Worker'
$TaskWslStop = 'NightShift_WSLStop'
$TaskWake    = 'NightShift_Wake'

function L([string]$m) { Write-NSLog 'power' "[$Action] $m" }

# ---- Display timeout (AC) via powercfg ------------------------------
# powercfg output is translated on non-English Windows, so we read the
# last two hex values (= current AC, current DC) instead of the labels.
function Get-MonitorTimeoutAC {
    $out = (powercfg /q SCHEME_CURRENT SUB_VIDEO VIDEOIDLE 2>$null) -join "`n"
    $hex = [regex]::Matches($out, '0x[0-9a-fA-F]{8}')
    if ($hex.Count -ge 2) { return [Convert]::ToInt32($hex[$hex.Count - 2].Value, 16) }
    return $null
}
function Set-MonitorTimeoutAC([int]$Seconds) {
    powercfg /setacvalueindex SCHEME_CURRENT SUB_VIDEO VIDEOIDLE $Seconds | Out-Null
    powercfg /setactive SCHEME_CURRENT | Out-Null
}

# ---- Is a person using the PC right now? ----------------------------
# Someone signed in on the console AND the screen is not locked
# (LogonUI.exe runs while the lock/sign-in screen is shown).
function Test-SomeoneUsingPC {
    $user = (Get-CimInstance Win32_ComputerSystem).UserName
    if (-not $user) { return $false }
    $locked = [bool](Get-Process -Name LogonUI -ErrorAction SilentlyContinue)
    return (-not $locked)
}

function Invoke-NSSleep {
    if ($NoSleep) { L '-NoSleep given: staying awake.'; return }
    if (Test-SomeoneUsingPC) { L 'Someone is signed in with an unlocked screen - NOT sleeping.'; return }
    [NSNative]::EnableShutdownPrivilege() | Out-Null
    L 'Going to Sleep now.'
    Start-Sleep -Seconds 2
    $ok = [NSNative]::SetSuspendState($false, $false, $false)   # sleep, not hibernate; wake timers allowed
    if (-not $ok) { L ("SetSuspendState failed (Win32 error {0})." -f [Runtime.InteropServices.Marshal]::GetLastWin32Error()) }
}

function Wait-TaskIdle([string]$Name, [int]$TimeoutSec) {
    $t0 = Get-Date
    while (((Get-Date) - $t0).TotalSeconds -lt $TimeoutSec) {
        $t = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
        if (-not $t -or $t.State -ne 'Running') { return $true }
        Start-Sleep -Seconds 3
    }
    return $false
}

switch ($Action) {

    # =================================================================
    'Night' {
        # Only the night needs the times, so a bad one can't stop the morning from giving the PC back.
        try {
            $WakeTime  = ConvertTo-NSTimeOfDay (Get-NSValue $Cfg 'WAKE_TIME' '21:45')
            $SleepTime = ConvertTo-NSTimeOfDay (Get-NSValue $Cfg 'SLEEP_TIME' '08:30')
        } catch { L "Not starting: in nightshift.conf, $($_.Exception.Message)"; exit 1 }

        # Never run in the daytime by accident (allow 15 min early start).
        $inWindow = Test-NSInWindow ($WakeTime - [TimeSpan]::FromMinutes(15)) $SleepTime
        if (-not ($Force -or $inWindow -or (Test-Path $AllowDaytime))) {
            L 'Outside the night window - doing nothing (use -Force to test).'
            exit 0
        }
        Remove-Item $StopFlag -ErrorAction SilentlyContinue
        [NSNative]::KeepAwake() | Out-Null
        L 'Woke up: holding the PC awake (ES_SYSTEM_REQUIRED).'

        # Display: remember the daytime value once, then 1 minute for the night
        $cur = Get-MonitorTimeoutAC
        if (($null -ne $cur) -and -not (Test-Path $MonitorFile)) { Set-Content -Path $MonitorFile -Value $cur -Encoding ASCII }
        Set-MonitorTimeoutAC 60
        [NSNative]::MonitorOff()
        L 'Display off requested (and display timeout set to 60 s for the night).'

        Start-ScheduledTask -TaskName $TaskWorker
        L "Started $TaskWorker (WSL2 + Tailscale + worker)."

        # Safety net: even if the morning task never comes, stop 20 min after SLEEP_TIME.
        # Worked out once, here: asked again after SLEEP_TIME, the answer would be tomorrow's.
        $nightEnds = Get-NSNextOccurrence $SleepTime
        $end = $nightEnds.AddMinutes(20)
        $restarts = 0
        while ((Get-Date) -lt $end -and -not (Test-Path $StopFlag)) {
            Start-Sleep -Seconds 30
            [NSNative]::KeepAwake() | Out-Null
            $state = (Get-ScheduledTask -TaskName $TaskWorker -ErrorAction SilentlyContinue).State
            $tooLate = (Get-Date) -gt $nightEnds.AddMinutes(-10)
            if ($state -ne 'Running' -and -not (Test-Path $StopFlag) -and -not $tooLate -and $restarts -lt 5) {
                $restarts++
                L "Worker task is '$state' - restarting it ($restarts/5)."
                Start-ScheduledTask -TaskName $TaskWorker
            }
        }
        [NSNative]::Release() | Out-Null
        L 'Night loop finished, keep-awake released.'
    }

    # =================================================================
    'Morning' {
        New-Item -ItemType File -Force -Path $StopFlag | Out-Null
        L "Stopping WSL ($TaskWslStop)..."
        Start-ScheduledTask -TaskName $TaskWslStop
        Start-Sleep -Seconds 5
        if (-not (Wait-TaskIdle $TaskWslStop 180)) { L "$TaskWslStop did not finish in 3 minutes - stopping it." ; Stop-ScheduledTask -TaskName $TaskWslStop }

        Stop-ScheduledTask -TaskName $TaskWorker -ErrorAction SilentlyContinue
        Stop-ScheduledTask -TaskName $TaskWake   -ErrorAction SilentlyContinue
        [NSNative]::Release() | Out-Null
        Start-Sleep -Seconds 5

        $vm = Get-Process -Name vmmem, vmmemWSL -ErrorAction SilentlyContinue
        if ($vm) { L ("WARNING: WSL VM process still running: {0}" -f (($vm | ForEach-Object Name) -join ', ')) }
        else     { L 'WSL VM is down - all its RAM is back to Windows.' }

        if (Test-Path $MonitorFile) {
            $v = [int](Get-Content $MonitorFile | Select-Object -First 1)
            Set-MonitorTimeoutAC $v
            Remove-Item $MonitorFile -ErrorAction SilentlyContinue
            L "Display timeout restored to $v s."
        }
        Invoke-NSSleep
    }

    # =================================================================
    'Evening' {
        Invoke-NSSleep
    }
}
exit 0
