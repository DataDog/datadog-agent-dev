# SPDX-FileCopyrightText: 2024-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from subprocess import CompletedProcess

import msgspec
import pytest

from dda.config.constants import AppEnvVars
from dda.env.dev.types.linux_container import LinuxContainer, LinuxContainerConfig, get_worktree_git_dirs
from dda.env.models import EnvironmentState, EnvironmentStatus
from dda.utils.fs import Path, cp_r
from dda.utils.git.constants import GitEnvVars

pytestmark = [pytest.mark.usefixtures("private_storage")]


@pytest.fixture(autouse=True)
def updated_config(config_file):
    # Allow Windows users to run these tests
    if sys.platform == "win32":
        config_file.data["env"] = {"dev": {"default-type": "linux-container"}}
        config_file.save()


@pytest.fixture(autouse=True)
def mock_browser_proxy(mocker):
    # Prevent the browser proxy daemon from launching real processes during tests. On Windows
    # a real Popen inherits the test CWD (a temp dir), holding a directory handle
    # that blocks pytest cleanup (WinError 32). Mocking here keeps all platforms
    # consistent without skipping browser-proxy logic in production code.
    mocker.patch("dda.env.dev.browser_proxy_manager.BrowserProxyManager.ensure_started")


@pytest.fixture(scope="module")
def host_user_args():
    return [] if sys.platform == "win32" else ["-e", f"HOST_UID={os.getuid()}", "-e", f"HOST_GID={os.getgid()}"]


def get_starship_mount(global_shared_dir: Path) -> list[str]:
    starship_config_file = Path.home() / ".config" / "starship.toml"
    if not starship_config_file.exists():
        return []

    return ["-v", f"{global_shared_dir / 'shell' / 'starship.toml'}:/.shared/shell/starship.toml"]


def get_aws_mount(home_dir: str = "/home/dd") -> list[str]:
    aws_dir = Path.home() / ".aws"
    if not aws_dir.is_dir():
        return []

    from dda.utils.container.model import Mount

    return [
        "--mount",
        Mount(type="bind", source=str(aws_dir), path=f"{home_dir}/.aws").as_csv(),
    ]


def get_codex_mount() -> list[str]:
    codex_home = Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else Path.home() / ".codex"
    codex_auth_file = codex_home / "auth.json"
    if not codex_auth_file.is_file():
        return []

    from dda.utils.container.model import Mount

    return [
        "--mount",
        Mount(type="bind", source=str(codex_auth_file), path="/.shared/shell/codex/auth.json").as_csv(),
    ]


def get_volumes() -> list[str]:
    return [*get_data_volumes(), *get_cache_volumes()]


def get_data_volumes() -> list[str]:
    return [
        "--mount",
        "type=volume,src=dda-env-dev-linux-container-data,dst=/var/lib/dd",
    ]


def get_cache_volumes() -> list[str]:
    return [
        "--mount",
        "type=volume,src=dda-env-dev-linux-container-cache,dst=/var/cache/dd",
    ]


def assert_ssh_config_written(method, hostname):
    method.assert_called_once_with(
        hostname,
        {
            "StrictHostKeyChecking": "no",
            "ForwardAgent": "yes",
            "UserKnownHostsFile": "/dev/null",
            "SetEnv": ["TERM=xterm-256color"],
        },
    )


def test_default_config(app):
    container = LinuxContainer(app=app, name="linux-container", instance="default")

    assert msgspec.to_builtins(container.config) == {
        "arch": None,
        "cli": "docker",
        "clone": False,
        "headless": False,
        "image": "registry.datadoghq.com/agent-dev-env-linux",
        "no_pull": False,
        "no_secrets": False,
        "repos": ["datadog-agent"],
        "shell": "zsh",
        "extra_volume_specs": [],
        "extra_mount_specs": [],
    }


def test_xdg_open_script_uses_lf_line_endings(app):
    # The script is mounted into and executed by the Linux container. CRLF endings (the
    # Windows text-mode default) would turn the `#!/usr/bin/env python3` shebang into a
    # nonexistent `python3\r` interpreter, so it must be written with LF on every host OS.
    container = LinuxContainer(app=app, name="linux-container", instance="default")
    container._write_xdg_open_script()  # noqa: SLF001

    raw = container._xdg_open_script_path.read_bytes()  # noqa: SLF001
    assert b"\r" not in raw
    assert raw.startswith(b"#!/usr/bin/env python3\n")


class TestStatus:
    def test_default(self, dda, helpers, mocker):
        mocker.patch("subprocess.run", return_value=CompletedProcess([], returncode=0, stdout="{}"))
        result = dda("env", "dev", "status")
        result.check(
            exit_code=0,
            stdout=helpers.dedent(
                """
                State: nonexistent
                """
            ),
        )

    @pytest.mark.parametrize(
        ("state", "data"),
        [
            pytest.param("started", {"Status": "running"}, id="running"),
            pytest.param("stopped", {"Status": "created"}, id="created"),
            pytest.param("stopped", {"Status": "paused"}, id="paused"),
            pytest.param("stopped", {"Status": "exited", "ExitCode": 0}, id="exited without error"),
            pytest.param("error", {"Status": "exited", "ExitCode": 1}, id="exited with error"),
            pytest.param("starting", {"Status": "restarting"}, id="restarting"),
            pytest.param("stopping", {"Status": "removing"}, id="removing"),
            pytest.param("unknown", {"Status": "foo"}, id="unknown"),
        ],
    )
    def test_states(self, dda, helpers, mocker, state, data):
        mocker.patch(
            "subprocess.run",
            return_value=CompletedProcess([], returncode=0, stdout=json.dumps([{"State": data}])),
        )
        result = dda("env", "dev", "status")
        result.check(
            exit_code=0,
            stdout=helpers.dedent(
                f"""
                State: {state}
                """
            ),
        )


