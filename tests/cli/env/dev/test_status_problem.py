# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import pytest

from dda.cli.env.dev.utils import show_status_problem
from dda.env.models import EnvironmentState, EnvironmentStatus


class TestShowStatusProblem:
    @pytest.mark.parametrize("state", [EnvironmentState.UNKNOWN, EnvironmentState.ERROR])
    def test_explains_states_that_cannot_be_worked_with(self, app, capsys, state):
        show_status_problem(app, EnvironmentStatus(state=state, info="Access was denied."))

        assert "Access was denied." in capsys.readouterr().err

    @pytest.mark.parametrize(
        "status",
        [
            EnvironmentStatus(state=EnvironmentState.STOPPED, info="VM is Off"),
            EnvironmentStatus(state=EnvironmentState.STARTED, info="192.168.61.10"),
            EnvironmentStatus(state=EnvironmentState.UNKNOWN),
        ],
    )
    def test_stays_quiet_otherwise(self, app, capsys, status):
        show_status_problem(app, status)

        captured = capsys.readouterr()
        assert captured.out == captured.err == ""


@pytest.mark.parametrize(
    "command",
    [["start"], ["stop"], ["shell"], ["gui"], ["remove"], ["run", "--", "hostname"]],
)
def test_commands_show_why_the_environment_could_not_be_used(dda, mocker, command):
    mocker.patch(
        "dda.env.dev.types.linux_container.LinuxContainer.status",
        return_value=EnvironmentStatus(state=EnvironmentState.UNKNOWN, info="Docker is not reachable."),
    )

    result = dda("env", "dev", command[0], "-t", "linux-container", *command[1:])

    result.check_exit_code(1)
    assert "Docker is not reachable." in result.output
    assert "state `unknown`" in result.output
