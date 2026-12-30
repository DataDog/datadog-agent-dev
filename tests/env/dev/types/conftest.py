# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from dda.env.dev.types.hyper_v import HyperV, HyperVConfig
from tests.env.dev.types.fake_hyperv import FakeGuest, FakeHyperV

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

    from dda.cli.application import Application
    from dda.env.dev.types.hyper_v import HyperVState

PASSWORD = "hunter2"


class Host:
    """The fake host, and the ways of driving `dda` against it."""

    def __init__(self, fake: FakeHyperV, app: Application, mocker: MockerFixture) -> None:
        self.fake = fake
        self.app = app
        self.proxy_starts = mocker.patch("dda.env.dev.browser_proxy_manager.BrowserProxyManager.ensure_started")
        self.prompts: list[str] = []
        self.password = PASSWORD
        self.installer = None

    def env(self, instance: str = "default", **config: Any) -> HyperV:
        config.setdefault("vm", "build")
        return HyperV(app=self.app, name="hyper-v", instance=instance, config=HyperVConfig(**config))

    def registrations(self, env: HyperV) -> dict[str, Any]:
        return env._registrations()  # noqa: SLF001

    def state(self, env: HyperV) -> HyperVState | None:
        return env._load_state()  # noqa: SLF001


@pytest.fixture
def host(mocker, app):
    fake = FakeHyperV()
    fake.add_vm("build", guest=FakeGuest(name="BUILD", password=PASSWORD))
    fake.add_vm("other", guest=FakeGuest(name="OTHER", password=PASSWORD))

    mocker.patch("dda.utils.hyperv.run_powershell", fake.run_powershell)
    mocker.patch("dda.utils.hyperv.is_admin", side_effect=lambda: fake.admin)
    mocker.patch("dda.utils.hyperv.can_connect", fake.can_connect)
    mocker.patch("dda.utils.hyperv.host_address_toward", fake.host_address_toward)
    mocker.patch("subprocess.run", fake.subprocess_run)
    mocker.patch("dda.utils.process.SubprocessRunner.run", lambda _self, command, **kw: fake.run_runner(command, **kw))
    mocker.patch("time.sleep")
    mocker.patch.object(HyperV, "_check_host")

    result = Host(fake, app, mocker)
    # Never download the real installer
    result.installer = mocker.patch.object(HyperV, "_fetch_openssh_installer", return_value="installer.msi")

    def prompt(text, **_kwargs):
        result.prompts.append(text)
        return {"Guest administrator user": "Administrator", "Password": PASSWORD, "Select a virtual machine": 1}[text]

    mocker.patch("click.prompt", prompt)
    return result