class TestStart:
    def test_already_started(self, dda, helpers):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Start command checks the status
                1: CompletedProcess([], returncode=0, stdout=json.dumps([{"State": {"Status": "running"}}])),
            },
        ):
            result = dda("env", "dev", "start")

        result.check(
            exit_code=1,
            output=helpers.dedent(
                """
                Cannot start developer environment `linux-container` in state `started`, must be one of: nonexistent, stopped
                """
            ),
        )

    def test_default(self, dda, helpers, mocker, temp_dir, host_user_args):
        repos_dir = temp_dir / "repos"
        repos_dir.ensure_dir()
        repo_dir = repos_dir / "datadog-agent"
        repo_dir.ensure_dir()

        write_server_config = mocker.patch("dda.utils.ssh.write_server_config")
        with (
            repo_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=1, stdout="[]"),
                    2: CompletedProcess([], returncode=0, stdout=""),
                    # Capture image pull
                    # Capture container creation and startup
                    # Readiness check
                    6: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Pulling image: registry.datadoghq.com/agent-dev-env-linux
                Creating container: dda-linux-container-default
                Starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                """
            ),
        )

        assert_ssh_config_written(write_server_config, "localhost")

        shared_dir = temp_dir / "data" / "env" / "dev" / "linux-container" / "default" / ".shared"
        global_shared_dir = shared_dir.parent.parent / ".shared"
        xdg_open_script_path = shared_dir.parent / "bin" / "xdg-open"
        starship_mount = get_starship_mount(global_shared_dir)
        volumes = get_volumes()
        assert calls == [
            (
                ([helpers.locate("docker"), "pull", "registry.datadoghq.com/agent-dev-env-linux"],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                (
                    [
                        helpers.locate("docker"),
                        "create",
                        "--pull",
                        "never",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "26090:22",
                        "-p",
                        "31381:9000",
                        "-v",
                        "/var/run/docker.sock:/var/run/docker.sock",
                        "--add-host",
                        "host.docker.internal:host-gateway",
                        *host_user_args,
                        "-e",
                        "BROWSER",
                        "-v",
                        f"{xdg_open_script_path}:/usr/local/bin/xdg-open:ro",
                        "-e",
                        "DD_SHELL",
                        "-e",
                        AppEnvVars.TELEMETRY_API_KEY,
                        "-e",
                        AppEnvVars.TELEMETRY_USER_MACHINE_ID,
                        "-e",
                        GitEnvVars.AUTHOR_NAME,
                        "-e",
                        GitEnvVars.AUTHOR_EMAIL,
                        "-e",
                        AppEnvVars.ENV_TYPE,
                        "-e",
                        AppEnvVars.ENV_MANAGER,
                        "-e",
                        "AWS_PROFILE",
                        "-e",
                        "AWS_REGION",
                        "-e",
                        "AWS_DEFAULT_REGION",
                        "-v",
                        f"{shared_dir}:/.shared",
                        *starship_mount,
                        "-v",
                        f"{global_shared_dir / 'shell' / 'zsh' / '.zsh_history'}:/.shared/shell/zsh/.zsh_history",
                        *volumes,
                        *get_aws_mount(),
                        *get_codex_mount(),
                        "-v",
                        f"{repo_dir}:/repos/datadog-agent",
                        "registry.datadoghq.com/agent-dev-env-linux",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                ([helpers.locate("docker"), "start", mocker.ANY],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
        ]

    def test_clone(self, dda, helpers, mocker, temp_dir, host_user_args):
        write_server_config = mocker.patch("dda.utils.ssh.write_server_config")
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Start command checks the status
                1: CompletedProcess([], returncode=1, stdout="[]"),
                2: CompletedProcess([], returncode=0, stdout=""),
                # Capture image pull
                # Capture container creation and startup
                # Readiness check
                6: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                # Capture repo cloning
            },
        ) as calls:
            result = dda("env", "dev", "start", "--clone")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Pulling image: registry.datadoghq.com/agent-dev-env-linux
                Creating container: dda-linux-container-default
                Starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                Cloning repository: datadog-agent
                """
            ),
        )

        assert_ssh_config_written(write_server_config, "localhost")

        shared_dir = temp_dir / "data" / "env" / "dev" / "linux-container" / "default" / ".shared"
        global_shared_dir = shared_dir.parent.parent / ".shared"
        xdg_open_script_path = shared_dir.parent / "bin" / "xdg-open"
        starship_mount = get_starship_mount(global_shared_dir)
        volumes = get_volumes()
        assert calls == [
            (
                ([helpers.locate("docker"), "pull", "registry.datadoghq.com/agent-dev-env-linux"],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                (
                    [
                        helpers.locate("docker"),
                        "create",
                        "--pull",
                        "never",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "26090:22",
                        "-p",
                        "31381:9000",
                        "-v",
                        "/var/run/docker.sock:/var/run/docker.sock",
                        "--add-host",
                        "host.docker.internal:host-gateway",
                        *host_user_args,
                        "-e",
                        "BROWSER",
                        "-v",
                        f"{xdg_open_script_path}:/usr/local/bin/xdg-open:ro",
                        "-e",
                        "DD_SHELL",
                        "-e",
                        AppEnvVars.TELEMETRY_API_KEY,
                        "-e",
                        AppEnvVars.TELEMETRY_USER_MACHINE_ID,
                        "-e",
                        GitEnvVars.AUTHOR_NAME,
                        "-e",
                        GitEnvVars.AUTHOR_EMAIL,
                        "-e",
                        AppEnvVars.ENV_TYPE,
                        "-e",
                        AppEnvVars.ENV_MANAGER,
                        "-e",
                        "AWS_PROFILE",
                        "-e",
                        "AWS_REGION",
                        "-e",
                        "AWS_DEFAULT_REGION",
                        "-v",
                        f"{shared_dir}:/.shared",
                        *starship_mount,
                        "-v",
                        f"{global_shared_dir / 'shell' / 'zsh' / '.zsh_history'}:/.shared/shell/zsh/.zsh_history",
                        *volumes,
                        *get_aws_mount(),
                        *get_codex_mount(),
                        "registry.datadoghq.com/agent-dev-env-linux",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                ([helpers.locate("docker"), "start", mocker.ANY],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                (
                    [
                        helpers.locate("ssh"),
                        "-A",
                        "-q",
                        "-t",
                        "-p",
                        "26090",
                        "dd@localhost",
                        "--",
                        "cd /home/dd && git dd-clone datadog-agent",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE},
            ),
        ]

    def test_no_pull(self, dda, helpers, mocker, temp_dir, host_user_args):
        repos_dir = temp_dir / "repos"
        repos_dir.ensure_dir()
        repo_dir = repos_dir / "datadog-agent"
        repo_dir.ensure_dir()

        write_server_config = mocker.patch("dda.utils.ssh.write_server_config")
        with (
            repo_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=1, stdout="[]"),
                    2: CompletedProcess([], returncode=0, stdout=""),
                    # Capture container creation and startup
                    # Readiness check
                    5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Creating container: dda-linux-container-default
                Starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                """
            ),
        )

        assert_ssh_config_written(write_server_config, "localhost")

        shared_dir = temp_dir / "data" / "env" / "dev" / "linux-container" / "default" / ".shared"
        global_shared_dir = shared_dir.parent.parent / ".shared"
        xdg_open_script_path = shared_dir.parent / "bin" / "xdg-open"
        starship_mount = get_starship_mount(global_shared_dir)
        volumes = get_volumes()
        assert calls == [
            (
                (
                    [
                        helpers.locate("docker"),
                        "create",
                        "--pull",
                        "never",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "26090:22",
                        "-p",
                        "31381:9000",
                        "-v",
                        "/var/run/docker.sock:/var/run/docker.sock",
                        "--add-host",
                        "host.docker.internal:host-gateway",
                        *host_user_args,
                        "-e",
                        "BROWSER",
                        "-v",
                        f"{xdg_open_script_path}:/usr/local/bin/xdg-open:ro",
                        "-e",
                        "DD_SHELL",
                        "-e",
                        AppEnvVars.TELEMETRY_API_KEY,
                        "-e",
                        AppEnvVars.TELEMETRY_USER_MACHINE_ID,
                        "-e",
                        GitEnvVars.AUTHOR_NAME,
                        "-e",
                        GitEnvVars.AUTHOR_EMAIL,
                        "-e",
                        AppEnvVars.ENV_TYPE,
                        "-e",
                        AppEnvVars.ENV_MANAGER,
                        "-e",
                        "AWS_PROFILE",
                        "-e",
                        "AWS_REGION",
                        "-e",
                        "AWS_DEFAULT_REGION",
                        "-v",
                        f"{shared_dir}:/.shared",
                        *starship_mount,
                        "-v",
                        f"{global_shared_dir / 'shell' / 'zsh' / '.zsh_history'}:/.shared/shell/zsh/.zsh_history",
                        *volumes,
                        *get_aws_mount(),
                        *get_codex_mount(),
                        "-v",
                        f"{repo_dir}:/repos/datadog-agent",
                        "registry.datadoghq.com/agent-dev-env-linux",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                ([helpers.locate("docker"), "start", mocker.ANY],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
        ]

    def test_multiple(self, dda, helpers, mocker, temp_dir, host_user_args):
        repos_dir = temp_dir / "repos"
        repos_dir.ensure_dir()
        repo1_dir = repos_dir / "datadog-agent"
        repo1_dir.ensure_dir()
        repo2_dir = repos_dir / "integrations-core"
        repo2_dir.ensure_dir()

        write_server_config = mocker.patch("dda.utils.ssh.write_server_config")
        with (
            repo1_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=1, stdout="[]"),
                    2: CompletedProcess([], returncode=0, stdout=""),
                    # Capture image pull
                    # Capture container creation and startup
                    # Readiness check
                    6: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "-r", "datadog-agent", "-r", "integrations-core")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Pulling image: registry.datadoghq.com/agent-dev-env-linux
                Creating container: dda-linux-container-default
                Starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                """
            ),
        )

        assert_ssh_config_written(write_server_config, "localhost")

        shared_dir = temp_dir / "data" / "env" / "dev" / "linux-container" / "default" / ".shared"
        global_shared_dir = shared_dir.parent.parent / ".shared"
        xdg_open_script_path = shared_dir.parent / "bin" / "xdg-open"
        starship_mount = get_starship_mount(global_shared_dir)
        volumes = get_volumes()
        assert calls == [
            (
                ([helpers.locate("docker"), "pull", "registry.datadoghq.com/agent-dev-env-linux"],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                (
                    [
                        helpers.locate("docker"),
                        "create",
                        "--pull",
                        "never",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "26090:22",
                        "-p",
                        "31381:9000",
                        "-v",
                        "/var/run/docker.sock:/var/run/docker.sock",
                        "--add-host",
                        "host.docker.internal:host-gateway",
                        *host_user_args,
                        "-e",
                        "BROWSER",
                        "-v",
                        f"{xdg_open_script_path}:/usr/local/bin/xdg-open:ro",
                        "-e",
                        "DD_SHELL",
                        "-e",
                        AppEnvVars.TELEMETRY_API_KEY,
                        "-e",
                        AppEnvVars.TELEMETRY_USER_MACHINE_ID,
                        "-e",
                        GitEnvVars.AUTHOR_NAME,
                        "-e",
                        GitEnvVars.AUTHOR_EMAIL,
                        "-e",
                        AppEnvVars.ENV_TYPE,
                        "-e",
                        AppEnvVars.ENV_MANAGER,
                        "-e",
                        "AWS_PROFILE",
                        "-e",
                        "AWS_REGION",
                        "-e",
                        "AWS_DEFAULT_REGION",
                        "-v",
                        f"{shared_dir}:/.shared",
                        *starship_mount,
                        "-v",
                        f"{global_shared_dir / 'shell' / 'zsh' / '.zsh_history'}:/.shared/shell/zsh/.zsh_history",
                        *volumes,
                        *get_aws_mount(),
                        *get_codex_mount(),
                        "-v",
                        f"{repo1_dir}:/repos/datadog-agent",
                        "-v",
                        f"{repo2_dir}:/repos/integrations-core",
                        "registry.datadoghq.com/agent-dev-env-linux",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                ([helpers.locate("docker"), "start", mocker.ANY],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
        ]

    def test_multiple_clones(self, dda, helpers, mocker, temp_dir, host_user_args):
        write_server_config = mocker.patch("dda.utils.ssh.write_server_config")
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Start command checks the status
                1: CompletedProcess([], returncode=1, stdout="[]"),
                2: CompletedProcess([], returncode=0, stdout=""),
                # Capture image pull
                # Capture container creation and startup
                # Readiness check
                6: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                # Capture repo cloning
            },
        ) as calls:
            result = dda("env", "dev", "start", "-r", "datadog-agent@tag", "-r", "integrations-core", "--clone")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Pulling image: registry.datadoghq.com/agent-dev-env-linux
                Creating container: dda-linux-container-default
                Starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                Cloning repository: datadog-agent@tag
                Cloning repository: integrations-core
                """
            ),
        )

        assert_ssh_config_written(write_server_config, "localhost")

        shared_dir = temp_dir / "data" / "env" / "dev" / "linux-container" / "default" / ".shared"
        global_shared_dir = shared_dir.parent.parent / ".shared"
        xdg_open_script_path = shared_dir.parent / "bin" / "xdg-open"
        starship_mount = get_starship_mount(global_shared_dir)
        volumes = get_volumes()
        assert calls == [
            (
                ([helpers.locate("docker"), "pull", "registry.datadoghq.com/agent-dev-env-linux"],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                (
                    [
                        helpers.locate("docker"),
                        "create",
                        "--pull",
                        "never",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "26090:22",
                        "-p",
                        "31381:9000",
                        "-v",
                        "/var/run/docker.sock:/var/run/docker.sock",
                        "--add-host",
                        "host.docker.internal:host-gateway",
                        *host_user_args,
                        "-e",
                        "BROWSER",
                        "-v",
                        f"{xdg_open_script_path}:/usr/local/bin/xdg-open:ro",
                        "-e",
                        "DD_SHELL",
                        "-e",
                        AppEnvVars.TELEMETRY_API_KEY,
                        "-e",
                        AppEnvVars.TELEMETRY_USER_MACHINE_ID,
                        "-e",
                        GitEnvVars.AUTHOR_NAME,
                        "-e",
                        GitEnvVars.AUTHOR_EMAIL,
                        "-e",
                        AppEnvVars.ENV_TYPE,
                        "-e",
                        AppEnvVars.ENV_MANAGER,
                        "-e",
                        "AWS_PROFILE",
                        "-e",
                        "AWS_REGION",
                        "-e",
                        "AWS_DEFAULT_REGION",
                        "-v",
                        f"{shared_dir}:/.shared",
                        *starship_mount,
                        "-v",
                        f"{global_shared_dir / 'shell' / 'zsh' / '.zsh_history'}:/.shared/shell/zsh/.zsh_history",
                        *volumes,
                        *get_aws_mount(),
                        *get_codex_mount(),
                        "registry.datadoghq.com/agent-dev-env-linux",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                ([helpers.locate("docker"), "start", mocker.ANY],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                (
                    [
                        helpers.locate("ssh"),
                        "-A",
                        "-q",
                        "-t",
                        "-p",
                        "26090",
                        "dd@localhost",
                        "--",
                        "cd /home/dd && git dd-clone datadog-agent tag",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE},
            ),
            (
                (
                    [
                        helpers.locate("ssh"),
                        "-A",
                        "-q",
                        "-t",
                        "-p",
                        "26090",
                        "dd@localhost",
                        "--",
                        "cd /home/dd && git dd-clone integrations-core",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE},
            ),
        ]

    @pytest.mark.parametrize(
        ("volume_specs"),
        [
            # Case 1: Single -v
            ["-v", "/tmp/mounted:/tmp/mounted_abs"],
            # Case 2: Single --volume
            ["--volume", "/tmp/mounted:/tmp/mounted_abs"],
            # Case 3: -v and --volume
            ["-v", "/tmp/mounted:/tmp/mounted_abs", "--volume", "./mounted:/tmp/mounted_rel"],
        ],
    )
    def test_extra_volume_specs(self, dda, helpers, mocker, temp_dir, host_user_args, volume_specs):
        mocker.patch("dda.utils.ssh.write_server_config")

        shared_dir = temp_dir / "data" / "env" / "dev" / "linux-container" / "default" / ".shared"
        global_shared_dir = shared_dir.parent.parent / ".shared"
        xdg_open_script_path = shared_dir.parent / "bin" / "xdg-open"
        starship_mount = get_starship_mount(global_shared_dir)
        volumes = get_volumes()

        with (
            temp_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=1, stdout="[]"),
                    2: CompletedProcess([], returncode=0, stdout=""),
                    # Capture container creation and startup
                    # Readiness check
                    5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                    # Repo cloning
                    6: CompletedProcess([], returncode=0, stdout="{}"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "--clone", *volume_specs)

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Creating container: dda-linux-container-default
                Starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                Cloning repository: datadog-agent
                """
            ),
        )
        assert calls == [
            (
                (
                    [
                        helpers.locate("docker"),
                        "create",
                        "--pull",
                        "never",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "26090:22",
                        "-p",
                        "31381:9000",
                        "-v",
                        "/var/run/docker.sock:/var/run/docker.sock",
                        "--add-host",
                        "host.docker.internal:host-gateway",
                        *host_user_args,
                        "-e",
                        "BROWSER",
                        "-v",
                        f"{xdg_open_script_path}:/usr/local/bin/xdg-open:ro",
                        "-e",
                        "DD_SHELL",
                        "-e",
                        AppEnvVars.TELEMETRY_API_KEY,
                        "-e",
                        AppEnvVars.TELEMETRY_USER_MACHINE_ID,
                        "-e",
                        GitEnvVars.AUTHOR_NAME,
                        "-e",
                        GitEnvVars.AUTHOR_EMAIL,
                        "-e",
                        AppEnvVars.ENV_TYPE,
                        "-e",
                        AppEnvVars.ENV_MANAGER,
                        "-e",
                        "AWS_PROFILE",
                        "-e",
                        "AWS_REGION",
                        "-e",
                        "AWS_DEFAULT_REGION",
                        "-v",
                        f"{shared_dir}:/.shared",
                        *starship_mount,
                        "-v",
                        f"{global_shared_dir / 'shell' / 'zsh' / '.zsh_history'}:/.shared/shell/zsh/.zsh_history",
                        *volumes,
                        *get_aws_mount(),
                        *get_codex_mount(),
                        *[(x if x != "-v" else "--volume") for x in volume_specs],
                        "registry.datadoghq.com/agent-dev-env-linux",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                ([helpers.locate("docker"), "start", mocker.ANY],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
        ]

    @pytest.mark.parametrize(
        ("mount_specs"),
        [
            # Case 1: -m, single bind mount
            ["-m", "type=bind,src=/tmp/mounted,dst=/tmp/mounted_abs"],
            # Case 2: -m, single volume mount
            ["-m", "type=volume,src=some-volume,dst=/tmp/mounted_abs"],
            # Case 3: -m, mounts with flags
            [
                "-m",
                "type=bind,source=/tmp/mounted,destination=/tmp/mounted_abs,ro,bind-propagation=rslave",
                "--mount",
                "type=volume,src=some-volume,target=/tmp/mounted_rel,volume-opt=foo=bar,volume-subpath=subpath",
            ],
            # Case 4: -m, --mount, multiple mounts with different syntax
            [
                "-m",
                "type=bind,source=/tmp/mounted,destination=/tmp/mounted_abs",
                "--mount",
                "type=volume,src=some-volume,target=/tmp/mounted_rel",
                "--mount",
                "type=bind,source=./relative,dst=/tmp/mounted_abs,readonly",
            ],
        ],
    )
    def test_extra_mounts(self, dda, helpers, mocker, temp_dir, host_user_args, mount_specs):
        mocker.patch("dda.utils.ssh.write_server_config")

        shared_dir = temp_dir / "data" / "env" / "dev" / "linux-container" / "default" / ".shared"
        global_shared_dir = shared_dir.parent.parent / ".shared"
        xdg_open_script_path = shared_dir.parent / "bin" / "xdg-open"
        starship_mount = get_starship_mount(global_shared_dir)
        volumes = get_volumes()

        with (
            temp_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=1, stdout="[]"),
                    2: CompletedProcess([], returncode=0, stdout=""),
                    # Capture container creation and startup
                    # Readiness check
                    5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                    # Repo cloning
                    6: CompletedProcess([], returncode=0, stdout="{}"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "--clone", *mount_specs)

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Creating container: dda-linux-container-default
                Starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                Cloning repository: datadog-agent
                """
            ),
        )

        assert calls == [
            (
                (
                    [
                        helpers.locate("docker"),
                        "create",
                        "--pull",
                        "never",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "26090:22",
                        "-p",
                        "31381:9000",
                        "-v",
                        "/var/run/docker.sock:/var/run/docker.sock",
                        "--add-host",
                        "host.docker.internal:host-gateway",
                        *host_user_args,
                        "-e",
                        "BROWSER",
                        "-v",
                        f"{xdg_open_script_path}:/usr/local/bin/xdg-open:ro",
                        "-e",
                        "DD_SHELL",
                        "-e",
                        AppEnvVars.TELEMETRY_API_KEY,
                        "-e",
                        AppEnvVars.TELEMETRY_USER_MACHINE_ID,
                        "-e",
                        GitEnvVars.AUTHOR_NAME,
                        "-e",
                        GitEnvVars.AUTHOR_EMAIL,
                        "-e",
                        AppEnvVars.ENV_TYPE,
                        "-e",
                        AppEnvVars.ENV_MANAGER,
                        "-e",
                        "AWS_PROFILE",
                        "-e",
                        "AWS_REGION",
                        "-e",
                        "AWS_DEFAULT_REGION",
                        "-v",
                        f"{shared_dir}:/.shared",
                        *starship_mount,
                        "-v",
                        f"{global_shared_dir / 'shell' / 'zsh' / '.zsh_history'}:/.shared/shell/zsh/.zsh_history",
                        *volumes,
                        *get_aws_mount(),
                        *get_codex_mount(),
                        *[(x if x != "-m" else "--mount") for x in mount_specs],
                        "registry.datadoghq.com/agent-dev-env-linux",
                    ],
                ),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
            (
                ([helpers.locate("docker"), "start", mocker.ANY],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
        ]

    def test_no_secrets(self, dda, helpers, mocker, temp_dir):
        # `--no-secrets` prevents the container from receiving host credentials even when the host has `~/.aws`.
        mocker.patch("dda.utils.ssh.write_server_config")
        with (
            temp_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=1, stdout="[]"),
                    2: CompletedProcess([], returncode=0, stdout=""),
                    # Capture container creation and startup
                    # Readiness check
                    5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                    # Repo cloning
                    6: CompletedProcess([], returncode=0, stdout="{}"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "--clone", "--no-secrets")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Creating container: dda-linux-container-default
                Starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                Cloning repository: datadog-agent
                """
            ),
        )

        create_command = calls[0][0][0]
        # The ~/.aws mount is suppressed, but the non-secret AWS_* selectors are still forwarded.
        assert all("/home/dd/.aws" not in arg for arg in create_command)
        assert "AWS_PROFILE" in create_command
        assert all("/.shared/shell/codex" not in arg for arg in create_command)

    def test_codex_auth(self, dda, helpers, mocker, temp_dir):
        from dda.utils.container.model import Mount
        from dda.utils.process import EnvVars

        codex_home = temp_dir / "codex"
        codex_home.ensure_dir()
        codex_auth_file = codex_home / "auth.json"
        codex_auth_file.write_text("{}")

        mocker.patch("dda.utils.ssh.write_server_config")
        with (
            temp_dir.as_cwd(),
            EnvVars({"CODEX_HOME": str(codex_home)}),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=1, stdout="[]"),
                    2: CompletedProcess([], returncode=0, stdout=""),
                    # Capture container creation and startup
                    # Readiness check
                    5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                    # Repo cloning
                    6: CompletedProcess([], returncode=0, stdout="{}"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "--clone")

        result.check_exit_code(0)

        create_command = calls[0][0][0]
        mount = Mount(type="bind", source=str(codex_auth_file), path="/.shared/shell/codex/auth.json").as_csv()
        assert create_command[create_command.index(mount) - 1] == "--mount"

    @pytest.mark.skipif(sys.platform == "win32", reason="Worktree Git directories are not mounted on Windows")
    def test_worktree(self, dda, helpers, mocker, temp_dir):
        main_git_dir = temp_dir / "main" / ".git"
        worktree_git_dir = main_git_dir / "worktrees" / "datadog-agent"
        worktree_git_dir.ensure_dir()
        (worktree_git_dir / "commondir").write_text("../..\n")

        repos_dir = temp_dir / "repos"
        repo_dir = repos_dir / "datadog-agent"
        repo_dir.ensure_dir()
        (repo_dir / ".git").write_text(f"gitdir: {worktree_git_dir}\n")

        mocker.patch("dda.utils.ssh.write_server_config")
        with (
            repo_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=1, stdout="[]"),
                    2: CompletedProcess([], returncode=0, stdout=""),
                    # Capture container creation and startup
                    # Readiness check
                    5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull")

        result.check_exit_code(0)

        create_command = calls[0][0][0]
        repo_mount_index = create_command.index(f"{repo_dir}:/repos/datadog-agent")
        assert create_command[repo_mount_index + 1 : repo_mount_index + 3] == [
            "-v",
            f"{main_git_dir.resolve()}:{main_git_dir.resolve().as_posix()}",
        ]

    @pytest.mark.skipif(sys.platform == "win32", reason="Worktree Git directories are not mounted on Windows")
    def test_worktrees_same_repository(self, dda, helpers, mocker, temp_dir):
        main_git_dir = temp_dir / "main" / ".git"
        repos_dir = temp_dir / "repos"
        for name in ("datadog-agent", "integrations-core"):
            worktree_git_dir = main_git_dir / "worktrees" / name
            worktree_git_dir.ensure_dir()
            (worktree_git_dir / "commondir").write_text("../..\n")
            (repos_dir / name).ensure_dir()
            (repos_dir / name / ".git").write_text(f"gitdir: {worktree_git_dir}\n")

        repo_dir = repos_dir / "datadog-agent"

        mocker.patch("dda.utils.ssh.write_server_config")
        with (
            repo_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=1, stdout="[]"),
                    2: CompletedProcess([], returncode=0, stdout=""),
                    # Capture container creation and startup
                    # Readiness check
                    5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "-r", "datadog-agent", "-r", "integrations-core")

        result.check_exit_code(0)

        create_command = calls[0][0][0]
        git_dir_mount = f"{main_git_dir.resolve()}:{main_git_dir.resolve().as_posix()}"
        assert create_command.count(git_dir_mount) == 1
        assert create_command[create_command.index(git_dir_mount) - 1] == "-v"


class TestHeadless:
    @pytest.fixture
    def container(self, app, mocker):
        config = LinuxContainerConfig(headless=True, image="test:headless", cli="podman", shell="bash")
        env = LinuxContainer(app=app, name="linux-container", instance="default", config=config)
        env.docker = mocker.Mock(path="podman")
        return env

    def test_start(self, container, mocker, temp_dir):
        checkout = temp_dir / "datadog-agent"
        checkout.ensure_dir()
        container.config.extra_volume_specs = ["/host/trust:/trust:ro"]
        container.config.extra_mount_specs = ["type=volume,src=extra,dst=/extra"]
        for name in (
            "ensure_ssh_config",
            "ensure_browser_proxy_started",
            "_write_xdg_open_script",
            "_add_secret_mounts",
        ):
            mocker.patch.object(container, name, side_effect=AssertionError(name))
        mocker.patch.object(container.shell, "collect_shared_files", side_effect=AssertionError)
        mocker.patch.object(
            type(container.app), "telemetry", new_callable=mocker.PropertyMock, side_effect=AssertionError
        )
        container.docker.capture.side_effect = ["[]", "", "new-id\n", '[{"State":{"Status":"running"}}]', "ready\n"]
        with checkout.as_cwd():
            container.start()

        args = container.docker.capture.call_args_list[2].args[0]
        assert args[0] == "create"
        assert container.docker.wait.call_args.args[0] == ["start", "new-id"]
        assert args[-1] == "test:headless"
        assert "--init" in args
        assert args[args.index("--tmpfs") + 1] == "/run/dda"
        assert f"{checkout}:/repos/datadog-agent" in args
        assert f"{container.shared_dir}:/.shared" in args
        assert "/host/trust:/trust:ro" in args
        assert "type=volume,src=extra,dst=/extra" in args
        for key in ("data", "cache"):
            assert container.get_volume_name(key) == f"dda-env-dev-linux-container-{key}-headless"
        assert not {"--entrypoint", "--add-host", "-p", "BROWSER", "AWS_PROFILE", "DDA_TELEMETRY_API_KEY"} & set(args)
        assert not any("docker.sock" in arg or "/.shared/shell/" in arg for arg in args)
        for proxy in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY"):
            for name in (proxy, proxy.lower()):
                assert args[args.index(f"{name}=") - 1] == "-e"

    @pytest.mark.parametrize("remove", [("stop", "-r"), ("remove",)])
    def test_cache_after_removal(self, container, dda, mocker, remove):
        container.config.arch = "arm64"
        container.save_config()
        state = "running" if remove[0] == "stop" else "exited"
        inspection = json.dumps([{"State": {"Status": state, "ExitCode": 0}}])
        workstation = "dda-env-dev-linux-container-cache"
        headless = f"{workstation}-headless-arm64"
        capture = mocker.patch(
            "dda.tools.docker.Docker.capture",
            autospec=True,
            side_effect=[
                inspection,
                *(["ready"] if state == "running" else []),
                f"{workstation} 2MB\n{headless} 3MB\n",
                "[]",
                "",
                f"{workstation}\n{headless}\n",
            ],
        )
        wait = mocker.patch("dda.tools.docker.Docker.wait", autospec=True)
        dda("env", "dev", *remove).check_exit_code(0)
        assert not container.config_file.exists()
        result = dda("env", "dev", "cache", "size")
        result.check_exit_code(0)
        assert "3.00 MiB" in result.output
        dda("env", "dev", "cache", "remove").check_exit_code(0)
        assert wait.call_args.args[1] == ["volume", "rm", headless]
        assert all(call.args[0].path == "podman" for call in capture.call_args_list + wait.call_args_list)

        # A new instance takes precedence over the previous cache selection.
        current = LinuxContainer(app=container.app, name=container.name, instance=container.instance)
        assert not current.config.headless
        current.save_config()
        capture.side_effect = [f"{workstation} 2MB\n{headless} 3MB\n"]
        result = dda("env", "dev", "cache", "size")
        result.check_exit_code(0)
        assert "2.00 MiB" in result.output
        assert capture.call_args.args[0].path == "docker"

    def test_restart_uses_saved_config_before_status(self, container, dda, config_file, mocker):
        container.save_config()
        original = container.config_file.read_bytes()
        config_file.data["envs"] = {"linux-container": {"image": "other", "cli": "other", "headless": False}}
        config_file.save()
        capture = mocker.patch(
            "dda.tools.docker.Docker.capture",
            autospec=True,
            side_effect=['[{"State":{"Status":"exited","ExitCode":0}}]', '[{"State":{"Status":"running"}}]', "ready"],
        )
        start = mocker.patch("dda.tools.docker.Docker.wait")
        mocker.patch.object(LinuxContainer, "ensure_browser_proxy_started", side_effect=AssertionError)
        result = dda("env", "dev", "start")
        result.check_exit_code(0)
        assert capture.call_args_list[0].args[0].path == "podman"
        assert capture.call_args.args[1] == ["exec", "--user", "dd", container.container_name, "cat", "/run/dda/ready"]
        assert start.call_args.args[0] == ["start", container.container_name]
        assert container.config_file.read_bytes() == original
        capture.side_effect = ['[{"State":{"Status":"exited","ExitCode":0}}]']
        result = dda("env", "dev", "start", "--image", "other")
        result.check_exit_code(1)
        assert "Cannot reconfigure an existing environment" in result.output
        start.assert_called_once()

    @pytest.mark.parametrize(("args", "image"), [([], "configured"), (["--image", "override"], "override")])
    def test_recreate_missing_container(self, container, dda, config_file, mocker, temp_dir, args, image):
        container.config_file.parent.ensure_dir()
        container.config_file.write_text('{"cli":"old-engine","image":"old-ssh"}', encoding="utf-8")
        config_file.data["envs"] = {
            "linux-container": {"headless": True, "image": "configured", "cli": "podman", "no_pull": True}
        }
        config_file.save()
        capture = mocker.patch(
            "dda.tools.docker.Docker.capture",
            autospec=True,
            side_effect=["[]", "", "[]", "", "new-id", '[{"State":{"Status":"running"}}]', "ready"],
        )
        wait = mocker.patch("dda.tools.docker.Docker.wait")
        mocker.patch.object(LinuxContainer, "ensure_browser_proxy_started", side_effect=AssertionError)
        checkout = temp_dir / "datadog-agent"
        checkout.ensure_dir()
        with checkout.as_cwd():
            dda("env", "dev", "start", *args).check_exit_code(0)

        assert [call.args[0].path for call in capture.call_args_list] == ["old-engine"] * 2 + ["podman"] * 5
        wait.assert_called_once()
        assert wait.call_args.args[0] == ["start", "new-id"]
        command = capture.call_args_list[4].args[1]
        assert command[0] == "create"
        assert "--init" in command
        assert command[-1] == image
        saved = json.loads(container.config_file.read_bytes())
        assert saved["image"] == image
        assert saved["headless"] is True
        assert saved["cli"] == "podman"

    def test_unreachable_saved_engine_preserves_settings(self, container, dda, mocker):
        container.save_config()
        original = container.config_file.read_bytes()
        capture = mocker.patch("dda.tools.docker.Docker.capture", autospec=True, side_effect=["[]", SystemExit(1)])
        wait = mocker.patch("dda.tools.docker.Docker.wait")
        dda("env", "dev", "start", "--cli", "docker").check_exit_code(1)
        assert [call.args[0].path for call in capture.call_args_list] == ["podman", "podman"]
        assert capture.call_args.args[1][0] == "ps"
        assert capture.call_args.kwargs.get("check", True)
        wait.assert_not_called()
        assert container.config_file.read_bytes() == original

    def test_inspection_failure_for_listed_container(self, container):
        container.docker.capture.side_effect = ["[]", container.container_name]
        with pytest.raises(SystemExit):
            container.status()
        assert "Cannot inspect existing container" in container.app.last_error

    def test_failed_creation_does_not_save_config(self, container, temp_dir):
        checkout = temp_dir / "datadog-agent"
        checkout.ensure_dir()
        container.config.no_pull = True
        container.docker.capture.side_effect = ["[]", "", SystemExit(1)]
        with checkout.as_cwd(), pytest.raises(SystemExit):
            container.start()
        assert container.docker.capture.call_args.args[0][0] == "create"
        container.docker.wait.assert_not_called()
        assert not container.config_file.exists()

    def test_failed_save_removes_only_the_new_container(self, container, temp_dir, mocker):
        checkout = temp_dir / "datadog-agent"
        checkout.ensure_dir()
        container.config.no_pull = True
        container.docker.capture.side_effect = ["[]", "", "new-id"]
        mocker.patch.object(container, "save_config", side_effect=OSError("disk full"))
        with checkout.as_cwd(), pytest.raises(OSError, match="disk full"):
            container.start()
        container.docker.wait.assert_called_once()
        assert container.docker.wait.call_args.args[0] == ["rm", "new-id"]

    def test_failed_first_start_retries_ssh_setup_on_saved_engine(self, container, dda, mocker):
        container.save_config()
        capture = mocker.patch(
            "dda.tools.docker.Docker.capture",
            autospec=True,
            side_effect=[
                "[]",
                "",
                "[]",
                "",
                "new-id",
                '[{"State":{"Status":"created"}}]',
                "Server listening on :: port 22",
            ],
        )
        wait = mocker.patch("dda.tools.docker.Docker.wait", side_effect=[SystemExit(1), 0])
        ssh = mocker.patch.object(LinuxContainer, "ensure_ssh_config")
        clone = mocker.patch.object(LinuxContainer, "construct_command", return_value=["ssh", "clone"])
        mocker.patch("dda.utils.process.SubprocessRunner.wait")
        dda("env", "dev", "start", "--cli", "docker", "--no-pull", "--clone").check_exit_code(1)
        assert wait.call_args.args[0] == ["start", "new-id"]
        assert json.loads(container.config_file.read_bytes())["cli"] == "docker"
        ssh.assert_not_called()
        dda("env", "dev", "start").check_exit_code(0)
        assert capture.call_args_list[-2].args[0].path == "docker"
        assert wait.call_args.args[0] == ["start", container.container_name]
        ssh.assert_called_once()
        clone.assert_called_once_with(["git", "dd-clone", "datadog-agent"])

    def test_stopped_container_without_settings_is_not_reconfigured(self, dda, mocker):
        mocker.patch("dda.tools.docker.Docker.capture", return_value='[{"State":{"Status":"exited","ExitCode":0}}]')
        wait = mocker.patch("dda.tools.docker.Docker.wait")
        result = dda("env", "dev", "start", "--headless", "--image", "new")
        result.check_exit_code(1)
        assert "without its saved configuration" in result.output
        wait.assert_not_called()

    @pytest.mark.parametrize("error", [RuntimeError("Timed out"), KeyboardInterrupt()])
    def test_incomplete_start_can_be_stopped(self, container, dda, mocker, temp_dir, error):
        checkout = temp_dir / "datadog-agent"
        checkout.ensure_dir()
        running = '[{"State":{"Status":"running"}}]'
        capture = mocker.patch(
            "dda.tools.docker.Docker.capture", autospec=True, side_effect=["[]", "", "new-id", running, "", running, ""]
        )
        wait = mocker.patch("dda.tools.docker.Docker.wait")
        mocker.patch("dda.utils.retry.wait_for", side_effect=error)
        mocker.patch.object(LinuxContainer, "ensure_ssh_config", side_effect=AssertionError)
        mocker.patch.object(LinuxContainer, "ensure_browser_proxy_started", side_effect=AssertionError)
        with checkout.as_cwd():
            result = dda("env", "dev", "start", "--cli", "podman", "--headless", "--image", "test", "--no-pull")
        result.check_exit_code(1)
        assert container.config_file.is_file()
        assert wait.call_args.args[0] == ["start", "new-id"]
        result = dda("env", "dev", "run", "--", "pwd")
        result.check_exit_code(1)
        assert "starting" in result.output
        dda("env", "dev", "stop", "-r").check_exit_code(0)
        assert all(call.args[0].path == "podman" for call in capture.call_args_list)
        assert [call.args[0][0] for call in wait.call_args_list] == ["start", "stop", "rm"]
        assert not container.config_file.exists()

    def test_old_ssh_config_keeps_ssh(self, container, dda, config_file, mocker):
        container.save_config()
        container.config_file.write_text('{"cli":"docker","image":"original"}', encoding="utf-8")
        config_file.data["envs"] = {"linux-container": {"image": "other", "headless": True}}
        config_file.save()
        mocker.patch("dda.tools.docker.Docker.capture", return_value='[{"State":{"Status":"exited","ExitCode":0}}]')
        mocker.patch("dda.tools.docker.Docker.wait")
        proxy = mocker.patch.object(LinuxContainer, "ensure_browser_proxy_started")
        dda("env", "dev", "start").check_exit_code(0)
        proxy.assert_called_once()
        assert json.loads(container.config_file.read_text()) == {"cli": "docker", "image": "original"}

    def test_wait_for_current_boot(self, container):
        container.docker.capture.side_effect = [
            '[{"State":{"Status":"running"}}]',
            "",
            '[{"State":{"Status":"running"}}]',
            "ready",
        ]
        assert container.status().state == EnvironmentState.STARTING
        container.check_readiness()

    def test_failed_start_reports_error_without_retry(self, container, mocker):
        mocker.patch("dda.utils.retry.time.sleep", side_effect=AssertionError)
        container.docker.capture.side_effect = [
            '[{"State":{"Status":"exited","ExitCode":0}}]',
            '[{"State":{"Status":"exited","ExitCode":1}}]',
            "trust directory is missing",
        ]
        with pytest.raises(SystemExit):
            container.start()
        assert "trust directory is missing" in container.app.last_error

    @pytest.mark.parametrize("tty", [True, False])
    def test_exec_and_shell(self, container, mocker, tty):
        mocker.patch("sys.stdin.isatty", return_value=tty)
        mocker.patch("sys.stdout.isatty", return_value=tty)
        attach = mocker.patch.object(container.app.subprocess, "attach", return_value=CompletedProcess([], 23))
        prefix = [
            "podman",
            "exec",
            "-i",
            *(["-t"] if tty else []),
            "--user",
            "dd",
            "--workdir",
            "/repos/datadog-agent",
            container.container_name,
        ]
        args = ["printf", "%s", "it's $HOME", 'a "quoted" name', "; echo hello", ""]
        container.run_command(args)
        attach.assert_called_once_with([*prefix, *args])
        with pytest.raises(SystemExit) as error:
            container.launch_shell()
        assert error.value.code == 23
        attach.assert_called_with([*prefix, "bash", "-l"], check=False)

    def test_transfer_paths_are_literal(self, container, mocker):
        run = mocker.patch.object(container, "run_command")
        paths = ["/path containing spaces", "/it's $HOME"]
        container._container_cp(*paths)  # noqa: SLF001
        container._container_mv(*paths)  # noqa: SLF001
        assert run.call_args_list == [mocker.call(["cp", "-r", *paths]), mocker.call(["mv", *paths])]

    def test_unsupported_operations(self, container, mocker):
        container.config.clone = True
        with pytest.raises(SystemExit):
            container.start()
        with pytest.raises(SystemExit):
            container.code(editor=mocker.Mock())
        container.docker.wait.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="Worktree Git directories are not mounted on Windows")
class TestGetWorktreeGitDirs:
    def test_worktree(self, temp_dir):
        main_git_dir = temp_dir / "main" / ".git"
        worktree_git_dir = main_git_dir / "worktrees" / "wt"
        worktree_git_dir.ensure_dir()
        (worktree_git_dir / "commondir").write_text("../..\n")
        repo_dir = temp_dir / "wt"
        repo_dir.ensure_dir()
        (repo_dir / ".git").write_text(f"gitdir: {worktree_git_dir}\n")

        assert get_worktree_git_dirs(repo_dir) == [main_git_dir.resolve()]

    def test_absolute_commondir(self, temp_dir):
        main_git_dir = temp_dir / "main" / ".git"
        worktree_git_dir = temp_dir / "elsewhere" / "wt"
        worktree_git_dir.ensure_dir()
        (worktree_git_dir / "commondir").write_text(f"{main_git_dir}\n")
        repo_dir = temp_dir / "wt"
        repo_dir.ensure_dir()
        (repo_dir / ".git").write_text(f"gitdir: {worktree_git_dir}\n")

        assert get_worktree_git_dirs(repo_dir) == [main_git_dir.resolve(), worktree_git_dir.resolve()]

    def test_regular_repository(self, temp_dir):
        (temp_dir / ".git").ensure_dir()

        assert get_worktree_git_dirs(temp_dir) == []

    def test_no_git(self, temp_dir):
        assert get_worktree_git_dirs(temp_dir) == []

    def test_submodule(self, temp_dir):
        # Submodules point to a Git directory without a `commondir` file
        module_git_dir = temp_dir / "parent" / ".git" / "modules" / "sub"
        module_git_dir.ensure_dir()
        repo_dir = temp_dir / "sub"
        repo_dir.ensure_dir()
        (repo_dir / ".git").write_text(f"gitdir: {module_git_dir}\n")

        assert get_worktree_git_dirs(repo_dir) == []

    def test_relative_gitdir(self, temp_dir):
        worktree_git_dir = temp_dir / "main" / ".git" / "worktrees" / "wt"
        worktree_git_dir.ensure_dir()
        (worktree_git_dir / "commondir").write_text("../..\n")
        repo_dir = temp_dir / "wt"
        repo_dir.ensure_dir()
        (repo_dir / ".git").write_text("gitdir: ../main/.git/worktrees/wt\n")

        assert get_worktree_git_dirs(repo_dir) == []


class TestStop:
    def test_nonexistent(self, dda, helpers, mocker):
        mocker.patch("subprocess.run", return_value=CompletedProcess([], returncode=0, stdout="{}"))

        result = dda("env", "dev", "stop")
        result.check(
            exit_code=1,
            output=helpers.dedent(
                """
                Cannot stop developer environment `linux-container` in state `nonexistent`, must be one of: started, starting
                """
            ),
        )

    def test_default(self, dda, helpers, mocker):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Stop command checks the status
                1: CompletedProcess([], returncode=0, stdout=json.dumps([{"State": {"Status": "running"}}])),
                # Capture container stop
            },
        ) as calls:
            result = dda("env", "dev", "stop")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Stopping container: dda-linux-container-default
                """
            ),
        )

        assert calls == [
            (
                ([helpers.locate("docker"), "stop", "-t", "0", "dda-linux-container-default"],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
        ]


class TestRemove:
    def test_nonexistent(self, dda, helpers, mocker):
        mocker.patch("subprocess.run", return_value=CompletedProcess([], returncode=0, stdout="{}"))

        result = dda("env", "dev", "remove")
        result.check(
            exit_code=1,
            output=helpers.dedent(
                """
                Cannot remove developer environment `linux-container` in state `nonexistent`, must be one of: error, stopped
                """
            ),
        )

    def test_default(self, dda, helpers, mocker):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Stop command checks the status
                1: CompletedProcess(
                    [], returncode=0, stdout=json.dumps([{"State": {"Status": "exited", "ExitCode": 0}}])
                ),
                # Capture container removal
            },
        ) as calls:
            result = dda("env", "dev", "remove")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Removing container: dda-linux-container-default
                """
            ),
        )

        assert calls == [
            (
                ([helpers.locate("docker"), "rm", "-f", "dda-linux-container-default"],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
        ]


class TestShell:
    def test_default(self, dda, helpers, mocker):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Stop command checks the status
                1: CompletedProcess([], returncode=0, stdout=json.dumps([{"State": {"Status": "running"}}])),
                # Capture ssh command
            },
        ) as calls:
            write_server_config = mocker.patch("dda.utils.ssh.write_server_config")

            result = dda("env", "dev", "shell")

        result.check(exit_code=0)

        assert_ssh_config_written(write_server_config, "localhost")
        assert calls == [
            (
                (
                    [
                        helpers.locate("ssh"),
                        "-A",
                        "-q",
                        "-t",
                        "-p",
                        "26090",
                        "dd@localhost",
                        "--",
                        "cd /repos/datadog-agent && zsh -l -i",
                    ],
                ),
                {},
            ),
        ]


