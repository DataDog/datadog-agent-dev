# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
"""Host-side helpers for working with Hyper-V virtual machines. Windows only, and most cmdlets need elevation."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from functools import cache
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class HyperVError(RuntimeError):
    pass


# The well-known ID of the Hyper-V "Default Switch", whose subnet is NAT-ed and changes between host boots
DEFAULT_SWITCH_ID = "c08cb7b8-9b3c-408e-8e30-5e16a3aeb444"


class Adapter(NamedTuple):
    """A virtual network adapter of a VM."""

    switch: str
    mac: str
    volatile: bool
    ip_addresses: tuple[str, ...]


# Written to the notes of every switch that dda creates. It is the only thing that lets dda delete a switch, so a
# switch that someone else set up can never be removed, and the switch belongs to dda rather than to one environment.
MANAGED_SWITCH_NOTE = "Managed by dda. Removed automatically when no virtual machine uses it."


class Switch(NamedTuple):
    name: str
    type: str
    # The host's own address on the switch, when it has one
    host_address: str | None
    prefix: int | None
    # Whether dda created the switch
    managed: bool = False


class VM(NamedTuple):
    name: str
    state: str
    # Ordered with the addresses that are least likely to change first
    ip_addresses: tuple[str, ...]
    # The addresses that live on the Default Switch and may change when the host reboots
    volatile_addresses: tuple[str, ...] = ()
    # The names of the virtual switches the VM is attached to
    switches: tuple[str, ...] = ()
    adapters: tuple[Adapter, ...] = ()


class GuestCredential(NamedTuple):
    user: str
    password: str


def is_admin() -> bool:
    # Checking the platform, rather than ignoring the type error, keeps the type checker happy on every platform
    if sys.platform != "win32":
        return False

    import ctypes

    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


@cache
def powershell_executable() -> str:
    """
    PowerShell 7 when it is installed, which starts about twice as fast as Windows PowerShell and loads the Hyper-V
    module natively, and otherwise the Windows PowerShell that ships with Windows.
    """
    return shutil.which("pwsh") or shutil.which("powershell.exe") or "powershell.exe"


# PowerShell 7 colors its errors and words them tersely, so ask for the same plain text that Windows PowerShell gives
_PREAMBLE = """$ProgressPreference = 'SilentlyContinue'
# PowerShell writes redirected output in the OEM code page unless it is told otherwise
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }
if ($PSVersionTable.PSVersion.Major -ge 7) { $ErrorView = 'NormalView'; $PSStyle.OutputRendering = 'PlainText' }

# Finds a VM by name, matching the name literally. A missing VM yields nothing, which is told apart from every other
# error, such as not being allowed to manage VMs, by the id that Hyper-V gives an unknown name. The id does not depend
# on the language of Windows, unlike the message.
function Get-DdaVm([string]$Name) {
    try { Get-VM -Name ([WildcardPattern]::Escape($Name)) -ErrorAction Stop }
    catch { if ($_.FullyQualifiedErrorId -like 'InvalidParameter,*') { return }; throw }
}
"""


def _clean_error(text: str) -> str:
    """Turn PowerShell's CLIXML error stream into plain text."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text).strip()
    if text.startswith("#< CLIXML"):
        parts = re.findall(r'<S S="Error">(.*?)</S>', text, flags=re.DOTALL)
        text = "".join(re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m.group(1), 16)), p) for p in parts)
    return text.strip()


# What PowerShell and Hyper-V say when the current user may not manage virtual machines
_HYPERV_PERMISSION_WORDING = (
    "do not have the required permission",
    "authorization policy",
)

# A plain "access is denied" says nothing about what was denied, so it only counts when a Hyper-V cmdlet reports it
_GENERIC_DENIAL_MARKERS = (
    "access is denied",
    "unauthorizedaccess",
    "0x80070005",
)

# The commands of the Hyper-V module that dda runs, such as Get-VM, New-VMSwitch and Add-VMNetworkAdapter
_HYPERV_COMMAND = re.compile(
    r"(?:Get|New|Set|Add|Remove|Start|Stop|Resume|Suspend|Connect|Enable|Disable)-VM\w*", re.IGNORECASE
)

# What PowerShell says when the Hyper-V module is not installed
_MISSING_MODULE_MARKERS = (
    "'get-vm' is not recognized",
    "the term 'get-vm'",
    "'get-vmswitch' is not recognized",
    "no valid module file was found",
)


