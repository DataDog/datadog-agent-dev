# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import itertools
import json

import pytest

from dda.env.dev import browser_proxy_manager
from dda.env.dev.browser_proxy_manager import DAEMON_MODULE, BrowserProxyManager

pytestmark = [pytest.mark.usefixtures("private_storage")]


@pytest.fixture
def manager(app):
    return BrowserProxyManager(app)


@pytest.fixture
def running(mocker):
    return mocker.patch.object(browser_proxy_manager, "can_connect", return_value=True)


@pytest.fixture
def not_running(mocker):
    return mocker.patch.object(browser_proxy_manager, "can_connect", return_value=False)


@pytest.fixture
def spawn(mocker):
    return mocker.patch("dda.utils.process.SubprocessRunner.spawn_daemon", return_value=4242)


def test_daemon_command_uses_fixed_port_log_and_registry(manager):
    command = manager.daemon_command()
    assert command[1:3] == ["-m", DAEMON_MODULE]
    assert command[3] == str(manager.port)
    assert command[command.index("--log-file") + 1] == str(manager.log_file)
    assert command[command.index("--registry") + 1] == str(manager.registry_file)


def test_port_is_stable(app):
    assert BrowserProxyManager(app).port == BrowserProxyManager(app).port


class TestEnsureStarted:
    def test_noop_when_already_answering(self, manager, running, spawn):
        manager.ensure_started()

        running.assert_called()
        spawn.assert_not_called()

    def test_spawns_and_records_pid(self, manager, mocker, spawn):
        # Not answering at first, answering once spawned
        mocker.patch.object(browser_proxy_manager, "can_connect", side_effect=[False, True])
        manager.ensure_started()

        spawn.assert_called_once_with(manager.daemon_command())
        assert manager.pid_file.read_text(encoding="utf-8") == "4242"

    def test_aborts_when_it_never_answers(self, manager, mocker, not_running, spawn):  # noqa: ARG002
        mocker.patch.object(browser_proxy_manager, "STARTUP_TIMEOUT", 0)
        with pytest.raises(SystemExit):
            manager.ensure_started()


class TestEnsureStartedWithoutWaiting:
    """Environments that do not need tokens only need the daemon to be on its way."""

    def test_returns_right_after_spawning(self, manager, not_running, spawn):
        manager.ensure_started(wait=False)

        spawn.assert_called_once()
        assert not_running.call_count == 1  # never polled

    def test_does_not_spawn_a_second_daemon_while_the_first_starts(self, manager, mocker, not_running, spawn):  # noqa: ARG002
        manager.pid_file.write_text("77", encoding="utf-8")
        process = mocker.Mock()
        process.is_running.return_value = True
        process.cmdline.return_value = ["python", "-m", DAEMON_MODULE]
        mocker.patch("psutil.Process", return_value=process)

        manager.ensure_started(wait=False)

        spawn.assert_not_called()

    def test_a_pid_file_of_an_unrelated_process_is_ignored(self, manager, mocker, not_running, spawn):  # noqa: ARG002
        manager.pid_file.write_text("77", encoding="utf-8")
        process = mocker.Mock()
        process.is_running.return_value = True
        process.cmdline.return_value = ["notepad.exe"]
        mocker.patch("psutil.Process", return_value=process)

        manager.ensure_started(wait=False)

        spawn.assert_called_once()


class TestDaemonThatPredatesRegistrations:
    def _daemons(self, mocker, *commands):
        mocker.patch.object(BrowserProxyManager, "daemon_commands", return_value=[list(c) for c in commands])

    def test_a_current_daemon_is_kept(self, manager, mocker, running, spawn):  # noqa: ARG002
        self._daemons(mocker, ["python", "-m", DAEMON_MODULE, "1", "--registry", str(manager.registry_file)])

        manager.ensure_started(tokens=True)

        spawn.assert_not_called()

    @pytest.mark.parametrize(
        "command",
        [
            ["python", "-m", DAEMON_MODULE, "1", "--log-file", "x"],
            ["python", "-m", DAEMON_MODULE, "1", "--registry", "somewhere-else.json"],
        ],
    )
    def test_a_daemon_that_cannot_see_the_registry_is_replaced(self, manager, mocker, spawn, command):
        self._daemons(mocker, command)
        # Answering until it is killed, then answering again once the new one is up
        answers = itertools.chain([True, False], itertools.repeat(True))
        mocker.patch.object(browser_proxy_manager, "can_connect", side_effect=answers)
        killed = mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[5])
        process = mocker.patch("psutil.Process")

        manager.ensure_started(tokens=True)

        killed.assert_called()
        process.assert_called_once_with(5)
        process.return_value.kill.assert_called_once()
        spawn.assert_called_once_with(manager.daemon_command())

    def test_tokens_are_not_needed_for_other_environments(self, manager, mocker, running, spawn):  # noqa: ARG002
        self._daemons(mocker, ["python", "-m", DAEMON_MODULE, "1"])

        manager.ensure_started()

        spawn.assert_not_called()