class TestRun:
    def test_nonexistent(self, dda, helpers, mocker):
        mocker.patch("subprocess.run", return_value=CompletedProcess([], returncode=0, stdout="{}"))

        result = dda("env", "dev", "run", "echo", "foo")
        result.check(
            exit_code=1,
            output=helpers.dedent(
                """
                Developer environment `linux-container` is in state `nonexistent`, must be `started`
                """
            ),
        )

    def test_default(self, dda, helpers, mocker):
        write_server_config = mocker.patch("dda.utils.ssh.write_server_config")
        run = mocker.patch("dda.utils.process.SubprocessRunner.run")

        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Stop command checks the status
                1: CompletedProcess([], returncode=0, stdout=json.dumps([{"State": {"Status": "running"}}])),
            },
        ):
            result = dda("env", "dev", "run", "echo", "foo")

        result.check(exit_code=0)

        assert_ssh_config_written(write_server_config, "localhost")
        run.assert_called_once_with(
            [
                "ssh",
                "-A",
                "-q",
                "-t",
                "-p",
                "26090",
                "dd@localhost",
                "--",
                "cd /repos/datadog-agent && echo foo",
            ],
        )


class TestCode:
    def test_nonexistent(self, dda, helpers, mocker):
        mocker.patch("subprocess.run", return_value=CompletedProcess([], returncode=0, stdout="{}"))

        result = dda("env", "dev", "code")
        result.check(
            exit_code=1,
            output=helpers.dedent(
                """
                Developer environment `linux-container` is in state `nonexistent`, must be `started`
                """
            ),
        )

    def test_default(self, dda, helpers, mocker):
        write_server_config = mocker.patch("dda.utils.ssh.write_server_config")
        run = mocker.patch("dda.utils.process.SubprocessRunner.run")

        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Code command checks the status
                1: CompletedProcess([], returncode=0, stdout=json.dumps([{"State": {"Status": "running"}}])),
            },
        ):
            result = dda("env", "dev", "code")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Stopping MCP server
                Starting MCP server
                """
            ),
        )

        assert_ssh_config_written(write_server_config, "localhost")
        run.assert_called_once_with(
            [
                "code",
                "--remote",
                "ssh-remote+dd@localhost:26090",
                "/repos/datadog-agent",
            ],
        )

    def test_editor_flag(self, dda, helpers, mocker):
        write_server_config = mocker.patch("dda.utils.ssh.write_server_config")
        run = mocker.patch("dda.utils.process.SubprocessRunner.run")

        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Code command checks the status
                1: CompletedProcess([], returncode=0, stdout=json.dumps([{"State": {"Status": "running"}}])),
            },
        ):
            result = dda("env", "dev", "code", "--editor", "cursor")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Stopping MCP server
                Starting MCP server
                """
            ),
        )

        assert_ssh_config_written(write_server_config, "localhost")
        run.assert_called_once_with(
            [
                "cursor",
                "--remote",
                "ssh-remote+dd@localhost:26090",
                "/repos/datadog-agent",
            ],
        )

    def test_editor_config(self, dda, config_file, helpers, mocker):
        config_file.data["env"]["dev"]["editor"] = "cursor"
        config_file.save()

        write_server_config = mocker.patch("dda.utils.ssh.write_server_config")
        run = mocker.patch("dda.utils.process.SubprocessRunner.run")

        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Stop command checks the status
                1: CompletedProcess([], returncode=0, stdout=json.dumps([{"State": {"Status": "running"}}])),
            },
        ):
            result = dda("env", "dev", "code")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Stopping MCP server
                Starting MCP server
                """
            ),
        )

        assert_ssh_config_written(write_server_config, "localhost")
        run.assert_called_once_with(
            [
                "cursor",
                "--remote",
                "ssh-remote+dd@localhost:26090",
                "/repos/datadog-agent",
            ],
        )


class TestRemoveCache:
    def test_not_stopped(self, dda, helpers):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                1: CompletedProcess([], returncode=0, stdout=json.dumps([{"State": {"Status": "running"}}])),
            },
        ):
            result = dda("env", "dev", "cache", "remove")

        result.check(
            exit_code=1,
            output=helpers.dedent(
                """
                Cannot remove cache for developer environment `linux-container` in state `started`, must be one of: nonexistent, stopped
                """
            ),
        )

    def test_default(self, dda, helpers, mocker):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                1: CompletedProcess(
                    [], returncode=0, stdout=json.dumps([{"State": {"Status": "exited", "ExitCode": 0}}])
                ),
                2: CompletedProcess([], returncode=0, stdout="foo\ndda-env-dev-linux-container-cache\nbar"),
                # Capture volume removal
            },
        ) as calls:
            result = dda("env", "dev", "cache", "remove")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Removing cache
                """
            ),
        )

        assert calls == [
            (
                ([helpers.locate("docker"), "volume", "rm", "dda-env-dev-linux-container-cache"],),
                {"encoding": "utf-8", "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": mocker.ANY},
            ),
        ]


