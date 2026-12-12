# SPDX-FileCopyrightText: 2024-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

import click

from dda.env.dev import AVAILABLE_DEV_ENVS, DEFAULT_DEV_ENV

if TYPE_CHECKING:
    from dda.cli.application import Application
    from dda.env.models import EnvironmentStatus


def get_env_type(ctx: click.Context, param: click.Option, value: str | None) -> str:
    if value:
        return value

    app: Application = ctx.obj
    env_type = app.config.env.dev.default_type or DEFAULT_DEV_ENV
    param.default = env_type
    return env_type


option_env_type = partial(
    click.option,
    "--type",
    "-t",
    "env_type",
    type=click.Choice(AVAILABLE_DEV_ENVS),
    show_default=True,
    is_eager=True,
    callback=get_env_type,
    help="The type of developer environment",
)


def show_status_problem(app: Application, status: EnvironmentStatus) -> None:
    """
    Show why an environment is in a state that a command cannot work with, for the states where the environment
    type has an explanation to give such as a missing permission.
    """
    from dda.env.models import EnvironmentState

    if status.info and status.state in {EnvironmentState.UNKNOWN, EnvironmentState.ERROR}:
        app.display_error(status.info)
