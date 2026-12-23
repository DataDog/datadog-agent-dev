# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
"""
A stand-in for a Hyper-V host and the guests on it, in the way the Linux container tests stand in for Docker.

Hyper-V is only ever reached through PowerShell, so that is where the fake sits: it receives every script that
`dda.utils.hyperv.run_powershell` would run, recognizes which operation it is and answers as Hyper-V would. All the
parsing and decisions in `dda` run for real. Guests are reached through `ssh`, which the fake answers according to
what was configured in the guest (the keys that were authorized, the addresses it was given).
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dda.utils.hyperv import DEFAULT_SWITCH_ID, MANAGED_SWITCH_NOTE, HyperVError

DEFAULT_SWITCH = "Default Switch"


@dataclass
class FakeGuest:
    name: str = "GUEST"
    password: str = "secret"
    user: str = "Administrator"
    ssh_installed: bool = False
    authorized_keys: set[str] = field(default_factory=set)
    # MAC address -> IPv4 address of each adapter, as configured inside the guest
    addresses: dict[str, str] = field(default_factory=dict)
    # Set when the guest user already chose another default browser
    user_choice: dict[str, str] = field(default_factory=dict)


@dataclass
class FakeVM:
    name: str
    state: str = "Running"
    generation: int = 2
    # name, switch and MAC address of each adapter
    adapters: list[dict[str, str]] = field(default_factory=list)
    guest: FakeGuest = field(default_factory=FakeGuest)


@dataclass
class FakeSwitch:
    name: str
    type: str = "Internal"
    host_address: str | None = None
    prefix: int | None = None
    notes: str = ""


class FakeHyperV:
    """The state of the host, and a record of what was done to it."""

    def __init__(self) -> None:
        self.admin = True
        self.vms: dict[str, FakeVM] = {}
        self.switches: dict[str, FakeSwitch] = {
            DEFAULT_SWITCH: FakeSwitch(DEFAULT_SWITCH, "Internal", "172.30.0.1", 20),
        }
        self.scheduled_tasks: dict[str, dict[str, str]] = {}
        self.operations: list[str] = []
        self.helper_refreshes: list[dict[str, Any]] = []
        self.guest_preparations: list[dict[str, Any]] = []
        self.ssh_commands: list[list[str]] = []
        self._next_mac = 0x00155D000010
        self.failures: dict[str, str] = {}

    # -- setting the scene -------------------------------------------------------------------------------------

    def add_vm(self, name: str, *, state: str = "Running", guest: FakeGuest | None = None, **kwargs: Any) -> FakeVM:
        guest = guest or FakeGuest(name=name.upper().replace(" ", "-"))
        vm = FakeVM(name, state=state, guest=guest, **kwargs)
        mac = self._mac()
        vm.adapters.append({"name": "Network Adapter", "switch": DEFAULT_SWITCH, "mac": mac})
        # The Default Switch hands out an address to the guest
        guest.addresses[mac] = f"172.30.0.{len(self.vms) + 5}"
        self.vms[name] = vm
        return vm

    def add_switch(self, name: str, host_address: str, prefix: int = 24, *, notes: str = "") -> FakeSwitch:
        switch = FakeSwitch(name, "Internal", host_address, prefix, notes)
        self.switches[name] = switch
        return switch

    def _mac(self) -> str:
        self._next_mac += 1
        return f"{self._next_mac:012X}"

    def fail(self, operation: str, message: str) -> None:
        """Make the next PowerShell script containing `operation` fail with `message`."""
        self.failures[operation] = message

    # -- what the guest looks like from the host ---------------------------------------------------------------

    def guest_addresses(self, vm: FakeVM) -> list[str]:
        return list(vm.guest.addresses.values()) if vm.state == "Running" else []

    def vm_for_address(self, address: str) -> FakeVM | None:
        return next((vm for vm in self.vms.values() if address in self.guest_addresses(vm)), None)

    def can_connect(self, address: str, port: int, timeout: float = 3) -> bool:  # noqa: ARG002
        vm = self.vm_for_address(address)
        return vm is not None and port == 22 and vm.guest.ssh_installed

    def host_address_toward(self, guest_address: str) -> str:
        import ipaddress

        for switch in self.switches.values():
            if switch.host_address and ipaddress.ip_address(guest_address) in ipaddress.ip_network(
                f"{switch.host_address}/{switch.prefix}", strict=False
            ):
                return switch.host_address
        message = f"no route to {guest_address}"
        raise OSError(message)

    # -- PowerShell -------------------------------------------------------------------------------------------

    def run_powershell(self, script: str, *, env: Any = None, timeout: float = 600) -> str:  # noqa: ARG002
        env = dict(env or {})
        for operation, message in list(self.failures.items()):
            if operation in script:
                del self.failures[operation]
                raise HyperVError(message)

        for marker, handler in self._handlers():
            if marker in script:
                return handler(env, script)

        message = f"The fake Hyper-V does not know this script:\n{script}"
        raise AssertionError(message)

    def _handlers(self):
        # Order matters: the first marker found in the script wins
        return [
            ("Get-VMNetworkAdapter -VM $vmList", self._list_vms),
            ("[string]$vm.State }", self._vm_state),
            ("Remove-VMSwitch", self._remove_switch),
            ("New-VMSwitch", self._create_switch),
            ("Add-VMNetworkAdapter", self._ensure_adapter),
            ("Remove-VMNetworkAdapter", self._remove_adapter),
            ("Get-NetRoute", self._used_networks),
            ("Start-VM", self._power_on),
            ("New-PSSession", self._guest_session),
            ("Register-ScheduledTask", self._register_task),
            ("Unregister-ScheduledTask", self._unregister_task),
            ("Get-VMSwitch", self._get_switch),
        ]

    def _list_vms(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        wanted = env.get("DDA_VM")
        vms = [vm for vm in self.vms.values() if not wanted or vm.name.lower() == wanted.lower()]
        return json.dumps([
            {
                "name": vm.name,
                "state": vm.state,
                "adapters": [
                    {
                        "switch": adapter["switch"],
                        # A dynamic MAC address is only assigned once the VM has run
                        "mac": "" if adapter.get("pending_mac") else adapter["mac"],
                        "volatile": adapter["switch"] == DEFAULT_SWITCH,
                        "ips": [vm.guest.addresses[adapter["mac"]]]
                        if vm.state == "Running" and adapter["mac"] in vm.guest.addresses
                        else [],
                    }
                    for adapter in vm.adapters
                ],
            }
            for vm in vms
        ])

    def _vm_state(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        vm = self.vms.get(env["DDA_VM"])
        return vm.state if vm else ""

    def _get_switch(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        switch = self.switches.get(env["DDA_SWITCH"])
        if switch is None:
            return "null"
        return json.dumps({
            "name": switch.name,
            "type": switch.type,
            "host_address": switch.host_address,
            "prefix": switch.prefix,
            "notes": switch.notes,
        })

    def _used_networks(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        networks = ["127.0.0.0/8"]
        networks.extend(f"{s.host_address}/{s.prefix}" for s in self.switches.values() if s.host_address)
        return json.dumps(networks)

    def _create_switch(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        name = env["DDA_SWITCH"]
        self.operations.append(f"create-switch {name}")
        self.switches[name] = FakeSwitch(name, "Internal", env["DDA_ADDRESS"], int(env["DDA_PREFIX"]), env["DDA_NOTE"])
        return ""

    def _remove_switch(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        switch = self.switches.get(env["DDA_SWITCH"])
        if switch is None:
            return "missing"
        if switch.notes != env["DDA_NOTE"]:
            return "not-managed"
        if any(a["switch"] == switch.name for vm in self.vms.values() for a in vm.adapters):
            return "in-use"
        self.operations.append(f"remove-switch {switch.name}")
        del self.switches[switch.name]
        return "removed"

    def _ensure_adapter(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        vm = self.vms[env["DDA_VM"]]
        existing = next((a for a in vm.adapters if a["switch"] == env["DDA_SWITCH"]), None)
        if existing:
            return json.dumps({"mac": "" if existing.get("pending_mac") else existing["mac"], "added": False})
        if vm.generation == 1 and vm.state != "Off":
            message = f"{vm.name} is a generation 1 virtual machine, and Hyper-V can only add a network adapter"
            raise HyperVError(message)
        adapter = {"name": env["DDA_ADAPTER"], "switch": env["DDA_SWITCH"], "mac": self._mac()}
        pending = vm.state == "Off"
        if pending:
            adapter["pending_mac"] = "yes"
        vm.adapters.append(adapter)
        self.operations.append(f"add-adapter {vm.name} {adapter['switch']}")
        return json.dumps({"mac": "" if pending else adapter["mac"], "added": True})

    def _remove_adapter(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        vm = self.vms.get(env["DDA_VM"])
        if vm:
            kept = [
                a for a in vm.adapters if not (a["switch"] == env["DDA_SWITCH"] and a["name"] == env["DDA_ADAPTER"])
            ]
            if len(kept) != len(vm.adapters):
                self.operations.append(f"remove-adapter {vm.name} {env['DDA_SWITCH']}")
            vm.adapters[:] = kept
        return ""

    def _power_on(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        vm = self.vms[env["DDA_VM"]]
        if vm.state in {"Off", "Saved", "Paused"}:
            self.operations.append(f"power-on {vm.name}")
            vm.state = "Running"
            for adapter in vm.adapters:
                adapter.pop("pending_mac", None)
        return ""

    def _register_task(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        name = env["DDA_TASK"]
        current = self.scheduled_tasks.get(name)
        wanted = {"exe": env["DDA_EXE"], "arguments": env["DDA_ARGS"]}
        if current == wanted:
            return "unchanged"
        self.scheduled_tasks[name] = wanted
        return "registered"

    def _unregister_task(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        self.scheduled_tasks.clear()
        return ""

    def _guest_session(self, env: dict[str, str], script: str) -> str:  # noqa: ARG002
        vm = self.vms[env["DDA_VM"]]
        guest = vm.guest
        if env["DDA_GUEST_PASSWORD"] != guest.password:
            message = "The user name or password is incorrect."
            raise HyperVError(message)
        args = json.loads(env["DDA_GUEST_ARGS"])
        self.guest_preparations.append({"vm": vm.name, "user": env["DDA_GUEST_USER"], "args": args})
        installed = not guest.ssh_installed
        guest.ssh_installed = True
        guest.authorized_keys.add(args["public_key"])
        result: dict[str, Any] = {"installed_ssh": installed}
        network = args.get("network")
        if network:
            result["network"] = self._configure_address(vm, network)
        result.update(
            user_choice=guest.user_choice,
            user=guest.user,
            computer_name=guest.name,
            host_keys=[f"ssh-ed25519 AAAA{guest.name}"],
        )
        return json.dumps(result)

    @staticmethod
    def _configure_address(vm: FakeVM, network: dict[str, Any]) -> dict[str, Any]:
        current = vm.guest.addresses.get(network["mac"])
        # An adapter that already has an address keeps it, as the real script does for a manual address
        if current and current != network["address"]:
            return {"address": current, "prefix": network["prefix"], "changed": False}
        changed = current != network["address"]
        vm.guest.addresses[network["mac"]] = network["address"]
        return {"address": network["address"], "prefix": network["prefix"], "changed": changed}

    # -- ssh --------------------------------------------------------------------------------------------------

    def subprocess_run(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if command[0] != "ssh":
            message = f"The fake Hyper-V cannot run {command[0]}"
            raise AssertionError(message)

        self.ssh_commands.append(command)
        target = next(part for part in command if re.match(r"^[\w.-]+@", part))
        user, address = target.split("@", 1)
        vm = self.vm_for_address(address)
        identity = Path(command[command.index("-i") + 1]) if "-i" in command else None
        authorized = (
            vm is not None
            and vm.guest.ssh_installed
            and user == vm.guest.user
            and identity is not None
            and identity.with_suffix(".pub").is_file()
            and identity.with_suffix(".pub").read_text(encoding="utf-8").strip() in vm.guest.authorized_keys
        )
        if not authorized:
            return subprocess.CompletedProcess(command, 255, "", "Permission denied (publickey).")

        assert vm is not None
        script = kwargs.get("input") or ""
        if command[-1].startswith("powershell"):
            return subprocess.CompletedProcess(command, 0, self._guest_script(vm, script), "")

        return subprocess.CompletedProcess(command, 0, "", "")

    def _guest_script(self, vm: FakeVM, script: str) -> str:
        match = re.search(r"ConvertFrom-Json '(.*)'\n", script)
        args = json.loads(match.group(1).replace("''", "'")) if match else {}
        if "Install-DdaHelper" in script:
            self.helper_refreshes.append(args)
            return json.dumps({"user_choice": vm.guest.user_choice})
        if "Set-DdaGuestAddress $a" in script:
            return json.dumps(self._configure_address(vm, args))
        if "$env:COMPUTERNAME" in script:
            return vm.guest.name

        message = f"The fake guest does not know this script:\n{script}"
        raise AssertionError(message)

    def run_runner(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:  # noqa: ARG002
        """Stands in for `app.subprocess.run`, which dda uses to create the key pair."""
        if command[0] == "ssh-keygen":
            private = Path(command[command.index("-f") + 1])
            private.write_text("PRIVATE KEY", encoding="utf-8")
            private.with_suffix(".pub").write_text(f"ssh-ed25519 AAAA{private.stem} dda-test\n", encoding="utf-8")
        self.operations.append(f"run {' '.join(command[:1])}")
        return subprocess.CompletedProcess(command, 0, "", "")


__all__ = [
    "DEFAULT_SWITCH",
    "DEFAULT_SWITCH_ID",
    "MANAGED_SWITCH_NOTE",
    "FakeGuest",
    "FakeHyperV",
    "FakeSwitch",
    "FakeVM",
]
