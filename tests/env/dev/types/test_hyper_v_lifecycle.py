# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
"""
The whole life of a `hyper-v` environment against a fake Hyper-V host (see `fake_hyperv.py`), the way the Linux
container tests run against a fake Docker. These run on every platform.
"""

from __future__ import annotations

import json

import msgspec
import pytest

from dda.env.dev.types.hyper_v import HyperV, HyperVConfig
from dda.env.models import EnvironmentState
from tests.env.dev.types.fake_hyperv import DEFAULT_SWITCH, MANAGED_SWITCH_NOTE

pytestmark = [pytest.mark.usefixtures("private_storage")]


class TestFirstStart:
    def test_prepares_the_guest_and_the_network(self, host):
        env = host.env()
        env.start()

        fake = host.fake
        switch = fake.switches["dda"]
        assert switch.notes == MANAGED_SWITCH_NOTE
        assert [a["switch"] for a in fake.vms["build"].adapters] == [DEFAULT_SWITCH, "dda"]

        (preparation,) = fake.guest_preparations
        assert preparation["user"] == "Administrator"
        assert preparation["args"]["network"]["address"].startswith(switch.host_address.rsplit(".", 1)[0])

        state = host.state(env)
        assert state.vm == "build"
        assert state.switch == "dda"
        assert state.nic_added is True
        assert state.stable_address == preparation["args"]["network"]["address"]
        assert state.guest_address == state.stable_address
        assert state.host_key_alias == "dda-default-build"

    def test_the_helper_is_told_where_the_proxy_is(self, host):
        env = host.env(forward_host=["login.example.com"])
        env.start()

        (preparation,) = host.fake.guest_preparations
        state = host.state(env)
        assert preparation["args"]["hosts"] == ["login.example.com"]
        (url, *_) = preparation["args"]["proxy_urls"]
        assert url == f"http://{state.host_address}:{env.browser_proxy_port}/open?token={state.token}"
        assert state.host_address == host.fake.switches["dda"].host_address

    def test_registers_the_guest_and_starts_the_proxy(self, host):
        env = host.env()
        env.start()

        state = host.state(env)
        registration = host.registrations(env)[state.token]
        assert registration["host"] == state.guest_address
        assert registration["user"] == "Administrator"
        assert registration["host_key_alias"] == state.host_key_alias
        assert registration["callback_host"] == "127.0.0.1"
        # The guest is refused until the proxy answers, so it is waited for, and a stale one is replaced
        host.proxy_starts.assert_called_once_with(wait=True, tokens=True)
        assert list(host.fake.scheduled_tasks) == ["dda-browser-proxy"]

    def test_openssh_is_installed_only_when_the_guest_has_none(self, host):
        host.env().start()
        host.installer.assert_called_once()
        (preparation,) = host.fake.guest_preparations
        assert preparation["args"]["msi"] is not None

        host.installer.reset_mock()
        guest = host.fake.vms["other"].guest
        guest.ssh_installed = True
        host.env(instance="second", vm="other").start()
        host.installer.assert_not_called()

    def test_the_guest_credential_is_asked_for_once_and_never_kept(self, host):
        env = host.env()
        env.start()

        assert host.prompts == ["Guest administrator user", "Password"]
        assert host.password not in (env.state_file.read_text(encoding="utf-8"))
        assert host.password not in json.dumps(host.registrations(env))

    def test_a_wrong_password_is_reported_and_nothing_is_saved(self, host, capsys):
        host.fake.vms["build"].guest.password = "something else"
        env = host.env()
        with pytest.raises(SystemExit):
            env.start()

        assert "password is incorrect" in capsys.readouterr().err
        assert host.state(env) is None
        assert host.registrations(env) == {}

    def test_creating_the_switch_needs_an_administrator(self, host, capsys):
        host.fake.admin = False
        env = host.env()
        with pytest.raises(SystemExit):
            env.start()

        assert "needs an administrator terminal" in capsys.readouterr().err
        assert host.fake.guest_preparations == []
        assert "dda" not in host.fake.switches

    def test_an_existing_switch_needs_no_administrator(self, host):
        host.fake.admin = False
        host.fake.add_switch("Domain", "192.168.61.1")
        env = host.env(switch="Domain")
        env.start()

        assert host.state(env).switch == "Domain"
        assert "dda" not in host.fake.switches
        assert not any(op.startswith("create-switch") for op in host.fake.operations)

    def test_a_switch_the_vm_is_already_on_is_used_when_none_is_given(self, host):
        host.fake.add_switch("Domain", "192.168.61.1")
        vm = host.fake.vms["build"]
        vm.adapters.append({"name": "Network Adapter", "switch": "Domain", "mac": "AAAAAAAAAAAA"})
        vm.guest.addresses["AAAAAAAAAAAA"] = "192.168.61.10"
        env = host.env()
        env.start()

        state = host.state(env)
        assert state.switch == "Domain"
        assert state.nic_added is False
        assert state.stable_address == "192.168.61.10"

    def test_a_switch_that_cannot_give_a_fixed_address_is_refused(self, host, capsys):
        host.fake.switches["External"] = type(host.fake.switches[DEFAULT_SWITCH])("External", "External")
        env = host.env(switch="External")
        with pytest.raises(SystemExit):
            env.start()

        assert "needs an Internal switch" in capsys.readouterr().err

    def test_a_running_generation_1_vm_cannot_get_an_adapter(self, host, capsys):
        host.fake.vms["build"].generation = 1
        env = host.env()
        with pytest.raises(SystemExit):
            env.start()

        assert "generation 1" in capsys.readouterr().err
        assert host.state(env) is None

    def test_a_vm_that_is_off_is_powered_on(self, host):
        host.fake.vms["build"].state = "Off"
        env = host.env()
        env.start()

        assert "power-on build" in host.fake.operations
        assert host.state(env).vm == "build"

    def test_the_adapter_is_attached_before_the_vm_is_turned_on(self, host):
        host.fake.vms["build"].state = "Off"
        env = host.env()
        env.start()

        operations = host.fake.operations
        assert operations.index("add-adapter build dda") < operations.index("power-on build")
        state = host.state(env)
        assert state.nic_added is True
        # The address Hyper-V assigned when the VM started is what the guest was configured for
        (preparation,) = host.fake.guest_preparations
        assert preparation["args"]["network"]["mac"] == host.fake.vms["build"].adapters[-1]["mac"] != ""

    def test_a_generation_1_vm_that_is_off_gets_its_adapter(self, host):
        vm = host.fake.vms["build"]
        vm.generation = 1
        vm.state = "Off"
        env = host.env()
        env.start()

        assert host.state(env).nic_added is True
        assert [a["switch"] for a in vm.adapters] == [DEFAULT_SWITCH, "dda"]

    def test_a_vm_is_chosen_from_a_list_when_none_is_named(self, host, capsys):
        env = host.env(vm=None)
        env.start()

        assert "Select a virtual machine" in host.prompts
        assert "1. build (Running)" in capsys.readouterr().out
        assert env.config.vm == "build"

    def test_a_guest_that_already_chose_a_browser_is_warned_about(self, host, capsys):
        host.fake.vms["build"].guest.user_choice = {"http": "MSEdgeHTM"}
        host.env().start()

        warning = capsys.readouterr().err
        assert "already chose a default browser (http -> MSEdgeHTM)" in warning
        assert "Settings > Apps > Default apps > DDA Browser and select Set default." in " ".join(warning.split())

    def test_a_missing_vm_is_reported(self, host, capsys):
        with pytest.raises(SystemExit):
            host.env(vm="nope").start()

        assert "not found: nope" in capsys.readouterr().err