class TestCacheSize:
    def test_default(self, dda, helpers):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                1: CompletedProcess(
                    [],
                    returncode=0,
                    stdout="""\
foo 1TB
dda-env-dev-linux-container-cache 512MB
dda-env-dev-linux-container-data 1GB
bar 1PB
""",
                ),
            },
        ):
            result = dda("env", "dev", "cache", "size")

        result.check(
            exit_code=0,
            stdout=helpers.dedent(
                """
                512.00 MiB
                """
            ),
            output=helpers.dedent(
                """
                Calculating cache size
                512.00 MiB
                """
            ),
        )

    def test_empty(self, dda, helpers):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                1: CompletedProcess([], returncode=0, stdout="foo 1TB\nbar 1PB"),
            },
        ):
            result = dda("env", "dev", "cache", "size")

        result.check(
            exit_code=0,
            stdout=helpers.dedent(
                """
                Empty
                """
            ),
            output=helpers.dedent(
                """
                Calculating cache size
                Empty
                """
            ),
        )

    def test_bytes(self, dda, helpers):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                1: CompletedProcess(
                    [],
                    returncode=0,
                    stdout="""\
foo 1TB
dda-env-dev-linux-container-cache 1000B
dda-env-dev-linux-container-data 23B
bar 1PB
""",
                ),
            },
        ):
            result = dda("env", "dev", "cache", "size")

        result.check(
            exit_code=0,
            stdout=helpers.dedent(
                """
                1000 B
                """
            ),
            output=helpers.dedent(
                """
                Calculating cache size
                1000 B
                """
            ),
        )


