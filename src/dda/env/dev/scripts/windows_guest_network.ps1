# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
#
# Defines Set-DdaGuestAddress, which gives a Hyper-V guest a fixed IPv4 address on the adapter that is
# attached to a particular virtual switch. The adapter is found by its MAC address. The input object has
# `mac`, `address` and `prefix`. An adapter that already has a manually configured address keeps it, so a
# network that was set up by hand is recorded rather than changed. Requires a guest administrator.
function Set-DdaGuestAddress($n) {
    $wanted = ($n.mac -replace '[^0-9A-Fa-f]', '').ToUpper()
    $nic = $null
    # A hot-added adapter can take a few seconds to show up in the guest
    for ($i = 0; $i -lt 60 -and -not $nic; $i++) {
        $nic = Get-NetAdapter -ErrorAction SilentlyContinue |
            Where-Object { ($_.MacAddress -replace '[^0-9A-Fa-f]', '').ToUpper() -eq $wanted } | Select-Object -First 1
        if (-not $nic) { Start-Sleep -Milliseconds 500 }
    }
    if (-not $nic) { throw "The guest has no network adapter with MAC address $($n.mac)" }
    if ($nic.Status -ne 'Up') { Enable-NetAdapter -Name $nic.Name -Confirm:$false -ErrorAction SilentlyContinue }

    $manual = @(Get-NetIPAddress -InterfaceIndex $nic.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.PrefixOrigin -eq 'Manual' })
    if ($manual.Count -gt 0) {
        return [ordered]@{ address = $manual[0].IPAddress; prefix = [int]$manual[0].PrefixLength; changed = $false; adapter = $nic.Name }
    }

    Set-NetIPInterface -InterfaceIndex $nic.ifIndex -AddressFamily IPv4 -Dhcp Disabled
    Get-NetIPAddress -InterfaceIndex $nic.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue
    New-NetIPAddress -InterfaceIndex $nic.ifIndex -IPAddress $n.address -PrefixLength ([int]$n.prefix) | Out-Null
    return [ordered]@{ address = $n.address; prefix = [int]$n.prefix; changed = $true; adapter = $nic.Name }
}
