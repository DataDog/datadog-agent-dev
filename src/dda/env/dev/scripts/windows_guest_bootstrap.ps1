# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
#
# Runs inside a Hyper-V guest through PowerShell Direct, as a guest administrator. Input is one JSON
# string with: public_key, source (C# helper code), proxy_urls, hosts, msi, network (mac, address, prefix) (guest path of the OpenSSH installer or null).
# Prints one JSON document describing the result.
param($json)
# @@HELPER_FUNCTION@@
# @@NETWORK_FUNCTION@@
$ErrorActionPreference = 'Stop'
$a = $json | ConvertFrom-Json
$result = [ordered]@{ installed_ssh = $false }

# 0. Fixed address on the adapter attached to the dda switch
if ($a.network) { $result.network = Set-DdaGuestAddress $a.network }

# 1. OpenSSH server
$svc = Get-Service sshd -ErrorAction SilentlyContinue
if (-not $svc) {
    if (-not $a.msi) { throw 'sshd is not installed and no installer was provided' }
    $p = Start-Process msiexec.exe -ArgumentList '/i', "`"$($a.msi)`"", '/qn', '/norestart' -Wait -PassThru
    if ($p.ExitCode -notin 0, 3010) { throw "The OpenSSH installer failed with exit code $($p.ExitCode)" }
    $svc = Get-Service sshd
    $result.installed_ssh = $true
}
Set-Service sshd -StartupType Automatic
if ($svc.Status -ne 'Running') { Start-Service sshd }
if (-not (Get-NetFirewallRule -Name 'dda-sshd' -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -Name 'dda-sshd' -DisplayName 'OpenSSH server (dda)' -Direction Inbound `
        -Protocol TCP -LocalPort 22 -Action Allow | Out-Null
}

# 2. Authorize the key
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    $keys = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
} else {
    $keys = Join-Path $HOME '.ssh\authorized_keys'
}
New-Item -ItemType Directory -Force -Path (Split-Path $keys) | Out-Null
$text = if (Test-Path $keys) { [IO.File]::ReadAllText($keys) } else { '' }
if (-not $text.Contains($a.public_key)) {
    if ($text -and -not $text.EndsWith("`n")) { $text += "`r`n" }
    $text += $a.public_key + "`r`n"
    [IO.File]::WriteAllText($keys, $text, (New-Object Text.ASCIIEncoding))
}
if ($isAdmin) {
    icacls.exe $keys /inheritance:r /grant 'Administrators:F' /grant 'SYSTEM:F' | Out-Null
}

# 3. Browser helper
$helper = Install-DdaHelper $a

# 4. Report
$result.user_choice = $helper.user_choice
$result.default_associations = $helper.default_associations
$result.user = $env:USERNAME
$result.computer_name = $env:COMPUTERNAME
$result.is_admin = $isAdmin
$result.host_keys = @(Get-ChildItem (Join-Path $env:ProgramData 'ssh') -Filter 'ssh_host_*_key.pub' |
        ForEach-Object { (Get-Content $_.FullName -Raw).Trim() })
$result.ssh_version = (Get-Item (Join-Path $env:SystemRoot 'System32\OpenSSH\sshd.exe') -ErrorAction SilentlyContinue).VersionInfo.ProductVersion
ConvertTo-Json -InputObject $result -Compress -Depth 4