@pytest.fixture
def test_files_root():
    # Folder containing test files to be copied
    # Stands in for an arbitrary path on the source filesystem
    return Path(__file__).parent.parent.parent.parent / "fixtures" / "import_export_tests" / "examples"


@pytest.fixture
def test_target_directory(temp_dir):
    # Directory where the test files should be copied to, should maybe already contain files
    # Stands in for an arbitrary path on the destination filesystem
    res = temp_dir / "test_target"
    res.ensure_dir()
    return res


@pytest.fixture
def test_container_directory(temp_dir):
    # Directory representing the container's filesystem for import tests
    # Stands in for the container's root directory
    res = temp_dir / "container_root"
    res.ensure_dir()
    return res


@pytest.fixture
def linux_container(test_files_root, test_container_directory, mocker, app):
    """Fixture for both export and import tests.

    - For export: reads from test_files_root (container source) via _container_cp
    - For import: writes to test_container_directory (container destination) via _container_mv
    """
    # 1. Create a linux container instance
    linux_container = LinuxContainer(app=app, name="test", instance="default")

    # 2. Make the temporary_directory() context manager predictable
    # linux_container.shared_dir is already forced to be in a temp directory by the `isolation` fixt\ure
    temp_shared_dir = linux_container.shared_dir / "share_test_temp"
    temp_shared_dir.ensure_dir()

    @contextmanager
    def _f(*args):  # noqa: ARG001 - args are not used but kept for signature match
        yield temp_shared_dir

    mocker.patch("dda.env.dev.types.linux_container.temp_directory", _f)

    # 2. Mock the LinuxContainer instance
    mocker.patch.object(linux_container, "start", return_value=0)
    mocker.patch.object(linux_container, "stop", return_value=0)
    mocker.patch.object(linux_container, "remove", return_value=0)
    mocker.patch.object(linux_container, "status", return_value=EnvironmentStatus(state=EnvironmentState.STARTED))

    # 3. Avoid running anything inside a container - instead run a "real" cp from the test files
    def _fake_cp(source: str, destination: str) -> None:
        # _fake_cp replaces _container_cp, so both source and destination are passed absolute paths in the container

        # Pseudo-chroot from `container:/` to `host:test_files_root/`
        real_source = test_files_root / Path(source).relative_to("/")

        # The shared directory is mounted as `/.shared` in the container
        # Pseudo-chroot from `container:/.shared` to `host:linux_container.shared_dir/`
        real_destination = linux_container.shared_dir / Path(destination).relative_to("/.shared")

        # Check the source exists otherwise the is_dir check will be nonsensical
        if not real_source.exists():
            msg = f"File not found: {real_source}"
            raise FileNotFoundError(msg)

        cp_r(real_source, real_destination)

    mocker.patch.object(linux_container, "_container_cp", _fake_cp)

    # 3. Avoid running anything inside a container - instead run a "real" mv on the host
    def _fake_mv(source: str, destination: str) -> None:
        # _fake_mv replaces _container_mv, so both source and destination are passed absolute paths in the container

        # The shared directory is mounted as `/.shared` in the container
        # Pseudo-chroot from `container:/.shared` to `host:linux_container.shared_dir/`
        real_source = linux_container.shared_dir / Path(source).relative_to("/.shared")

        # Pseudo-chroot from `container:/` to `host:test_container_directory/`
        real_destination = test_container_directory / Path(destination).relative_to("/")

        # Check the source exists otherwise the is_dir check will be nonsensical
        if not real_source.exists():
            msg = f"File not found: {real_source}"
            raise FileNotFoundError(msg)

        # Simulate mv behavior: if destination is a directory, move source into it
        if real_destination.is_dir():
            real_destination /= real_source.name

        # Use cp_r followed by removal to simulate move
        cp_r(real_source, real_destination)
        if real_source.is_dir():
            import shutil

            shutil.rmtree(real_source)
        else:
            real_source.unlink()

    mocker.patch.object(linux_container, "_container_mv", _fake_mv)

    return linux_container


