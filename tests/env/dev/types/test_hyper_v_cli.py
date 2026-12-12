# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
"""
The `dda env dev` commands for the `hyper-v` type, against the fake Hyper-V host. The type is only offered on
Windows hosts, so these only run there, like the other command tests for the type.
"""

from __future__ import annotations

import sys

import pytest

pytestmark = [
    pytest.mark.usefixtures("private_storage"),
    pytest.mark.skipif(sys.platform != "win32", reason="The hyper-v type is only available on Windows"),
]


def run(dda, command, *args):
    return dda("env", "dev", command, "-t", "hyper-v", *args)


class TestCommands:
    def test_start_then_status_then_stop_then_remove(self, dda, host):
        result = run(dda, "start", "--vm", "build")
        result.check_exit_code(0)
        assert "Environment ready: build" in result.output
        assert "dda" in host.fake.switches

        result = run(dda, "status")
        result.check_exit_code(0)
        assert "started" in result.output

        result = run(dda, "stop")
        result.check_exit_code(0)
        assert "stopped" in run(dda, "status").output

        # Starting it again does not ask for a password or prepare the guest again
        host.prompts.clear()
        host.fake.guest_preparations.clear()
        run(dda, "start").check_exit_code(0)
        assert host.prompts == []
        assert host.fake.guest_preparations == []

        run(dda, "stop", "-r").check_exit_code(0)
        assert "dda" not in host.fake.switches
        result = run(dda, "status")
        assert "nonexistent" in result.output

    def test_forward_host_is_an_option_and_reaches_the_guest(self, dda, host):
        run(dda, "start", "--vm", "build", "--forward-host", "login.example.com").check_exit_code(0)

        assert host.fake.guest_preparations[0]["args"]["hosts"] == ["login.example.com"]
        result = dda("env", "dev", "show")
        result.check_exit_code(0)
        assert "login.example.com" in result.output
        assert "build" in result.output

    def test_options_cannot_be_changed_once_the_environment_exists(self, dda, host):
        run(dda, "start", "--vm", "build").check_exit_code(0)
        run(dda, "stop").check_exit_code(0)

        result = run(dda, "start", "--vm", "other")
        result.check_exit_code(1)
        assert "cannot be reconfigured" in result.output
        assert host.fake.guest_preparations[-1]["vm"] == "build"

    def test_a_started_environment_cannot_be_started_again(self, dda, host):  # noqa: ARG002
        run(dda, "start", "--vm", "build").check_exit_code(0)

        result = run(dda, "start")
        result.check_exit_code(1)
        assert "Cannot start developer environment" in result.output

    def test_a_failure_is_reported_without_a_traceback(self, dda, host):
        host.fake.admin = False
        result = run(dda, "start", "--vm", "build")

        result.check_exit_code(1)
        assert "needs an administrator terminal" in result.output
        assert "Traceback" not in result.output

    def test_gui_opens_the_console(self, dda, host, mocker):  # noqa: ARG002
        run(dda, "start", "--vm", "build").check_exit_code(0)
        mocker.patch("shutil.which", return_value="vmconnect.exe")
        spawn = mocker.patch("dda.utils.process.SubprocessRunner.spawn_daemon")

        run(dda, "gui").check_exit_code(0)
        spawn.assert_called_once_with(["vmconnect.exe", "localhost", "build"])

    def test_run_executes_over_ssh_with_the_pinned_host_key(self, dda, host, mocker):  # noqa: ARG002
        run(dda, "start", "--vm", "build").check_exit_code(0)
        exit_with = mocker.patch("dda.utils.process.SubprocessRunner.exit_with")

        run(dda, "run", "--", "hostname", "-f").check_exit_code(0)
        (command,) = exit_with.call_args.args
        assert command[0] == "ssh"
        assert "StrictHostKeyChecking=yes" in command
        assert "HostKeyAlias=dda-default-build" in command
        assert command[-1] == "hostname -f"

    def test_shell_replaces_the_process_with_an_interactive_ssh(self, dda, host, mocker):  # noqa: ARG002
        run(dda, "start", "--vm", "build").check_exit_code(0)
        replace = mocker.patch("dda.utils.process.SubprocessRunner.replace_current_process")

        run(dda, "shell").check_exit_code(0)
        (command,) = replace.call_args.args
        assert command[:2] == ["ssh", "-t"]

    def test_the_repository_options_are_refused(self, dda, host):  # noqa: ARG002
        run(dda, "start", "--vm", "build").check_exit_code(0)

        result = run(dda, "run", "--repo", "datadog-agent", "--", "ls")
        result.check_exit_code(1)
        assert "does not manage repositories" in result.output

    def test_files_are_copied_with_scp(self, dda, host, mocker, tmp_path):  # noqa: ARG002
        run(dda, "start", "--vm", "build").check_exit_code(0)
        runner = mocker.patch("dda.utils.process.SubprocessRunner.run")

        dda("env", "dev", "fs", "export", "-t", "hyper-v", "C:/out", str(tmp_path)).check_exit_code(0)
        assert runner.call_args.args[0][0] == "scp"
