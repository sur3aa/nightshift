<#
    Installs NightShift on a real Windows PC, does one job with it, removes it, and compares the PC
    with how it was before.

    The installer, the Linux side, the worker and the controller are all the real ones. Tailscale is
    a stand-in (see image/), and the PC isn't put to sleep. Needs the image as -Image.
    GitHub's PCs can't hibernate, so turning that back on isn't tested.

    It creates accounts and changes power settings, so it only runs on GitHub's throwaway PCs.
#>
param([Parameter(Mandatory)][string]$Image)
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') { throw 'This creates accounts and changes power settings. It only runs on a throwaway GitHub PC.' }

$repo = Split-Path $PSScriptRoot
$stick = "$env:RUNNER_TEMP\stick"
$ps = "$PSHOME\powershell.exe"
$hidden = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList'
$fakeKey = 'made-up-key-for-this-test'
$results = [Collections.Generic.List[object]]::new()
function Add-Result([string]$What, [bool]$Passed, [string]$Detail) {
    $results.Add([pscustomobject]@{ Result = ('FAIL', 'Pass')[[int]$Passed]; What = $What; Detail = $Detail })
}
function Wait-Until([scriptblock]$Test, [int]$Seconds) {
    $t = [Diagnostics.Stopwatch]::StartNew()
    while ($t.Elapsed.TotalSeconds -lt $Seconds) { if (& $Test) { return [int]$t.Elapsed.TotalSeconds }; Start-Sleep 2 }
    return -1
}
function Get-Power([string]$Group, [string]$Setting) {
    $hex = [regex]::Matches(((powercfg /q SCHEME_CURRENT $Group $Setting) -join "`n"), '0x[0-9a-fA-F]{8}')
    '{0} plugged in, {1} on battery' -f [Convert]::ToInt32($hex[$hex.Count - 2].Value, 16), [Convert]::ToInt32($hex[$hex.Count - 1].Value, 16)
}
function Get-Pc {
    secedit /export /cfg "$env:TEMP\rights.inf" /areas USER_RIGHTS | Out-Null
    $power = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Power'
    [ordered]@{
        'Scheduled tasks'     = @(Get-ScheduledTask | Where-Object TaskName -like 'NightShift*' | ForEach-Object TaskName)
        'Accounts'            = @(Get-LocalUser | ForEach-Object Name)
        'Profiles'            = @(Get-ChildItem C:\Users -Directory -Force | ForEach-Object Name)
        'Hidden accounts'     = @(if (Test-Path $hidden) { (Get-Item $hidden).Property })
        'Batch job right'     = @(((Get-Content "$env:TEMP\rights.inf") -match '^SeBatchLogonRight').Split('=')[-1].Split(',').Trim())
        'Folders on C:'       = @(Get-ChildItem C:\ -Directory -Force | ForEach-Object Name)
        'Hibernation'         = @([int]$power.HibernateEnabled)
        'Wake timers'         = @(Get-Power SUB_SLEEP RTCWAKE)
        'Screen timeout'      = @(Get-Power SUB_VIDEO VIDEOIDLE)
    }
}
function Invoke-Setup([string]$Switch) {
    $ErrorActionPreference = 'Continue'
    & $ps -NoProfile -ExecutionPolicy Bypass -File "$stick\setup.ps1" $(if ($Switch) { $Switch }) 2>&1 | ForEach-Object { "  $_" } | Out-Host
    $LASTEXITCODE
}
function Invoke-Controller { $ErrorActionPreference = 'Continue'; (python "$repo\controller\controller.py" @args 2>&1 | ForEach-Object { "$_" }) -join "`n" }

# Somebody else's hidden account, and settings a PC might really have.
New-Item $hidden -Force | Out-Null
New-ItemProperty $hidden -Name 'someone-else' -Value 0 -PropertyType DWord -Force | Out-Null
powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 0
powercfg /setdcvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 0
powercfg /setactive SCHEME_CURRENT
$before = Get-Pc

