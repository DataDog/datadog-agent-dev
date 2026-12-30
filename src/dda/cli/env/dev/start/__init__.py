# SPDX-FileCopyrightText: 2024-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

from typing import TYPE_CHECKING

import click

from dda.cli.base import dynamic_command
from dda.cli.env.dev.utils import get_env_type, option_env_type, show_status_problem
from dda.env.dev import get_dev_env

if TYPE_CHECKING:
    from dda.cli.application import Application
    from dda.cli.base import DynamicContext


def resolve_environment(ctx: DynamicContext, param: click.Option, value: str) -> str:
    from msgspec_click import generate_options

    env_type = get_env_type(ctx, param, value)
    env_class = get_dev_env(env_type)
    unsupported = env_class.unsupported_options()
    ctx.dynamic_params.extend(
        option for option in generate_options(env_class.config_class()) if option.name not in unsupported
    )
    return env_type


@dynamic_command(
    short_help="Start a developer environment",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
@option_env_type(callback=resolve_environment)
@click.option("--id", "instance", default="default", help="Unique identifier for the environment")
@click.pass_context
def cmd(ctx: click.Context, *, env_type: str, instance: str) -> None:
    """
    Start a developer environment.
    """
    import msgspec

    from dda.env.models import EnvironmentState

    app: Application = ctx.obj

    dynamic_context = ctx.get_dynamic_sibling()  # type: ignore[attr-defined]
    dynamic_options = {
        param: value
        for param, value in dynamic_context.params.items()
        if dynamic_context.get_parameter_source(param).name != "DEFAULT"
    }
    env_class = get_dev_env(env_type)
    # Inspect the saved engine first. Its container may have been removed outside DDA.
    env = env_class(app=app, name=env_type, instance=instance)
    status = env.status() if env.config_file.is_file() else None
    if status is None or status.state == EnvironmentState.NONEXISTENT:
        user_config = dict(app.config.envs.get(env_type, {}))
        rejected = sorted({key.replace("-", "_") for key in user_config} & env_class.unsupported_options())
        if rejected:
            app.abort(
                f"The `{env_type}` developer environment does not support these options, remove them from "
                f"`[envs.{env_type}]` in your configuration: {', '.join(rejected)}"
            )

        user_config.update(dynamic_options)
        if "clone" not in user_config and app.config.env.dev.clone_repos:
            user_config["clone"] = True
        if "shell" not in user_config and app.config.env.dev.universal_shell:
            user_config["shell"] = "nu"

        config = msgspec.convert(user_config, env_class.config_class())
        env = env_class(app=app, name=env_type, instance=instance, config=config)
        status = env.status()
        if status.state == EnvironmentState.STOPPED:
            app.abort("Cannot restart a stopped environment without its saved configuration. Remove it first.")
    elif dynamic_options:
        options = ", ".join(sorted(dynamic_options))
        app.abort(
            f"Cannot reconfigure an existing environment with the following options: {options}\n"
            "To change the configuration, you must remove the environment after stopping it."
        )

    transition_states = {EnvironmentState.NONEXISTENT, EnvironmentState.STOPPED}
    if status.state not in transition_states:
        show_status_problem(app, status)
        app.abort(
            f"Cannot start developer environment `{env_type}` in state `{status.state}`, must be one of: "
            f"{', '.join(sorted(transition_states))}"
        )

    env.start()
