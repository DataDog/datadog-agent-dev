# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import hashlib
import json
import shutil
import sys

import pytest

from dda.env.dev.interface import DeveloperEnvironmentInterface
from dda.env.dev.types.hyper_v import (
    OPENSSH_MSI_NAME,
    OPENSSH_MSI_SHA256,
    OPENSSH_MSI_URL,
    HyperV,
    HyperVConfig,
    HyperVState,
    NetworkPlan,
    bootstrap_script,
    format_known_hosts,
    helper_digest,
    helper_refresh_script,
    helper_source,
    network_script,
    proxy_url,
    proxy_urls,
    slug,
    verify_sha256,
)
from dda.env.models import EnvironmentState, EnvironmentStatus
from dda.utils.hyperv import (
    VM,
    Adapter,
    HyperVError,
    Switch,
    choose_subnet,
    explain_error,
    parse_vms,
    run_powershell,
)


def _adapter(switch, ips, *, volatile=False, mac=""):
    return {"switch": switch, "volatile": volatile, "ips": ips, "mac": mac}


def test_parse_vms_orders_stable_addresses_first():
    output = json.dumps([
        {
            "name": "A",
            "state": "Running",
            "adapters": [
                _adapter("Default Switch", ["172.18.65.1"], volatile=True, mac="00155D000001"),
                _adapter("Domain", ["192.168.61.10"], mac="00155D000002"),
            ],
        },
        {"name": "B", "state": "Off", "adapters": []},
    ])
    assert parse_vms(output) == [
        VM(
            "A",
            "Running",
            ("192.168.61.10", "172.18.65.1"),
            ("172.18.65.1",),
            ("Default Switch", "Domain"),
            (
                Adapter("Default Switch", "00155D000001", True, ("172.18.65.1",)),
                Adapter("Domain", "00155D000002", False, ("192.168.61.10",)),
            ),
        ),
        VM("B", "Off", ()),
    ]


def test_parse_vms_single_object_and_empty():
    output = json.dumps({"name": "A", "state": "Running", "adapters": _adapter("Domain", "10.0.0.2")})
    assert parse_vms(output) == [
        VM("A", "Running", ("10.0.0.2",), (), ("Domain",), (Adapter("Domain", "", False, ("10.0.0.2",)),))
    ]
    assert parse_vms("  ") == []


def test_parse_vms_older_shape_without_switch_details():
    assert parse_vms('[{"name":"A","state":"Running","ips":["10.0.0.2"]}]') == [VM("A", "Running", ("10.0.0.2",))]


def test_known_hosts_uses_key_type_and_blob_only():
    content = format_known_hosts(["10.0.0.2", "10.0.1.2"], ["ssh-ed25519 AAAA host-comment"])
    assert content == "10.0.0.2 ssh-ed25519 AAAA\n10.0.1.2 ssh-ed25519 AAAA\n"


def test_known_hosts_non_default_port():
    assert format_known_hosts(["10.0.0.2"], ["ssh-rsa BBBB"], port=2222) == "[10.0.0.2]:2222 ssh-rsa BBBB\n"


def test_proxy_url_carries_token():
    assert (
        proxy_url(host_address="172.18.64.1", proxy_port=4242, token="abc") == "http://172.18.64.1:4242/open?token=abc"
    )


def test_helper_source_is_self_contained():
    source = helper_source()
    assert 'AssemblyTitle("DDA Browser")' in source
    assert "helper.conf" in source
    assert "@@" not in source


def test_digest_changes_with_everything_the_guest_embeds():
    def digest(urls=("http://a:1/open?token=t",), hosts=()):
        return helper_digest(urls=list(urls), hosts=list(hosts))

    base = digest()
    assert base == digest()
    assert base != digest(urls=("http://b:1/open?token=t",))
    assert base != digest(urls=("http://a:1/open?token=t", "http://b:1/open?token=t"))
    assert base != digest(hosts=["*.example.com"])


def test_digest_ignores_host_order():
    first = helper_digest(urls=["u"], hosts=["a.com", "b.com"])
    assert first == helper_digest(urls=["u"], hosts=["b.com", "a.com"])


def test_proxy_urls_keep_order():
    assert proxy_urls(hosts=["h1", "h2"], proxy_port=9, token="t") == [
        "http://h1:9/open?token=t",
        "http://h2:9/open?token=t",
    ]


def test_slug_is_safe_for_known_hosts():
    assert slug("Windows Server 2022") == "Windows-Server-2022"


class TestProxyHosts:
    def test_stable_then_name_then_default_switch_address(self, mocker):
        mocker.patch("socket.gethostname", return_value="HOST")
        mocker.patch(
            "dda.utils.hyperv.host_address_toward",
            side_effect=lambda ip: {"192.168.61.10": "192.168.61.1", "172.18.65.1": "172.18.64.1"}[ip],
        )
        vm = VM("A", "Running", ("192.168.61.10", "172.18.65.1"), ("172.18.65.1",), ("Domain", "Default Switch"))
        assert HyperV._proxy_hosts(vm) == ["192.168.61.1", "HOST.mshome.net", "172.18.64.1"]  # noqa: SLF001

    def test_no_name_candidate_without_the_default_switch(self, mocker):
        mocker.patch("dda.utils.hyperv.host_address_toward", return_value="192.168.61.1")
        vm = VM("A", "Running", ("192.168.61.10",), (), ("Domain",))
        assert HyperV._proxy_hosts(vm) == ["192.168.61.1"]  # noqa: SLF001


class TestChooseGuestAddress:
    def test_prefers_a_reachable_stable_address(self, mocker):
        mocker.patch("dda.utils.hyperv.find_reachable_address", side_effect=lambda ips: ips[0] if ips else None)
        vm = VM("A", "Running", ("192.168.61.10", "172.18.65.1"), ("172.18.65.1",))
        assert HyperV._choose_guest_address(vm, "GUEST") == "192.168.61.10"  # noqa: SLF001

    def test_uses_the_name_on_the_default_switch(self, mocker):
        mocker.patch("dda.utils.hyperv.find_reachable_address", return_value=None)
        mocker.patch("dda.utils.hyperv.can_connect", return_value=True)
        vm = VM("A", "Running", ("172.18.65.1",), ("172.18.65.1",))
        assert HyperV._choose_guest_address(vm, "GUEST") == "GUEST.mshome.net"  # noqa: SLF001

    def test_falls_back_to_the_default_switch_address(self, mocker):
        mocker.patch(
            "dda.utils.hyperv.find_reachable_address",
            side_effect=lambda ips: ips[0] if ips == ["172.18.65.1"] else None,
        )
        mocker.patch("dda.utils.hyperv.can_connect", return_value=False)
        vm = VM("A", "Running", ("172.18.65.1",), ("172.18.65.1",))
        assert HyperV._choose_guest_address(vm, "GUEST") == "172.18.65.1"  # noqa: SLF001

    def test_nothing_reachable(self, mocker):
        mocker.patch("dda.utils.hyperv.find_reachable_address", return_value=None)
        mocker.patch("dda.utils.hyperv.can_connect", return_value=False)
        assert HyperV._choose_guest_address(VM("A", "Running", ()), "GUEST") is None  # noqa: SLF001


def test_refresh_script_embeds_input_with_quotes_escaped():
    script = helper_refresh_script({"source": "it's", "proxy_url": "u", "hosts": ["*.example.com"]})
    assert "it''s" in script
    assert "*.example.com" in script
    assert "Install-DdaHelper $a" in script


def test_verify_sha256(tmp_path):
    path = tmp_path / "file.bin"
    path.write_bytes(b"data")
    verify_sha256(path, hashlib.sha256(b"data").hexdigest())
    with pytest.raises(OSError, match="Checksum mismatch"):
        verify_sha256(path, "0" * 64)


def test_pinned_installer_is_consistent():
    assert OPENSSH_MSI_URL.endswith(f"/{OPENSSH_MSI_NAME}")
    assert len(OPENSSH_MSI_SHA256) == 64


