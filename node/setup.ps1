<#
=======================================================================
 setup.ps1 - NightShift node installer (called by INSTALL.bat)

 What it does on each lab PC (all automatic):
   1. Checks the PC (virtualization, sleep type) and finds the Ubuntu
      rootfs on the USB stick.
   2. Copies the runtime files to C:\NightShift (rootfs to
      C:\NightShift\installer so the USB stick can be removed).
   3. Enables the WSL2 platform (offline: Windows features + the WSL MSI
      from the USB stick). If Windows must restart, it schedules itself
      to continue after the reboot and restarts the PC.
   4. Power: hibernation off, wake timers on.
   5. Creates a hidden local account 'nightshift' (random password that
      nobody knows) - WSL distros are per-user, and SYSTEM cannot run WSL
      reliably, so the Linux side runs under this account.
   6. Registers the scheduled tasks:
        NightShift_Wake    SYSTEM, daily WAKE_TIME, WakeToRun
                           -> display off, keep PC awake, start worker
        NightShift_Sleep   SYSTEM, daily SLEEP_TIME, WakeToRun
                           -> stop worker, wsl --shutdown, Sleep
        NightShift_Worker  nightshift user, on demand (started by Wake)
                           -> boots WSL2 (sshd + tailscale + worker)
        NightShift_WSLStop nightshift user, on demand (started by Sleep)
                           -> stops worker, wsl --shutdown
        NightShift_EveningSleep (optional) SYSTEM, daily EVENING_SLEEP_TIME
   7. Imports the Ubuntu rootfs + runs provision.sh inside WSL
      (creates .wslconfig, joins Tailscale, installs the worker service).
   8. Wipes the Tailscale key from the local copy and removes the
      installer cache.

 Switches:
   -Uninstall   remove everything NightShift created
   -Reinstall   unregister the existing WSL distro first, then install
   -Resume      (internal) continue after the reboot
=======================================================================
#>
[CmdletBinding()]
param(
    [switch]$Resume,
    [switch]$Uninstall,
    [switch]$Reinstall
)

$ErrorActionPreference = 'Stop'
$Src = $PSScriptRoot
. (Join-Path $Src 'nightshift-common.ps1')

$Root         = $script:NSRoot                 # C:\NightShift
$InstallerDir = Join-Path $Root 'installer'
$LogDir       = Join-Path $Root 'logs'
$StateDir     = Join-Path $Root 'state'

$TaskWake      = 'NightShift_Wake'
$TaskSleep     = 'NightShift_Sleep'
$TaskEvening   = 'NightShift_EveningSleep'
$TaskWorker    = 'NightShift_Worker'
$TaskWslStop   = 'NightShift_WSLStop'
$TaskProvision = 'NightShift_Provision'
$TaskResume    = 'NightShift_ResumeSetup'
$TaskUnreg     = 'NightShift_Unregister'
$TaskCleanup   = 'NightShift_Cleanup'

$UserName = 'nightshift'
$FullUser = "$env:COMPUTERNAME\$UserName"
$PsExe    = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

# ---------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------
$transcriptDir = if ($Uninstall) { $env:TEMP } else { $LogDir }
New-Item -ItemType Directory -Force -Path $transcriptDir | Out-Null
$transcript = Join-Path $transcriptDir ("nightshift-setup-{0}.log" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))
Start-Transcript -Path $transcript -Append | Out-Null

function Step([string]$m) { Write-Host ''; Write-Host "==> $m" -ForegroundColor Cyan }
function Info([string]$m) { Write-Host "    $m" }
function Warn([string]$m) { Write-Host "    WARNING: $m" -ForegroundColor Yellow }
function Fail([string]$m) {
    Write-Host "ERROR: $m" -ForegroundColor Red
    Write-Host "Full log: $transcript"
    try { Stop-Transcript | Out-Null } catch { }
    exit 1
}

# ---------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------
function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]$id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# Random password: 28 chars + guaranteed complexity. Never stored or shown.
function New-NSPassword {
    $chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'.ToCharArray()
    $bytes = New-Object byte[] 28
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    return ((-join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] })) + '!Aa9')
}

