# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

from typing import TYPE_CHECKING

from dda.cli.base import dynamic_command, pass_app

if TYPE_CHECKING:
    from dda.cli.application import Application


@dynamic_command(short_help="Start the browser proxy")
@pass_app
def cmd(app: Application) -> None:
    """
    Start the browser proxy that forwards links from developer environments to the host browser.
    """
    from dda.env.dev.browser_proxy_manager import BrowserProxyManager

    manager = BrowserProxyManager(app)
    manager.start()
