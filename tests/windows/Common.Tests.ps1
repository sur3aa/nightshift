# The clock, the config file and the names, checked without touching the PC.
BeforeAll { . "$PSScriptRoot/../../node/nightshift-common.ps1" }

Describe 'Times in the config' {
    It 'reads <Text>' -TestCases @(
        @{ Text = '21:45'; Minutes = 1305 }, @{ Text = '08:30'; Minutes = 510 }
        @{ Text = '8:30'; Minutes = 510 }, @{ Text = '00:00'; Minutes = 0 }
    ) { (ConvertTo-NSTimeOfDay $Text).TotalMinutes | Should -Be $Minutes }

    It 'refuses <Text>' -TestCases @('8', '0830', '8.30', '24:00', '21:60', '-08:30', '9pm', '21:45 # late', '' | ForEach-Object { @{ Text = $_ } }) {
        { ConvertTo-NSTimeOfDay $Text } | Should -Throw '*is not a time*HH:mm*'
    }
}

Describe 'Is it night?' {
    It 'at <Now>, for a night of <Start> to <End>: <Night>' -TestCases @(
        @{ Now = '21:44'; Start = '21:45'; End = '08:30'; Night = $false }
        @{ Now = '21:45'; Start = '21:45'; End = '08:30'; Night = $true }
        @{ Now = '23:59'; Start = '21:45'; End = '08:30'; Night = $true }
        @{ Now = '00:00'; Start = '21:45'; End = '08:30'; Night = $true }
        @{ Now = '08:29'; Start = '21:45'; End = '08:30'; Night = $true }
        @{ Now = '08:30'; Start = '21:45'; End = '08:30'; Night = $false }
        @{ Now = '12:00'; Start = '21:45'; End = '08:30'; Night = $false }
        @{ Now = '00:59'; Start = '01:00'; End = '05:00'; Night = $false }
        @{ Now = '01:00'; Start = '01:00'; End = '05:00'; Night = $true }
        @{ Now = '05:00'; Start = '01:00'; End = '05:00'; Night = $false }
    ) {
        $clock = [datetime]"2027-01-15 $Now"
        Mock Get-Date { $clock }
        Test-NSInWindow $Start $End | Should -Be $Night
    }
}

Describe 'The next time the clock shows 08:30' {
    It 'from <Now> it is <Next>' -TestCases @(
        @{ Now = '2027-01-15 08:29'; Next = '2027-01-15 08:30' }
        @{ Now = '2027-01-15 08:30'; Next = '2027-01-16 08:30' }
        @{ Now = '2027-12-31 22:00'; Next = '2028-01-01 08:30' }
    ) {
        $clock = [datetime]$Now
        Mock Get-Date { $clock }
        Get-NSNextOccurrence '08:30' | Should -Be ([datetime]$Next)
    }
}

Describe 'The config file' {
    BeforeAll {
        $file = Join-Path $TestDrive 'nightshift.conf'
        "# a comment=ignored", '', '  WAKE_TIME = 22:00  ', 'TOKEN=abc=def==', "NAME='Lab A'", 'EMPTY=', 'no equals sign', '=no key' |
            Set-Content $file -Encoding UTF8
        $cfg = Read-NSConfig $file
    }
    It 'reads only the settings' { $cfg.Keys | Sort-Object | Should -Be 'EMPTY', 'NAME', 'TOKEN', 'WAKE_TIME' }
    It 'drops spaces around a value' { $cfg['WAKE_TIME'] | Should -Be '22:00' }
    It 'keeps an equals sign inside a value' { $cfg['TOKEN'] | Should -Be 'abc=def==' }
    It 'drops quotes around a value' { $cfg['NAME'] | Should -Be 'Lab A' }
    It 'uses the default for an empty or missing setting' {
        Get-NSValue $cfg 'EMPTY' 'x' | Should -Be 'x'
        Get-NSValue $cfg 'MISSING' 'x' | Should -Be 'x'
        Get-NSValue $cfg 'WAKE_TIME' 'x' | Should -Be '22:00'
    }
    It 'says which file is missing' { { Read-NSConfig "$TestDrive/gone.conf" } | Should -Throw '*gone.conf*' }
}

Describe 'Names and files' {
    BeforeAll { $pc = $env:COMPUTERNAME }
    AfterAll { $env:COMPUTERNAME = $pc }
    It 'makes a name that works on a network' {
        $env:COMPUTERNAME = 'LAB_PC 01'
        Get-NSNodeName @{} | Should -BeExactly 'nightshift-lab-pc-01'
        Get-NSNodeName @{ NODE_PREFIX = '-Room.5' } | Should -BeExactly 'room-5-lab-pc-01'
    }
    It 'writes files Linux can read: no BOM, no carriage returns' {
        Write-NSTextFileLF "$TestDrive/a.sh" "one`r`ntwo`n"
        [IO.File]::ReadAllBytes("$TestDrive/a.sh") | Should -Be ([Text.Encoding]::ASCII.GetBytes("one`ntwo`n"))
    }
}
