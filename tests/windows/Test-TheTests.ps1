<#
    Breaks a copy of nightshift-common.ps1 in one place at a time. Common.Tests.ps1 must fail every time.
    Needs Pester 5.
#>
$ErrorActionPreference = 'Stop'
$breaks = @(
    , @('Any kind of time is accepted', "if (-not [TimeSpan]::TryParseExact(`$HHmm, 'h\:mm', [Globalization.CultureInfo]::InvariantCulture, [ref]`$time)) {", 'if (-not [TimeSpan]::TryParse($HHmm, [ref]$time)) {')
    , @('A night may not cross midnight', 'if ($Start -le $End) {', 'if ($true) {')
    , @('Every night crosses midnight', 'if ($Start -le $End) {', 'if ($false) {')
    , @('A night starts a minute late', 'return ($now -ge $Start -or $now -lt $End)', 'return ($now -gt $Start -or $now -lt $End)')
    , @('A night ends a minute late', 'return ($now -ge $Start -or $now -lt $End)', 'return ($now -ge $Start -or $now -le $End)')
    , @('A short night starts a minute late', 'return ($now -ge $Start -and $now -lt $End)', 'return ($now -gt $Start -and $now -lt $End)')
    , @('A short night ends a minute late', 'return ($now -ge $Start -and $now -lt $End)', 'return ($now -ge $Start -and $now -le $End)')
    , @('The next morning is always today', '$d = $d.AddDays(1)', '$d = $d')
    , @('At 08:30 the next 08:30 is now', 'if ($d -le (Get-Date))', 'if ($d -lt (Get-Date))')
    , @('Comments count as settings', "-or `$l.StartsWith('#')", '')
    , @('A line without a key counts', 'if ($i -lt 1)', 'if ($i -lt 0)')
    , @('A value stops at its last equals sign', "`$l.IndexOf('=')", "`$l.LastIndexOf('=')")
    , @('Quotes stay in the value', ".Trim('`"').Trim(`"'`")", '')
    , @('An empty setting beats the default', "-and `$Cfg[`$Key] -ne ''", '')
    , @('A missing config goes unnoticed', 'throw "Config file not found: $Path"', 'return @{}')
    , @('The PC name keeps its capitals', '.ToLower()', '')
    , @('Odd characters stay in the name', "-replace '[^a-z0-9-]', '-'", '')
    , @('A name may start with a dash', "return `$name.Trim('-')", 'return $name')
    , @('Linux gets carriage returns', '$Text -replace "`r`n", "`n"', '$Text')
    , @('Linux gets a BOM', 'UTF8Encoding($false)', 'UTF8Encoding($true)')
)

$root = Split-Path (Split-Path $PSScriptRoot)
$copy = Join-Path ([IO.Path]::GetTempPath()) "nightshift-$([guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory "$copy/node", "$copy/tests/windows" | Out-Null
Copy-Item "$root/node/nightshift-common.ps1" "$copy/node"
Copy-Item "$PSScriptRoot/Common.Tests.ps1" "$copy/tests/windows"
$file = "$copy/node/nightshift-common.ps1"
$good = [IO.File]::ReadAllText($file)

function Get-Failed {
    $run = Invoke-Pester "$copy/tests/windows/Common.Tests.ps1" -PassThru -Output None
    if ($run.TotalCount -lt 1) { throw 'No tests ran, so this proves nothing' }
    $run.FailedCount + $run.FailedContainersCount
}

$missed = 0
try {
    if (Get-Failed) { throw 'The tests must pass before anything is broken' }
    foreach ($b in $breaks) {
        if (($good.Length - $good.Replace($b[1], '').Length) -ne $b[1].Length) { throw "Update this list: '$($b[0])' no longer matches one place in the script" }
        [IO.File]::WriteAllText($file, $good.Replace($b[1], $b[2]))
        $failed = Get-Failed
        if (-not $failed) { $missed++ }
        '{0,-8} {1}' -f $(if ($failed) { 'noticed' } else { 'MISSED' }), $b[0]
    }
}
finally { Remove-Item $copy -Recurse -Force }
"$($breaks.Count - $missed) of $($breaks.Count) noticed"
# Pester leaves the last broken run behind as the exit code, so say which one counts.
exit [int][bool]$missed
