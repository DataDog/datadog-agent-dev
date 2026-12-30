# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
"""Which developer environment types each platform offers, simulated so every platform checks all of them."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

import click
import pytest

from dda.env import dev

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from types import ModuleType

    from pytest_mock import MockerFixture


@pytest.fixture
def on_platform(mocker: MockerFixture) -> Generator[Callable[[str], ModuleType], None, None]:
    def switch(platform: str) -> ModuleType:
        mocker.patch("sys.platform", platform)
        importlib.reload(dev)
        return dev

    yield switch
    mocker.stopall()
    importlib.reload(dev)


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("win32", ["hyper-v", "linux-container", "windows-cloud", "windows-container"]),
        ("darwin", ["linux-container", "windows-cloud"]),
        ("linux", ["linux-container", "windows-cloud"]),
    ],
)
def test_types_offered_per_platform(on_platform, platform, expected):
    assert expected == on_platform(platform).AVAILABLE_DEV_ENVS


def test_hyper_v_is_unknown_off_windows(on_platform):
    for platform in ("darwin", "linux"):
        with pytest.raises(ValueError, match="Unknown developer environment: hyper-v"):
            on_platform(platform).get_dev_env("hyper-v")


def test_hyper_v_is_found_on_windows(on_platform):
    from dda.env.dev.types.hyper_v import HyperV

    assert on_platform("win32").get_dev_env("hyper-v") is HyperV


@pytest.mark.parametrize("env_type", ["windows-container", "windows-cloud"])
def test_types_that_do_not_exist_yet_explain_it(on_platform, env_type):
    with pytest.raises(click.UsageError, match=f"`{env_type}` developer environment is not available yet"):
        on_platform("win32").get_dev_env(env_type)