function Find-Rootfs([string]$Dir, [string]$Preferred) {
    $p = Join-Path $Dir $Preferred
    if ($Preferred -and (Test-Path -LiteralPath $p)) { return (Get-Item -LiteralPath $p) }
    foreach ($pattern in 'ubuntu-wsl.tar.gz', 'ubuntu-wsl.tar', '*.wsl', '*.tar.gz', '*.tar') {
        $f = Get-ChildItem -LiteralPath $Dir -Filter $pattern -File -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($f) { return $f }
    }
    return $null
}

function Remove-NSTask([string]$Name) {
    if (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) {
        try { Stop-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue } catch { }
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
    }
}

# Task that runs nightshift-wsl.ps1 as the hidden 'nightshift' user.
function Register-NSUserTask([string]$Name, [string]$WslAction, [string]$Password, [int]$Hours) {
    $arg = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Root\nightshift-wsl.ps1`" -Action $WslAction"
    $action   = New-ScheduledTaskAction -Execute $PsExe -Argument $arg -WorkingDirectory $Root
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                    -ExecutionTimeLimit (New-TimeSpan -Hours $Hours) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $Name -Action $action -Settings $settings `
        -User $FullUser -Password $Password -RunLevel Limited -Force | Out-Null
}

# Daily SYSTEM task that wakes the PC from Sleep (WakeToRun).
# StartWhenAvailable stays OFF: if the PC was switched off and missed the
# run, it must NOT run late during the day.
function Register-NSSystemTask([string]$Name, [string]$PowerAction, [string]$At, [int]$Hours) {
    $arg = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Root\nightshift-power.ps1`" -Action $PowerAction"
    $action    = New-ScheduledTaskAction -Execute $PsExe -Argument $arg -WorkingDirectory $Root
    $trigger   = New-ScheduledTaskTrigger -Daily -At $At
    $settings  = New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                     -ExecutionTimeLimit (New-TimeSpan -Hours $Hours) -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Force | Out-Null
}

# Only SYSTEM and Administrators from here on, whoever made the folder and whatever they allowed.
# It happens before the first copy: the files hold keys, and SYSTEM runs scripts from here.
function Protect-NSFolder([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { New-Item -ItemType Directory -Path $Path | Out-Null }
    if ((Get-Item -LiteralPath $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { Fail "$Path is a link to another folder. Remove it and run INSTALL.bat again." }
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner((New-Object Security.Principal.SecurityIdentifier 'S-1-5-32-544'))
    foreach ($sid in 'S-1-5-18', 'S-1-5-32-544') {
        $who = New-Object Security.Principal.SecurityIdentifier $sid
        $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule $who, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
    if (Get-ChildItem -LiteralPath $Path -Force) {
        icacls "$Path\*" /setowner '*S-1-5-32-544' /T /C /Q | Out-Null
        icacls "$Path\*" /reset /T /C /Q | Out-Null   # everything inside follows the folder
    }
}

# ---- Settings we change, remembered once so the uninstaller can put them back ----
function Get-NSWakeTimers {
    $hex = [regex]::Matches(((powercfg /q SCHEME_CURRENT SUB_SLEEP RTCWAKE) -join "`n"), '0x[0-9a-fA-F]{8}')
    if ($hex.Count -lt 2) { return $null }
    return @([Convert]::ToInt32($hex[$hex.Count - 2].Value, 16), [Convert]::ToInt32($hex[$hex.Count - 1].Value, 16))
}
function Save-NSPower {
    $file = Join-Path $StateDir 'power-before.json'
    if (Test-Path $file) { return }   # a repair run must not save our own settings as the old ones
    $hibernate = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Power' -Name HibernateEnabled -ErrorAction SilentlyContinue).HibernateEnabled
    @{ Hibernate = $hibernate; WakeTimers = Get-NSWakeTimers } | ConvertTo-Json | Set-Content -Path $file -Encoding ASCII
}
function Restore-NSPower {
    $file = Join-Path $StateDir 'power-before.json'
    if (-not (Test-Path $file)) { Info 'No record of the old power settings. Hibernation was left off:  powercfg /h on  turns it on.'; return }
    $old = Get-Content $file -Raw | ConvertFrom-Json
    if ($old.Hibernate -eq 1) {
        cmd /c 'powercfg /h on >nul 2>&1'
        if ($LASTEXITCODE -eq 0) { Info 'Hibernation is on again.' } else { Warn 'Windows would not turn hibernation back on. Try:  powercfg /h on' }
    }
    if ($old.WakeTimers) {
        powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE $old.WakeTimers[0]
        powercfg /setdcvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE $old.WakeTimers[1]
        powercfg /setactive SCHEME_CURRENT
        Info 'Wake timers are back as they were.'
    }
}

