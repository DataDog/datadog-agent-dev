# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import pytest

from dda.env.dev.interface import DeveloperEnvironmentInterface
from dda.env.dev.types.linux_container import LinuxContainer
from dda.env.models import EnvironmentState, EnvironmentStatus


@pytest.fixture
def type_without_code(mocker):
    """A type that does not manage code, which is what `linux-container` would be without `clone` and `repos`."""
    mocker.patch.object(LinuxContainer, "unsupported_options", classmethod(lambda _cls: frozenset({"clone", "repos"})))


def test_types_support_everything_by_default():
    assert DeveloperEnvironmentInterface.unsupported_options() == frozenset()
    assert LinuxContainer.unsupported_options() == frozenset()


class TestStart:
    def test_every_option_is_offered_by_default(self, dda):
        result = dda("env", "dev", "start", "-t", "linux-container", "--help")

        result.check_exit_code(0)
        assert "--clone" in result.output
        assert "--repo" in result.output

    @pytest.mark.usefixtures("type_without_code")
    def test_they_are_not_in_the_help(self, dda):
        result = dda("env", "dev", "start", "-t", "linux-container", "--help")

        result.check_exit_code(0)
        assert "--image" in result.output
        assert "--clone" not in result.output
        assert "--repo" not in result.output

    @pytest.mark.usefixtures("type_without_code")
    @pytest.mark.parametrize("args", [["--clone"], ["--repo", "datadog-agent"], ["-r", "datadog-agent"]])
    def test_they_are_not_options(self, dda, args):
        result = dda("env", "dev", "start", "-t", "linux-container", *args)

        result.check_exit_code(2)
        assert "No such option" in result.output

    @pytest.mark.usefixtures("type_without_code")
    @pytest.mark.parametrize("key", ["repos", "clone"])
    def test_the_configuration_for_the_type_cannot_set_them(self, dda, config_file, key):
        config_file.data["envs"] = {"linux-container": {key: True}}
        config_file.save()

        result = dda("env", "dev", "start", "-t", "linux-container")

        result.check_exit_code(1)
        assert "does not support these options" in result.output
        assert key in result.output

    @pytest.mark.usefixtures("type_without_code")
    def test_a_global_default_to_clone_is_not_an_error(self, dda, config_file, mocker):
        # The setting applies to every type, so a type that does not manage code just ignores it
        config_file.data["env"] = {"dev": {"clone-repos": True}}
        config_file.save()
        start = mocker.patch.object(LinuxContainer, "start")
        mocker.patch.object(
            LinuxContainer, "status", return_value=EnvironmentStatus(state=EnvironmentState.NONEXISTENT)
        )
        mocker.patch.object(LinuxContainer, "save_config")

        result = dda("env", "dev", "start", "-t", "linux-container")

        result.check_exit_code(0)
        start.assert_called_once()


@pytest.mark.usefixtures("private_storage")
class TestShow:
    @pytest.fixture
    def saved(self, app, mocker):
        mocker.patch.object(LinuxContainer, "status", return_value=EnvironmentStatus(state=EnvironmentState.STOPPED))
        LinuxContainer(app=app, name="linux-container", instance="default").save_config()

    def test_shows_every_option_by_default(self, dda, saved):  # noqa: ARG002
        result = dda("env", "dev", "show")

        result.check_exit_code(0)
        assert "clone" in result.output

    @pytest.mark.usefixtures("type_without_code")
    def test_hides_the_ones_that_do_not_apply(self, dda, saved):  # noqa: ARG002
        result = dda("env", "dev", "show")

        result.check_exit_code(0)
        assert "image" in result.output
        assert "clone" not in result.output
        assert "repos" not in result.output
