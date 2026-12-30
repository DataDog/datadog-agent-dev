# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
# ruff: noqa: SLF001, ARG001, PLC2701
from __future__ import annotations

import json
import sys

import pytest

from dda.env.dev import browser_proxy
from dda.env.dev.browser_proxy import _Handler, _Target


@pytest.fixture
def registry(tmp_path, monkeypatch):
    path = tmp_path / "registrations.json"
    path.write_text(
        json.dumps({
            "good-token": {
                "host": "10.0.0.2",
                "port": 22,
                "user": "admin",
                "identity_file": "key",
                "known_hosts_file": "known",
            }
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(browser_proxy, "_registry_file", str(path))
    return path


def test_lookup_known_token(registry):
    assert browser_proxy._lookup_token("good-token") == _Target("10.0.0.2", 22, "admin", "key", "known")


def test_lookup_unknown_token_and_missing_registry(registry, monkeypatch):
    assert browser_proxy._lookup_token("nope") is None
    monkeypatch.setattr(browser_proxy, "_registry_file", None)
    assert browser_proxy._lookup_token("good-token") is None


def test_unknown_token_is_rejected_and_does_not_open(registry, mocker):
    opened = mocker.patch.object(browser_proxy, "_handle_open")
    assert _Handler._handle_open_request({"url": ["https://example.com"], "token": ["bad"]}) == 403
    opened.assert_not_called()


def test_known_token_opens_with_registered_target(registry, mocker):
    opened = mocker.patch.object(browser_proxy, "_handle_open")
    assert _Handler._handle_open_request({"url": ["https://example.com"], "token": ["good-token"]}) == 200
    opened.assert_called_once_with("https://example.com", _Target("10.0.0.2", 22, "admin", "key", "known"))


def test_non_http_urls_are_not_opened(registry, mocker):
    opened = mocker.patch.object(browser_proxy, "_handle_open")
    _Handler._handle_open_request({"url": ["file:///etc/passwd"], "token": ["good-token"]})
    opened.assert_not_called()


def test_legacy_ssh_port_still_supported(mocker):
    opened = mocker.patch.object(browser_proxy, "_handle_open")
    _Handler._handle_open_request({"url": ["https://example.com"], "ssh_port": ["2222"]})
    opened.assert_called_once_with("https://example.com", _Target("localhost", 2222, "dd"))


def test_tunnel_command_uses_fixed_destination_and_pinned_host_keys():
    command = browser_proxy._ssh_tunnel_command(_Target("10.0.0.2", 22, "admin", "key", "known"), 8080)
    assert command[-1] == "admin@10.0.0.2"
    assert "StrictHostKeyChecking=yes" in command
    assert "UserKnownHostsFile=known" in command
    assert "127.0.0.1:8080:localhost:8080" in command
    assert browser_proxy._TUNNEL_TAG in command


def test_tunnel_forwards_to_the_registered_callback_host():
    default = browser_proxy._ssh_tunnel_command(_Target("10.0.0.2", 22, "admin"), 8251)
    windows = browser_proxy._ssh_tunnel_command(_Target("10.0.0.2", 22, "admin", callback_host="127.0.0.1"), 8251)
    assert "127.0.0.1:8251:localhost:8251" in default
    assert "127.0.0.1:8251:127.0.0.1:8251" in windows


def test_registration_callback_host_is_read_and_defaults_to_localhost(tmp_path, monkeypatch):
    path = tmp_path / "registrations.json"
    path.write_text(
        json.dumps({
            "old": {"host": "h", "port": 22, "user": "u"},
            "new": {"host": "h", "port": 22, "user": "u", "callback_host": "127.0.0.1"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(browser_proxy, "_registry_file", str(path))
    assert browser_proxy._lookup_token("old").callback_host == "localhost"
    assert browser_proxy._lookup_token("new").callback_host == "127.0.0.1"


def test_orphan_matching_uses_the_callback_host():
    target = _Target("10.0.0.2", 22, "admin", callback_host="127.0.0.1")
    command = browser_proxy._ssh_tunnel_command(target, 8251)
    assert browser_proxy._is_our_tunnel(command, target, 8251)
    assert not browser_proxy._is_our_tunnel(command, _Target("10.0.0.2", 22, "admin"), 8251)


def test_port_is_free_detects_a_held_port():
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        port = held.getsockname()[1]
        assert not browser_proxy._port_is_free(port)

    assert browser_proxy._port_is_free(port)


def test_orphan_scan_only_runs_when_the_port_is_held(mocker):
    scan = mocker.patch.object(browser_proxy, "_kill_orphaned_tunnels")
    popen = mocker.patch.object(browser_proxy.subprocess, "Popen")
    mocker.patch.object(browser_proxy, "_wait_for_port_bound", return_value=False)
    mocker.patch.object(browser_proxy, "_kill_tunnel_process")
    popen.return_value.stderr = None
    target = _Target("10.0.0.2", 22, "admin")

    mocker.patch.object(browser_proxy, "_port_is_free", return_value=True)
    browser_proxy._setup_port_forward(target, 8251)
    scan.assert_not_called()

    mocker.patch.object(browser_proxy, "_port_is_free", return_value=False)
    browser_proxy._setup_port_forward(target, 8251)
    scan.assert_called_once_with(target, 8251)


def test_tunnel_looks_the_guest_up_by_alias_when_registered():
    target = _Target("10.0.0.2", 22, "admin", "key", "known", host_key_alias="dda-default-vm")
    command = browser_proxy._ssh_tunnel_command(target, 8251)
    assert "HostKeyAlias=dda-default-vm" in command
    assert not any(c.startswith("HostKeyAlias=") for c in browser_proxy._ssh_tunnel_command(_Target("h", 22, "u"), 1))


def test_tunnels_never_open_a_console_window(mocker):
    popen = mocker.patch.object(browser_proxy.subprocess, "Popen")
    popen.return_value.stderr = None
    mocker.patch.object(browser_proxy, "_port_is_free", return_value=True)
    mocker.patch.object(browser_proxy, "_wait_for_port_bound", return_value=False)
    mocker.patch.object(browser_proxy, "_kill_tunnel_process")

    browser_proxy._setup_port_forward(_Target("10.0.0.2", 22, "admin"), 8251)

    assert popen.call_args.kwargs["creationflags"] == browser_proxy._NO_WINDOW


@pytest.mark.skipif(sys.platform != "win32", reason="Windows opens a console window for console programs")
def test_the_flag_that_hides_the_window_is_set_on_windows():
    import subprocess

    assert browser_proxy._NO_WINDOW == subprocess.CREATE_NO_WINDOW != 0


@pytest.mark.skipif(sys.platform == "win32", reason="Other platforms have no such flag")
def test_other_platforms_get_no_special_flag():
    assert browser_proxy._NO_WINDOW == 0


class TestContainerRequestsAreUnchanged:
    """Requests from Linux containers carry only an SSH port, and what the daemon does for them must not change."""

    def test_the_tunnel_goes_to_the_container_without_pinned_keys(self):
        command = browser_proxy._ssh_tunnel_command(_Target("localhost", 2222, "dd"), 8251)

        assert command[-1] == "dd@localhost"
        assert command[command.index("-p") + 1] == "2222"
        assert "127.0.0.1:8251:localhost:8251" in command
        assert "StrictHostKeyChecking=no" in command
        assert "UserKnownHostsFile=/dev/null" in command
        assert "-i" not in command
        assert not any(c.startswith("HostKeyAlias=") for c in command)

    def test_a_request_without_a_token_or_port_opens_the_browser_only(self, mocker):
        forward = mocker.patch.object(browser_proxy, "_setup_port_forward")
        opened = mocker.patch.object(browser_proxy, "_open_browser")

        url = "https://login.example.com/?redirect_uri=http%3A%2F%2Flocalhost%3A8251%2Fcb"
        assert _Handler._handle_open_request({"url": [url]}) == 200

        forward.assert_not_called()
        opened.assert_called_once_with(url)

    def test_a_bad_port_is_ignored(self, mocker):
        opened = mocker.patch.object(browser_proxy, "_handle_open")
        _Handler._handle_open_request({"url": ["https://example.com"], "ssh_port": ["not-a-port"]})
        opened.assert_called_once_with("https://example.com", None)

    def test_an_oauth_callback_sets_up_a_tunnel_before_opening(self, mocker):
        calls = []
        mocker.patch.object(
            browser_proxy, "_setup_port_forward", side_effect=lambda t, p: calls.append(("tunnel", t, p))
        )
        mocker.patch.object(browser_proxy, "_open_browser", side_effect=lambda u: calls.append(("open", u)))
        url = "https://login.example.com/?redirect_uri=http%3A%2F%2Flocalhost%3A8251%2Fcb"

        _Handler._handle_open_request({"url": [url], "ssh_port": ["2222"]})

        assert calls == [("tunnel", _Target("localhost", 2222, "dd"), 8251), ("open", url)]


class TestTunnels:
    @pytest.fixture(autouse=True)
    def clean(self, mocker):
        mocker.patch.object(browser_proxy, "_active_tunnels", {})
        mocker.patch.object(browser_proxy, "_TUNNEL_LIFETIME", 0.05)
        mocker.patch.object(browser_proxy, "_sweep_done")

    @pytest.fixture
    def ssh(self, mocker):
        """Stands in for ssh. A tunnel that works holds its port, so a real socket does that for it."""
        import socket

        listeners = []

        def popen(command, **kwargs):
            process = mocker.Mock()
            process.command = command
            process.stderr = mocker.Mock()
            process.stderr.read.return_value = b"Permission denied"
            if popen.fail:
                process.poll.return_value = 255
            else:
                process.poll.return_value = None
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.bind(("127.0.0.1", popen.port))
                listener.listen()
                listeners.append(listener)
            popen.processes.append(process)
            return process

        popen.fail = False
        popen.processes = []
        popen.port = 0
        mocker.patch.object(browser_proxy.subprocess, "Popen", popen)
        yield popen
        for listener in listeners:
            listener.close()

    @staticmethod
    def free_port():
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def test_a_tunnel_is_made_once_and_reused(self, ssh, mocker):
        mocker.patch.object(browser_proxy, "_TUNNEL_LIFETIME", 60)
        ssh.port = self.free_port()
        target = _Target("10.0.0.2", 22, "admin")

        browser_proxy._setup_port_forward(target, ssh.port)
        browser_proxy._setup_port_forward(target, ssh.port)

        assert len(ssh.processes) == 1
        assert list(browser_proxy._active_tunnels) == [(target.key, ssh.port)]

    def test_a_tunnel_that_cannot_be_made_is_forgotten_and_stopped(self, ssh, mocker):
        stopped = mocker.patch.object(browser_proxy, "_kill_tunnel_process")
        ssh.fail = True
        ssh.port = self.free_port()

        browser_proxy._setup_port_forward(_Target("10.0.0.2", 22, "admin"), ssh.port)

        assert browser_proxy._active_tunnels == {}
        stopped.assert_called_once_with(ssh.processes[0])

    def test_a_tunnel_is_closed_after_its_lifetime(self, ssh):
        import time

        ssh.port = self.free_port()
        browser_proxy._setup_port_forward(_Target("10.0.0.2", 22, "admin"), ssh.port)

        for _ in range(100):
            if not browser_proxy._active_tunnels:
                break
            time.sleep(0.05)

        assert browser_proxy._active_tunnels == {}
        ssh.processes[0].terminate.assert_called()


class TestKillingProcesses:
    def test_a_process_that_exits_is_left_alone_after_terminating(self, mocker):
        process = mocker.Mock()
        process.poll.return_value = 0
        browser_proxy._kill_tunnel_process(process)
        process.terminate.assert_called_once()
        process.kill.assert_not_called()

    def test_a_process_that_will_not_exit_is_killed(self, mocker):
        mocker.patch("time.sleep")
        process = mocker.Mock()
        process.poll.return_value = None
        browser_proxy._kill_tunnel_process(process)
        process.kill.assert_called_once()

    def test_nothing_to_kill(self):
        browser_proxy._kill_tunnel_process(None)


class TestOrphanSweep:
    def _process(self, mocker, name, cmdline, pid=1):
        process = mocker.Mock()
        process.pid = pid
        process.info = {"pid": pid, "name": name, "cmdline": cmdline}
        return process

    def test_the_startup_sweep_kills_every_tunnel_of_ours_and_nothing_else(self, mocker):
        ours = self._process(mocker, "ssh.exe", browser_proxy._ssh_tunnel_command(_Target("h", 22, "u"), 8251), 1)
        legacy = self._process(
            mocker, "ssh", ["ssh", "-N", "-L", "127.0.0.1:1:localhost:1", "dd@localhost"], 2
        )  # a tunnel from before the tag existed
        other = self._process(mocker, "ssh", ["ssh", "-L", "1:2:3", "someone@else"], 3)
        unrelated = self._process(mocker, "python", ["python", "app.py"], 4)
        mocker.patch("psutil.process_iter", return_value=[ours, legacy, other, unrelated])

        browser_proxy._kill_orphaned_tunnels()

        ours.kill.assert_called_once()
        other.kill.assert_not_called()
        unrelated.kill.assert_not_called()
        assert (
            legacy.kill.call_count == 0
        )  # a tunnel of an older daemon is not recognized, a one-time leftover after upgrading

    def test_a_targeted_sweep_only_kills_that_tunnel(self, mocker):
        target = _Target("10.0.0.2", 22, "admin")
        mine = self._process(mocker, "ssh", browser_proxy._ssh_tunnel_command(target, 8251), 1)
        another_port = self._process(mocker, "ssh", browser_proxy._ssh_tunnel_command(target, 9000), 2)
        mocker.patch("psutil.process_iter", return_value=[mine, another_port])

        browser_proxy._kill_orphaned_tunnels(target, 8251)

        mine.kill.assert_called_once()
        another_port.kill.assert_not_called()

    def test_processes_that_vanish_are_skipped(self, mocker):
        import psutil

        gone = self._process(mocker, "ssh", browser_proxy._ssh_tunnel_command(_Target("h", 22, "u"), 1))
        gone.kill.side_effect = psutil.NoSuchProcess(1)
        mocker.patch("psutil.process_iter", return_value=[gone])
        browser_proxy._kill_orphaned_tunnels()


class TestLookups:
    @pytest.mark.parametrize(
        "content", ["{not json", json.dumps({"t": "not an object"}), json.dumps({"t": {"host": "h"}})]
    )
    def test_a_damaged_registry_means_no_target(self, tmp_path, monkeypatch, content):
        path = tmp_path / "registrations.json"
        path.write_text(content, encoding="utf-8")
        monkeypatch.setattr(browser_proxy, "_registry_file", str(path))

        assert browser_proxy._lookup_token("t") is None

    def test_an_unreadable_registry_means_no_target(self, tmp_path, monkeypatch):
        monkeypatch.setattr(browser_proxy, "_registry_file", str(tmp_path / "missing.json"))
        assert browser_proxy._lookup_token("t") is None


class TestServing:
    @pytest.mark.usefixtures("registry")
    def test_the_handler_answers_over_http(self, mocker):
        import threading
        import urllib.error
        import urllib.request
        from http.server import HTTPServer

        opened = mocker.patch.object(browser_proxy, "_open_browser")
        server = HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            assert urllib.request.urlopen(f"{base}/", timeout=10).status == 200
            assert (
                urllib.request.urlopen(f"{base}/open?token=good-token&url=https%3A%2F%2Fexample.com", timeout=10).status
                == 200
            )
            with pytest.raises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(f"{base}/open?token=bad&url=https%3A%2F%2Fexample.com", timeout=10)
            assert refused.value.code == 403
        finally:
            server.shutdown()
            server.server_close()

        opened.assert_called_once_with("https://example.com")

    def test_serve_listens_on_the_given_port_and_sweeps_in_the_background(self, mocker, tmp_path):
        mocker.patch("logging.basicConfig")
        server = mocker.patch.object(browser_proxy, "HTTPServer")
        sweep = mocker.patch.object(browser_proxy, "_kill_orphaned_tunnels")

        browser_proxy.serve(27952, str(tmp_path / "log"), str(tmp_path / "registry.json"))

        assert server.call_args.args[0] == ("0.0.0.0", 27952)
        server.return_value.serve_forever.assert_called_once()
        assert browser_proxy._registry_file == str(tmp_path / "registry.json")
        assert browser_proxy._sweep_done.wait(10)
        sweep.assert_called_once_with()

    def test_the_browser_is_opened_with_webbrowser(self, mocker):
        opened = mocker.patch("webbrowser.open")
        browser_proxy._open_browser("https://example.com")
        opened.assert_called_once_with("https://example.com")