# Windows can keep an account's registry loaded long after its last task, with no program using it, and
# then the profile can't be removed until a restart. In that case a one-off task does it at the next start.
function Remove-NSProfile([string]$Sid) {
    $userProfile = Get-CimInstance Win32_UserProfile -Filter "SID='$Sid'"
    if (-not $userProfile) { return }
    $folder = $userProfile.LocalPath
    foreach ($try in 1..4) {
        try { Get-CimInstance Win32_UserProfile -Filter "SID='$Sid'" | Remove-CimInstance -ErrorAction Stop } catch { }
        if (-not (Get-CimInstance Win32_UserProfile -Filter "SID='$Sid'") -and -not (Test-Path -LiteralPath $folder)) { Info "Removed $folder"; return }
        Start-Sleep -Seconds 5
    }
    $clean = "Get-CimInstance Win32_UserProfile -Filter `"SID='$Sid'`" | Remove-CimInstance; if (-not (Test-Path -LiteralPath '$folder')) { Unregister-ScheduledTask -TaskName '$TaskCleanup' -Confirm:`$false }"
    $encoded   = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($clean))
    $action    = New-ScheduledTaskAction -Execute $PsExe -Argument "-NoProfile -NonInteractive -EncodedCommand $encoded"
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName $TaskCleanup -Action $action -Trigger (New-ScheduledTaskTrigger -AtStartup) -Principal $principal -Force | Out-Null
    Warn "Windows still has $folder open. It will be deleted at the next restart."
}

# Start a task, stream a log file while it runs, return LastTaskResult.
function Invoke-NSTaskAndWait([string]$Name, [string]$LogFile, [int]$TimeoutSec) {
    $start = Get-Date
    $seen = 0
    if (Test-Path $LogFile) { $seen = @(Get-Content $LogFile).Count }
    Start-ScheduledTask -TaskName $Name
    Start-Sleep -Seconds 3
    while ($true) {
        if (Test-Path $LogFile) {
            $lines = @(Get-Content $LogFile)
            if ($lines.Count -gt $seen) { $lines[$seen..($lines.Count - 1)] | ForEach-Object { Info $_ }; $seen = $lines.Count }
        }
        $state = [string](Get-ScheduledTask -TaskName $Name).State
        if ($state -ne 'Running' -and $state -ne 'Queued') { break }
        if (((Get-Date) - $start).TotalSeconds -gt $TimeoutSec) {
            Stop-ScheduledTask -TaskName $Name
            return -1
        }
        Start-Sleep -Seconds 3
    }
    return (Get-ScheduledTaskInfo -TaskName $Name).LastTaskResult
}

