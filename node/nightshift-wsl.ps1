<#
=======================================================================
 nightshift-wsl.ps1 - runs as the hidden 'nightshift' Windows account
 (WSL distros are registered per user, so everything WSL happens here).

   -Action Provision   once, during INSTALL: write .wslconfig, wsl --import,
                       run provision.sh (setup), restart WSL, run
                       provision.sh (join = Tailscale), wsl --shutdown.
   -Action Start       nightly (NightShift_Worker): boot the distro - systemd
                       starts sshd, tailscaled and nightshift-worker - and keep
                       one wsl.exe process open so WSL does not idle-stop.
   -Action Stop        morning (NightShift_WSLStop): stop the worker cleanly
                       (running tasks are reported 'interrupted' and re-queued
                       by the controller), then wsl --shutdown.
   -Action Unregister  uninstall: wsl --unregister + remove .wslconfig.
=======================================================================
#>
param([Parameter(Mandatory)][ValidateSet('Provision', 'Start', 'Stop', 'Unregister')][string]$Action)

$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'nightshift-common.ps1')

$Cfg        = Read-NSConfig (Join-Path $PSScriptRoot 'nightshift.conf')
$Distro     = Get-NSValue $Cfg 'DISTRO_NAME' 'Ubuntu'
$InstallDir = Get-NSValue $Cfg 'WSL_INSTALL_DIR' "C:\WSL\$Distro"
$NodeName   = Get-NSNodeName $Cfg
$Wsl        = Get-NSWslExe
$env:WSL_UTF8 = '1'          # make wsl.exe print UTF-8 instead of UTF-16
$LinuxRoot  = '/mnt/c/NightShift'
$LogName    = 'wsl-' + $Action.ToLower()

function L([string]$m) { Write-NSLog $LogName $m }

# Run wsl.exe, copy its output into our log, return its exit code.
function Invoke-Wsl([string[]]$WslArgs) {
    $out = & $Wsl @WslArgs 2>&1
    $code = $LASTEXITCODE
    foreach ($o in $out) { $s = ($o.ToString() -replace "`0", '').TrimEnd(); if ($s) { L "  | $s" } }
    return $code
}
function Get-Distros([switch]$Running) {
    $a = @('--list', '--quiet'); if ($Running) { $a = @('--list', '--running', '--quiet') }
    return @(& $Wsl @a 2>$null | ForEach-Object { ($_.ToString() -replace "`0", '').Trim() } | Where-Object { $_ })
}

switch ($Action) {

    # =================================================================
    'Provision' {
        L "Provisioning '$Distro' for node $NodeName (user $env:USERNAME, $Wsl)"

        # --- .wslconfig (per user: C:\Users\nightshift\.wslconfig) ---
        $wslconfig = @"
# Written by NightShift - limits for the night-time WSL2 VM
[wsl2]
memory=$(Get-NSValue $Cfg 'WSL_MEMORY' '5GB')
processors=$(Get-NSValue $Cfg 'WSL_PROCESSORS' '6')
swap=$(Get-NSValue $Cfg 'WSL_SWAP' '2GB')
guiApplications=false
nestedVirtualization=false

[experimental]
# hand unused memory back to Windows while the VM runs
autoMemoryReclaim=gradual
"@
        Write-NSTextFileLF (Join-Path $env:USERPROFILE '.wslconfig') $wslconfig
        L ".wslconfig written to $env:USERPROFILE"
        Invoke-Wsl @('--shutdown') | Out-Null     # make sure the new limits apply

        # --- Import the offline rootfs ---
        if ((Get-Distros) -notcontains $Distro) {
            $rootfs = (Get-Content (Join-Path $script:NSRoot 'state\rootfs-path.txt') -ErrorAction SilentlyContinue | Select-Object -First 1)
            if (-not $rootfs -or -not (Test-Path $rootfs)) { L "Rootfs not found ($rootfs)."; exit 10 }
            New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
            L "wsl --import $Distro $InstallDir $rootfs"
            $code = Invoke-Wsl @('--import', $Distro, $InstallDir, $rootfs, '--version', '2')
            if ($code -ne 0) { L "Import failed (exit $code)."; exit 10 }
        } else {
            L "Distro '$Distro' already registered - re-running provisioning only."
        }

        # --- Phase 1: packages, users, ssh, worker service, wsl.conf ---
        $code = Invoke-Wsl @('-d', $Distro, '-u', 'root', '--exec', '/bin/bash', "$LinuxRoot/provision.sh", 'setup', $LinuxRoot, $NodeName)
        if ($code -ne 0) { L "provision.sh setup failed (exit $code)."; exit 11 }

        # --- Restart so wsl.conf (systemd, default user) takes effect ---
        Invoke-Wsl @('--terminate', $Distro) | Out-Null
        Start-Sleep -Seconds 3

        # --- Phase 2: join the tailnet, test the controller ---
        $code = Invoke-Wsl @('-d', $Distro, '-u', 'root', '--exec', '/bin/bash', "$LinuxRoot/provision.sh", 'join', $LinuxRoot, $NodeName)
        if ($code -ne 0) { L "provision.sh join failed (exit $code)."; exit 12 }

        # --- Leave nothing running in the daytime ---
        Invoke-Wsl @('--shutdown') | Out-Null
        L 'Provisioning finished, WSL shut down.'
        exit 0
    }

    # =================================================================
    'Start' {
        L "Booting '$Distro'..."
        $code = Invoke-Wsl @('-d', $Distro, '-u', 'root', '--exec', '/bin/systemctl', 'start', 'tailscaled', 'ssh', 'nightshift-worker')
        if ($code -ne 0) { L "systemctl start returned $code (continuing)." }
        L 'WSL is up. Holding it open until the morning stop task ends this process.'
        # This blocks all night. While this wsl.exe is alive WSL does not
        # auto-stop the distro; the services run under systemd inside it.
        & $Wsl -d $Distro -u root --exec /bin/sleep infinity
        L "Hold process ended (exit $LASTEXITCODE)."
    }

    # =================================================================
    'Stop' {
        if ((Get-Distros -Running) -contains $Distro) {
            L 'Stopping nightshift-worker (running tasks get re-queued)...'
            Invoke-Wsl @('-d', $Distro, '-u', 'root', '--exec', '/bin/systemctl', 'stop', 'nightshift-worker') | Out-Null
        } else {
            L "'$Distro' is not running."
        }
        # NOTE: never 'tailscale down' here - it would stop auto-reconnect tomorrow.
        $code = Invoke-Wsl @('--shutdown')
        L "wsl --shutdown done (exit $code)."
    }

    # =================================================================
    'Unregister' {
        Invoke-Wsl @('--shutdown') | Out-Null
        if ((Get-Distros) -contains $Distro) {
            $code = Invoke-Wsl @('--unregister', $Distro)
            L "Unregistered '$Distro' (exit $code)."
        } else { L "'$Distro' was not registered." }
        Remove-Item (Join-Path $env:USERPROFILE '.wslconfig') -ErrorAction SilentlyContinue
    }
}
exit 0