class TestExportFiles:
    """Basic export operations."""

    @pytest.mark.parametrize(
        ("source", "destination", "expected"),
        [
            pytest.param("/file_root.txt", "", ["file_root.txt"], id="single_file"),
            pytest.param("/file_root.txt", "file_renamed.txt", ["file_renamed.txt"], id="file_rename"),
            pytest.param(
                "/folder1",
                "",
                ["folder1", "folder1/file_deep1.txt", "folder1/subfolder1", "folder1/subfolder2"],
                id="directory",
            ),
        ],
    )
    def test_export_into_empty_directory(self, linux_container, test_target_directory, source, destination, expected):
        destination = test_target_directory / destination
        linux_container.export_path(source=source, destination=destination)

        for expected_file in expected:
            assert (test_target_directory / expected_file).exists()
            # Verify content for files (not directories)
            file_path = test_target_directory / expected_file
            if file_path.is_file() and "renamed" not in expected_file:
                assert file_path.read_text().strip() == "source"

    class TestExportToExistingElements:
        """Tests for exporting to a directory that already contains stuff."""

        def test_directory_to_existing_directory(self, linux_container, test_target_directory):
            (test_target_directory / "existing_dir").ensure_dir()

            linux_container.export_path(source="/folder1", destination=test_target_directory / "existing_dir")

            assert (test_target_directory / "existing_dir" / "folder1").exists()
            assert (test_target_directory / "existing_dir" / "folder1" / "file_deep1.txt").exists()

        def test_directory_to_existing_file_fails(self, linux_container, test_target_directory):
            from dda.utils.platform import PLATFORM_ID

            existing_file = test_target_directory / "some_file.txt"
            existing_file.write_text("existing content")

            message = (
                "Cannot create a file when that file already exists: '.*'"
                if PLATFORM_ID == "windows"
                else f"File exists: '{existing_file}'"
            )
            with pytest.raises(FileExistsError, match=message):
                linux_container.export_path(source="/folder1", destination=existing_file)