function Ensure-NSUser([string]$Password) {
    $sec = ConvertTo-SecureString $Password -AsPlainText -Force
    $u = Get-LocalUser -Name $UserName -ErrorAction SilentlyContinue
    if ($u) {
        Set-LocalUser -Name $UserName -Password $sec -PasswordNeverExpires $true
        Enable-LocalUser -Name $UserName
        Info "Account '$UserName' exists - password rotated."
    } else {
        New-LocalUser -Name $UserName -Password $sec -PasswordNeverExpires -UserMayNotChangePassword `
            -AccountNeverExpires -FullName 'NightShift' -Description 'NightShift WSL worker (do not delete)' | Out-Null
        Info "Created hidden account '$UserName'."
    }
    # Builtin 'Users' group by SID (works on Arabic / any-language Windows)
    try { Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $UserName -ErrorAction Stop } catch { }
    # Hide it from the sign-in screen
    $key = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList'
    # New-Item -Force on a key that exists empties it, and with it everybody else's hidden accounts.
    if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }
    New-ItemProperty -Path $key -Name $UserName -Value 0 -PropertyType DWord -Force | Out-Null
}


# 'Log on as a batch job' right - needed for tasks that run as 'nightshift'
# while nobody is signed in. Task Scheduler usually grants it itself; this
# makes sure, using secedit (language independent, uses the SID).
function Set-NSBatchLogon([bool]$Allowed) {
    $me = '*' + (Get-LocalUser -Name $UserName).SID.Value
    $tmp = Join-Path $env:TEMP 'ns-secpol'
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    secedit /export /cfg "$tmp\cur.inf" /areas USER_RIGHTS | Out-Null
    $line = Get-Content "$tmp\cur.inf" | Where-Object { $_ -match '^SeBatchLogonRight' } | Select-Object -First 1
    $who = @(if ($line) { $line.Split('=', 2)[1].Split(',') | ForEach-Object { $_.Trim() } | Where-Object { $_ } })
    # secedit writes an account's name when it can, and its SID when it can't
    $others = @($who | Where-Object { $_ -ne $me -and $_ -ne $UserName -and $_ -ne $FullUser })
    if (($others.Count -lt $who.Count) -ne $Allowed) {
        $list = if ($Allowed) { $who + $me } else { $others }
        @('[Unicode]', 'Unicode=yes', '[Version]', 'signature="$CHICAGO$"', 'Revision=1', '[Privilege Rights]', "SeBatchLogonRight = $($list -join ',')") |
            Set-Content -Path "$tmp\new.inf" -Encoding Unicode
        secedit /configure /db "$tmp\ns.sdb" /cfg "$tmp\new.inf" /areas USER_RIGHTS | Out-Null
        Info $(if ($Allowed) { "Granted 'Log on as a batch job' to $UserName." } else { "Took 'Log on as a batch job' away from $UserName." })
    }
    Remove-Item $tmp -Recurse -Force
}

# ---------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------
if (-not (Test-IsAdmin)) { Fail 'Please run INSTALL.bat as Administrator.' }

$confPath = Join-Path $Src 'nightshift.conf'
if (-not (Test-Path $confPath)) { $confPath = Join-Path $Root 'nightshift.conf' }
$Cfg = Read-NSConfig $confPath

$Distro     = Get-NSValue $Cfg 'DISTRO_NAME' 'Ubuntu'
$WslDir     = Get-NSValue $Cfg 'WSL_INSTALL_DIR' "C:\WSL\$Distro"
$NodeName   = Get-NSNodeName $Cfg
$WakeTime   = Get-NSValue $Cfg 'WAKE_TIME' '21:45'
$SleepTime  = Get-NSValue $Cfg 'SLEEP_TIME' '08:30'
$EveningOn  = (Get-NSValue $Cfg 'ENABLE_EVENING_SLEEP' '0') -eq '1'
$EveningAt  = Get-NSValue $Cfg 'EVENING_SLEEP_TIME' '21:30'

Write-Host ''
Write-Host '=====================================================' -ForegroundColor Green
Write-Host "  NightShift node setup  -  $env:COMPUTERNAME  ->  $NodeName" -ForegroundColor Green
Write-Host '=====================================================' -ForegroundColor Green

# =====================================================================
# UNINSTALL
# =====================================================================
if ($Uninstall) {
    Step 'Removing scheduled tasks'
    foreach ($t in $TaskWake, $TaskSleep, $TaskEvening, $TaskWorker, $TaskWslStop, $TaskProvision, $TaskResume, $TaskUnreg) { Remove-NSTask $t }

    if (Get-LocalUser -Name $UserName -ErrorAction SilentlyContinue) {
        Step "Unregistering WSL distro '$Distro' (as $UserName)"
        if (-not (Test-Path (Join-Path $Root 'nightshift-wsl.ps1'))) {
            New-Item -ItemType Directory -Force -Path $Root | Out-Null
            Copy-Item (Join-Path $Src 'nightshift-common.ps1'), (Join-Path $Src 'nightshift-wsl.ps1'), $confPath -Destination $Root -Force
        }
        $pw = New-NSPassword
        Ensure-NSUser $pw
        Set-NSBatchLogon $true
        Register-NSUserTask $TaskUnreg 'Unregister' $pw 1
        $rc = Invoke-NSTaskAndWait $TaskUnreg (Join-Path $LogDir 'wsl-unregister.log') 300
        Info "Unregister result: $rc"
        Remove-NSTask $TaskUnreg

        Step "Removing account '$UserName' and its profile"
        $sid = (Get-LocalUser -Name $UserName).SID.Value
        Remove-NSProfile $sid
        Set-NSBatchLogon $false
        Remove-LocalUser -Name $UserName
        Remove-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList' -Name $UserName -ErrorAction SilentlyContinue
    }

    Step 'Restoring display timeout if NightShift changed it'
    $mon = Join-Path $StateDir 'monitor-timeout-ac.txt'
    if (Test-Path $mon) {
        $v = [int](Get-Content $mon)
        powercfg /setacvalueindex SCHEME_CURRENT SUB_VIDEO VIDEOIDLE $v | Out-Null
        powercfg /setactive SCHEME_CURRENT | Out-Null
        Info "Display timeout restored to $v seconds."
    }

    Step 'Restoring hibernation and wake timers'
    Restore-NSPower

    Step 'Deleting files'
    foreach ($d in $WslDir, $Root) {
        if (Test-Path $d) { Remove-Item -LiteralPath $d -Recurse -Force -ErrorAction SilentlyContinue; Info "Removed $d" }
    }
    $parent = Split-Path $WslDir
    if ($parent.Length -gt 3 -and (Test-Path $parent) -and -not (Get-ChildItem $parent -Force)) { Remove-Item -LiteralPath $parent; Info "Removed $parent (empty)" }
    Write-Host ''
    Write-Host 'Uninstall complete.' -ForegroundColor Green
    Info "Remove the node '$NodeName' in the Tailscale admin console (Machines page)."
    try { Stop-Transcript | Out-Null } catch { }
    exit 0
}

# =====================================================================
# 1. Checks
# =====================================================================
Step '1/8  Checking this PC'
# Before anything is changed: a bad time used to stop the install at the last step, or schedule the wrong day.
$times = [ordered]@{ WAKE_TIME = $WakeTime; SLEEP_TIME = $SleepTime }
if ($EveningOn) { $times['EVENING_SLEEP_TIME'] = $EveningAt }
foreach ($key in $times.Keys) {
    try { ConvertTo-NSTimeOfDay $times[$key] | Out-Null } catch { Fail "$key in nightshift.conf: $($_.Exception.Message)" }
}

$os = Get-CimInstance Win32_OperatingSystem
Info "Windows: $($os.Caption) build $($os.BuildNumber)"
if ([int]$os.BuildNumber -lt 19041) { Fail 'WSL2 needs Windows 10 2004 (build 19041) or newer.' }

$cs  = Get-CimInstance Win32_ComputerSystem
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
Info ("CPU: {0}  |  RAM: {1:N1} GB" -f $cpu.Name.Trim(), ($cs.TotalPhysicalMemory / 1GB))
if (-not ($cpu.VirtualizationFirmwareEnabled -or $cs.HypervisorPresent)) {
    Warn 'CPU virtualization looks DISABLED in BIOS/UEFI. Enable "Intel Virtualization Technology (VT-x)" or WSL2 will not start.'
}

Initialize-NSNative
$caps = [NSNative]::PowerCapabilities()
if ($caps) {
    $hasS3 = $caps[5] -ne 0
    $aoac  = $caps[20] -ne 0
    Info "Sleep support: S3=$hasS3  ModernStandby(S0ix)=$aoac"
    if ($aoac -and -not $hasS3) {
        Warn 'This PC uses Modern Standby (S0 Low Power Idle), not classic S3 sleep.'
        Warn 'Timed wake-up and staying awake with the screen off behave differently on these PCs.'
        Warn 'Do the pilot test in README_SETUP.md (section 7) on ONE PC before rolling out.'
    }
}
powercfg /a | ForEach-Object { if ($_.Trim()) { Info "  $_" } }

# Rootfs: look next to setup.ps1 (USB stick, or installer cache after reboot)
$rootfs = Find-Rootfs $Src (Get-NSValue $Cfg 'ROOTFS_FILE' 'ubuntu-wsl.tar.gz')
if (-not $rootfs) { Fail "No Ubuntu rootfs found next to setup.ps1 (expected $(Get-NSValue $Cfg 'ROOTFS_FILE' 'ubuntu-wsl.tar.gz'))." }
Info ("Rootfs: {0} ({1:N0} MB)" -f $rootfs.Name, ($rootfs.Length / 1MB))

if ((Get-NSValue $Cfg 'TAILSCALE_AUTH_KEY' '') -match 'REPLACE') { Warn 'TAILSCALE_AUTH_KEY is still the placeholder - this PC will not join the tailnet.' }
if ((Get-NSValue $Cfg 'API_TOKEN' '') -match 'REPLACE')          { Warn 'API_TOKEN is still the placeholder - the worker cannot talk to the controller.' }

# =====================================================================
# 2. Copy files to C:\NightShift
# =====================================================================
Step "2/8  Copying files to $Root"
Protect-NSFolder $Root
New-Item -ItemType Directory -Force -Path $LogDir, $StateDir, $InstallerDir | Out-Null

foreach ($f in 'nightshift-common.ps1', 'nightshift-power.ps1', 'nightshift-wsl.ps1', 'setup.ps1') {
    if ((Join-Path $Src $f) -ne (Join-Path $Root $f)) { Copy-Item -LiteralPath (Join-Path $Src $f) -Destination $Root -Force }
}
Copy-Item -LiteralPath $confPath -Destination (Join-Path $Root 'nightshift.conf') -Force -ErrorAction SilentlyContinue
# Linux files must have LF line endings
foreach ($f in 'provision.sh', 'worker.py') {
    Write-NSTextFileLF (Join-Path $Root $f) ([IO.File]::ReadAllText((Join-Path $Src $f)))
}
$ak = Join-Path $Src 'authorized_keys'
if (Test-Path $ak) { Write-NSTextFileLF (Join-Path $Root 'authorized_keys') ([IO.File]::ReadAllText($ak)) }
else { Warn 'authorized_keys not found on the USB stick - SSH from the controller PC will not work (the worker still will).' }

# Installer cache: everything needed to resume after a reboot, plus the rootfs
if ($Src -ne $InstallerDir) {
    foreach ($f in 'setup.ps1', 'nightshift-common.ps1', 'nightshift-power.ps1', 'nightshift-wsl.ps1', 'provision.sh', 'worker.py', 'nightshift.conf', 'authorized_keys') {
        $p = Join-Path $Src $f
        if (Test-Path $p) { Copy-Item -LiteralPath $p -Destination $InstallerDir -Force }
    }
    $cachedRootfs = Join-Path $InstallerDir $rootfs.Name
    if (-not (Test-Path $cachedRootfs) -or (Get-Item $cachedRootfs).Length -ne $rootfs.Length) {
        Info 'Copying rootfs from USB (this is the slow part)...'
        Copy-Item -LiteralPath $rootfs.FullName -Destination $cachedRootfs -Force
    }
    $rootfsLocal = $cachedRootfs
} else {
    $rootfsLocal = $rootfs.FullName
}
Set-Content -Path (Join-Path $StateDir 'rootfs-path.txt') -Value $rootfsLocal -Encoding ASCII
Info 'Files copied.'

# =====================================================================
# 3. WSL2 platform (offline)
# =====================================================================
Step '3/8  Enabling WSL2'
$needReboot = $false
foreach ($feat in 'VirtualMachinePlatform', 'Microsoft-Windows-Subsystem-Linux') {
    $state = (Get-WindowsOptionalFeature -Online -FeatureName $feat).State
    if ($state -ne 'Enabled') {
        Info "Enabling Windows feature $feat ..."
        $r = Enable-WindowsOptionalFeature -Online -FeatureName $feat -All -NoRestart
        if ($r.RestartNeeded) { $needReboot = $true }
    } else { Info "$feat already enabled." }
}

if (-not (Test-Path (Join-Path $env:ProgramFiles 'WSL\wsl.exe'))) {
    $msi = Get-ChildItem -LiteralPath $Src -Filter 'wsl*x64.msi' -File -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
    if ($msi) {
        Info "Installing $($msi.Name) (offline WSL package) ..."
        $p = Start-Process msiexec.exe -ArgumentList "/i `"$($msi.FullName)`" /qn /norestart" -Wait -PassThru
        if ($p.ExitCode -eq 3010) { $needReboot = $true }
        elseif ($p.ExitCode -ne 0) { Fail "WSL MSI install failed (exit $($p.ExitCode))." }
    } else {
        Info 'No wsl*.x64.msi on the USB stick - trying online install (wsl --install --no-distribution)...'
        & (Join-Path $env:SystemRoot 'System32\wsl.exe') --install --no-distribution
        if (-not (Test-Path (Join-Path $env:ProgramFiles 'WSL\wsl.exe'))) { $needReboot = $true }
    }
} else { Info 'WSL package already installed.' }

