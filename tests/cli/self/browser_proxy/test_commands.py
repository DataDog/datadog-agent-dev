# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import json

import pytest

from dda.env.dev import browser_proxy_manager
from dda.env.dev.browser_proxy_manager import BrowserProxyManager

pytestmark = [pytest.mark.usefixtures("private_storage")]


@pytest.fixture
def manager(app):
    return BrowserProxyManager(app)


@pytest.fixture
def answering(mocker):
    return mocker.patch.object(browser_proxy_manager, "can_connect", return_value=True)


@pytest.fixture
def silent(mocker):
    return mocker.patch.object(browser_proxy_manager, "can_connect", return_value=False)


@pytest.fixture
def spawn(mocker):
    return mocker.patch("dda.utils.process.SubprocessRunner.spawn_daemon", return_value=4242)


class TestStatus:
    def test_not_running(self, dda, silent, mocker):  # noqa: ARG002
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[])
        result = dda("self", "browser-proxy", "status")

        result.check_exit_code(0)
        assert "not running" in result.output
        assert "No environments are registered" in result.output

    def test_running_with_registrations(self, dda, manager, answering, mocker):  # noqa: ARG002
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[123])
        manager.registry_file.write_text(
            json.dumps({"t": {"environment": "hyper-v/default", "user": "Administrator", "host": "10.0.0.2"}}),
            encoding="utf-8",
        )
        result = dda("self", "browser-proxy", "status")

        result.check_exit_code(0)
        assert f"running on port {manager.port}" in result.output
        assert "Process ID: 123" in result.output
        assert "hyper-v/default -> Administrator@10.0.0.2" in result.output

    def test_a_process_that_does_not_answer(self, dda, silent, mocker):  # noqa: ARG002
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[5])
        result = dda("self", "browser-proxy", "status")

        assert "exists but is not answering" in result.output


class TestStartAndStop:
    @pytest.fixture(autouse=True)
    def sweep(self, mocker):
        # Never look for, and kill, real tunnels
        return mocker.patch("dda.env.dev.browser_proxy._kill_orphaned_tunnels")

    def test_start_spawns_the_daemon_and_waits(self, dda, manager, mocker, spawn):
        mocker.patch.object(browser_proxy_manager, "can_connect", side_effect=[False, False, True])
        result = dda("self", "browser-proxy", "start")

        result.check_exit_code(0)
        spawn.assert_called_once_with(manager.daemon_command())
        assert "is running on port" in result.output

    def test_start_refuses_when_already_running(self, dda, answering, spawn):  # noqa: ARG002
        result = dda("self", "browser-proxy", "start")

        result.check_exit_code(1)
        assert "already running" in result.output
        spawn.assert_not_called()

    def test_stop_kills_every_daemon_whoever_started_it(self, dda, manager, mocker):
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[7, 8])
        process = mocker.patch("psutil.Process")
        manager.pid_file.write_text("7", encoding="utf-8")

        result = dda("self", "browser-proxy", "stop")

        result.check_exit_code(0)
        assert [call.args for call in process.call_args_list] == [(7,), (8,)]
        assert not manager.pid_file.exists()
        assert "was stopped" in result.output

    def test_stop_when_nothing_runs(self, dda, mocker):
        mocker.patch.object(BrowserProxyManager, "daemon_pids", return_value=[])
        result = dda("self", "browser-proxy", "stop")

        result.check_exit_code(0)
        assert "not running" in result.output


class TestLog:
    def test_without_a_log(self, dda):
        result = dda("self", "browser-proxy", "log")

        result.check_exit_code(0)
        assert "No logs available" in result.output

    def test_prints_the_log(self, dda, manager):
        manager.log_file.write_text("line one\nline two\n", encoding="utf-8")
        result = dda("self", "browser-proxy", "log")

        result.check_exit_code(0)
        assert "line two" in result.output