class TestImportFiles:
    """Basic import operations."""

    @pytest.mark.parametrize(
        ("source", "destination", "expected"),
        [
            pytest.param("file_root.txt", "/file_root.txt", ["/file_root.txt"], id="single_file"),
            pytest.param("file_root.txt", "/file_renamed.txt", ["/file_renamed.txt"], id="file_rename"),
            pytest.param(
                "folder1",
                "/folder1",
                ["/folder1", "/folder1/file_deep1.txt", "/folder1/subfolder1", "/folder1/subfolder2"],
                id="directory",
            ),
        ],
    )
    def test_import_into_empty_directory(
        self, linux_container, test_container_directory, test_files_root, source, destination, expected
    ):
        source_path = test_files_root / source
        linux_container.import_path(source=source_path, destination=destination)

        for expected_file in expected:
            # Verify file exists in the "container" (simulated as test_container_directory)
            container_path = test_container_directory / Path(expected_file).relative_to("/")
            assert container_path.exists()
            # Verify content for files (not directories)
            if container_path.is_file() and "renamed" not in expected_file:
                assert container_path.read_text().strip() == "source"

    class TestImportToExistingElements:
        """Tests for importing to a container directory that already contains stuff."""

        def test_directory_to_existing_directory(self, linux_container, test_container_directory, test_files_root):
            # Create an existing directory in the "container"
            existing_dir = test_container_directory / "existing_dir"
            existing_dir.ensure_dir()

            source_path = test_files_root / "folder1"
            linux_container.import_path(source=source_path, destination="/existing_dir")

            # Verify the folder was imported into the existing directory
            assert (test_container_directory / "existing_dir" / "folder1").exists()
            assert (test_container_directory / "existing_dir" / "folder1" / "file_deep1.txt").exists()

        def test_directory_to_existing_file_fails(self, linux_container, test_container_directory, test_files_root):
            # Create an existing file in the "container"
            existing_file = test_container_directory / "some_file.txt"
            existing_file.write_text("existing content")

            source_path = test_files_root / "folder1"
            with pytest.raises(FileExistsError):
                linux_container.import_path(source=source_path, destination="/some_file.txt")