class TestChooseSubnet:
    def test_first_free_private_network(self):
        assert choose_subnet(["192.168.1.0/24"]) == ("10.213.1.1", "10.213.1.2", 24)

    def test_skips_networks_that_overlap_what_the_host_uses(self):
        used = ["10.213.1.0/24", "10.213.2.5/24", "0.0.0.0/0", "10.213.3.7/32"]
        assert choose_subnet(used) == ("10.213.3.1", "10.213.3.2", 24)

    def test_a_large_corporate_route_moves_on_to_another_range(self):
        host, guest, prefix = choose_subnet(["10.0.0.0/8"])
        assert (host, guest, prefix) == ("172.29.1.1", "172.29.1.2", 24)

    def test_default_route_and_garbage_are_ignored(self):
        assert choose_subnet(["0.0.0.0/0", "not-a-network"]) == ("10.213.1.1", "10.213.1.2", 24)

    def test_nothing_free(self):
        used = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
        with pytest.raises(HyperVError, match="free private subnet"):
            choose_subnet(used)


@pytest.fixture
def env(app, private_storage):  # noqa: ARG001
    return HyperV(app=app, name="hyper-v", instance="default", config=HyperVConfig())


def _plan(**overrides):
    values = {
        "switch": "dda",
        "created": False,
        "nic_added": False,
        "mac": "00155D000003",
        "host_address": "10.213.1.1",
        "guest_address": "10.213.1.2",
        "prefix": 24,
    }
    return NetworkPlan(**{**values, **overrides})


class TestEnsureNetwork:
    @pytest.fixture
    def hyperv(self, mocker):
        return {
            "get_switch": mocker.patch("dda.utils.hyperv.get_switch"),
            "create": mocker.patch("dda.utils.hyperv.create_internal_switch"),
            "adapter": mocker.patch("dda.utils.hyperv.ensure_vm_adapter", return_value=("00155D000003", True)),
            "used": mocker.patch("dda.utils.hyperv.used_ipv4_networks", return_value=[]),
            "list_vms": mocker.patch("dda.utils.hyperv.list_vms", return_value=[]),
            "is_admin": mocker.patch("dda.utils.hyperv.is_admin", return_value=True),
        }

    def test_creates_the_default_switch_when_nothing_is_configured(self, env, hyperv):
        hyperv["get_switch"].return_value = None
        plan = env._ensure_network(VM("vm", "Running", ()))  # noqa: SLF001

        hyperv["create"].assert_called_once_with("dda", "10.213.1.1", 24)
        hyperv["adapter"].assert_called_once_with("vm", "dda")
        assert plan == NetworkPlan("dda", True, True, "00155D000003", "10.213.1.1", "10.213.1.2", 24)

    def test_uses_an_existing_switch_as_is(self, env, hyperv):
        env.config.switch = "Domain"
        hyperv["get_switch"].return_value = Switch("Domain", "Internal", "192.168.61.1", 24)
        hyperv["adapter"].return_value = ("00155D3C3339", False)
        plan = env._ensure_network(VM("vm", "Running", ()))  # noqa: SLF001

        hyperv["create"].assert_not_called()
        assert plan == NetworkPlan("Domain", False, False, "00155D3C3339", "192.168.61.1", "192.168.61.2", 24)

    def test_creates_a_configured_switch_that_does_not_exist(self, env, hyperv):
        env.config.switch = "lab"
        hyperv["get_switch"].return_value = None
        env._ensure_network(VM("vm", "Running", ()))  # noqa: SLF001
        assert hyperv["create"].call_args.args[0] == "lab"

    def test_creating_a_switch_needs_an_administrator(self, env, hyperv):
        hyperv["get_switch"].return_value = None
        hyperv["is_admin"].return_value = False
        with pytest.raises(HyperVError, match="administrator terminal"):
            env._ensure_network(VM("vm", "Running", ()))  # noqa: SLF001

        hyperv["create"].assert_not_called()
        hyperv["adapter"].assert_not_called()

    def test_using_an_existing_switch_does_not_need_an_administrator(self, env, hyperv):
        env.config.switch = "Domain"
        hyperv["is_admin"].return_value = False
        hyperv["get_switch"].return_value = Switch("Domain", "Internal", "192.168.61.1", 24)
        hyperv["adapter"].return_value = ("00155D3C3339", False)

        env._ensure_network(VM("vm", "Running", ()))  # noqa: SLF001

        hyperv["create"].assert_not_called()

    def test_rejects_a_switch_that_is_not_internal(self, env, hyperv):
        env.config.switch = "Wired"
        hyperv["get_switch"].return_value = Switch("Wired", "External", None, None)
        with pytest.raises(HyperVError, match="Internal"):
            env._ensure_network(VM("vm", "Running", ()))  # noqa: SLF001

        hyperv["adapter"].assert_not_called()

    def test_rejects_a_switch_without_a_host_address(self, env, hyperv):
        env.config.switch = "lab"
        hyperv["get_switch"].return_value = Switch("lab", "Internal", None, None)
        with pytest.raises(HyperVError, match="no IPv4 address"):
            env._ensure_network(VM("vm", "Running", ()))  # noqa: SLF001


class TestResolveSwitchName:
    def test_configured_wins(self, env):
        env.config.switch = "lab"
        assert env._resolve_switch_name(VM("vm", "Running", ())) == "lab"  # noqa: SLF001

    def test_reuses_a_fixed_subnet_switch_the_vm_is_already_on(self, env, mocker):
        mocker.patch("dda.utils.hyperv.get_switch", return_value=Switch("Domain", "Internal", "192.168.61.1", 24))
        vm = VM(
            "vm",
            "Running",
            (),
            (),
            ("Default Switch", "Domain"),
            (Adapter("Default Switch", "m1", True, ()), Adapter("Domain", "m2", False, ("192.168.61.10",))),
        )
        assert env._resolve_switch_name(vm) == "Domain"  # noqa: SLF001

    def test_the_default_switch_is_never_reused(self, env, mocker):
        get_switch = mocker.patch("dda.utils.hyperv.get_switch")
        vm = VM("vm", "Running", (), (), ("Default Switch",), (Adapter("Default Switch", "m1", True, ()),))
        assert env._resolve_switch_name(vm) == "dda"  # noqa: SLF001
        get_switch.assert_not_called()

    def test_an_external_switch_is_not_a_fixed_subnet(self, env, mocker):
        mocker.patch("dda.utils.hyperv.get_switch", return_value=Switch("Wired", "External", "10.0.0.5", 24))
        vm = VM("vm", "Running", (), (), ("Wired",), (Adapter("Wired", "m1", False, ("10.0.0.9",)),))
        assert env._resolve_switch_name(vm) == "dda"  # noqa: SLF001

    def test_remembers_the_switch_used_before(self, env):
        env._save_state(  # noqa: SLF001
            HyperVState(
                vm="vm",
                guest_address="g",
                host_address="h",
                ssh_user="u",
                token="t",
                identity_file="i",
                known_hosts_file="k",
                switch="lab",
            )
        )
        assert env._resolve_switch_name(VM("vm", "Running", ())) == "lab"  # noqa: SLF001


class TestCheckGuestNetwork:
    def test_accepts_an_address_in_the_switch_network(self):
        assert HyperV._check_guest_network(_plan(), {"address": "10.213.1.50"}) == "10.213.1.50"  # noqa: SLF001

    def test_rejects_an_address_outside_the_switch_network(self):
        with pytest.raises(HyperVError, match="outside the switch network"):
            HyperV._check_guest_network(_plan(), {"address": "192.168.5.5"})  # noqa: SLF001

    @pytest.mark.parametrize("result", [None, {}, {"address": ""}, "text"])
    def test_rejects_a_missing_report(self, result):
        with pytest.raises(HyperVError, match="did not report"):
            HyperV._check_guest_network(_plan(), result)  # noqa: SLF001