class TestStart:
    def test_refuses_when_running(self, manager, running, spawn):  # noqa: ARG002
        with pytest.raises(SystemExit):
            manager.start()

        spawn.assert_not_called()


class TestStop:
    @pytest.fixture(autouse=True)
    def sweep(self, mocker):
        # Never look for, and kill, real tunnels
        return mocker.patch("dda.env.dev.browser_proxy._kill_orphaned_tunnels")

    def test_kills_every_daemon_and_removes_pid_file(self, manager, mocker):
        manager.pid_file.write_text("1", encoding="utf-8")
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[10, 11])
        process = mocker.patch("psutil.Process")

        manager.stop()

        assert [call.args[0] for call in process.call_args_list] == [10, 11]
        assert process.return_value.kill.call_count == 2
        assert not manager.pid_file.exists()

    def test_not_running(self, manager, mocker):
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[])
        process = mocker.patch("psutil.Process")

        manager.stop()

        process.assert_not_called()

    def test_closes_the_tunnels_after_the_daemon(self, manager, mocker, sweep):
        calls = []
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[10])
        process = mocker.patch("psutil.Process")
        process.return_value.kill.side_effect = lambda: calls.append("daemon")
        sweep.side_effect = lambda: calls.append("tunnels")

        manager.stop()

        # They are separate processes, so they outlive the daemon unless they are closed too
        assert calls == ["daemon", "tunnels"]

    def test_closes_leftover_tunnels_even_when_the_daemon_is_gone(self, manager, mocker, sweep):
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[])

        manager.stop()

        sweep.assert_called_once_with()


class TestStatus:
    def test_lists_registered_environments(self, manager, running, mocker, capsys):  # noqa: ARG002
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[7])
        manager.registry_file.write_text(
            json.dumps({"token": {"environment": "hyper-v/default", "user": "admin", "host": "10.0.0.2"}}),
            encoding="utf-8",
        )

        manager.status()

        captured = capsys.readouterr()
        output = captured.out + captured.err
        assert f"running on port {manager.port}" in output
        assert "hyper-v/default -> admin@10.0.0.2" in output
        assert "token" not in output

    def test_not_running_without_registrations(self, manager, not_running, mocker, capsys):  # noqa: ARG002
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[])

        manager.status()

        captured = capsys.readouterr()
        output = captured.out + captured.err
        assert "not running" in output
        assert "No environments are registered" in output

    def test_corrupt_registry_is_treated_as_empty(self, manager):
        manager.registry_file.write_text("{not json", encoding="utf-8")
        assert manager.registrations() == {}


def test_daemon_pids_match_by_module_in_command_line(manager, mocker):
    class FakeProcess:
        def __init__(self, pid, cmdline):
            self.info = {"pid": pid, "cmdline": cmdline}

    processes = [
        FakeProcess(1, ["python", "-m", DAEMON_MODULE, "27952"]),
        FakeProcess(2, ["python", "-m", "something.else"]),
        FakeProcess(3, None),
        FakeProcess(4, ["pythonw", "-m", DAEMON_MODULE]),
    ]
    mocker.patch("psutil.process_iter", return_value=processes)

    assert manager.daemon_pids() == [1, 4]


@pytest.mark.parametrize("command", ["start", "stop", "status", "log"])
def test_commands_are_registered(dda, command):
    result = dda("self", "browser-proxy", command, "--help")
    result.check_exit_code(0)
    assert "Usage" in result.output