def explain_error(message: str) -> str:
    """
    Replace the errors that users commonly hit with what they should do about them, keeping PowerShell's own
    message for reference. Other messages are returned as they are, without the location in the script.
    """
    lowered = message.lower()
    # PowerShell wraps its message and then appends the location in the script, which is only noise here
    summary_lines: list[str] = []
    for line in message.splitlines():
        stripped = line.strip()
        if stripped.startswith(("At line:", "+ ", "CategoryInfo", "FullyQualifiedErrorId")):
            break
        if stripped:
            summary_lines.append(stripped)
    summary = " ".join(summary_lines) or message.strip()
    # PowerShell starts its message with the command that failed, such as `Get-VM : ...`
    failing_command = summary.split(":", 1)[0].strip()
    from_hyperv = bool(_HYPERV_COMMAND.fullmatch(failing_command)) or "hyper-v" in lowered
    if any(marker in lowered for marker in _HYPERV_PERMISSION_WORDING) or (
        from_hyperv and any(marker in lowered for marker in _GENERIC_DENIAL_MARKERS)
    ):
        return (
            "Hyper-V denied access. Run this command in an administrator terminal, or add your user to the "
            "'Hyper-V Administrators' group and then sign out and back in so that the change takes effect. "
            f"PowerShell said: {summary}"
        )

    if any(marker in lowered for marker in _MISSING_MODULE_MARKERS):
        return (
            "The Hyper-V PowerShell module is not available. Turn on the 'Hyper-V Module for Windows PowerShell' "
            "feature in 'Turn Windows features on or off', restart, and try again. "
            f"PowerShell said: {summary}"
        )

    return summary


def _loads(output: str, doing: str) -> Any:
    """Parse the JSON that a script printed, reporting anything else as an error."""
    try:
        return json.loads(output)
    except ValueError as e:
        message = f"Hyper-V returned something unexpected while {doing}: {output.strip()[:200]!r}"
        raise HyperVError(message) from e