class TestGuestAddressPreference:
    def test_the_fixed_address_wins_when_it_answers(self, mocker):
        mocker.patch("dda.utils.hyperv.can_connect", return_value=True)
        vm = VM("vm", "Running", ("192.168.61.10",))
        assert HyperV._choose_guest_address(vm, "G", "10.213.1.2") == "10.213.1.2"  # noqa: SLF001

    def test_falls_back_when_it_does_not(self, mocker):
        mocker.patch("dda.utils.hyperv.can_connect", return_value=False)
        mocker.patch("dda.utils.hyperv.find_reachable_address", side_effect=lambda ips: ips[0] if ips else None)
        vm = VM("vm", "Running", ("192.168.61.10",))
        assert HyperV._choose_guest_address(vm, "G", "10.213.1.2") == "192.168.61.10"  # noqa: SLF001

    def test_the_hosts_fixed_address_is_the_first_candidate_for_the_helper(self, mocker):
        mocker.patch("dda.utils.hyperv.host_address_toward", return_value="172.18.64.1")
        mocker.patch("socket.gethostname", return_value="HOST")
        vm = VM("vm", "Running", ("172.18.65.1",), ("172.18.65.1",))
        assert HyperV._proxy_hosts(vm, "10.213.1.1") == [  # noqa: SLF001
            "10.213.1.1",
            "HOST.mshome.net",
            "172.18.64.1",
        ]


def test_network_script_carries_its_input_and_the_function():
    script = network_script({"mac": "00-15", "address": "10.0.0.2", "prefix": 24})
    assert "function Set-DdaGuestAddress" in script
    assert "10.0.0.2" in script
    assert script.rstrip().endswith("-Compress")


def test_bootstrap_inlines_both_functions():
    script = bootstrap_script()
    assert "function Install-DdaHelper" in script
    assert "function Set-DdaGuestAddress" in script
    assert "@@" not in script


class TestRemoveNetwork:
    def _state(self, **overrides):
        values = {
            "vm": "vm",
            "guest_address": "g",
            "host_address": "h",
            "ssh_user": "u",
            "token": "t",
            "identity_file": "i",
            "known_hosts_file": "k",
            "switch": "dda",
        }
        return HyperVState(**{**values, **overrides})

    def test_undoes_only_what_dda_added(self, env, mocker):
        remove_adapter = mocker.patch("dda.utils.hyperv.remove_vm_adapter")
        remove_switch = mocker.patch("dda.utils.hyperv.remove_switch_if_unused", return_value=True)
        env._remove_network(self._state(nic_added=True))  # noqa: SLF001

        remove_adapter.assert_called_once_with("vm", "dda")
        remove_switch.assert_called_once_with("dda")

    def test_leaves_an_adapter_the_user_added(self, env, mocker):
        remove_adapter = mocker.patch("dda.utils.hyperv.remove_vm_adapter")
        mocker.patch("dda.utils.hyperv.remove_switch_if_unused", return_value=False)
        env._remove_network(self._state(switch="Domain"))  # noqa: SLF001

        remove_adapter.assert_not_called()

    def test_any_environment_may_remove_a_switch_dda_owns(self, env, mocker):
        # This environment did not create the switch or attach an adapter, yet it may remove it once unused
        remove_switch = mocker.patch("dda.utils.hyperv.remove_switch_if_unused", return_value=True)
        env._remove_network(self._state(switch="dda", nic_added=False))  # noqa: SLF001

        remove_switch.assert_called_once_with("dda")

    def test_a_failure_is_a_warning_not_an_error(self, env, mocker, capsys):
        mocker.patch("dda.utils.hyperv.remove_vm_adapter", side_effect=HyperVError("busy"))
        env._remove_network(self._state(nic_added=True))  # noqa: SLF001

        warning = capsys.readouterr().err
        assert "Could not remove the network that was added for this environment" in warning
        assert "busy" in warning


def test_start_moving_to_another_switch_undoes_what_was_added_for_the_old_one(env, mocker):
    old = HyperVState(
        vm="vm",
        guest_address="10.213.1.2",
        host_address="h",
        ssh_user="u",
        token="t",
        identity_file="i",
        known_hosts_file="k",
        switch="dda",
        nic_added=True,
    )
    vm = VM("vm", "Running", ("192.168.61.10",), (), ("Domain",))
    plan = _plan(switch="Domain", host_address="192.168.61.1", guest_address="192.168.61.2")
    mocker.patch.object(HyperV, "_check_host")
    mocker.patch.object(HyperV, "_select_vm", return_value=vm)
    mocker.patch.object(HyperV, "_ensure_network", return_value=plan)
    mocker.patch("dda.utils.hyperv.find_vm", return_value=vm)
    mocker.patch.object(HyperV, "_load_state", return_value=old)
    mocker.patch.object(HyperV, "_reconnect", return_value=old)
    for name in ("_save_state", "_write_registration", "_ensure_proxy_task"):
        mocker.patch.object(HyperV, name)
    mocker.patch.object(HyperV, "ensure_browser_proxy_started")
    remove = mocker.patch.object(HyperV, "_remove_network")

    env.start()

    remove.assert_called_once_with(old)
    assert (old.switch, old.nic_added) == ("Domain", False)


class TestAllocateGuestAddress:
    def _state(self, vm, address, switch="dda"):
        return HyperVState(
            vm=vm,
            guest_address=address,
            host_address="h",
            ssh_user="u",
            token=f"t-{vm}",
            identity_file="i",
            known_hosts_file="k",
            switch=switch,
            stable_address=address,
        )

    def test_first_address_after_the_host(self, env, mocker):
        mocker.patch("dda.utils.hyperv.list_vms", return_value=[])
        assert env._allocate_guest_address(VM("a", "Running", ()), "dda", "10.213.1.1", 24) == "10.213.1.2"  # noqa: SLF001

    def test_skips_addresses_other_vms_report_on_the_switch(self, env, mocker):
        other = VM("b", "Running", (), (), ("dda",), (Adapter("dda", "m", False, ("10.213.1.2", "10.213.1.3")),))
        elsewhere = VM("c", "Running", (), (), ("Domain",), (Adapter("Domain", "m", False, ("10.213.1.4",)),))
        mocker.patch("dda.utils.hyperv.list_vms", return_value=[other, elsewhere])
        # .4 belongs to a different switch, so it is still free
        assert env._allocate_guest_address(VM("a", "Running", ()), "dda", "10.213.1.1", 24) == "10.213.1.4"  # noqa: SLF001

    def test_the_vm_does_not_conflict_with_itself(self, env, mocker):
        itself = VM("A", "Running", (), (), ("dda",), (Adapter("dda", "m", False, ("10.213.1.2",)),))
        mocker.patch("dda.utils.hyperv.list_vms", return_value=[itself])
        assert env._allocate_guest_address(VM("a", "Running", ()), "dda", "10.213.1.1", 24) == "10.213.1.2"  # noqa: SLF001

    def test_skips_addresses_recorded_by_other_environments(self, env, mocker):
        mocker.patch("dda.utils.hyperv.list_vms", return_value=[])
        # A stopped VM reports no addresses, but its environment remembers the one it was given
        other = HyperV(app=env.app, name="hyper-v", instance="other", config=HyperVConfig())
        other._save_state(self._state("b", "10.213.1.2"))  # noqa: SLF001
        unrelated = HyperV(app=env.app, name="hyper-v", instance="third", config=HyperVConfig())
        unrelated._save_state(self._state("c", "10.213.1.3", switch="Domain"))  # noqa: SLF001

        assert env._allocate_guest_address(VM("a", "Off", ()), "dda", "10.213.1.1", 24) == "10.213.1.3"  # noqa: SLF001

    def test_a_full_network(self, env, mocker):
        other = VM("b", "Running", (), (), ("dda",), (Adapter("dda", "m", False, ("10.213.1.2",)),))
        mocker.patch("dda.utils.hyperv.list_vms", return_value=[other])
        with pytest.raises(HyperVError, match="no free address"):
            env._allocate_guest_address(VM("a", "Running", ()), "dda", "10.213.1.1", 30)  # noqa: SLF001