class TestFailedFirstStart:
    """Nothing is recorded when preparing the guest fails, so what was added for it has to be undone."""

    def test_a_wrong_password_leaves_no_adapter_or_switch_behind(self, host):
        host.fake.vms["build"].guest.password = "something else"
        with pytest.raises(SystemExit):
            host.env().start()

        assert [a["switch"] for a in host.fake.vms["build"].adapters] == [DEFAULT_SWITCH]
        assert "dda" not in host.fake.switches

    def test_a_retry_after_a_wrong_password_still_owns_what_it_added(self, host):
        guest = host.fake.vms["build"].guest
        guest.password = "something else"
        env = host.env()
        with pytest.raises(SystemExit):
            env.start()

        guest.password = host.password
        env.start()
        assert host.state(env).nic_added is True

        env.remove()
        assert [a["switch"] for a in host.fake.vms["build"].adapters] == [DEFAULT_SWITCH]
        assert "dda" not in host.fake.switches

    def test_interrupting_the_password_prompt_undoes_it_too(self, host, mocker):
        mocker.patch("click.prompt", side_effect=KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            host.env().start()

        assert [a["switch"] for a in host.fake.vms["build"].adapters] == [DEFAULT_SWITCH]
        assert "dda" not in host.fake.switches

    def test_an_adapter_that_was_already_there_is_never_removed(self, host):
        host.fake.add_switch("Domain", "192.168.61.1")
        vm = host.fake.vms["build"]
        vm.adapters.append({"name": "Network Adapter", "switch": "Domain", "mac": "AAAAAAAAAAAA"})
        vm.guest.addresses["AAAAAAAAAAAA"] = "192.168.61.10"
        vm.guest.password = "something else"
        with pytest.raises(SystemExit):
            host.env(switch="Domain").start()

        assert [a["switch"] for a in vm.adapters] == [DEFAULT_SWITCH, "Domain"]
        assert "Domain" in host.fake.switches
        assert not any(op.startswith("remove-") for op in host.fake.operations)

    def test_a_vm_that_cannot_be_started_is_rolled_back_as_well(self, host, capsys):
        host.fake.vms["build"].state = "Off"
        host.fake.fail("Start-VM", "Hyper-V could not start it")
        with pytest.raises(SystemExit):
            host.env().start()

        assert "could not start it" in capsys.readouterr().err
        assert [a["switch"] for a in host.fake.vms["build"].adapters] == [DEFAULT_SWITCH]
        assert "dda" not in host.fake.switches


class TestLaterStarts:
    @pytest.fixture
    def started(self, host):
        env = host.env()
        env.start()
        host.fake.operations.clear()
        host.fake.guest_preparations.clear()
        host.prompts.clear()
        host.proxy_starts.reset_mock()
        return env

    def test_reuses_the_key_without_asking_for_anything(self, host, started):
        before = host.state(started)
        started.start()

        assert host.prompts == []
        assert host.fake.guest_preparations == []
        assert host.fake.helper_refreshes == []
        assert host.state(started).token == before.token
        host.proxy_starts.assert_called_once()

    def test_an_unchanged_forward_list_does_not_touch_the_guest(self, host, started):
        host.env(forward_host=[]).start()

        assert host.fake.helper_refreshes == []
        assert started is not None

    def test_changing_the_forward_list_updates_the_helper_over_ssh(self, host, started):
        env = host.env(forward_host=["a.example.com", "b.example.com"])
        env.start()

        (refresh,) = host.fake.helper_refreshes
        assert refresh["hosts"] == ["a.example.com", "b.example.com"]
        assert host.fake.guest_preparations == []
        assert host.state(env).forward_host == ["a.example.com", "b.example.com"]
        assert started is not None

    def test_follows_the_guest_to_a_new_address(self, host, started):
        vm = host.fake.vms["build"]
        old = host.state(started).guest_address
        # The fixed address was lost and the guest is only reachable on its other adapter
        vm.guest.addresses = {mac: ip for mac, ip in vm.guest.addresses.items() if ip != old}
        started.start()

        # The fixed address is configured again
        assert host.state(started).guest_address == old
        assert host.fake.guest_preparations == []

    def test_powers_the_vm_on_and_goes_on(self, host, started):
        host.fake.vms["build"].state = "Off"
        started.start()

        assert host.fake.operations.count("power-on build") == 1
        assert host.fake.guest_preparations == []

    def test_a_key_that_stopped_working_means_preparing_again(self, host, started, capsys):
        old = host.state(started)
        host.fake.vms["build"].guest.authorized_keys.clear()
        started.start()

        assert "needs to be prepared again" in capsys.readouterr().err
        assert len(host.fake.guest_preparations) == 1
        new = host.state(started)
        assert new.token != old.token
        # What was registered for the old token is gone, and the adapter dda added is still remembered
        assert list(host.registrations(started)) == [new.token]
        assert new.nic_added is True
        assert new.switch == "dda"

    def test_moving_to_another_vm_undoes_the_network_of_the_first(self, host, started):
        old = host.state(started)
        env = host.env(vm="other")
        env.start()

        assert "remove-adapter build dda" in host.fake.operations
        assert [a["switch"] for a in host.fake.vms["build"].adapters] == [DEFAULT_SWITCH]
        state = host.state(env)
        assert state.vm == "other"
        assert old.token not in host.registrations(env)
        assert list(host.registrations(env)) == [state.token]
        # The switch is still used by the new VM
        assert "dda" in host.fake.switches
        assert state.nic_added is True

    def test_moving_to_another_switch_undoes_the_adapter_on_the_first(self, host, started):
        assert host.state(started).switch == "dda"
        host.fake.add_switch("Lab", "10.99.0.1")
        env = host.env(switch="Lab")
        env.start()

        assert "remove-adapter build dda" in host.fake.operations
        assert "remove-switch dda" in host.fake.operations
        assert host.state(env).switch == "Lab"
        assert "dda" not in host.fake.switches

    def test_stop_disables_forwarding_and_start_enables_it_again(self, host, started):
        token = host.state(started).token
        started.stop()

        assert host.registrations(started) == {}
        assert started.status().state == EnvironmentState.STOPPED
        assert host.fake.vms["build"].state == "Running"

        started.start()
        assert list(host.registrations(started)) == [token]
        assert host.fake.guest_preparations == []
        assert started.status().state == EnvironmentState.STARTED

    def test_status_follows_the_vm(self, host, started):
        assert started.status().state == EnvironmentState.STARTED

        host.fake.vms["build"].state = "Off"
        status = started.status()
        assert status.state == EnvironmentState.STOPPED
        assert status.info == "VM is Off"

        del host.fake.vms["build"]
        assert started.status().state == EnvironmentState.UNKNOWN

    def test_a_second_environment_gets_its_own_fixed_address(self, host, started):
        second = host.env(instance="second", vm="other")
        second.start()

        first_address = host.state(started).stable_address
        second_address = host.state(second).stable_address
        assert first_address != second_address
        assert second_address.rsplit(".", 1)[0] == first_address.rsplit(".", 1)[0]
        assert len(host.registrations(second)) == 2


class TestRemove:
    def test_undoes_what_dda_added_and_nothing_else(self, host):
        env = host.env()
        env.start()
        env.remove()

        fake = host.fake
        assert [a["switch"] for a in fake.vms["build"].adapters] == [DEFAULT_SWITCH]
        assert "dda" not in fake.switches
        assert fake.scheduled_tasks == {}
        assert not env.state_file.exists()
        assert not env.key_path.exists()
        assert host.registrations(env) == {}
        assert fake.vms["build"].state == "Running"

    def test_a_switch_that_dda_did_not_create_is_never_removed(self, host):
        host.fake.add_switch("Domain", "192.168.61.1")
        env = host.env(switch="Domain")
        env.start()
        env.remove()

        assert "Domain" in host.fake.switches
        assert not any(op.startswith("remove-switch") for op in host.fake.operations)
        # The adapter dda attached is still removed
        assert [a["switch"] for a in host.fake.vms["build"].adapters] == [DEFAULT_SWITCH]

    def test_the_switch_stays_while_another_vm_uses_it(self, host):
        first = host.env()
        first.start()
        second = host.env(instance="second", vm="other")
        second.start()

        first.remove()
        assert "dda" in host.fake.switches
        # Another environment still needs the proxy task
        assert host.fake.scheduled_tasks

        second.remove()
        assert "dda" not in host.fake.switches
        assert host.fake.scheduled_tasks == {}

    def test_a_failure_to_remove_the_network_is_a_warning(self, host, capsys):
        env = host.env()
        env.start()
        host.fake.fail("Remove-VMNetworkAdapter", "Hyper-V said no")
        env.remove()

        assert "Could not remove the network" in capsys.readouterr().err
        assert not env.state_file.exists()

    def test_a_failure_to_remove_the_task_is_a_warning(self, host, capsys):
        env = host.env()
        env.start()
        host.fake.fail("Unregister-ScheduledTask", "access is denied")
        env.remove()

        assert "scheduled task" in capsys.readouterr().err
        assert not env.state_file.exists()

    def test_removing_an_environment_that_never_started_is_fine(self, host):
        host.env().remove()


class TestOlderEnvironments:
    def test_known_hosts_keyed_by_address_is_migrated_to_an_alias(self, host):
        env = host.env()
        env.start()
        env.stop()

        state = host.state(env)
        old = msgspec.structs.replace(state, host_key_alias="", guest_name="")
        env._save_state(old)  # noqa: SLF001
        env.known_hosts_path.write_text(f"{state.guest_address} ssh-ed25519 AAAAKEY\n", encoding="utf-8")

        env.start()

        migrated = host.state(env)
        assert migrated.host_key_alias == "dda-default-build"
        assert migrated.guest_name == "BUILD"
        assert env.known_hosts_path.read_text(encoding="utf-8") == "dda-default-build ssh-ed25519 AAAAKEY\n"
        assert host.registrations(env)[migrated.token]["host_key_alias"] == "dda-default-build"


class TestDownloadingOpenSsh:
    @pytest.fixture
    def env(self, app):
        # Not the `host` fixture, which replaces the download
        return HyperV(app=app, name="hyper-v", instance="default", config=HyperVConfig(vm="build"))

    @pytest.fixture
    def installer(self, mocker, env):  # noqa: ARG002
        import hashlib

        content = b"msi"
        mocker.patch("dda.env.dev.types.hyper_v.OPENSSH_MSI_SHA256", hashlib.sha256(content).hexdigest())
        return content

    def test_downloads_once_and_checks_the_checksum(self, env, installer, mocker):
        response = mocker.MagicMock()
        response.__enter__.return_value.read.return_value = installer
        urlopen = mocker.patch("urllib.request.urlopen", return_value=response)

        first = env._fetch_openssh_installer()  # noqa: SLF001
        second = env._fetch_openssh_installer()  # noqa: SLF001

        assert first == second
        assert first.read_bytes() == installer
        urlopen.assert_called_once()

    def test_a_download_that_does_not_match_is_refused_and_not_kept(self, env, installer, mocker):  # noqa: ARG002
        from dda.utils.hyperv import HyperVError

        response = mocker.MagicMock()
        response.__enter__.return_value.read.return_value = b"tampered"
        mocker.patch("urllib.request.urlopen", return_value=response)

        with pytest.raises(HyperVError, match="Checksum mismatch"):
            env._fetch_openssh_installer()  # noqa: SLF001
        assert list(env.app.config.storage.join("downloads").cache.glob("*")) == []

    def test_a_network_failure_is_an_ordinary_error(self, env, installer, mocker):  # noqa: ARG002
        import urllib.error

        from dda.utils.hyperv import HyperVError

        mocker.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline"))
        with pytest.raises(HyperVError, match="Could not download"):
            env._fetch_openssh_installer()  # noqa: SLF001

    def test_a_damaged_copy_in_the_cache_is_replaced(self, env, installer, mocker):
        cache = env.app.config.storage.join("downloads").cache
        cache.ensure_dir()
        (cache / "OpenSSH-Win64-v10.4.0.0.msi").write_bytes(b"damaged")
        response = mocker.MagicMock()
        response.__enter__.return_value.read.return_value = installer
        mocker.patch("urllib.request.urlopen", return_value=response)

        assert env._fetch_openssh_installer().read_bytes() == installer  # noqa: SLF001


class TestGuestProblems:
    def test_a_guest_address_outside_the_switch_is_refused(self, host, capsys):
        # The guest keeps an address that someone set up by hand on the adapter
        host.fake.vms["build"].guest.addresses["00155D000011"] = "10.99.99.9"
        original = host.fake._configure_address  # noqa: SLF001
        host.fake._configure_address = lambda vm, network: {  # noqa: SLF001
            **original(vm, network),
            "address": "10.99.99.9",
        }
        with pytest.raises(SystemExit):
            host.env().start()

        assert "outside the switch network" in capsys.readouterr().err

    def test_an_address_that_is_not_an_address_is_refused(self, host, capsys):
        host.fake._configure_address = lambda vm, network: {"address": "not-an-ip", "changed": True}  # noqa: ARG005, SLF001
        with pytest.raises(SystemExit):
            host.env().start()

        assert "outside the switch network" in capsys.readouterr().err
