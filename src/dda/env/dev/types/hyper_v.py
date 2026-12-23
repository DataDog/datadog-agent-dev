# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
"""A developer environment backed by an existing Windows Hyper-V virtual machine.

`dda` never creates or deletes the VM, and the only power operation it performs is turning the VM on when starting
the environment. Starting the environment prepares the guest (OpenSSH, a dedicated key, and a browser helper) over
PowerShell Direct and makes links opened inside the guest appear in the host's default browser.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import socket
import subprocess
import sys
import time
from functools import cached_property
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple, NoReturn

import msgspec

from dda.env.dev.interface import DeveloperEnvironmentConfig, DeveloperEnvironmentInterface

if TYPE_CHECKING:
    from collections.abc import Sequence

    from dda.env.dev.browser_proxy_manager import BrowserProxyManager
    from dda.env.models import EnvironmentStatus
    from dda.utils.editors.interface import EditorInterface
    from dda.utils.fs import Path
    from dda.utils.hyperv import VM, GuestCredential

# Pinned official Win32-OpenSSH release, used only when the guest has no OpenSSH server. Upstream tags this release
# as a preview, and the checksum below pins the exact file that is installed.
# https://github.com/PowerShell/Win32-OpenSSH/releases
OPENSSH_MSI_NAME = "OpenSSH-Win64-v10.4.0.0.msi"
OPENSSH_MSI_URL = f"https://github.com/PowerShell/Win32-OpenSSH/releases/download/10.4.0.0p1-Preview/{OPENSSH_MSI_NAME}"
OPENSSH_MSI_SHA256 = "788d8643464a01eb63640a2fd746f9ed23d106b5a901a35f88dc8cd40e446ac9"

PROXY_TASK_NAME = "dda-browser-proxy"
GUEST_MSI_PATH = "C:\\Windows\\Temp\\dda-openssh.msi"

# The switch that is created when none is configured and the VM is not already on a fixed-subnet one
DEFAULT_SWITCH_NAME = "dda"


class HyperVConfig(DeveloperEnvironmentConfig):
    vm: Annotated[
        str | None,
        msgspec.Meta(
            extra={
                "help": "The name of the existing Hyper-V virtual machine, otherwise you are prompted to choose one",
            }
        ),
    ] = None
    switch: Annotated[
        str | None,
        msgspec.Meta(
            extra={
                "help": (
                    "The Internal virtual switch that gives the VM a fixed address, created if it does not exist. "
                    "By default a fixed-subnet switch the VM is already on is used, otherwise a switch named `dda`"
                ),
            }
        ),
    ] = None
    forward_host: Annotated[
        list[str],
        msgspec.Meta(
            extra={
                "params": ["--forward-host"],
                "help": (
                    "Only forward links whose host matches this pattern to the host browser, other links open in "
                    "the VM's own browser. Supports exact hosts and subdomain wildcards like `*.example.com`, "
                    "and may be supplied multiple times. By default every link is forwarded"
                ),
            }
        ),
    ] = msgspec.field(default_factory=list)


class HyperVState(msgspec.Struct, kw_only=True):
    """Details discovered while preparing the guest, persisted with the environment."""

    vm: str
    guest_address: str
    host_address: str
    ssh_user: str
    token: str
    identity_file: str
    known_hosts_file: str
    ssh_port: int = 22
    active: bool = True
    helper_digest: str = ""
    forward_host: list[str] = msgspec.field(default_factory=list)
    # The guest's computer name, used to find it again by name when its address changes
    guest_name: str = ""
    # Host keys are looked up in known_hosts by this alias instead of by address
    host_key_alias: str = ""
    # The switch that gives the guest a fixed address, and whether dda attached the adapter so it can be undone
    switch: str = ""
    nic_added: bool = False
    stable_address: str = ""


class NetworkPlan(NamedTuple):
    """The fixed-address network used by the environment."""

    switch: str
    created: bool
    nic_added: bool
    mac: str
    host_address: str
    guest_address: str
    prefix: int


def verify_sha256(path: Path, expected: str) -> None:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)

    if digest.hexdigest() != expected:
        message = f"Checksum mismatch for {path.name}: expected {expected}, got {digest.hexdigest()}"
        raise OSError(message)


def _script_text(name: str) -> str:
    import importlib.resources

    return importlib.resources.files("dda.env.dev.scripts").joinpath(name).read_text(encoding="utf-8")


def helper_source() -> str:
    return _script_text("windows_open_url.cs.template")


def proxy_url(*, host_address: str, proxy_port: int, token: str) -> str:
    return f"http://{host_address}:{proxy_port}/open?token={token}"


def proxy_urls(*, hosts: list[str], proxy_port: int, token: str) -> list[str]:
    """The addresses the guest helper tries, in order."""
    return [proxy_url(host_address=host, proxy_port=proxy_port, token=token) for host in hosts]


def helper_digest(*, urls: Sequence[str], hosts: Sequence[str]) -> str:
    """Identifies everything the installed guest helper depends on, so it is refreshed when any of it changes."""
    import hashlib

    content = "\n".join([helper_source(), _script_text("windows_guest_helper.ps1"), *urls, "--", *sorted(hosts)])
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", value)


def bootstrap_script() -> str:
    """The PowerShell Direct script, with the helper installer inlined after its `param` block."""
    return (
        _script_text("windows_guest_bootstrap.ps1")
        .replace("# @@HELPER_FUNCTION@@", _script_text("windows_guest_helper.ps1"))
        .replace("# @@NETWORK_FUNCTION@@", _script_text("windows_guest_network.ps1"))
    )


def network_script(args: dict[str, Any]) -> str:
    """A script that only sets the fixed address. It is sent over SSH, so it carries its input inline."""
    encoded = json.dumps(args).replace("'", "''")
    return (
        "$ErrorActionPreference = 'Stop'\n"
        + _script_text("windows_guest_network.ps1")
        + f"\n$a = ConvertFrom-Json '{encoded}'\nConvertTo-Json -InputObject (Set-DdaGuestAddress $a) -Compress\n"
    )


def helper_refresh_script(args: dict[str, Any]) -> str:
    """A script that reinstalls only the helper. It is sent over SSH, so it carries its input inline."""
    encoded = json.dumps(args).replace("'", "''")
    return (
        "$ErrorActionPreference = 'Stop'\n"
        + _script_text("windows_guest_helper.ps1")
        + f"\n$a = ConvertFrom-Json '{encoded}'\nConvertTo-Json -InputObject (Install-DdaHelper $a) -Compress -Depth 4\n"
    )


def format_known_hosts(addresses: list[str], host_keys: list[str], port: int = 22) -> str:
    """Build known_hosts content from public key lines read from the guest."""
    lines = []
    for address in addresses:
        host = address if port == 22 else f"[{address}]:{port}"  # noqa: PLR2004
        for key in host_keys:
            parts = key.split()
            if len(parts) >= 2:  # noqa: PLR2004
                lines.append(f"{host} {parts[0]} {parts[1]}")

    return "\n".join(lines) + "\n"


class HyperV(DeveloperEnvironmentInterface[HyperVConfig]):
    @classmethod
    def config_class(cls) -> type[HyperVConfig]:
        return HyperVConfig

    @classmethod
    def unsupported_options(cls) -> frozenset[str]:
        # The VM does not get a checkout of the repositories
        return frozenset({"repos", "clone"})

    # -- lifecycle ---------------------------------------------------------------------------------------------

    def start(self) -> None:
        from dda.utils.hyperv import HyperVError, find_vm, power_on_vm, wait_for_vm_address

        self._check_host()
        try:
            if self.config.vm or self._load_state() is not None:
                self.app.display_waiting("Looking up the virtual machine")
            vm = self._select_vm()
            plan: NetworkPlan | None = None
            saved_state = False
            try:
                if vm.state != "Running":
                    # Attach the adapter first, because a generation 1 VM only accepts one while it is turned off
                    plan = self._ensure_network(vm)
                    action = "resuming" if vm.state == "Paused" else "starting"
                    self.app.display_waiting(f"Virtual machine `{vm.name}` is {vm.state}, {action} it")
                    power_on_vm(vm.name)
                    self.app.display_waiting("Waiting for the guest to boot")
                    vm = wait_for_vm_address(vm.name)
                    if vm.state != "Running":
                        self.app.abort(f"Virtual machine `{vm.name}` is {vm.state} and could not be started.")
                    if not vm.ip_addresses:
                        self.app.display_warning(
                            "The guest has not reported an address yet, so it may still be booting"
                        )
                    self._wait_for_booted_guest(vm)
                else:
                    plan = self._ensure_network(vm)

                # Pick up the adapter that may just have been added, and the address Hyper-V gave it
                vm = find_vm(vm.name)
                plan = self._with_assigned_mac(plan, vm)

                saved = self._load_state()
                state = (
                    self._reconnect(vm, saved, plan)
                    if saved is not None and saved.vm.lower() == vm.name.lower()
                    else None
                )
                if state is None:
                    state = self._prepare_guest(vm, plan)
                    if saved is not None:
                        self._replace_saved(saved, state, vm)

                if state.switch and state.switch != plan.switch:
                    # Moving to another switch: undo what was added for the previous one
                    self._remove_network(state)
                    state.nic_added = False

                same_switch = state.switch == plan.switch
                state.nic_added = plan.nic_added or (same_switch and state.nic_added)
                state.switch = plan.switch
                state.active = True
                # Record what was chosen, which `dda env dev show` displays
                self.config = msgspec.structs.replace(
                    self.config, vm=vm.name, switch=plan.switch, forward_host=list(state.forward_host)
                )
                self._save_state(state)
                saved_state = True
            except BaseException:
                # Nothing recorded that dda added the adapter or the switch, so a retry would treat them as someone
                # else's and never remove them. This includes a wrong password, or the prompt being interrupted.
                if plan is not None and not saved_state and (plan.nic_added or plan.created):
                    self._undo_network(vm.name, plan.switch, adapter=plan.nic_added)
                raise

            self._write_registration(state)
            self._ensure_proxy_task()
            self.ensure_browser_proxy_started()
        except HyperVError as e:
            self.app.abort(str(e))

        self.app.display_success(f"Environment ready: {vm.name} ({state.ssh_user}@{state.guest_address})")

    def stop(self) -> None:
        # The VM is never powered off, this only disables browser forwarding
        state = self._load_state()
        if state is None:
            return

        state.active = False
        self._save_state(state)
        self._remove_registration(state)

    def remove(self) -> None:
        from dda.utils.hyperv import HyperVError

        state = self._load_state()
        if state is not None:
            self.app.display_waiting("Removing the environment")
            self._remove_registration(state)
            if not self._registrations():
                try:
                    self._remove_proxy_task()
                except HyperVError as e:
                    self.app.display_warning(f"Could not remove the `{PROXY_TASK_NAME}` scheduled task: {e}")
            self._remove_network(state)

        for path in (self.state_file, self.key_path, self.key_path.with_suffix(".pub"), self.known_hosts_path):
            if path.is_file():
                path.unlink()

        self.remove_config()

    def status(self) -> EnvironmentStatus:
        from dda.env.models import EnvironmentState, EnvironmentStatus
        from dda.utils.hyperv import HyperVError, can_connect, vm_state

        state = self._load_state()
        if state is None:
            return EnvironmentStatus(state=EnvironmentState.NONEXISTENT)

        if not state.active:
            return EnvironmentStatus(state=EnvironmentState.STOPPED, info="Link forwarding is off")

        # A guest that answers on SSH is running, which takes milliseconds to find out. Asking Hyper-V takes seconds,
        # so only do that to find out why the guest does not answer.
        if can_connect(state.guest_address, state.ssh_port, timeout=1):
            return EnvironmentStatus(state=EnvironmentState.STARTED, info=state.guest_address)

        self.app.display_waiting("Asking Hyper-V about the virtual machine")
        try:
            power = vm_state(state.vm)
        except (HyperVError, OSError) as e:
            return EnvironmentStatus(state=EnvironmentState.UNKNOWN, info=str(e))

        if power is None:
            return EnvironmentStatus(
                state=EnvironmentState.UNKNOWN, info=f"Hyper-V virtual machine not found: {state.vm}"
            )
        if power == "Running":
            return EnvironmentStatus(
                state=EnvironmentState.STARTED, info=f"{state.guest_address} is not answering on SSH"
            )

        return EnvironmentStatus(state=EnvironmentState.STOPPED, info=f"VM is {power}")

    # -- using the guest ---------------------------------------------------------------------------------------

    def code(self, *, editor: EditorInterface, repo: str | None = None) -> None:
        raise NotImplementedError

    def run_command(self, command: list[str], *, repo: str | None = None) -> None:
        self._reject_repo(repo)
        self.app.subprocess.exit_with([*self._ssh_command(tty=False), subprocess.list2cmdline(command)])

    def _reject_repo(self, repo: str | None) -> None:
        if repo:
            self.app.abort(
                "The `hyper-v` developer environment does not manage repositories, so `--repo` is not supported."
            )

    def launch_gui(self) -> NoReturn:
        """Open Virtual Machine Connection, the VM's graphical console. It needs no network access to the guest."""
        state = self._require_state()
        vmconnect = shutil.which("vmconnect.exe")
        if vmconnect is None:
            self.app.abort(
                "`vmconnect.exe` was not found. Install the Hyper-V management tools to open the VM's console."
            )

        # The window is independent of this command, which should not wait for it to be closed
        self.app.subprocess.spawn_daemon([vmconnect, "localhost", state.vm])
        self.app.abort(code=0)

    def launch_shell(self, *, repo: str | None = None) -> NoReturn:
        self._reject_repo(repo)
        self.app.subprocess.replace_current_process(self._ssh_command(tty=True))

    def export_path(self, source: str, destination: Path) -> None:
        state = self._require_state()
        self.app.subprocess.run([
            "scp",
            *self._scp_options(state),
            "-r",
            f"{state.ssh_user}@{state.guest_address}:{source}",
            str(destination),
        ])

    def import_path(self, source: Path, destination: str) -> None:
        state = self._require_state()
        self.app.subprocess.run([
            "scp",
            *self._scp_options(state),
            "-r",
            str(source),
            f"{state.ssh_user}@{state.guest_address}:{destination}",
        ])

    # -- paths -------------------------------------------------------------------------------------------------

    @cached_property
    def state_file(self) -> Path:
        return self.storage_dirs.data / "state.json"

    @cached_property
    def key_path(self) -> Path:
        return self.storage_dirs.data / "id_ed25519"

    @cached_property
    def known_hosts_path(self) -> Path:
        return self.storage_dirs.data / "known_hosts"

    @cached_property
    def browser_proxy(self) -> BrowserProxyManager:
        from dda.env.dev.browser_proxy_manager import BrowserProxyManager

        return BrowserProxyManager(self.app)

    def ensure_browser_proxy_started(self) -> None:
        # Guests are refused until the proxy answers and knows their token, so wait for it
        self.browser_proxy.ensure_started(wait=True, tokens=True)

    # -- internals ---------------------------------------------------------------------------------------------

    def _replace_saved(self, saved: HyperVState, state: HyperVState, vm: VM) -> None:
        """
        A guest was prepared again, which gives it a new token. Forget what the previous preparation registered and,
        when it was for a different VM, undo the network that was added to that one.
        """
        self._remove_registration(saved)
        if saved.vm.lower() == vm.name.lower():
            # Still the same VM, so its adapter is still ours to undo later
            state.switch = saved.switch
            state.nic_added = saved.nic_added
        else:
            self._remove_network(saved)

    def _wait_for_booted_guest(self, vm: VM) -> None:
        """
        After powering a VM on, wait for SSH when the guest was prepared before. A guest that reports an address while
        it is still booting does not answer yet, and that must not be mistaken for a key that stopped working, which
        would ask for the guest password again.
        """
        from dda.utils.hyperv import wait_for_port

        saved = self._load_state()
        if saved is None or saved.vm.lower() != vm.name.lower():
            # Nothing was prepared yet, and PowerShell Direct needs no network
            return

        self.app.display_waiting("Waiting for SSH in the guest")
        candidates = list(dict.fromkeys(a for a in (saved.stable_address, saved.guest_address) if a))
        if wait_for_port(candidates, saved.ssh_port) is None:
            self.app.display_warning("The guest is not answering on SSH yet, continuing anyway")

    def _check_host(self) -> None:
        # Elevation is only needed to create a virtual switch, which is checked where that happens. Everything
        # else works for a member of the Hyper-V Administrators group.
        if sys.platform != "win32":
            self.app.abort("The `hyper-v` developer environment is only available on Windows hosts.")

    def _select_vm(self) -> VM:
        import click

        from dda.utils.hyperv import find_vm, list_vms

        if self.config.vm:
            return find_vm(self.config.vm)

        saved = self._load_state()
        if saved is not None:
            return find_vm(saved.vm)

        vms = list_vms()
        if not vms:
            self.app.abort("No Hyper-V virtual machines found.")

        self.app.display("Available virtual machines:")
        for i, vm in enumerate(vms, 1):
            self.app.display(f"  {i}. {vm.name} ({vm.state})")
        choice = self.app.prompt("Select a virtual machine", type=click.IntRange(1, len(vms)))
        vm = vms[int(choice) - 1]
        self.config = msgspec.structs.replace(self.config, vm=vm.name)
        return vm

    def _prompt_credential(self, vm: str) -> GuestCredential:
        from dda.utils.hyperv import GuestCredential

        self.app.display_info(
            f"A guest administrator credential for `{vm}` is needed once to prepare it. It is used only for this "
            "command and is never stored."
        )
        user = self.app.prompt("Guest administrator user")
        password = self.app.prompt("Password", hide_input=True)
        return GuestCredential(user, password)

    def _ensure_key(self) -> str:
        if not self.key_path.is_file():
            self.key_path.parent.ensure_dir()
            self.app.subprocess.run([
                "ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                f"dda-{self.instance}",
                "-f",
                str(self.key_path),
            ])
        return self.key_path.with_suffix(".pub").read_text(encoding="utf-8").strip()

    def _fetch_openssh_installer(self) -> Path:
        import urllib.request

        cache = self.app.config.storage.join("downloads").cache
        cache.ensure_dir()
        msi = cache / OPENSSH_MSI_NAME
        if msi.is_file():
            try:
                verify_sha256(msi, OPENSSH_MSI_SHA256)
            except OSError:
                msi.unlink()
        if not msi.is_file():
            from dda.utils.hyperv import HyperVError

            self.app.display_waiting(f"Downloading {OPENSSH_MSI_NAME}")
            partial = msi.with_suffix(".part")
            try:
                with urllib.request.urlopen(OPENSSH_MSI_URL, timeout=60) as response, partial.open("wb") as f:  # noqa: S310
                    f.write(response.read())
                verify_sha256(partial, OPENSSH_MSI_SHA256)
            except OSError as e:
                # URLError and timeouts are OSErrors too
                partial.unlink(missing_ok=True)
                message = f"Could not download {OPENSSH_MSI_NAME} to install OpenSSH in the guest: {e}"
                raise HyperVError(message) from e
            partial.replace(msi)
        return msi

    def _prepare_guest(self, vm: VM, plan: NetworkPlan) -> HyperVState:
        from dda.utils.hyperv import (
            HyperVError,
            find_reachable_address,
            find_vm,
            invoke_in_guest,
        )

        if not vm.ip_addresses and not plan.nic_added:
            message = (
                f"`{vm.name}` reports no IP address. Check that it is booted and has a network adapter on a switch "
                "the host can reach."
            )
            raise HyperVError(message)

        reachable = find_reachable_address(vm.ip_addresses)
        if reachable is None:
            self.app.display_warning(
                "No SSH server is reachable in the guest, the pinned OpenSSH release will be installed"
            )
        else:
            self.app.display_info(f"SSH is reachable at {reachable}")

        import secrets

        proxy_hosts = self._proxy_hosts(vm, plan.host_address)
        public_key = self._ensure_key()
        token = secrets.token_urlsafe(24)
        hosts = list(self.config.forward_host)
        helper_args = {
            "source": helper_source(),
            "proxy_urls": proxy_urls(hosts=proxy_hosts, proxy_port=self.browser_proxy_port, token=token),
            "hosts": hosts,
        }

        copies: dict[str, str] = {}
        if reachable is None:
            copies[str(self._fetch_openssh_installer())] = GUEST_MSI_PATH

        credential = self._prompt_credential(vm.name)
        self.app.display_waiting("Preparing the guest over PowerShell Direct")
        result = invoke_in_guest(
            vm.name,
            credential,
            bootstrap_script(),
            args={
                "public_key": public_key,
                **helper_args,
                "msi": GUEST_MSI_PATH if copies else None,
                "network": {"mac": plan.mac, "address": plan.guest_address, "prefix": plan.prefix},
            },
            copies=copies,
        )
        if not isinstance(result, dict):
            message = "The guest did not report a result"
            raise HyperVError(message)

        if result.get("installed_ssh"):
            self.app.display_success(f"Installed OpenSSH {OPENSSH_MSI_NAME}")
        self._warn_about_user_choice(result.get("user_choice") or {})
        stable_address = self._check_guest_network(plan, result.get("network"))

        guest_name = str(result.get("computer_name") or "")

        # Addresses may only appear once the guest is up, and sshd needs a moment to start
        address = None
        for _ in range(30):
            current = find_vm(vm.name)
            address = self._choose_guest_address(current, guest_name, stable_address)
            if address:
                break
            time.sleep(1)
        if address is None:
            message = "SSH is not reachable in the guest after preparation"
            raise HyperVError(message)

        alias = self._host_alias(vm.name)
        self.known_hosts_path.parent.ensure_dir()
        self.known_hosts_path.write_text(format_known_hosts([alias], result.get("host_keys") or []), encoding="utf-8")
        state = HyperVState(
            vm=vm.name,
            guest_address=address,
            host_address=proxy_hosts[0] if proxy_hosts else "",
            ssh_user=str(result["user"]),
            token=token,
            identity_file=str(self.key_path),
            known_hosts_file=str(self.known_hosts_path),
            helper_digest=helper_digest(urls=helper_args["proxy_urls"], hosts=hosts),
            forward_host=hosts,
            guest_name=guest_name,
            host_key_alias=alias,
            stable_address=stable_address,
        )
        if not self._ssh_works(state):
            message = f"Key-based SSH to {state.ssh_user}@{address} failed after preparation"
            raise HyperVError(message)

        return state

    def _refresh_helper_if_stale(self, state: HyperVState, vm: VM, plan: NetworkPlan) -> None:
        """Reinstall the guest helper over SSH (no guest password needed) when anything it embeds has changed."""
        proxy_hosts = self._proxy_hosts(vm, plan.host_address)
        urls = proxy_urls(hosts=proxy_hosts, proxy_port=self.browser_proxy_port, token=state.token)
        # An explicit setting wins, otherwise keep what the environment was started with
        hosts = list(self.config.forward_host or state.forward_host)
        digest = helper_digest(urls=urls, hosts=hosts)
        if digest == state.helper_digest:
            return

        self.app.display_waiting("Updating the browser helper in the guest")
        output = self._ssh_script(
            state,
            helper_refresh_script({"source": helper_source(), "proxy_urls": urls, "hosts": hosts}),
            "update the browser helper",
        )
        state.host_address = proxy_hosts[0] if proxy_hosts else ""
        state.helper_digest = digest
        state.forward_host = hosts
        with contextlib.suppress(ValueError, IndexError):
            self._warn_about_user_choice(json.loads(output.strip().splitlines()[-1]).get("user_choice") or {})

    def _ssh_script(self, state: HyperVState, script: str, purpose: str) -> str:
        """Run a PowerShell script in the guest over SSH, sent through standard input. Returns its output."""
        from dda.utils.hyperv import HyperVError

        try:
            result = subprocess.run(
                [  # noqa: S607
                    "ssh",
                    "-T",
                    *self._ssh_options(state),
                    "-p",
                    str(state.ssh_port),
                    f"{state.ssh_user}@{state.guest_address}",
                    "powershell -NoProfile -NonInteractive -Command -",
                ],
                input=script,
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            message = f"Could not {purpose} over SSH: {e}"
            raise HyperVError(message) from e
        if result.returncode:
            message = f"Could not {purpose}: {(result.stderr or result.stdout).strip()}"
            raise HyperVError(message)

        return result.stdout

    def _host_alias(self, vm_name: str) -> str:
        return f"dda-{slug(self.instance)}-{slug(vm_name)}"

    @staticmethod
    def _proxy_hosts(vm: VM, host_address: str | None = None) -> list[str]:
        """
        The addresses the guest can use to reach the host, most stable first: the host's address on the fixed
        address switch, its address on other switches with a fixed subnet, then the host's name (which the Default
        Switch's DNS keeps current), then its address on the Default Switch, which changes when the host reboots.
        """
        from dda.utils.hyperv import host_address_toward

        stable: list[str] = [host_address] if host_address else []
        volatile: list[str] = []
        for ip in vm.ip_addresses:
            try:
                address = host_address_toward(ip)
            except OSError:
                continue
            (volatile if ip in vm.volatile_addresses else stable).append(address)

        hosts = [*stable]
        if vm.volatile_addresses:
            hosts.append(f"{socket.gethostname()}.mshome.net")
        hosts.extend(volatile)
        return list(dict.fromkeys(hosts))

    @staticmethod
    def _choose_guest_address(vm: VM, guest_name: str, preferred: str | None = None) -> str | None:
        """Prefer the fixed address, then another unlikely to change, then the guest's name, then whatever works."""
        from dda.utils.hyperv import can_connect, find_reachable_address

        if preferred and can_connect(preferred, 22):
            return preferred

        volatile = set(vm.volatile_addresses)
        address = find_reachable_address([ip for ip in vm.ip_addresses if ip not in volatile])
        if address:
            return address

        # The Default Switch changes subnet when the host reboots, but its DNS follows the guest
        if volatile and guest_name:
            name = f"{guest_name}.mshome.net"
            if can_connect(name, 22):
                return name

        return find_reachable_address([ip for ip in vm.ip_addresses if ip in volatile])

    def _reconnect(self, vm: VM, state: HyperVState, plan: NetworkPlan) -> HyperVState | None:
        """
        Reuse a prepared guest, following it if its address changed. Returns None when the saved key no longer
        works anywhere, which means the guest has to be prepared again.
        """
        preferred = self._choose_guest_address(vm, state.guest_name, state.stable_address or None)
        for address in dict.fromkeys(a for a in (preferred, state.guest_address) if a):
            candidate = (
                state if address == state.guest_address else msgspec.structs.replace(state, guest_address=address)
            )
            if not self._ssh_works(candidate):
                continue

            if address != state.guest_address:
                self.app.display_info(f"The guest is now reachable at {address}")
            else:
                self.app.display_info("Guest is already prepared, reusing the existing SSH key")
            if not candidate.host_key_alias:
                candidate = self._migrate_to_host_key_alias(candidate)
            candidate = self._ensure_guest_network(candidate, plan)
            self._refresh_helper_if_stale(candidate, vm, plan)
            return candidate

        self.app.display_warning("The saved SSH key no longer works, the guest needs to be prepared again")
        return None

    def _resolve_switch_name(self, vm: VM) -> str:
        """The configured switch, else the one used before, else a fixed-subnet one the VM is already on."""
        from dda.utils.hyperv import get_switch

        if self.config.switch:
            return self.config.switch

        saved = self._load_state()
        if saved is not None and saved.switch:
            return saved.switch

        for adapter in vm.adapters:
            if adapter.volatile or not adapter.switch:
                continue
            switch = get_switch(adapter.switch)
            if switch is not None and switch.type == "Internal" and switch.host_address:
                return switch.name

        return DEFAULT_SWITCH_NAME

    def _ensure_network(self, vm: VM) -> NetworkPlan:
        """Make sure there is a switch with a fixed host address and that the VM has an adapter on it."""
        from dda.utils.hyperv import (
            HyperVError,
            choose_subnet,
            create_internal_switch,
            ensure_vm_adapter,
            get_switch,
            is_admin,
            used_ipv4_networks,
        )

        name = self._resolve_switch_name(vm)
        switch = get_switch(name)
        created = False
        if switch is None:
            if not is_admin():
                message = (
                    f"Creating the `{name}` virtual switch needs an administrator terminal, because it sets the "
                    "host's address on the switch. Run this once as administrator and later starts will not need "
                    "it, or use a switch that already exists with `--switch`."
                )
                raise HyperVError(message)

            host_address, _, prefix = choose_subnet(used_ipv4_networks())
            self.app.display_waiting(f"Creating the `{name}` virtual switch ({host_address}/{prefix})")
            create_internal_switch(name, host_address, prefix)
            created = True
        else:
            if switch.type != "Internal":
                message = (
                    f"The `{name}` virtual switch is {switch.type}, but a fixed address needs an Internal switch. "
                    "Choose another with `--switch`."
                )
                raise HyperVError(message)
            if not switch.host_address or not switch.prefix:
                message = (
                    f"The host has no IPv4 address on the `{name}` switch. Give the `vEthernet ({name})` adapter a "
                    "fixed address or choose another switch with `--switch`."
                )
                raise HyperVError(message)

            host_address, prefix = switch.host_address, switch.prefix

        guest_address = self._allocate_guest_address(vm, name, host_address, prefix)
        mac, added = ensure_vm_adapter(vm.name, name)
        if added:
            self.app.display_success(f"Attached `{vm.name}` to the `{name}` switch")
        return NetworkPlan(name, created, added, mac, host_address, guest_address, prefix)

    def _allocate_guest_address(self, vm: VM, switch: str, host_address: str, prefix: int) -> str:
        """The first address on the switch network that nothing else is known to use."""
        import ipaddress

        from dda.utils.hyperv import HyperVError, list_vms

        network = ipaddress.ip_network(f"{host_address}/{prefix}", strict=False)
        taken = {host_address, *self._other_environment_addresses(switch)}
        for other in list_vms():
            if other.name.lower() == vm.name.lower():
                continue
            for adapter in other.adapters:
                if adapter.switch == switch:
                    taken.update(adapter.ip_addresses)

        for candidate in network.hosts():
            if str(candidate) not in taken:
                return str(candidate)

        message = f"The `{switch}` virtual switch network {network} has no free address left"
        raise HyperVError(message)

    def _other_environment_addresses(self, switch: str) -> set[str]:
        """Fixed addresses that other dda environments on this host recorded for guests on the same switch."""
        addresses: set[str] = set()
        for state_file in self.storage_dirs.data.parent.glob("*/state.json"):
            if state_file.parent.name == self.instance:
                continue
            try:
                other = msgspec.json.decode(state_file.read_bytes(), type=HyperVState)
            except (OSError, msgspec.DecodeError):
                continue
            if other.switch == switch and other.stable_address:
                addresses.add(other.stable_address)

        return addresses

    @staticmethod
    def _check_guest_network(plan: NetworkPlan, result: Any) -> str:
        """Validate what the guest reported for its fixed address and return the address."""
        from dda.utils.hyperv import HyperVError

        if not isinstance(result, dict) or not result.get("address"):
            message = "The guest did not report its address on the fixed address switch"
            raise HyperVError(message)

        import ipaddress

        address = str(result["address"])
        network = ipaddress.ip_network(f"{plan.host_address}/{plan.prefix}", strict=False)
        try:
            inside = ipaddress.ip_address(address) in network
        except ValueError:
            inside = False
        if not inside:
            message = (
                f"The guest adapter on the `{plan.switch}` switch has the address {address}, which is outside the "
                f"switch network {network}. Change it, or choose another switch with `--switch`."
            )
            raise HyperVError(message)

        return address

    def _ensure_guest_network(self, state: HyperVState, plan: NetworkPlan) -> HyperVState:
        """Check, over SSH, that the guest adapter has a fixed address, and set one if it does not."""
        from dda.utils.hyperv import can_connect

        output = self._ssh_script(
            state,
            network_script({"mac": plan.mac, "address": plan.guest_address, "prefix": plan.prefix}),
            "configure the guest network",
        )
        try:
            result = json.loads(output.strip().splitlines()[-1])
        except (ValueError, IndexError):
            result = None
        address = self._check_guest_network(plan, result)
        if result and result.get("changed"):
            self.app.display_success(f"Gave the guest the fixed address {address}")

        updated = msgspec.structs.replace(state, stable_address=address)
        if address != state.guest_address and result and result.get("changed"):
            # A new address can take a moment to start answering
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not can_connect(address, 22):
                time.sleep(1)
        if address != state.guest_address and can_connect(address, 22):
            updated = msgspec.structs.replace(updated, guest_address=address)
        return updated

    @staticmethod
    def _with_assigned_mac(plan: NetworkPlan, vm: VM) -> NetworkPlan:
        """A dynamic MAC address is only assigned once the VM has run, so look it up again after starting it."""
        if plan.mac:
            return plan

        for adapter in vm.adapters:
            if adapter.switch == plan.switch and adapter.mac:
                return plan._replace(mac=adapter.mac)

        return plan

    def _remove_network(self, state: HyperVState) -> None:
        """
        Undo only what dda added: the adapter it attached, and the switch if dda owns it and nothing else
        uses it. A switch belongs to dda rather than to an environment, so any environment can remove it
        once the last VM is gone, and one that dda did not create is never removed.
        """
        self._undo_network(state.vm, state.switch, adapter=state.nic_added)

    def _undo_network(self, vm: str, switch: str, *, adapter: bool) -> None:
        from dda.utils.hyperv import HyperVError, remove_switch_if_unused, remove_vm_adapter

        try:
            if adapter and switch:
                remove_vm_adapter(vm, switch)
            if switch and remove_switch_if_unused(switch):
                self.app.display_info(f"Removed the `{switch}` virtual switch")
        except HyperVError as e:
            self.app.display_warning(f"Could not remove the network that was added for this environment: {e}")

    def _migrate_to_host_key_alias(self, state: HyperVState) -> HyperVState:
        """Rewrite known_hosts, which older versions keyed by address, to be keyed by an alias."""
        from dda.utils.fs import Path

        keys = []
        for line in Path(state.known_hosts_file).read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 3 and f"{parts[1]} {parts[2]}" not in keys:  # noqa: PLR2004
                keys.append(f"{parts[1]} {parts[2]}")

        alias = self._host_alias(state.vm)
        Path(state.known_hosts_file).write_text(format_known_hosts([alias], keys), encoding="utf-8")
        migrated = msgspec.structs.replace(state, host_key_alias=alias)
        if not migrated.guest_name:
            migrated = msgspec.structs.replace(migrated, guest_name=self._ssh_output(migrated, "$env:COMPUTERNAME"))
        return migrated

    def _ssh_output(self, state: HyperVState, command: str) -> str:
        try:
            result = subprocess.run(
                [  # noqa: S607
                    "ssh",
                    "-T",
                    *self._ssh_options(state),
                    "-p",
                    str(state.ssh_port),
                    f"{state.ssh_user}@{state.guest_address}",
                    # The guest's default SSH shell is cmd.exe, so the command is given to PowerShell on standard input
                    "powershell -NoProfile -NonInteractive -Command -",
                ],
                input=command,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""

    def _warn_about_user_choice(self, choice: dict[str, Any]) -> None:
        foreign = {scheme: prog_id for scheme, prog_id in choice.items() if prog_id and prog_id != "DDABrowserURL"}
        if foreign:
            details = ", ".join(f"{s} -> {p}" for s, p in sorted(foreign.items()))
            self.app.display_warning(
                f"The guest user already chose a default browser ({details}). Inside the VM, open Settings > Apps > "
                "Default apps > DDA Browser and select Set default."
            )

    @staticmethod
    def _ssh_options(state: HyperVState) -> list[str]:
        return [
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={state.known_hosts_file}",
            "-i",
            state.identity_file,
            *(["-o", f"HostKeyAlias={state.host_key_alias}"] if state.host_key_alias else []),
        ]

    def _scp_options(self, state: HyperVState) -> list[str]:
        return [*self._ssh_options(state), "-P", str(state.ssh_port)]

    def _ssh_command(self, *, tty: bool) -> list[str]:
        state = self._require_state()
        return [
            "ssh",
            "-t" if tty else "-T",
            *self._ssh_options(state),
            "-p",
            str(state.ssh_port),
            f"{state.ssh_user}@{state.guest_address}",
        ]

    def _ssh_works(self, state: HyperVState) -> bool:
        try:
            result = subprocess.run(
                [  # noqa: S607
                    "ssh",
                    "-T",
                    "-o",
                    "ConnectTimeout=5",
                    *self._ssh_options(state),
                    "-p",
                    str(state.ssh_port),
                    f"{state.ssh_user}@{state.guest_address}",
                    "exit 0",
                ],
                capture_output=True,
                timeout=30,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def _load_state(self) -> HyperVState | None:
        if not self.state_file.is_file():
            return None
        return msgspec.json.decode(self.state_file.read_bytes(), type=HyperVState)

    def _require_state(self) -> HyperVState:
        state = self._load_state()
        if state is None:
            self.app.abort("The environment has not been started.")
        return state

    def _save_state(self, state: HyperVState) -> None:
        self.state_file.parent.ensure_dir()
        self.state_file.write_bytes(msgspec.json.encode(state))

    def _registrations(self) -> dict[str, Any]:
        if not self.browser_proxy.registry_file.is_file():
            return {}
        try:
            return dict(json.loads(self.browser_proxy.registry_file.read_text(encoding="utf-8")))
        except ValueError:
            return {}

    def _write_registrations(self, registrations: dict[str, Any]) -> None:
        self.browser_proxy.registry_file.parent.ensure_dir()
        temp = self.browser_proxy.registry_file.with_suffix(".tmp")
        temp.write_text(json.dumps(registrations, indent=2), encoding="utf-8")
        temp.replace(self.browser_proxy.registry_file)

    def _write_registration(self, state: HyperVState) -> None:
        registrations = self._registrations()
        registrations[state.token] = {
            "host": state.guest_address,
            "port": state.ssh_port,
            "user": state.ssh_user,
            "identity_file": state.identity_file,
            "known_hosts_file": state.known_hosts_file,
            "callback_host": "127.0.0.1",
            "host_key_alias": state.host_key_alias or None,
            "environment": f"{self.name}/{self.instance}",
        }
        self._write_registrations(registrations)

    def _remove_registration(self, state: HyperVState) -> None:
        registrations = self._registrations()
        if registrations.pop(state.token, None) is not None:
            self._write_registrations(registrations)

    def _ensure_proxy_task(self) -> None:
        from pathlib import Path as StdPath

        from dda.utils.hyperv import HyperVError, run_powershell

        executable = StdPath(sys.executable)
        windowless = executable.with_name("pythonw.exe")
        if windowless.is_file():
            executable = windowless

        arguments = subprocess.list2cmdline(self.browser_proxy.daemon_command()[1:])
        # A task that is created from an elevated terminal is owned by the Administrators group and gives the user
        # read access only, so rewriting it on every start would fail without elevation. Leave it alone when it
        # already does what is wanted, and when elevated give the user full control of it so that later starts,
        # which need no elevation, can still manage it.
        script = """
$ErrorActionPreference = 'Stop'
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)

function Grant-Control {
    if (-not $isAdmin) { return }
    $service = New-Object -ComObject Schedule.Service
    $service.Connect()
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $service.GetFolder('\').GetTask($env:DDA_TASK).SetSecurityDescriptor("D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;FA;;;$sid)", 0)
}

$existing = Get-ScheduledTask -TaskName $env:DDA_TASK -ErrorAction SilentlyContinue
if ($existing) {
    $current = $existing.Actions | Select-Object -First 1
    $sameUser = $existing.Principal.UserId.EndsWith($env:USERNAME, [StringComparison]::OrdinalIgnoreCase)
    if ($sameUser -and $current.Execute -eq $env:DDA_EXE -and $current.Arguments -eq $env:DDA_ARGS) {
        Grant-Control
        'unchanged'
        return
    }
}
$action = New-ScheduledTaskAction -Execute $env:DDA_EXE -Argument $env:DDA_ARGS
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $env:DDA_TASK -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'Opens links from dda developer environments in the default browser' -Force | Out-Null
Grant-Control
'registered'
"""
        try:
            run_powershell(script, env={"DDA_EXE": str(executable), "DDA_ARGS": arguments, "DDA_TASK": PROXY_TASK_NAME})
        except HyperVError as e:
            # The task only brings the proxy back after a restart, which is no reason to stop the environment
            self.app.display_warning(
                f"Could not update the `{PROXY_TASK_NAME}` scheduled task, so the proxy may not start again after a "
                f"restart. Run `dda env dev start` from an administrator terminal to fix that. {e}"
            )

    @staticmethod
    def _remove_proxy_task() -> None:
        from dda.utils.hyperv import run_powershell

        run_powershell(
            f"Stop-ScheduledTask -TaskName '{PROXY_TASK_NAME}' -ErrorAction SilentlyContinue; "
            f"Unregister-ScheduledTask -TaskName '{PROXY_TASK_NAME}' -Confirm:$false -ErrorAction SilentlyContinue"
        )