class TestManagedSwitches:
    def test_the_marker_is_what_get_switch_reports(self, mocker):
        from dda.utils.hyperv import MANAGED_SWITCH_NOTE, get_switch

        mocker.patch(
            "dda.utils.hyperv.run_powershell",
            return_value=json.dumps({
                "name": "dda",
                "type": "Internal",
                "host_address": "10.0.0.1",
                "prefix": 24,
                "notes": MANAGED_SWITCH_NOTE,
            }),
        )
        assert get_switch("dda").managed is True

        mocker.patch(
            "dda.utils.hyperv.run_powershell",
            return_value=json.dumps({
                "name": "Domain",
                "type": "Internal",
                "host_address": "10.0.0.1",
                "prefix": 24,
                "notes": "",
            }),
        )
        assert get_switch("Domain").managed is False

    def test_new_switches_are_created_with_the_marker(self, mocker):
        from dda.utils.hyperv import MANAGED_SWITCH_NOTE, create_internal_switch

        run = mocker.patch("dda.utils.hyperv.run_powershell")
        create_internal_switch("dda", "10.0.0.1", 24)

        assert run.call_args.kwargs["env"]["DDA_NOTE"] == MANAGED_SWITCH_NOTE
        assert "-Notes $env:DDA_NOTE" in run.call_args.args[0]

    def test_removal_is_guarded_by_the_marker_in_the_script_itself(self, mocker):
        from dda.utils.hyperv import MANAGED_SWITCH_NOTE, remove_switch_if_unused

        run = mocker.patch("dda.utils.hyperv.run_powershell", return_value="not-managed")
        assert remove_switch_if_unused("Domain") is False

        script = run.call_args.args[0]
        assert run.call_args.kwargs["env"]["DDA_NOTE"] == MANAGED_SWITCH_NOTE
        # The marker check comes before anything is deleted
        assert script.index("$switch.Notes -ne $env:DDA_NOTE") < script.index("Remove-VMSwitch")

    @pytest.mark.parametrize(("output", "removed"), [("removed", True), ("in-use", False), ("missing", False)])
    def test_removal_result(self, mocker, output, removed):
        from dda.utils.hyperv import remove_switch_if_unused

        mocker.patch("dda.utils.hyperv.run_powershell", return_value=output)
        assert remove_switch_if_unused("dda") is removed


class TestLaunchGui:
    def _state(self):
        return HyperVState(
            vm="Windows Server 2022",
            guest_address="g",
            host_address="h",
            ssh_user="u",
            token="t",
            identity_file="i",
            known_hosts_file="k",
        )

    def test_opens_virtual_machine_connection_without_waiting_for_it(self, env, mocker):
        mocker.patch.object(HyperV, "_load_state", return_value=self._state())
        mocker.patch("shutil.which", return_value="C:\\Windows\\System32\\vmconnect.exe")
        spawn = mocker.patch("dda.utils.process.SubprocessRunner.spawn_daemon", return_value=1)

        with pytest.raises(SystemExit) as exit_info:
            env.launch_gui()

        spawn.assert_called_once_with(["C:\\Windows\\System32\\vmconnect.exe", "localhost", "Windows Server 2022"])
        assert exit_info.value.code == 0

    def test_explains_how_to_get_the_tool_when_it_is_missing(self, env, mocker):
        mocker.patch.object(HyperV, "_load_state", return_value=self._state())
        mocker.patch("shutil.which", return_value=None)
        spawn = mocker.patch("dda.utils.process.SubprocessRunner.spawn_daemon")

        with pytest.raises(SystemExit) as exit_info:
            env.launch_gui()

        assert exit_info.value.code == 1
        spawn.assert_not_called()

    def test_requires_a_started_environment(self, env, mocker):
        mocker.patch.object(HyperV, "_load_state", return_value=None)
        with pytest.raises(SystemExit):
            env.launch_gui()


class TestUnsupportedRepositoryOptions:
    def test_the_type_declares_what_it_cannot_honor(self):
        assert HyperV.unsupported_options() == {"repos", "clone"}
        assert DeveloperEnvironmentInterface.unsupported_options() == frozenset()

    @pytest.mark.parametrize("method", ["run_command", "launch_shell"])
    def test_a_repository_is_rejected_by_the_commands_that_take_one(self, env, method):
        args = (["ls"],) if method == "run_command" else ()
        with pytest.raises(SystemExit) as exit_info:
            getattr(env, method)(*args, repo="datadog-agent")

        assert exit_info.value.code == 1


@pytest.mark.skipif(sys.platform != "win32", reason="The hyper-v type is only available on Windows")
class TestStartCommandRejectsThem:
    @pytest.mark.parametrize("option", ["--clone", "--repo=datadog-agent", "-r"])
    def test_they_are_not_options_of_the_type(self, dda, option):
        args = ["env", "dev", "start", "-t", "hyper-v", option]
        if option == "-r":
            args.append("datadog-agent")

        result = dda(*args)
        result.check_exit_code(2)
        assert "No such option" in result.output

    def test_they_are_not_in_the_help(self, dda):
        result = dda("env", "dev", "start", "-t", "hyper-v", "--help")
        result.check_exit_code(0)
        assert "--forward-host" in result.output
        assert "--clone" not in result.output
        assert "--repo" not in result.output

    def test_other_types_keep_them(self, dda):
        result = dda("env", "dev", "start", "-t", "linux-container", "--help")
        result.check_exit_code(0)
        assert "--clone" in result.output
        assert "--repo" in result.output

    @pytest.mark.parametrize("key", ["repos", "clone"])
    def test_the_configuration_for_the_type_cannot_set_them(self, dda, config_file, key):
        config_file.data["envs"] = {"hyper-v": {key: True}}
        config_file.save()

        result = dda("env", "dev", "start", "-t", "hyper-v")
        result.check_exit_code(1)
        assert "does not support these options" in result.output
        assert key in result.output

    def test_a_global_default_to_clone_is_not_an_error(self, dda, config_file, mocker):
        # The setting applies to every type, so a type that does not manage code just ignores it
        config_file.data["env"] = {"dev": {"clone-repos": True}}
        config_file.save()
        start = mocker.patch("dda.env.dev.types.hyper_v.HyperV.start")
        mocker.patch(
            "dda.env.dev.types.hyper_v.HyperV.status",
            return_value=EnvironmentStatus(state=EnvironmentState.NONEXISTENT),
        )
        mocker.patch("dda.env.dev.types.hyper_v.HyperV.save_config")

        result = dda("env", "dev", "start", "-t", "hyper-v")
        result.check_exit_code(0)
        start.assert_called_once()


USER_REPORTED_PERMISSION_ERROR = """Get-VM : You do not have the required permission to complete this task. Contact the administrator of the authorization policy for
the computer 'WIN-PF3MTV53'.
At line:4 char:10
+ $vms = @(Get-VM | ForEach-Object {
+          ~~~~~~
    + CategoryInfo          : NotSpecified: (:) [Get-VM], VirtualizationException
    + FullyQualifiedErrorId : Unspecified,Microsoft.HyperV.PowerShell.Commands.GetVM"""


