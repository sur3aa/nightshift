# =====================================================================
#  nightshift-common.ps1 - shared helpers, dot-sourced by:
#    setup.ps1           (installer, runs as Administrator / SYSTEM)
#    nightshift-power.ps1 (wake / keep-awake / sleep, runs as SYSTEM)
#    nightshift-wsl.ps1   (WSL import / start / stop, runs as 'nightshift')
#  Windows PowerShell 5.1 compatible (no PS7-only syntax).
# =====================================================================

$script:NSRoot = 'C:\NightShift'

# ---- Config file: KEY=VALUE, '#' comments, optional quotes ----------
function Read-NSConfig {
    param([Parameter(Mandatory)][string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { throw "Config file not found: $Path" }
    $cfg = @{}
    foreach ($line in [IO.File]::ReadAllLines($Path)) {
        $l = $line.Trim().TrimStart([char]0xFEFF)
        if ($l -eq '' -or $l.StartsWith('#')) { continue }
        $i = $l.IndexOf('=')
        if ($i -lt 1) { continue }
        $k = $l.Substring(0, $i).Trim()
        $v = $l.Substring($i + 1).Trim().Trim('"').Trim("'")
        $cfg[$k] = $v
    }
    return $cfg
}

function Get-NSValue {
    param($Cfg, [string]$Key, $Default)
    if ($Cfg.ContainsKey($Key) -and $Cfg[$Key] -ne '') { return $Cfg[$Key] }
    return $Default
}

# ---- Logging: C:\NightShift\logs\<name>.log + console ---------------
function Write-NSLog {
    param([string]$Name, [string]$Message)
    $dir = Join-Path $script:NSRoot 'logs'
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    $line = '{0} [{1}] {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $env:USERNAME, $Message
    try { Add-Content -Path (Join-Path $dir "$Name.log") -Value $line -Encoding UTF8 } catch { }
    Write-Host $line
}

# ---- Node name: <prefix>-<computername>, lowercase, DNS-safe --------
function Get-NSNodeName {
    param($Cfg)
    $prefix = Get-NSValue $Cfg 'NODE_PREFIX' 'nightshift'
    $name = ("$prefix-$env:COMPUTERNAME").ToLower() -replace '[^a-z0-9-]', '-'
    return $name.Trim('-')
}

# ---- Time helpers ---------------------------------------------------
# Only HH:mm. TimeSpan.Parse reads '8' as eight days, and Task Scheduler reads '8.30' as 30 August.
function ConvertTo-NSTimeOfDay {
    param([string]$HHmm)
    $time = [TimeSpan]::Zero
    if (-not [TimeSpan]::TryParseExact($HHmm, 'h\:mm', [Globalization.CultureInfo]::InvariantCulture, [ref]$time)) {
        throw "'$HHmm' is not a time. Write it as HH:mm, for example 08:30."
    }
    return $time
}

# True if 'now' is inside [Start, End) - handles windows that cross midnight.
function Test-NSInWindow {
    param([TimeSpan]$Start, [TimeSpan]$End)
    $now = (Get-Date).TimeOfDay
    if ($Start -le $End) { return ($now -ge $Start -and $now -lt $End) }
    return ($now -ge $Start -or $now -lt $End)
}

# Next DateTime at which the clock shows $Time (today or tomorrow).
function Get-NSNextOccurrence {
    param([TimeSpan]$Time)
    $d = (Get-Date).Date.Add($Time)
    if ($d -le (Get-Date)) { $d = $d.AddDays(1) }
    return $d
}

# ---- WSL executable (MSI / Store install lives in Program Files\WSL) -
function Get-NSWslExe {
    $p = Join-Path $env:ProgramFiles 'WSL\wsl.exe'
    if (Test-Path $p) { return $p }
    return (Join-Path $env:SystemRoot 'System32\wsl.exe')
}

# ---- Write UTF-8 (no BOM) with Linux line endings -------------------
function Write-NSTextFileLF {
    param([string]$Path, [string]$Text)
    $lf = $Text -replace "`r`n", "`n"
    [IO.File]::WriteAllText($Path, $lf, (New-Object System.Text.UTF8Encoding($false)))
}

# ---- Native Windows APIs (power + display) --------------------------
function Initialize-NSNative {
    if ('NSNative' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class NSNative {
    // --- Keep the PC awake (blocks idle sleep, NOT explicit sleep) ---
    const uint ES_CONTINUOUS      = 0x80000000;
    const uint ES_SYSTEM_REQUIRED = 0x00000001;
    [DllImport("kernel32.dll")] static extern uint SetThreadExecutionState(uint esFlags);
    public static uint KeepAwake() { return SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED); }
    public static uint Release()   { return SetThreadExecutionState(ES_CONTINUOUS); }

    // --- Turn monitors off: SendMessage(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, 2) ---
    // SendMessageTimeout + SMTO_ABORTIFHUNG so a hung window can never block us.
    [DllImport("user32.dll", SetLastError = true)]
    static extern IntPtr SendMessageTimeout(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam,
                                            uint fuFlags, uint uTimeout, out IntPtr lpdwResult);
    public static void MonitorOff() {
        IntPtr result;
        SendMessageTimeout(new IntPtr(0xFFFF), 0x0112, new IntPtr(0xF170), new IntPtr(2), 0x0002, 2000, out result);
    }

    // --- Sleep (S3 / Modern Standby). hibernate=false because hibernation is disabled. ---
    [DllImport("powrprof.dll", SetLastError = true)]
    public static extern bool SetSuspendState(bool hibernate, bool forceCritical, bool disableWakeEvent);

    // --- Read SYSTEM_POWER_CAPABILITIES as raw bytes (byte 5 = S3, byte 20 = AoAc/Modern Standby) ---
    [DllImport("powrprof.dll")] static extern bool GetPwrCapabilities(IntPtr caps);
    public static byte[] PowerCapabilities() {
        IntPtr buf = Marshal.AllocHGlobal(512);
        try {
            for (int i = 0; i < 512; i++) Marshal.WriteByte(buf, i, 0);
            if (!GetPwrCapabilities(buf)) return null;
            byte[] b = new byte[64];
            Marshal.Copy(buf, b, 0, 64);
            return b;
        } finally { Marshal.FreeHGlobal(buf); }
    }

    // --- SetSuspendState needs SeShutdownPrivilege enabled in our token ---
    [StructLayout(LayoutKind.Sequential, Pack = 1)]
    struct TokPriv1Luid { public int Count; public long Luid; public int Attr; }
    [DllImport("advapi32.dll", SetLastError = true)] static extern bool OpenProcessToken(IntPtr h, int acc, ref IntPtr phtok);
    [DllImport("advapi32.dll", SetLastError = true)] static extern bool LookupPrivilegeValue(string host, string name, ref long pluid);
    [DllImport("advapi32.dll", SetLastError = true)] static extern bool AdjustTokenPrivileges(IntPtr htok, bool disall, ref TokPriv1Luid newst, int len, IntPtr prev, IntPtr relen);
    [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
    public static bool EnableShutdownPrivilege() {
        IntPtr htok = IntPtr.Zero;
        if (!OpenProcessToken(GetCurrentProcess(), 0x0028, ref htok)) return false; // ADJUST_PRIVILEGES | QUERY
        TokPriv1Luid tp; tp.Count = 1; tp.Luid = 0; tp.Attr = 2;                     // SE_PRIVILEGE_ENABLED
        if (!LookupPrivilegeValue(null, "SeShutdownPrivilege", ref tp.Luid)) return false;
        return AdjustTokenPrivileges(htok, false, ref tp, 0, IntPtr.Zero, IntPtr.Zero);
    }
}
'@
}