if ($needReboot -and -not $Resume) {
    Step 'A restart is required - setup will continue automatically afterwards'
    $arg = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$InstallerDir\setup.ps1`" -Resume"
    $action    = New-ScheduledTaskAction -Execute $PsExe -Argument $arg -WorkingDirectory $InstallerDir
    $trigger   = New-ScheduledTaskTrigger -AtStartup
    $trigger.Delay = 'PT1M'
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName $TaskResume -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    Info 'Restarting in 30 seconds. You can remove the USB stick now.'
    Info "After the restart, progress is logged in $LogDir"
    shutdown.exe /r /t 30 /c "NightShift setup will continue after this restart"
    try { Stop-Transcript | Out-Null } catch { }
    exit 3010
}
if ($needReboot -and $Resume) { Fail 'WSL still needs a restart after resuming - check the BIOS virtualization setting and run INSTALL.bat again.' }

# =====================================================================
# 4. Power settings
# =====================================================================
Step '4/8  Power settings (hibernation off, wake timers on)'
Save-NSPower
powercfg /h off
# 'Allow wake timers' = Enable (1) on AC and battery, current plan
powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1
powercfg /setdcvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1
powercfg /setactive SCHEME_CURRENT
Info 'Done. (If wake-up fails, check BIOS options such as "Wake on RTC" / deep sleep / ErP.)'

# =====================================================================
# 5. Hidden account + folder permissions
# =====================================================================
Step "5/8  Account '$UserName' and folder permissions"
$Password = New-NSPassword
Ensure-NSUser $Password
Set-NSBatchLogon $true

# The nightshift account may read the folder, and write only its logs and state.
# No /T here: with (OI)(CI) it leaves each file with an empty access list, and still reports success.
icacls $Root     /grant:r "${FullUser}:(OI)(CI)RX" /Q | Out-Null
icacls $LogDir   /grant:r "${FullUser}:(OI)(CI)M" /Q | Out-Null
icacls $StateDir /grant:r "${FullUser}:(OI)(CI)M" /Q | Out-Null
# C:\WSL\<distro>: virtual disk lives here
Protect-NSFolder $WslDir
icacls $WslDir   /grant:r "${FullUser}:(OI)(CI)F" /Q | Out-Null
Info 'Permissions set (normal daytime users cannot read C:\NightShift).'

# =====================================================================
# 6. Scheduled tasks
# =====================================================================
Step '6/8  Scheduled tasks'
Remove-NSTask $TaskResume
Register-NSUserTask   $TaskWorker    'Start'     $Password 11
Register-NSUserTask   $TaskWslStop   'Stop'      $Password 1
Register-NSUserTask   $TaskProvision 'Provision' $Password 2
Register-NSSystemTask $TaskWake  'Night'   $WakeTime  12
Register-NSSystemTask $TaskSleep 'Morning' $SleepTime 1
if ($EveningOn) { Register-NSSystemTask $TaskEvening 'Evening' $EveningAt 1; Info "$TaskEvening at $EveningAt" }
else { Remove-NSTask $TaskEvening }
Info "$TaskWake at $WakeTime  |  $TaskSleep at $SleepTime  (both wake the PC)"

# =====================================================================
# 7. Import Ubuntu + provision (runs as 'nightshift')
# =====================================================================
Step "7/8  Importing Ubuntu into WSL2 and provisioning ($NodeName)"
if ($Reinstall) {
    Info 'Reinstall requested: unregistering the existing distro first...'
    Register-NSUserTask $TaskUnreg 'Unregister' $Password 1
    Invoke-NSTaskAndWait $TaskUnreg (Join-Path $LogDir 'wsl-unregister.log') 300 | Out-Null
    Remove-NSTask $TaskUnreg
}
$rc = Invoke-NSTaskAndWait $TaskProvision (Join-Path $LogDir 'wsl-provision.log') 3600
Remove-NSTask $TaskProvision
if ($rc -ne 0) { Fail "Provisioning failed (code $rc). See $LogDir\wsl-provision.log - fix the issue and run INSTALL.bat again." }

$tsIp = ''
$m = Select-String -Path (Join-Path $LogDir 'wsl-provision.log') -Pattern 'NIGHTSHIFT_TS_IP=(\S+)' | Select-Object -Last 1
if ($m) { $tsIp = $m.Matches[0].Groups[1].Value }

# =====================================================================
# 8. Clean up secrets + installer cache
# =====================================================================
Step '8/8  Cleaning up'
$localConf = Join-Path $Root 'nightshift.conf'
$text = [IO.File]::ReadAllText($localConf) -replace '(?m)^TAILSCALE_AUTH_KEY=.*$', 'TAILSCALE_AUTH_KEY=REMOVED_AFTER_JOIN'
[IO.File]::WriteAllText($localConf, $text, (New-Object System.Text.UTF8Encoding($false)))
Info 'Tailscale auth key wiped from the local copy (the node stays joined).'
# Installer cache holds the rootfs and a copy of the auth key - delete it.
# (Safe even when this script runs from it after a reboot: PowerShell has
#  already loaded the whole script into memory.)
Remove-Item -LiteralPath $InstallerDir -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $StateDir 'rootfs-path.txt') -ErrorAction SilentlyContinue

Write-Host ''
Write-Host '=====================================================' -ForegroundColor Green
Write-Host "  DONE: $NodeName" -ForegroundColor Green
if ($tsIp) { Write-Host "  Tailscale IP: $tsIp" -ForegroundColor Green }
Write-Host "  Next wake-up: $WakeTime   |   back to sleep: $SleepTime" -ForegroundColor Green
Write-Host '=====================================================' -ForegroundColor Green
Info 'Test now (Admin PowerShell):  powershell -ep bypass -File C:\NightShift\nightshift-power.ps1 -Action Night -Force'
Info 'Stop the test without sleeping: powershell -ep bypass -File C:\NightShift\nightshift-power.ps1 -Action Morning -NoSleep'
if ($Resume) { try { msg.exe * "NightShift setup finished on $env:COMPUTERNAME ($NodeName)." } catch { } }
try { Stop-Transcript | Out-Null } catch { }
exit 0