class TestExplainError:
    def test_permission_errors_say_what_to_do(self):
        message = explain_error(USER_REPORTED_PERMISSION_ERROR)
        assert "administrator terminal" in message
        assert "'Hyper-V Administrators' group" in message
        assert "sign out and back in" in message
        # PowerShell's message is kept for reference, whole even though it was wrapped, without the script location
        assert (
            "Get-VM : You do not have the required permission to complete this task. Contact the administrator of "
            "the authorization policy for the computer 'WIN-PF3MTV53'."
        ) in message
        assert "CategoryInfo" not in message
        assert "At line" not in message

    @pytest.mark.parametrize(
        "text",
        [
            "New-VMSwitch : Access is denied.",
            "Add-VMNetworkAdapter : Operation failed with HRESULT 0x80070005",
            "Start-VM : UnauthorizedAccessException: Attempted to perform an unauthorized operation",
            "Something : Hyper-V says: Access is denied.",
        ],
    )
    def test_other_forms_of_access_denied_from_hyper_v(self, text):
        assert "Hyper-V Administrators" in explain_error(text)

    @pytest.mark.parametrize(
        "text",
        [
            "Register-ScheduledTask : Access is denied.",
            "New-NetIPAddress : Access is denied.",
            "Operation failed with HRESULT 0x80070005",
            "Set-Content : UnauthorizedAccessException",
        ],
    )
    def test_access_denied_by_something_else_is_not_blamed_on_hyper_v(self, text):
        assert explain_error(text) == text

    def test_a_missing_hyper_v_module(self):
        message = explain_error("Get-VM : The term 'Get-VM' is not recognized as the name of a cmdlet, function")
        assert "Hyper-V PowerShell module is not available" in message
        assert "Hyper-V Administrators" not in message

    @pytest.mark.parametrize(
        "text",
        [
            'Get-VM : Hyper-V was unable to find a virtual machine with name "nope".',
            "Cannot bind argument to parameter 'Path'",
            "",
        ],
    )
    def test_everything_else_is_left_alone(self, text):
        assert explain_error(text) == text

    def test_run_powershell_raises_the_explained_error(self, mocker):
        process = mocker.Mock(returncode=1, stdout="", stderr=USER_REPORTED_PERMISSION_ERROR)
        mocker.patch("subprocess.run", return_value=process)
        with pytest.raises(HyperVError, match="Hyper-V Administrators"):
            run_powershell("Get-VM")

    def test_run_powershell_without_a_message_still_reports_the_exit_code(self, mocker):
        mocker.patch("subprocess.run", return_value=mocker.Mock(returncode=3, stdout="", stderr=""))
        with pytest.raises(HyperVError, match="exited with code 3"):
            run_powershell("exit 3")


class TestShowStatusProblem:
    @pytest.mark.parametrize("state", [EnvironmentState.UNKNOWN, EnvironmentState.ERROR])
    def test_explains_states_that_cannot_be_worked_with(self, app, capsys, state):
        from dda.cli.env.dev.utils import show_status_problem

        show_status_problem(app, EnvironmentStatus(state=state, info="Hyper-V denied access."))
        assert "Hyper-V denied access." in capsys.readouterr().err

    @pytest.mark.parametrize(
        "status",
        [
            EnvironmentStatus(state=EnvironmentState.STOPPED, info="VM is Off"),
            EnvironmentStatus(state=EnvironmentState.STARTED, info="192.168.61.10"),
            EnvironmentStatus(state=EnvironmentState.UNKNOWN),
        ],
    )
    def test_stays_quiet_otherwise(self, app, capsys, status):
        from dda.cli.env.dev.utils import show_status_problem

        show_status_problem(app, status)
        captured = capsys.readouterr()
        assert captured.out == captured.err == ""


@pytest.mark.skipif(sys.platform != "win32", reason="The hyper-v type is only available on Windows")
@pytest.mark.parametrize("command", [["gui"], ["shell"], ["stop"], ["run", "--", "hostname"]])
def test_commands_show_why_the_environment_could_not_be_used(dda, mocker, command):
    reason = explain_error(USER_REPORTED_PERMISSION_ERROR)
    mocker.patch(
        "dda.env.dev.types.hyper_v.HyperV.status",
        return_value=EnvironmentStatus(state=EnvironmentState.UNKNOWN, info=reason),
    )

    result = dda("env", "dev", *command[:1], "-t", "hyper-v", *command[1:])

    result.check_exit_code(1)
    assert "Hyper-V Administrators" in result.output
    assert "in state `unknown`" in result.output or "state `unknown`" in result.output


class TestHostCheck:
    def test_does_not_require_elevation(self, env, mocker):
        # The type is only available on Windows, which the check insists on, so pretend to be on Windows to see
        # that elevation is not required there. Without this the test could only pass on Windows.
        mocker.patch("sys.platform", "win32")
        mocker.patch("dda.utils.hyperv.is_admin", return_value=False)
        env._check_host()  # noqa: SLF001

    def test_still_requires_windows(self, env, mocker):
        mocker.patch("sys.platform", "linux")
        with pytest.raises(SystemExit):
            env._check_host()  # noqa: SLF001


class TestProxyTask:
    @pytest.fixture
    def run(self, mocker):
        return mocker.patch("dda.utils.hyperv.run_powershell", return_value="unchanged")

    def test_only_writes_the_task_when_it_differs(self, env, run):
        env._ensure_proxy_task()  # noqa: SLF001

        script = run.call_args.args[0]
        # What exists is compared first, and the task is only registered after that
        assert script.index("Get-ScheduledTask") < script.index("Register-ScheduledTask")
        assert "'unchanged'" in script
        assert run.call_args.kwargs["env"]["DDA_TASK"] == "dda-browser-proxy"

    def test_a_task_that_cannot_be_updated_is_a_warning_not_an_error(self, env, run, capsys):
        run.side_effect = HyperVError("Register-ScheduledTask : Access is denied.")

        env._ensure_proxy_task()  # noqa: SLF001

        warning = capsys.readouterr().err
        assert "Could not update the `dda-browser-proxy` scheduled task" in warning
        assert "administrator terminal" in warning
        assert "Register-ScheduledTask : Access is denied." in warning

    def test_the_user_keeps_full_control_of_a_task_made_from_an_elevated_terminal(self, env, run):
        env._ensure_proxy_task()  # noqa: SLF001

        script = run.call_args.args[0]
        # Only an elevated session can change who may manage the task, and it does so after writing or confirming it
        assert "if (-not $isAdmin) { return }" in script
        assert "SetSecurityDescriptor" in script
        assert script.count("Grant-Control") == 3  # the definition and both ways out of the script

    def test_the_comparison_uses_no_regular_expression(self, env, run):
        # A regular expression for the user name once lost a backslash and silently broke the comparison
        env._ensure_proxy_task()  # noqa: SLF001

        assert "-replace" not in run.call_args.args[0]


class TestPowerShellChoice:
    @pytest.fixture(autouse=True)
    def fresh_choice(self):
        from dda.utils.hyperv import powershell_executable

        powershell_executable.cache_clear()
        yield
        powershell_executable.cache_clear()

    def test_prefers_powershell_7_when_it_is_installed(self, mocker):
        from dda.utils.hyperv import powershell_executable

        mocker.patch("shutil.which", side_effect={"pwsh": "C:/pwsh.exe", "powershell.exe": "C:/ps.exe"}.get)
        assert powershell_executable() == "C:/pwsh.exe"

    def test_falls_back_to_the_powershell_that_ships_with_windows(self, mocker):
        from dda.utils.hyperv import powershell_executable

        mocker.patch("shutil.which", side_effect={"powershell.exe": "C:/ps.exe"}.get)
        assert powershell_executable() == "C:/ps.exe"

    def test_runs_scripts_with_the_chosen_shell_and_plain_errors(self, mocker):
        from dda.utils.hyperv import run_powershell

        mocker.patch("shutil.which", side_effect={"pwsh": "C:/pwsh.exe"}.get)
        run = mocker.patch("subprocess.run", return_value=mocker.Mock(returncode=0, stdout="ok", stderr=""))

        assert run_powershell("Get-VM") == "ok"
        command = run.call_args.args[0]
        assert command[0] == "C:/pwsh.exe"
        assert command[1:4] == ["-NoProfile", "-NonInteractive", "-OutputFormat"]
        import base64

        script = base64.b64decode(command[-1]).decode("utf-16-le")
        assert "$ErrorView = 'NormalView'" in script
        assert "$PSStyle.OutputRendering = 'PlainText'" in script
        assert script.endswith("Get-VM")

    def test_color_codes_never_reach_the_user(self, mocker):
        from dda.utils.hyperv import run_powershell

        colored = "\x1b[31;1mGet-VM: \x1b[31;1mHyper-V was unable to find a virtual machine\x1b[0m"
        mocker.patch("subprocess.run", return_value=mocker.Mock(returncode=1, stdout="", stderr=colored))
        with pytest.raises(HyperVError) as error:
            run_powershell("Get-VM")

        assert "\x1b" not in str(error.value)
        assert "Hyper-V was unable to find a virtual machine" in str(error.value)

    def test_the_permission_error_is_recognized_in_powershell_7_wording(self):
        # PowerShell 7 puts no space before the colon after the command name
        message = "Get-VM: You do not have the required permission to complete this task."
        assert "Hyper-V Administrators" in explain_error(message)
        assert explain_error("Register-ScheduledTask: Access is denied.") == "Register-ScheduledTask: Access is denied."