def run_powershell(script: str, *, env: Mapping[str, str] | None = None, timeout: float = 600) -> str:
    """
    Run a PowerShell script on the host and return its standard output.

    The script is passed with `-EncodedCommand` so no quoting is required. Secrets and other inputs
    must be passed through `env` rather than interpolated into the script.
    """
    script = _PREAMBLE + script
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    # A PowerShell 7 parent sets a module path that Windows PowerShell 5.1 cannot load core modules from
    environment = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    environment.update(env or {})
    try:
        process = subprocess.run(
            [
                powershell_executable(),
                "-NoProfile",
                "-NonInteractive",
                "-OutputFormat",
                "Text",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            # Never fail on a byte that is not UTF-8, which is what a localized error message may contain
            errors="replace",
            timeout=timeout,
            env=environment,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        message = f"PowerShell did not finish within {timeout:g} seconds"
        raise HyperVError(message) from e
    except OSError as e:
        message = f"Could not run PowerShell: {e}"
        raise HyperVError(message) from e

    if process.returncode:
        message = _clean_error(process.stderr or process.stdout)
        raise HyperVError(explain_error(message) if message else f"PowerShell exited with code {process.returncode}")

    return process.stdout


def list_vms(name: str | None = None) -> list[VM]:
    """
    The virtual machines on the host, or only the one called `name`. Listing every VM is slow because Hyper-V takes
    a while to enumerate them, so ask for a single one whenever the name is known.
    """
    script = f"""
$ErrorActionPreference = 'Stop'
$wanted = $env:DDA_VM
$vmList = if ($wanted) {{ @(Get-DdaVm $wanted) }} else {{ @(Get-VM) }}
$adapters = if ($vmList.Count) {{ @(Get-VMNetworkAdapter -VM $vmList) }} else {{ @() }}
$byVm = @{{}}
foreach ($adapter in $adapters) {{
    if (-not $byVm.ContainsKey($adapter.VMName)) {{ $byVm[$adapter.VMName] = @() }}
    $byVm[$adapter.VMName] += $adapter
}}
$vms = @($vmList | ForEach-Object {{
    $mine = @($byVm[$_.Name] | ForEach-Object {{
        [pscustomobject]@{{
            switch = [string]$_.SwitchName
            mac = [string]$_.MacAddress
            volatile = ([string]$_.SwitchId -eq '{DEFAULT_SWITCH_ID}')
            ips = @($_.IPAddresses | Where-Object {{ $_ -match '^\\d+\\.\\d+\\.\\d+\\.\\d+$' }})
        }}
    }})
    [pscustomobject]@{{ name = $_.Name; state = [string]$_.State; adapters = $mine }}
}})
ConvertTo-Json -InputObject $vms -Compress -Depth 5
"""
    return parse_vms(run_powershell(script, env={"DDA_VM": name} if name else None))


def vm_state(name: str) -> str | None:
    """The power state of one VM such as `Running` or `Off`, or None when there is no such VM."""
    output = run_powershell(
        "$vm = Get-DdaVm $env:DDA_VM | Select-Object -First 1\nif ($vm) { [string]$vm.State }",
        env={"DDA_VM": name},
    ).strip()
    return output or None


def parse_vms(output: str) -> list[VM]:
    output = output.strip()
    if not output:
        return []

    data = _loads(output, "listing virtual machines")
    if isinstance(data, dict):
        data = [data]

    vms = []
    for item in data:
        adapters = item.get("adapters")
        if adapters is None:
            # Older shape without switch details
            vms.append(VM(item["name"], item["state"], tuple(item.get("ips") or ())))
            continue

        if isinstance(adapters, dict):
            adapters = [adapters]
        stable: list[str] = []
        volatile: list[str] = []
        switches: list[str] = []
        parsed: list[Adapter] = []
        for adapter in adapters:
            ips = adapter.get("ips") or []
            if isinstance(ips, str):
                ips = [ips]
            (volatile if adapter.get("volatile") else stable).extend(ips)
            if adapter.get("switch"):
                switches.append(adapter["switch"])
            parsed.append(
                Adapter(
                    adapter.get("switch") or "",
                    adapter.get("mac") or "",
                    bool(adapter.get("volatile")),
                    tuple(ips),
                )
            )
        vms.append(
            VM(
                item["name"],
                item["state"],
                (*stable, *volatile),
                tuple(volatile),
                tuple(dict.fromkeys(switches)),
                tuple(parsed),
            )
        )

    return vms


def get_switch(name: str) -> Switch | None:
    output = run_powershell(
        """
$ErrorActionPreference = 'Stop'
# Compare names instead of using them as a pattern, and do not hide errors such as not being allowed
$switch = Get-VMSwitch | Where-Object { $_.Name -eq $env:DDA_SWITCH } | Select-Object -First 1
if (-not $switch) { 'null'; return }
$ip = Get-NetIPAddress -InterfaceAlias "vEthernet ($($switch.Name))" -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -notlike '169.254.*' } | Select-Object -First 1
ConvertTo-Json -Compress -InputObject @{
    name = $switch.Name; type = [string]$switch.SwitchType; host_address = $ip.IPAddress; prefix = $ip.PrefixLength
    notes = [string]$switch.Notes
}
""",
        env={"DDA_SWITCH": name},
    ).strip()
    data = _loads(output, "looking up a virtual switch") if output else None
    if not data:
        return None

    return Switch(
        data["name"],
        data["type"],
        data.get("host_address") or None,
        data.get("prefix") or None,
        data.get("notes") == MANAGED_SWITCH_NOTE,
    )


def used_ipv4_networks() -> list[str]:
    """The IPv4 networks the host already has addresses or routes on, as CIDR strings."""
    output = run_powershell(
        """
$ErrorActionPreference = 'Stop'
$networks = @()
$networks += Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength)" }
$networks += Get-NetRoute -AddressFamily IPv4 -ErrorAction SilentlyContinue | ForEach-Object { $_.DestinationPrefix }
ConvertTo-Json -Compress -InputObject @($networks | Sort-Object -Unique)
"""
    ).strip()
    data = _loads(output, "listing the host networks") if output else []
    return [data] if isinstance(data, str) else list(data)


def choose_subnet(used: Sequence[str]) -> tuple[str, str, int]:
    """
    Pick a /24 for a new switch that does not overlap anything the host already uses.

    Returns the host address, the guest address, and the prefix length.
    """
    import ipaddress

    taken = []
    for entry in used:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        # A default route would overlap everything, and single-host routes cannot collide with a /24
        if 8 <= network.prefixlen < 32:  # noqa: PLR2004
            taken.append(network)

    candidates = [
        *(ipaddress.ip_network(f"10.213.{n}.0/24") for n in range(1, 255)),
        *(ipaddress.ip_network(f"172.29.{n}.0/24") for n in range(1, 255)),
        *(ipaddress.ip_network(f"192.168.{n}.0/24") for n in range(200, 255)),
    ]
    for candidate in candidates:
        if not any(candidate.overlaps(t) for t in taken):
            hosts = candidate.hosts()
            return str(next(hosts)), str(next(hosts)), candidate.prefixlen

    message = "Could not find a free private subnet for a new virtual switch"
    raise HyperVError(message)


def create_internal_switch(name: str, host_address: str, prefix: int) -> None:
    run_powershell(
        """
$ErrorActionPreference = 'Stop'
New-VMSwitch -Name $env:DDA_SWITCH -SwitchType Internal -Notes $env:DDA_NOTE | Out-Null
$alias = "vEthernet ($env:DDA_SWITCH)"
for ($i = 0; $i -lt 60 -and -not (Get-NetAdapter -Name $alias -ErrorAction SilentlyContinue); $i++) { Start-Sleep -Milliseconds 500 }
New-NetIPAddress -InterfaceAlias $alias -IPAddress $env:DDA_ADDRESS -PrefixLength $env:DDA_PREFIX | Out-Null
""",
        env={
            "DDA_SWITCH": name,
            "DDA_ADDRESS": host_address,
            "DDA_PREFIX": str(prefix),
            "DDA_NOTE": MANAGED_SWITCH_NOTE,
        },
    )


# The adapter that dda adds to a VM is named so it can be recognized, and removed, later
ADAPTER_NAME = "dda"


def ensure_vm_adapter(vm: str, switch: str) -> tuple[str, bool]:
    """Make sure the VM has an adapter on `switch`. Returns its MAC address and whether it was added."""
    output = run_powershell(
        """
$ErrorActionPreference = 'Stop'
$vm = Get-DdaVm $env:DDA_VM | Select-Object -First 1
if (-not $vm) { throw "Hyper-V virtual machine not found: $($env:DDA_VM)" }
$adapter = Get-VMNetworkAdapter -VM $vm | Where-Object { $_.SwitchName -eq $env:DDA_SWITCH } | Select-Object -First 1
$added = $false
if (-not $adapter) {
    if ($vm.Generation -eq 1 -and $vm.State -ne 'Off') {
        throw "$($vm.Name) is a generation 1 virtual machine, and Hyper-V can only add a network adapter to one while it is turned off. Turn it off and start the environment again."
    }
    $adapter = Add-VMNetworkAdapter -VM $vm -SwitchName $env:DDA_SWITCH -Name $env:DDA_ADAPTER -PassThru
    $added = $true
}
# A dynamic MAC address is assigned once the adapter is attached to a running VM, so it is empty for a VM that is off
for ($i = 0; $i -lt 40 -and $vm.State -ne 'Off' -and ($adapter.MacAddress -match '^0+$' -or -not $adapter.MacAddress); $i++) {
    Start-Sleep -Milliseconds 500
    $adapter = Get-VMNetworkAdapter -VM $vm | Where-Object { $_.SwitchName -eq $env:DDA_SWITCH } | Select-Object -First 1
}
$mac = [string]$adapter.MacAddress
if ($mac -match '^0+$') { $mac = '' }
ConvertTo-Json -Compress -InputObject @{ mac = $mac; added = $added }
""",
        env={"DDA_VM": vm, "DDA_SWITCH": switch, "DDA_ADAPTER": ADAPTER_NAME},
    )
    data = _loads(output.strip().splitlines()[-1], "adding a network adapter")
    return str(data["mac"]), bool(data["added"])


def remove_vm_adapter(vm: str, switch: str) -> None:
    run_powershell(
        """
$ErrorActionPreference = 'Stop'
$vm = Get-DdaVm $env:DDA_VM | Select-Object -First 1
if ($vm) {
    Get-VMNetworkAdapter -VM $vm | Where-Object { $_.SwitchName -eq $env:DDA_SWITCH -and $_.Name -eq $env:DDA_ADAPTER } |
        Remove-VMNetworkAdapter
}
""",
        env={"DDA_VM": vm, "DDA_SWITCH": switch, "DDA_ADAPTER": ADAPTER_NAME},
    )


def remove_switch_if_unused(name: str) -> bool:
    """
    Delete a switch that dda created, and with it the host address on it, once no VM is attached.

    A switch without the dda marker is never deleted. Returns whether it was removed.
    """
    output = run_powershell(
        """
$ErrorActionPreference = 'Stop'
$switch = Get-VMSwitch | Where-Object { $_.Name -eq $env:DDA_SWITCH } | Select-Object -First 1
if (-not $switch) { 'missing'; return }
# Never delete a switch that dda did not create
if ($switch.Notes -ne $env:DDA_NOTE) { 'not-managed'; return }
# Only VM adapters count: the host's own vEthernet adapter on the switch is removed together with it
if (Get-VM | Get-VMNetworkAdapter | Where-Object { $_.SwitchName -eq $env:DDA_SWITCH }) { 'in-use'; return }
$switch | Remove-VMSwitch -Force
'removed'
""",
        env={"DDA_SWITCH": name, "DDA_NOTE": MANAGED_SWITCH_NOTE},
    )
    return output.strip().endswith("removed")


def find_vm(name: str) -> VM:
    for vm in list_vms(name):
        if vm.name.lower() == name.lower():
            return vm

    message = f"Hyper-V virtual machine not found: {name}"
    raise HyperVError(message)


def power_on_vm(name: str) -> None:
    """
    Start a VM that is off or saved, or resume one that is paused. A VM that is already starting or that is still
    shutting down is left alone, because Hyper-V refuses to start it and there is nothing to do but wait.
    """
    run_powershell(
        """
$ErrorActionPreference = 'Stop'
$vm = Get-VM -Name ([WildcardPattern]::Escape($env:DDA_VM))
switch ([string]$vm.State) {
    'Paused' { Resume-VM -VM $vm }
    'Off' { Start-VM -VM $vm }
    'Saved' { Start-VM -VM $vm }
}
""",
        env={"DDA_VM": name},
    )


def wait_for_vm_address(name: str, timeout: float = 180) -> VM:
    """Wait for a running VM to report an IP address, which means the guest has booted. Returns the latest state."""
    import time

    deadline = time.monotonic() + timeout
    while True:
        vm = find_vm(name)
        if (vm.state == "Running" and vm.ip_addresses) or time.monotonic() >= deadline:
            return vm
        time.sleep(2)


def can_connect(address: str, port: int, timeout: float = 3) -> bool:
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_port(addresses: Sequence[str], port: int = 22, timeout: float = 120) -> str | None:
    """Wait until one of the addresses accepts connections on `port` and return it, or None if none did in time."""
    import time

    deadline = time.monotonic() + timeout
    while True:
        address = find_reachable_address(addresses, port)
        if address is not None or time.monotonic() >= deadline:
            return address
        time.sleep(2)


def find_reachable_address(addresses: Sequence[str], port: int = 22) -> str | None:
    """Return the first guest address that accepts TCP connections on `port`."""
    for address in addresses:
        if can_connect(address, port):
            return address

    return None


def host_address_toward(guest_address: str) -> str:
    """Return the host's own address on the network used to reach `guest_address`."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((guest_address, 9))
        return str(sock.getsockname()[0])


_GUEST_WRAPPER = """
$ErrorActionPreference = 'Stop'
$password = ConvertTo-SecureString $env:DDA_GUEST_PASSWORD -AsPlainText -Force
$credential = New-Object System.Management.Automation.PSCredential($env:DDA_GUEST_USER, $password)
$session = New-PSSession -VMName $env:DDA_VM -Credential $credential
try {
    $copies = ConvertFrom-Json $env:DDA_COPIES
    foreach ($copy in $copies) {
        Copy-Item -ToSession $session -Path $copy.source -Destination $copy.destination -Force
    }
    $block = [scriptblock]::Create($env:DDA_GUEST_SCRIPT)
    Invoke-Command -Session $session -ScriptBlock $block -ArgumentList $env:DDA_GUEST_ARGS
} finally {
    Remove-PSSession $session
}
"""


def invoke_in_guest(
    vm: str,
    credential: GuestCredential,
    script: str,
    *,
    args: Mapping[str, Any] | None = None,
    copies: Mapping[str, str] | None = None,
) -> Any:
    """
    Run `script` inside the guest with PowerShell Direct, which needs no guest networking. The script
    receives its inputs as a single JSON string argument and should print one JSON document.

    Parameters:
        vm: The Hyper-V VM name.
        credential: A guest administrator credential. This is used only for this call.
        script: The script to run in the guest. Its first line should be `param($json)`.
        args: Values serialized to JSON for the script.
        copies: Host paths to copy into the guest before the script runs, mapped to guest paths.
    """
    env = {
        "DDA_VM": vm,
        "DDA_GUEST_USER": credential.user,
        "DDA_GUEST_PASSWORD": credential.password,
        "DDA_GUEST_SCRIPT": script,
        "DDA_GUEST_ARGS": json.dumps(args or {}),
        "DDA_COPIES": json.dumps([{"source": s, "destination": d} for s, d in (copies or {}).items()]),
    }
    output = run_powershell(_GUEST_WRAPPER, env=env).strip()
    if not output:
        return None

    # Tolerate stray lines emitted before the JSON document
    return json.loads(output.splitlines()[-1])
