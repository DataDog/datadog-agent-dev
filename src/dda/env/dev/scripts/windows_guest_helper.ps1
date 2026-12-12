# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
#
# Defines Install-DdaHelper, which compiles the browser helper in a Hyper-V guest and registers it as a
# browser for http/https links. The input object has `source` (C# code), `proxy_urls` (the proxy addresses to
# try in order, each including the token) and `hosts` (patterns of links to forward; empty forwards every link). Requires a guest administrator and the .NET Framework compiler, which Windows ships.
function Install-DdaHelper($a) {
    $dir = Join-Path $env:ProgramData 'dda'
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    # The helper runs as whichever user opens a link, so nobody but administrators may replace it, or the
    # configuration that says where links go. Ordinary users may only read and run it.
    & icacls.exe $dir /setowner '*S-1-5-32-544' /T /C | Out-Null
    & icacls.exe $dir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-32-545:(OI)(CI)RX' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Could not restrict access to $dir" }
    $exe = Join-Path $dir 'dda-open-url.exe'
    $source = Join-Path $dir 'dda-open-url.cs'
    # The guest's own browser, used for links that are not forwarded
    $fallback = ''
    foreach ($name in 'msedge.exe', 'iexplore.exe') {
        $key = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\$name"
        if (Test-Path $key) {
            $candidate = (Get-ItemProperty $key).'(default)'
            if ($candidate -and (Test-Path $candidate)) { $fallback = $candidate; break }
        }
    }
    $conf = @(@($a.proxy_urls) | ForEach-Object { "proxy=$_" }) + @("fallback=$fallback") + @(@($a.hosts) | Where-Object { $_ } | ForEach-Object { "host=$_" })
    [IO.File]::WriteAllText((Join-Path $dir 'helper.conf'), ($conf -join "`r`n") + "`r`n", (New-Object Text.UTF8Encoding($false)))
    [IO.File]::WriteAllText($source, $a.source, (New-Object Text.UTF8Encoding($false)))

    $csc = Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    if (-not (Test-Path $csc)) { $csc = Join-Path $env:SystemRoot 'Microsoft.NET\Framework\v4.0.30319\csc.exe' }
    if (-not (Test-Path $csc)) { throw 'The .NET Framework compiler (csc.exe) was not found in the guest' }
    $output = & $csc /nologo /target:winexe /optimize "/out:$exe" $source 2>&1
    if ($LASTEXITCODE -ne 0) { throw "Compiling the browser helper failed: $output" }

    $command = "`"$exe`" `"%1`""
    $progId = 'DDABrowserURL'
    $classKey = "HKLM:\SOFTWARE\Classes\$progId"
    New-Item -Path "$classKey\shell\open\command" -Force | Out-Null
    Set-ItemProperty -Path $classKey -Name '(default)' -Value 'DDA Browser'
    Set-ItemProperty -Path $classKey -Name 'URL Protocol' -Value ''
    Set-ItemProperty -Path "$classKey\shell\open\command" -Name '(default)' -Value $command

    # Gives the executable its own identity in the "Choose an app" list
    $appClass = 'HKLM:\SOFTWARE\Classes\Applications\dda-open-url.exe'
    New-Item -Path "$appClass\shell\open\command" -Force | Out-Null
    Set-ItemProperty -Path $appClass -Name 'FriendlyAppName' -Value 'DDA Browser'
    Set-ItemProperty -Path "$appClass\shell\open\command" -Name '(default)' -Value $command

    $appKey = 'HKLM:\SOFTWARE\Clients\StartMenuInternet\DDA Browser'
    New-Item -Path "$appKey\Capabilities\URLAssociations" -Force | Out-Null
    New-Item -Path "$appKey\shell\open\command" -Force | Out-Null
    Set-ItemProperty -Path $appKey -Name '(default)' -Value 'DDA Browser'
    Set-ItemProperty -Path "$appKey\Capabilities" -Name 'ApplicationName' -Value 'DDA Browser'
    Set-ItemProperty -Path "$appKey\Capabilities" -Name 'ApplicationDescription' -Value 'Opens links in the default browser of the host'
    foreach ($scheme in 'http', 'https') {
        Set-ItemProperty -Path "$appKey\Capabilities\URLAssociations" -Name $scheme -Value $progId
    }
    Set-ItemProperty -Path "$appKey\shell\open\command" -Name '(default)' -Value $command
    New-Item -Path 'HKLM:\SOFTWARE\RegisteredApplications' -Force | Out-Null
    Set-ItemProperty -Path 'HKLM:\SOFTWARE\RegisteredApplications' -Name 'DDA Browser' `
        -Value 'SOFTWARE\Clients\StartMenuInternet\DDA Browser\Capabilities'

    # Tools that honor $BROWSER (Python's webbrowser, for example)
    [Environment]::SetEnvironmentVariable('BROWSER', "$exe %s", 'Machine')

    # Default associations for profiles created from now on
    $defaults = $false
    try {
        $xml = Join-Path $dir 'default-associations.xml'
        $items = ('http', 'https', '.htm', '.html') | ForEach-Object {
            "  <Association Identifier=`"$_`" ProgId=`"$progId`" ApplicationName=`"DDA Browser`" />"
        }
        Set-Content -Path $xml -Encoding UTF8 -Value (@('<?xml version="1.0" encoding="UTF-8"?>', '<DefaultAssociations>') + $items + '</DefaultAssociations>')
        dism.exe /Online /Import-DefaultAppAssociations:$xml | Out-Null
        $defaults = ($LASTEXITCODE -eq 0)
    } catch {
        $defaults = $false
    }

    $choice = @{}
    foreach ($scheme in 'http', 'https') {
        $k = "HKCU:\SOFTWARE\Microsoft\Windows\Shell\Associations\UrlAssociations\$scheme\UserChoice"
        $choice[$scheme] = if (Test-Path $k) { (Get-ItemProperty $k).ProgId } else { $null }
    }
    return [ordered]@{ default_associations = $defaults; user_choice = $choice; fallback_browser = $fallback }
}