class TestStatus:
    @pytest.fixture
    def saved(self, mocker):
        def make(**overrides):
            values = {
                "vm": "vm",
                "guest_address": "192.168.61.10",
                "host_address": "h",
                "ssh_user": "u",
                "token": "t",
                "identity_file": "i",
                "known_hosts_file": "k",
            }
            state = HyperVState(**{**values, **overrides})
            mocker.patch.object(HyperV, "_load_state", return_value=state)
            return state

        return make

    @pytest.fixture
    def hyperv(self, mocker):
        return {
            "can_connect": mocker.patch("dda.utils.hyperv.can_connect", return_value=True),
            "vm_state": mocker.patch("dda.utils.hyperv.vm_state", return_value="Running"),
        }

    def test_nothing_saved(self, env, mocker):
        mocker.patch.object(HyperV, "_load_state", return_value=None)
        assert env.status().state == EnvironmentState.NONEXISTENT

    def test_a_guest_that_answers_is_started_without_asking_hyper_v(self, env, saved, hyperv):
        saved()
        status = env.status()

        assert (status.state, status.info) == (EnvironmentState.STARTED, "192.168.61.10")
        hyperv["can_connect"].assert_called_once_with("192.168.61.10", 22, timeout=1)
        hyperv["vm_state"].assert_not_called()

    def test_stopped_by_dda_needs_no_lookup_at_all(self, env, saved, hyperv):
        saved(active=False)

        assert env.status().state == EnvironmentState.STOPPED
        hyperv["can_connect"].assert_not_called()
        hyperv["vm_state"].assert_not_called()

    @pytest.mark.parametrize(
        ("power", "state"),
        [("Off", EnvironmentState.STOPPED), ("Saved", EnvironmentState.STOPPED), ("Running", EnvironmentState.STARTED)],
    )
    def test_a_silent_guest_is_explained_by_the_power_state(self, env, saved, hyperv, power, state):
        saved()
        hyperv["can_connect"].return_value = False
        hyperv["vm_state"].return_value = power

        status = env.status()

        assert status.state == state
        assert power in status.info or "not answering" in status.info
        hyperv["vm_state"].assert_called_once_with("vm")

    def test_a_vm_that_no_longer_exists(self, env, saved, hyperv):
        saved()
        hyperv["can_connect"].return_value = False
        hyperv["vm_state"].return_value = None

        status = env.status()

        assert status.state == EnvironmentState.UNKNOWN
        assert "not found" in status.info

    def test_status_shows_the_explained_error(self, env, saved, hyperv):
        saved()
        hyperv["can_connect"].return_value = False
        hyperv["vm_state"].side_effect = HyperVError(explain_error(USER_REPORTED_PERMISSION_ERROR))

        status = env.status()

        assert status.state == EnvironmentState.UNKNOWN
        assert "Hyper-V Administrators" in status.info


class TestFindVm:
    def test_asks_for_the_one_vm_instead_of_listing_them_all(self, mocker):
        from dda.utils.hyperv import find_vm

        run = mocker.patch(
            "dda.utils.hyperv.run_powershell",
            return_value=json.dumps([{"name": "Windows Server 2022", "state": "Running", "adapters": []}]),
        )

        assert find_vm("windows server 2022").name == "Windows Server 2022"
        assert run.call_args.kwargs["env"] == {"DDA_VM": "windows server 2022"}

    def test_a_missing_vm(self, mocker):
        from dda.utils.hyperv import find_vm

        mocker.patch("dda.utils.hyperv.run_powershell", return_value="[]")
        with pytest.raises(HyperVError, match="not found"):
            find_vm("nope")

    def test_listing_everything_sends_no_name(self, mocker):
        from dda.utils.hyperv import list_vms

        run = mocker.patch("dda.utils.hyperv.run_powershell", return_value="[]")
        list_vms()
        assert run.call_args.kwargs["env"] is None


def test_start_records_what_was_chosen_in_the_saved_config(env, mocker):
    vm = VM("Windows Server 2022", "Running", ("192.168.61.10",), (), ("Domain",))
    state = HyperVState(
        vm=vm.name,
        guest_address="192.168.61.10",
        host_address="h",
        ssh_user="u",
        token="t",
        identity_file="i",
        known_hosts_file="k",
        forward_host=["*.example.com"],
    )
    plan = _plan(switch="Domain", host_address="192.168.61.1", guest_address="192.168.61.2")
    mocker.patch.object(HyperV, "_check_host")
    mocker.patch.object(HyperV, "_select_vm", return_value=vm)
    mocker.patch.object(HyperV, "_ensure_network", return_value=plan)
    mocker.patch("dda.utils.hyperv.find_vm", return_value=vm)
    mocker.patch.object(HyperV, "_load_state", return_value=state)
    mocker.patch.object(HyperV, "_reconnect", return_value=state)
    for name in ("_save_state", "_write_registration", "_ensure_proxy_task"):
        mocker.patch.object(HyperV, name)
    mocker.patch.object(HyperV, "ensure_browser_proxy_started")

    env.start()

    # What `dda env dev show` prints, rather than None for options that were never typed
    assert env.config.vm == "Windows Server 2022"
    assert env.config.switch == "Domain"
    assert env.config.forward_host == ["*.example.com"]


@pytest.mark.skipif(sys.platform != "win32", reason="The hyper-v type is only available on Windows")
def test_show_leaves_out_the_options_the_type_cannot_honor(dda, config_file, private_storage, mocker):  # noqa: ARG001
    environment = config_file.path.parent / "data" / "env" / "dev" / "hyper-v" / "default"
    environment.ensure_dir()
    (environment / "config.json").write_text(
        json.dumps({"vm": "vm", "switch": "Domain", "forward_host": [], "repos": ["datadog-agent"], "clone": False}),
        encoding="utf-8",
    )
    mocker.patch(
        "dda.env.dev.types.hyper_v.HyperV.status", return_value=EnvironmentStatus(state=EnvironmentState.STARTED)
    )

    result = dda("env", "dev", "show")

    result.check_exit_code(0)
    assert "switch" in result.output
    assert "repos" not in result.output
    assert "clone" not in result.output