# ---- the controller, on this PC
$ip = (Get-NetIPConfiguration | Where-Object IPv4DefaultGateway | Select-Object -First 1).IPv4Address.IPAddress
$env:NIGHTSHIFT_HOST = $ip
$env:NIGHTSHIFT_ENFORCE_NIGHT_WINDOW = '0'   # the test may run at any hour
Invoke-Controller init | Out-Null
$token = ((Get-Content "$repo\controller\controller.env") -match '^API_TOKEN=')[0].Split('=', 2)[1]
New-NetFirewallRule -DisplayName 'NightShift test' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8765 | Out-Null
$server = Start-Process python "`"$repo\controller\controller.py`" serve --host 0.0.0.0 --port 8765" -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput "$env:RUNNER_TEMP\controller.log" -RedirectStandardError "$env:RUNNER_TEMP\controller.err"

# ---- the USB stick
New-Item -ItemType Directory -Force $stick | Out-Null
Copy-Item "$repo\node\*" $stick
Copy-Item $Image "$stick\ubuntu-wsl.tar.gz"
$now = Get-Date
$mine = @{
    TAILSCALE_AUTH_KEY = $fakeKey; CONTROLLER_URL = "http://${ip}:8765"; API_TOKEN = $token; INSTALL_PLAYWRIGHT = '0'
    WSL_MEMORY = '3GB'; WSL_PROCESSORS = '2'; WAKE_TIME = $now.AddHours(10).ToString('HH:mm'); SLEEP_TIME = $now.AddHours(6).ToString('HH:mm')
}
Get-Content "$repo\node\nightshift.conf.example" | ForEach-Object {
    $key = $_.Split('=')[0]
    if ($mine.ContainsKey($key)) { "$key=$($mine[$key])" } else { $_ }
} | Set-Content "$stick\nightshift.conf"

# ---- a mistyped time is refused before anything is changed
$conf = Get-Content "$stick\nightshift.conf"
$conf -replace '^SLEEP_TIME=.*', 'SLEEP_TIME=8.30' | Set-Content "$stick\nightshift.conf"
$code = Invoke-Setup
$now = Get-Pc
$changed = @($before.Keys | Where-Object { $_ -ne 'Folders on C:' -and ($before[$_] -join '|') -ne ($now[$_] -join '|') })   # its log makes a folder
Add-Result 'SLEEP_TIME=8.30 is refused, and nothing is changed' ($code -eq 1 -and -not $changed) "exit code $code, changed: $(if ($changed) { $changed -join ', ' } else { 'nothing' })"
$conf | Set-Content "$stick\nightshift.conf"

# ---- install, while something watches who can read the keys
$watch = Start-Job {
    $everyone = 'S-1-1-0', 'S-1-5-11', 'S-1-5-32-545'
    $file = 'C:\NightShift\nightshift.conf'
    $open = [Diagnostics.Stopwatch]::new()
    $end = (Get-Date).AddMinutes(12)
    while ((Get-Date) -lt $end) {
        try {
            $rules = (Get-Acl $file -ErrorAction Stop).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
            if ($rules | Where-Object { $everyone -contains $_.IdentityReference.Value }) { $open.Start() }
            elseif ($open.IsRunning) { $open.Stop() }
            elseif (Get-Item C:\NightShift\logs\wsl-provision.log -ErrorAction SilentlyContinue) { break }
        } catch { }
        Start-Sleep -Milliseconds 20
    }
    [int]$open.Elapsed.TotalMilliseconds
}
$code = Invoke-Setup
if ($code -ne 0) {
    "The installer stopped with $code"
    Get-Content C:\NightShift\logs\wsl-provision.log -Tail 40 -ErrorAction SilentlyContinue
}
Add-Result 'The installer finishes' ($code -eq 0) "exit code $code"
$open = [int]($watch | Wait-Job -Timeout 30 | Receive-Job)
Add-Result 'Ordinary users can never read the keys' ($open -eq 0) "readable for $open ms"
$during = Get-Pc
Add-Result 'Its four tasks are there' ($during['Scheduled tasks'].Count -eq 4) ($during['Scheduled tasks'] -join ', ')
Add-Result 'Its own account is hidden' ($during['Hidden accounts'] -contains 'nightshift') ''
Add-Result "Another program's hidden account stays hidden" ($during['Hidden accounts'] -contains 'someone-else') ''
$left = @(Get-ChildItem C:\NightShift -Recurse -File -Force | Where-Object { Select-String -LiteralPath $_.FullName -Pattern $fakeKey -SimpleMatch -Quiet })
Add-Result 'The Tailscale key is wiped afterwards' ($left.Count -eq 0) (($left | ForEach-Object Name) -join ', ')

# ---- one night's work
if ($code -eq 0) {
    New-Item -ItemType File -Force C:\NightShift\state\allow-daytime.flag | Out-Null
    $started = 'C:\NightShift\logs\wsl-start.log'
    Start-ScheduledTask NightShift_Wake
    $up = Wait-Until { (Test-Path $started) -and (Select-String $started -Pattern 'WSL is up' -Quiet) -and (Invoke-Controller nodes) -match '(?m)^\s*[1-9]\d*/\d+ workers ready' } 150
    Add-Result 'The Linux worker reports to the controller' ($up -ge 0) "after $up s"
    $queued = Invoke-Controller run-script "$repo\controller\examples\hello.sh" --broadcast
    $job = [regex]::Match($queued, 'queued job (\S+)').Groups[1].Value
    $done = Wait-Until { (Invoke-Controller status $job) -match 'status=(done|failed)' } 90
    $answer = Invoke-Controller status $job
    Add-Result 'It does a job' ($answer -match 'status=done') "after $done s"
    $queued, $answer | Out-Host

    & $ps -NoProfile -ExecutionPolicy Bypass -File C:\NightShift\nightshift-power.ps1 -Action Morning -NoSleep | Out-Host
    $vm = @(Get-Process vmmem, vmmemWSL -ErrorAction SilentlyContinue)
    Add-Result 'In the morning Linux is gone from memory' ($vm.Count -eq 0) "$($vm.Count) left"
}

# ---- uninstall
$code = Invoke-Setup '-Uninstall'
Add-Result 'The uninstaller finishes' ($code -eq 0) "exit code $code"
$after = Get-Pc
# Windows may not let go of the account's profile before a restart. Then the uninstaller must have left
# a task for it. These PCs can't be restarted, so that the task does its work isn't tested here.
if ($after['Scheduled tasks'] -contains 'NightShift_Cleanup') {
    $task = Get-ScheduledTask NightShift_Cleanup
    Add-Result 'The profile is left for the next restart' ($task.Triggers[0].CimClass.CimClassName -eq 'MSFT_TaskBootTrigger' -and $after['Profiles'] -contains 'nightshift') 'Windows still has it open'
    $after['Scheduled tasks'] = @($after['Scheduled tasks'] | Where-Object { $_ -ne 'NightShift_Cleanup' })
    $before.Remove('Profiles')
}
foreach ($part in @($before.Keys)) {
    $new = @($after[$part] | Where-Object { $before[$part] -notcontains $_ })
    $gone = @($before[$part] | Where-Object { $after[$part] -notcontains $_ })
    $same = -not ($new.Count + $gone.Count)
    Add-Result "Put back: $($part.ToLower())" $same $(if ($same) { 'as before' } else { "was: $($gone -join '; ')  now: $($new -join '; ')" })
}
Stop-Process $server -Force -ErrorAction SilentlyContinue

$results | Format-Table -AutoSize -Wrap | Out-String -Width 190
if ($results.Result -contains 'FAIL') {
    foreach ($log in "$env:RUNNER_TEMP\controller.err", 'C:\NightShift\logs\wsl-start.log') { if (Test-Path $log) { "== $log"; Get-Content $log -Tail 20 } }
    exit 1
}
