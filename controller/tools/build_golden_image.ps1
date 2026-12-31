<#
=======================================================================
 build_golden_image.ps1 - run ONCE on the controller PC (normal PowerShell, internet on).

 Builds the "golden" Ubuntu image for the USB stick: everything the nodes
 need (openssh, python, venv, tailscale, Playwright + Chromium, your extra
 pip packages, the worker service) is installed here once, so INSTALL.bat
 on each lab PC is a pure offline import that takes seconds/minutes.

 Usage (example - USB stick is E:):
   powershell -ExecutionPolicy Bypass -File .\tools\build_golden_image.ps1 `
       -WslImage "$env:USERPROFILE\Downloads\ubuntu-24.04.3-wsl-amd64.wsl" `
       -UsbNodeSetup "E:\node"

 Result: E:\node\ubuntu-wsl.tar.gz (or ubuntu-wsl.tar if this
 WSL version cannot compress exports - setup.ps1 finds either).
=======================================================================
#>
param(
    [Parameter(Mandatory)][string]$WslImage,       # .wsl / .tar.gz from ubuntu.com
    [Parameter(Mandatory)][string]$UsbNodeSetup,   # folder that holds INSTALL.bat
    [string]$TempDistro = 'NightShiftGolden'
)
$ErrorActionPreference = 'Stop'
$env:WSL_UTF8 = '1'

$WslImage     = (Resolve-Path $WslImage).Path
$UsbNodeSetup = (Resolve-Path $UsbNodeSetup).Path
foreach ($f in 'provision.sh', 'worker.py', 'nightshift.conf') {
    if (-not (Test-Path (Join-Path $UsbNodeSetup $f))) { throw "$f not found in $UsbNodeSetup" }
}

# Work folder on C: with LF copies of the Linux files
$work = Join-Path $env:TEMP 'nightshift-golden'
if (Test-Path $work) { Remove-Item $work -Recurse -Force }
New-Item -ItemType Directory -Path $work, "$work\distro" | Out-Null
$utf8 = New-Object System.Text.UTF8Encoding($false)
foreach ($f in 'provision.sh', 'worker.py', 'nightshift.conf') {
    $t = [IO.File]::ReadAllText((Join-Path $UsbNodeSetup $f)) -replace "`r`n", "`n"
    [IO.File]::WriteAllText((Join-Path $work $f), $t, $utf8)
}

$existing = @(wsl.exe --list --quiet | ForEach-Object { ($_ -replace "`0", '').Trim() })
if ($existing -contains $TempDistro) { throw "A distro named $TempDistro already exists - remove it first: wsl --unregister $TempDistro" }

Write-Host "==> Importing $WslImage as $TempDistro" -ForegroundColor Cyan
wsl.exe --import $TempDistro "$work\distro" $WslImage --version 2
if ($LASTEXITCODE -ne 0) { throw 'wsl --import failed' }

try {
    # C:\Users\me\AppData\Local\Temp\nightshift-golden  ->  /mnt/c/Users/me/AppData/Local/Temp/nightshift-golden
    $linuxWork = '/mnt/' + $work.Substring(0, 1).ToLower() + ($work.Substring(2) -replace '\\', '/')

    Write-Host '==> Installing packages + Playwright inside the image (10-20 min)' -ForegroundColor Cyan
    wsl.exe -d $TempDistro -u root --exec /bin/bash "$linuxWork/provision.sh" golden $linuxWork
    if ($LASTEXITCODE -ne 0) { throw 'provision.sh golden failed' }
    wsl.exe --terminate $TempDistro

    $out = Join-Path $UsbNodeSetup 'ubuntu-wsl.tar.gz'
    Remove-Item $out, (Join-Path $UsbNodeSetup 'ubuntu-wsl.tar') -ErrorAction SilentlyContinue
    Write-Host "==> Exporting to $out" -ForegroundColor Cyan
    wsl.exe --export $TempDistro $out --format tar.gz
    if ($LASTEXITCODE -ne 0) {
        Write-Host '    This WSL version cannot export tar.gz - exporting plain .tar instead.' -ForegroundColor Yellow
        Remove-Item $out -ErrorAction SilentlyContinue
        $out = Join-Path $UsbNodeSetup 'ubuntu-wsl.tar'
        wsl.exe --export $TempDistro $out
        if ($LASTEXITCODE -ne 0) { throw 'wsl --export failed' }
        Write-Host '    Set ROOTFS_FILE=ubuntu-wsl.tar in nightshift.conf (setup.ps1 also finds it automatically).' -ForegroundColor Yellow
    }
    Write-Host ("==> Done: {0} ({1:N0} MB)" -f $out, ((Get-Item $out).Length / 1MB)) -ForegroundColor Green
}
finally {
    wsl.exe --unregister $TempDistro | Out-Null
    Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue
}