class TestPowerOnHelpers:
    def test_the_script_only_acts_on_states_it_can_change(self, mocker):
        from dda.utils.hyperv import power_on_vm

        run = mocker.patch("dda.utils.hyperv.run_powershell")
        power_on_vm("lab [1]")

        script = run.call_args.args[0]
        assert run.call_args.kwargs["env"] == {"DDA_VM": "lab [1]"}
        # A name with wildcard characters is matched literally
        assert "[WildcardPattern]::Escape($env:DDA_VM)" in script
        assert "'Paused' { Resume-VM" in script
        assert "'Off' { Start-VM" in script
        assert "'Saved' { Start-VM" in script
        # Hyper-V refuses to start a VM that is starting or stopping, so those are left for the caller to wait for
        assert "Starting" not in script
        assert "Stopping" not in script

    def test_waiting_returns_once_the_guest_reports_an_address(self, mocker):
        from dda.utils.hyperv import wait_for_vm_address

        states = [VM("vm", "Off", ()), VM("vm", "Running", ()), VM("vm", "Running", ("192.168.61.10",))]
        mocker.patch("dda.utils.hyperv.find_vm", side_effect=states)
        sleep = mocker.patch("time.sleep")

        assert wait_for_vm_address("vm") == states[2]
        assert sleep.call_count == 2

    def test_waiting_gives_up_and_returns_the_latest_state(self, mocker):
        from dda.utils.hyperv import wait_for_vm_address

        silent = VM("vm", "Running", ())
        mocker.patch("dda.utils.hyperv.find_vm", return_value=silent)
        mocker.patch("time.sleep")
        mocker.patch("time.monotonic", side_effect=[0, 1, 999])

        assert wait_for_vm_address("vm", timeout=60) == silent

    def test_waiting_for_a_port_returns_the_first_address_that_answers(self, mocker):
        from dda.utils.hyperv import wait_for_port

        mocker.patch("dda.utils.hyperv.find_reachable_address", side_effect=[None, "192.168.61.10"])
        mocker.patch("time.sleep")

        assert wait_for_port(["192.168.61.10", "172.18.65.1"]) == "192.168.61.10"

    def test_waiting_for_a_port_gives_up(self, mocker):
        from dda.utils.hyperv import wait_for_port

        mocker.patch("dda.utils.hyperv.find_reachable_address", return_value=None)
        mocker.patch("time.sleep")
        mocker.patch("time.monotonic", side_effect=[0, 1, 999])

        assert wait_for_port(["192.168.61.10"], timeout=60) is None


class TestStartPowersTheVmOn:
    @pytest.fixture
    def parts(self, mocker):
        booted = VM("vm", "Running", ("192.168.61.10",), (), ("Domain",))
        prepared = HyperVState(
            vm="vm",
            guest_address="172.18.65.1",
            host_address="h",
            ssh_user="u",
            token="t",
            identity_file="i",
            known_hosts_file="k",
            stable_address="192.168.61.10",
        )
        plan = _plan(switch="Domain", host_address="192.168.61.1", guest_address="192.168.61.2")
        mocker.patch.object(HyperV, "_check_host")
        mocker.patch.object(HyperV, "_ensure_network", return_value=plan)
        mocker.patch.object(HyperV, "_load_state", return_value=prepared)
        reconnect = mocker.patch.object(HyperV, "_reconnect", return_value=prepared)
        for name in ("_save_state", "_write_registration", "_ensure_proxy_task", "ensure_browser_proxy_started"):
            mocker.patch.object(HyperV, name)
        return {
            "booted": booted,
            "prepared": prepared,
            "reconnect": reconnect,
            "find_vm": mocker.patch("dda.utils.hyperv.find_vm", return_value=booted),
            "power_on": mocker.patch("dda.utils.hyperv.power_on_vm"),
            "wait_for_address": mocker.patch("dda.utils.hyperv.wait_for_vm_address", return_value=booted),
            "wait_for_port": mocker.patch("dda.utils.hyperv.wait_for_port", return_value="192.168.61.10"),
            "select": lambda vm: mocker.patch.object(HyperV, "_select_vm", return_value=vm),
        }

    def test_a_running_vm_is_left_alone(self, env, parts):
        parts["select"](parts["booted"])
        env.start()

        parts["power_on"].assert_not_called()
        parts["wait_for_address"].assert_not_called()
        parts["wait_for_port"].assert_not_called()

    @pytest.mark.parametrize(("power", "verb"), [("Off", "starting"), ("Saved", "starting"), ("Paused", "resuming")])
    def test_a_vm_that_is_not_running_is_brought_up_and_waited_for(self, env, parts, capsys, power, verb):
        parts["select"](VM("vm", power, ()))
        env.start()

        parts["power_on"].assert_called_once_with("vm")
        parts["wait_for_address"].assert_called_once_with("vm")
        assert f"is {power}, {verb} it" in capsys.readouterr().err

    def test_it_waits_for_ssh_before_trying_the_saved_key(self, env, parts, mocker):
        # A guest that has an address but whose SSH server is still starting must not look like a broken key,
        # which would ask for the guest password again
        parts["select"](VM("vm", "Off", ()))
        order = mocker.Mock()
        order.attach_mock(parts["wait_for_port"], "wait_for_ssh")
        order.attach_mock(parts["reconnect"], "reconnect")

        env.start()

        assert [call[0] for call in order.mock_calls] == ["wait_for_ssh", "reconnect"]
        # The fixed address is tried first, then the address the guest was reached on before, on the SSH port
        parts["wait_for_port"].assert_called_once_with(["192.168.61.10", "172.18.65.1"], 22)

    def test_there_is_nothing_to_wait_for_on_a_first_start(self, env, parts, mocker):
        # No SSH server exists yet, and PowerShell Direct needs no network
        parts["select"](VM("vm", "Off", ()))
        mocker.patch.object(HyperV, "_load_state", return_value=None)
        mocker.patch.object(HyperV, "_prepare_guest", return_value=parts["prepared"])

        env.start()

        parts["power_on"].assert_called_once_with("vm")
        parts["wait_for_port"].assert_not_called()

    def test_a_guest_that_never_answers_is_a_warning(self, env, parts, capsys):
        parts["select"](VM("vm", "Off", ()))
        parts["wait_for_port"].return_value = None

        env.start()

        assert "not answering on SSH yet" in capsys.readouterr().err
        parts["reconnect"].assert_called_once()

    def test_a_guest_without_an_address_is_a_warning(self, env, parts, capsys):
        parts["select"](VM("vm", "Off", ()))
        parts["wait_for_address"].return_value = VM("vm", "Running", ())

        env.start()

        assert "has not reported an address yet" in capsys.readouterr().err

    def test_a_vm_that_does_not_come_up_is_an_error(self, env, parts, capsys):
        parts["select"](VM("vm", "Off", ()))
        parts["wait_for_address"].return_value = VM("vm", "Off", ())

        with pytest.raises(SystemExit) as exit_info:
            env.start()

        assert exit_info.value.code == 1
        assert "is Off and could not be started" in capsys.readouterr().err
        parts["reconnect"].assert_not_called()


_HAS_POWERSHELL = bool(shutil.which("pwsh") or shutil.which("powershell.exe"))
needs_powershell = pytest.mark.skipif(not _HAS_POWERSHELL, reason="PowerShell is not installed")


class TestRunningPowerShell:
    def test_undecodable_output_never_crashes_the_reader(self, mocker):
        from dda.utils.hyperv import run_powershell

        run = mocker.patch("subprocess.run", return_value=mocker.Mock(returncode=0, stdout="ok", stderr=""))
        run_powershell("Get-VM")
        assert run.call_args.kwargs["errors"] == "replace"

    def test_a_script_that_takes_too_long_is_an_error(self, mocker):
        import subprocess

        from dda.utils.hyperv import run_powershell

        mocker.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("powershell", 5))
        with pytest.raises(HyperVError, match="did not finish within 5 seconds"):
            run_powershell("Start-Sleep 60", timeout=5)

    def test_a_shell_that_cannot_be_started_is_an_error(self, mocker):
        from dda.utils.hyperv import run_powershell

        mocker.patch("subprocess.run", side_effect=FileNotFoundError("no such file"))
        with pytest.raises(HyperVError, match="Could not run PowerShell"):
            run_powershell("Get-VM")

    @needs_powershell
    def test_non_ascii_output_survives_the_trip(self):
        from dda.utils.hyperv import run_powershell

        # PowerShell used to write this in the console's OEM code page, which cannot be read as UTF-8
        assert run_powershell("[Console]::Out.Write([string][char]0x00E9 + [string][char]0x4E2D)") == "\u00e9\u4e2d"

    @needs_powershell
    def test_non_ascii_error_text_is_reported_not_raised_as_a_decoding_error(self):
        from dda.utils.hyperv import run_powershell

        with pytest.raises(HyperVError):
            run_powershell("throw ([string][char]0x00E9 + ' trouble')")

    def test_unexpected_output_is_an_error_not_a_traceback(self, mocker):
        from dda.utils.hyperv import get_switch, list_vms, used_ipv4_networks

        mocker.patch("dda.utils.hyperv.run_powershell", return_value="this is not json")
        for call in (list_vms, lambda: get_switch("dda"), used_ipv4_networks):
            with pytest.raises(HyperVError, match="unexpected"):
                call()

    def test_location_noise_is_removed_from_every_error(self):
        message = "Hyper-V virtual machine not found: vm\nAt line:16 char:17\n+ if (-not $vm) { throw 'x' }\n+ ~~~~"
        assert explain_error(message) == "Hyper-V virtual machine not found: vm"


class TestLookingUpByName:
    @needs_powershell
    @pytest.mark.parametrize(
        ("fqid", "found"),
        [
            ("InvalidParameter,Microsoft.HyperV.PowerShell.Commands.GetVM", False),
            ("Unspecified,Microsoft.HyperV.PowerShell.Commands.GetVM", True),
        ],
    )
    def test_a_missing_vm_is_told_apart_from_not_being_allowed(self, fqid, found):
        from dda.utils.hyperv import run_powershell

        # A stand-in for Get-VM that fails the way Hyper-V does for an unknown name, and for a missing permission
        script = (
            "function Get-VM { param($Name, $ErrorAction) throw (New-Object System.Management.Automation.ErrorRecord("
            "(New-Object System.Exception('boom')), $env:DDA_FQID, 'NotSpecified', $null)) }\n"
            "@(Get-DdaVm 'x').Count"
        )
        if found:
            with pytest.raises(HyperVError, match="boom"):
                run_powershell(script, env={"DDA_FQID": fqid})
        else:
            assert run_powershell(script, env={"DDA_FQID": fqid}).strip() == "0"

    def test_names_are_never_used_as_wildcard_patterns(self, mocker):
        from dda.utils.hyperv import (
            ensure_vm_adapter,
            get_switch,
            list_vms,
            remove_switch_if_unused,
            remove_vm_adapter,
            vm_state,
        )

        cases = [
            (lambda: list_vms("lab [1]"), "[]"),
            (lambda: vm_state("lab [1]"), "Running"),
            (lambda: ensure_vm_adapter("lab [1]", "sw"), '{"mac": "00", "added": false}'),
            (lambda: remove_vm_adapter("lab [1]", "sw"), ""),
            (lambda: get_switch("sw"), "null"),
            (lambda: remove_switch_if_unused("sw"), "removed"),
        ]
        for call, output in cases:
            run = mocker.patch("dda.utils.hyperv.run_powershell", return_value=output)
            call()

            script = run.call_args.args[0]
            # These parameters take patterns, so a name goes through Get-DdaVm or is compared for equality instead
            assert "-VMName $env:DDA_VM" not in script
            assert "Get-VMSwitch -Name" not in script
            assert "Remove-VMSwitch -Name" not in script

    def test_a_running_generation_1_vm_gets_an_explanation(self, mocker):
        from dda.utils.hyperv import ensure_vm_adapter

        run = mocker.patch("dda.utils.hyperv.run_powershell", return_value='{"mac": "00", "added": true}')
        ensure_vm_adapter("vm", "sw")

        script = run.call_args.args[0]
        assert "$vm.Generation -eq 1 -and $vm.State -ne 'Off'" in script
        # The check comes before the adapter is added
        assert script.index("Generation -eq 1") < script.index("Add-VMNetworkAdapter")


class TestLifecycle:
    """Stopping, removing and the files an environment keeps. Everything outside the files is replaced."""

    @pytest.fixture
    def saved(self, env, mocker):
        state = HyperVState(
            vm="vm",
            guest_address="10.0.0.2",
            host_address="10.0.0.1",
            ssh_user="Administrator",
            token="tok",
            identity_file="id",
            known_hosts_file="kh",
            host_key_alias="alias",
            switch="dda",
            nic_added=True,
        )
        env._save_state(state)  # noqa: SLF001
        mocker.patch.object(HyperV, "_remove_proxy_task")
        mocker.patch.object(HyperV, "_remove_network")
        return state

    def test_registrations_round_trip_through_the_shared_file(self, env, saved):
        env._write_registration(saved)  # noqa: SLF001
        registrations = env._registrations()  # noqa: SLF001
        assert registrations["tok"]["host"] == "10.0.0.2"
        assert registrations["tok"]["host_key_alias"] == "alias"
        assert registrations["tok"]["callback_host"] == "127.0.0.1"

        env._remove_registration(saved)  # noqa: SLF001
        assert env._registrations() == {}  # noqa: SLF001

    def test_a_damaged_registry_reads_as_empty(self, env):
        env.browser_proxy.registry_file.parent.ensure_dir()
        env.browser_proxy.registry_file.write_text("{not json", encoding="utf-8")
        assert env._registrations() == {}  # noqa: SLF001

    def test_stop_only_disables_forwarding(self, env, saved):
        env._write_registration(saved)  # noqa: SLF001
        env.stop()

        assert env._registrations() == {}  # noqa: SLF001
        assert env._load_state().active is False  # noqa: SLF001
        HyperV._remove_network.assert_not_called()  # noqa: SLF001  # the VM and its network are left alone

    def test_stop_without_an_environment_does_nothing(self, env):
        env.stop()
        assert env._load_state() is None  # noqa: SLF001

    def test_remove_forgets_everything(self, env, saved):
        env._write_registration(saved)  # noqa: SLF001
        env.remove()

        assert not env.state_file.exists()
        assert env._registrations() == {}  # noqa: SLF001
        HyperV._remove_network.assert_called_once()  # noqa: SLF001
        HyperV._remove_proxy_task.assert_called_once()  # noqa: SLF001

    def test_the_logon_task_stays_while_another_environment_uses_the_proxy(self, env, saved):
        env._write_registration(saved)  # noqa: SLF001
        registrations = env._registrations()  # noqa: SLF001
        registrations["other"] = {"host": "x", "port": 22, "user": "u"}
        env._write_registrations(registrations)  # noqa: SLF001

        env.remove()

        assert list(env._registrations()) == ["other"]  # noqa: SLF001
        HyperV._remove_proxy_task.assert_not_called()  # noqa: SLF001

    def test_files_are_copied_over_scp_with_the_pinned_key(self, env, saved, mocker, tmp_path):  # noqa: ARG002
        run = mocker.patch.object(env.app.subprocess, "run")
        env.export_path("C:/out", tmp_path)
        env.import_path(tmp_path, "C:/in")

        export, import_ = (call.args[0] for call in run.call_args_list)
        assert export[0] == import_[0] == "scp"
        assert "-r" in export
        assert export[-2:] == ["Administrator@10.0.0.2:C:/out", str(tmp_path)]
        assert import_[-2:] == [str(tmp_path), "Administrator@10.0.0.2:C:/in"]
        assert "-P" in export
        assert "HostKeyAlias=alias" in " ".join(export)

    def test_the_console_needs_the_hyper_v_tools(self, env, saved, mocker, capsys):  # noqa: ARG002
        mocker.patch("shutil.which", return_value=None)
        with pytest.raises(SystemExit):
            env.launch_gui()
        assert "vmconnect.exe" in capsys.readouterr().err

    def test_the_console_opens_in_its_own_process(self, env, saved, mocker):  # noqa: ARG002
        mocker.patch("shutil.which", return_value="vmconnect.exe")
        spawn = mocker.patch.object(env.app.subprocess, "spawn_daemon")
        with pytest.raises(SystemExit) as exit_info:
            env.launch_gui()
        assert exit_info.value.code == 0
        spawn.assert_called_once_with(["vmconnect.exe", "localhost", "vm"])
