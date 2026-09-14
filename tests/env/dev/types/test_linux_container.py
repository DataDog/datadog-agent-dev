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
from unittest.mock import call

import msgspec
import pytest

from dda.config.constants import AppEnvVars
from dda.env.dev.types.linux_container import LinuxContainer, LinuxContainerConfig, get_worktree_git_dirs
from dda.env.models import EnvironmentState, EnvironmentStatus
from dda.utils.fs import Path, cp_r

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


@pytest.fixture(autouse=True)
def mock_git_ssh_context(mocker):
    return mocker.patch(
        "dda.env.dev.git_ssh.write_git_ssh_context",
        return_value=None,
    )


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
        "image": "registry.datadoghq.com/agent-dev-env-linux",
        "no_pull": False,
        "no_secrets": False,
        "repos": ["datadog-agent"],
        "shell": "zsh",
        "extra_volume_specs": [],
        "extra_mount_specs": [],
    }


def test_owner_qualified_repo_path(app):
    config = LinuxContainerConfig(repos=["ddoghq-sandbox/experiment"])
    container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

    assert container.repo_path(None) == "/repos/experiment"
    assert container.repo_path("ddoghq/repository") == "/repos/repository"


def test_repository_name_collision(app):
    config = LinuxContainerConfig(repos=["ddoghq/project", "ddoghq-sandbox/project"])
    container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

    with pytest.raises(SystemExit):
        _ = container.repository_specs


def test_repository_spec_rejects_mixed_case_enterprise_owner(app):
    config = LinuxContainerConfig(repos=["DDOGHQ/repository"])
    container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

    with pytest.raises(SystemExit):
        _ = container.repository_specs

    assert (
        "Enterprise repository owner `DDOGHQ` must use canonical lowercase casing: `ddoghq/repository`"
        in app.last_error
    )


def test_no_secrets_keeps_agent_forwarding(app):
    config = LinuxContainerConfig(no_secrets=True)
    container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

    assert container.ssh_command()[1] == "-A"


def test_xdg_open_script_uses_lf_line_endings(app):
    # The script is mounted into and executed by the Linux container. CRLF endings (the
    # Windows text-mode default) would turn the `#!/usr/bin/env python3` shebang into a
    # nonexistent `python3\r` interpreter, so it must be written with LF on every host OS.
    container = LinuxContainer(app=app, name="linux-container", instance="default")
    container._write_xdg_open_script()  # noqa: SLF001

    raw = container._xdg_open_script_path.read_bytes()  # noqa: SLF001
    assert b"\r" not in raw
    assert raw.startswith(b"#!/usr/bin/env python3\n")


@pytest.mark.parametrize(
    ("owner", "suffix"),
    [("ddoghq", ""), ("ddoghq", ".git"), ("ddoghq", "/"), ("ddoghq-new-org", "")],
)
def test_mounted_enterprise_repository_accepts_canonical_https_origin(app, mocker, temp_dir, owner, suffix):
    repos_dir = temp_dir / "repos"
    repo_dir = repos_dir / "repository"
    repo_dir.ensure_dir()
    capture = mocker.patch.object(
        app.tools.git,
        "capture",
        side_effect=[f"https://github.com/{owner}/repository{suffix}\n", ""],
    )
    config = LinuxContainerConfig(repos=[f"{owner}/repository"])
    container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

    with repo_dir.as_cwd():
        repositories = container._host_repositories()  # noqa: SLF001

    assert list(repositories.values()) == [repo_dir]
    assert capture.call_args_list == [
        call(["config", "--local", "--get", "remote.origin.url"], cwd=repo_dir, check=False),
        call(["config", "--local", "--get-all", "remote.origin.pushurl"], cwd=repo_dir, check=False),
    ]


@pytest.mark.parametrize("owner", ["ddoghq", "ddoghq-new-org"])
def test_mounted_enterprise_repository_rejects_ssh_origin(app, mocker, temp_dir, owner):
    repos_dir = temp_dir / "repos"
    repo_dir = repos_dir / "repository"
    repo_dir.ensure_dir()
    mocker.patch.object(app.tools.git, "capture", return_value=f"git@github.com-ddoghq:{owner}/repository\n")
    config = LinuxContainerConfig(repos=[f"{owner}/repository"])
    container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

    with repo_dir.as_cwd(), pytest.raises(SystemExit):
        container._host_repositories()  # noqa: SLF001

    expected = f"https://github.com/{owner}/repository"
    assert f"Mounted enterprise repository `{owner}/repository` must use the canonical HTTPS origin" in app.last_error
    assert f'git -C "{repo_dir}" remote set-url origin {expected}' in app.last_error


def test_mounted_enterprise_repository_rejects_mixed_case_owner(app, mocker, temp_dir):
    repos_dir = temp_dir / "repos"
    repo_dir = repos_dir / "repository"
    repo_dir.ensure_dir()
    mocker.patch.object(app.tools.git, "capture", return_value="https://github.com/DDOGHQ/repository\n")
    config = LinuxContainerConfig(repos=["ddoghq/repository"])
    container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

    with repo_dir.as_cwd(), pytest.raises(SystemExit):
        container._host_repositories()  # noqa: SLF001

    assert "must use the canonical HTTPS origin `https://github.com/ddoghq/repository`" in app.last_error


def test_mounted_enterprise_repository_accepts_canonical_push_urls(app, mocker, temp_dir):
    repos_dir = temp_dir / "repos"
    repo_dir = repos_dir / "repository"
    repo_dir.ensure_dir()
    mocker.patch.object(
        app.tools.git,
        "capture",
        side_effect=[
            "https://github.com/ddoghq/repository\n",
            "https://github.com/ddoghq/repository.git\nhttps://github.com/ddoghq/repository/\n",
        ],
    )
    config = LinuxContainerConfig(repos=["ddoghq/repository"])
    container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

    with repo_dir.as_cwd():
        repositories = container._host_repositories()  # noqa: SLF001

    assert list(repositories.values()) == [repo_dir]


@pytest.mark.parametrize("owner", ["ddoghq", "ddoghq-new-org"])
def test_mounted_enterprise_repository_rejects_noncanonical_push_url(app, mocker, temp_dir, owner):
    repos_dir = temp_dir / "repos"
    repo_dir = repos_dir / "repository"
    repo_dir.ensure_dir()
    push_url = f"git@github.com:{owner}/repository"
    mocker.patch.object(
        app.tools.git,
        "capture",
        side_effect=[f"https://github.com/{owner}/repository\n", f"{push_url}\n"],
    )
    config = LinuxContainerConfig(repos=[f"{owner}/repository"])
    container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

    with repo_dir.as_cwd(), pytest.raises(SystemExit):
        container._host_repositories()  # noqa: SLF001

    assert f"has a noncanonical push URL: `{push_url}`" in app.last_error
    assert f'git -C "{repo_dir}" config --local --unset-all remote.origin.pushurl' in app.last_error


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
    @pytest.mark.parametrize("owner", ["DataDog", "ddoghqish"])
    def test_personal_repositories_do_not_require_enterprise_identity(self, app, owner):
        config = LinuxContainerConfig(repos=[f"{owner}/repository"])
        container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)

        container._validate_enterprise_access("Missing enterprise selector.")  # noqa: SLF001

    def test_invalid_repository_is_rejected_before_status_check(self, app, mocker, mock_git_ssh_context):
        config = LinuxContainerConfig(repos=["../repository"], clone=True)
        container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)
        status = mocker.patch.object(container, "status")

        with pytest.raises(SystemExit):
            container.start()

        assert "Invalid repository specification" in app.last_error
        status.assert_not_called()
        mock_git_ssh_context.assert_not_called()

    @pytest.mark.parametrize("owner", ["ddoghq", "ddoghq-sandbox", "ddoghq-new-org"])
    def test_enterprise_clone_requires_available_identity(self, app, mocker, mock_git_ssh_context, owner):
        config = LinuxContainerConfig(repos=[f"{owner}/repository"], clone=True, no_pull=True)
        container = LinuxContainer(app=app, name="linux-container", instance="default", config=config)
        mocker.patch.object(
            container,
            "status",
            return_value=EnvironmentStatus(state=EnvironmentState.NONEXISTENT),
        )
        mock_git_ssh_context.return_value = "Missing enterprise selector."

        with pytest.raises(SystemExit):
            container.start()

        assert "Enterprise repository access is unavailable" in app.last_error
        assert f"for `{owner}`. Missing enterprise selector." in app.last_error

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

    def test_default(self, dda, helpers, mocker, temp_dir, host_user_args, mock_git_ssh_context):
        repos_dir = temp_dir / "repos"
        repos_dir.ensure_dir()
        repo_dir = repos_dir / "datadog-agent"
        repo_dir.ensure_dir()

        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
        with (
            repo_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=0, stdout="{}"),
                    # Start method checks the status
                    2: CompletedProcess([], returncode=0, stdout="{}"),
                    # Capture image pull
                    # Capture container run
                    # Readiness check
                    5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Pulling image: registry.datadoghq.com/agent-dev-env-linux
                Creating and starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                """
            ),
        )

        assert_ssh_config_written(write_host_config, "localhost")

        shared_dir = temp_dir / "data" / "env" / "dev" / "linux-container" / "default" / ".shared"
        mock_git_ssh_context.assert_called_once()
        assert mock_git_ssh_context.call_args.args[1] == shared_dir / "git-ssh"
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
                        "run",
                        "--pull",
                        "never",
                        "-d",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "127.0.0.1:26090:22",
                        "-p",
                        "127.0.0.1:31381:9000",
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
        ]

    def test_restart_does_not_refresh_git_ssh_context(self, dda, helpers, mock_git_ssh_context):
        stopped = json.dumps([{"State": {"Status": "exited", "ExitCode": 0}}])
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                1: CompletedProcess([], returncode=0, stdout=stopped),
                2: CompletedProcess([], returncode=0, stdout=stopped),
            },
        ):
            result = dda("env", "dev", "start")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Starting container: dda-linux-container-default
                """
            ),
        )
        mock_git_ssh_context.assert_not_called()

    def test_clone(self, dda, helpers, mocker, temp_dir, host_user_args, app):
        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Start command checks the status
                1: CompletedProcess([], returncode=0, stdout="{}"),
                # Start method checks the status
                2: CompletedProcess([], returncode=0, stdout="{}"),
                # Capture image pull
                # Capture container run
                # Readiness check
                5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                # Capture repo cloning
            },
        ) as calls:
            result = dda("env", "dev", "start", "--clone")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Pulling image: registry.datadoghq.com/agent-dev-env-linux
                Creating and starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                Cloning repository: datadog-agent
                """
            ),
        )

        assert_ssh_config_written(write_host_config, "localhost")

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
                        "run",
                        "--pull",
                        "never",
                        "-d",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "127.0.0.1:26090:22",
                        "-p",
                        "127.0.0.1:31381:9000",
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
                (
                    [
                        app.tools.ssh.path,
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

        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
        with (
            repo_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=0, stdout="{}"),
                    # Start method checks the status
                    2: CompletedProcess([], returncode=0, stdout="{}"),
                    # Capture container run
                    # Readiness check
                    4: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Creating and starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                """
            ),
        )

        assert_ssh_config_written(write_host_config, "localhost")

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
                        "run",
                        "--pull",
                        "never",
                        "-d",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "127.0.0.1:26090:22",
                        "-p",
                        "127.0.0.1:31381:9000",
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
        ]

    def test_multiple(self, dda, helpers, mocker, temp_dir, host_user_args):
        repos_dir = temp_dir / "repos"
        repos_dir.ensure_dir()
        repo1_dir = repos_dir / "datadog-agent"
        repo1_dir.ensure_dir()
        repo2_dir = repos_dir / "integrations-core"
        repo2_dir.ensure_dir()

        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
        validate_enterprise_remote = mocker.patch.object(LinuxContainer, "_validate_enterprise_remote")
        with (
            repo1_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=0, stdout="{}"),
                    # Start method checks the status
                    2: CompletedProcess([], returncode=0, stdout="{}"),
                    # Capture image pull
                    # Capture container run
                    # Readiness check
                    5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "-r", "datadog-agent", "-r", "ddoghq/integrations-core")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Pulling image: registry.datadoghq.com/agent-dev-env-linux
                Creating and starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                """
            ),
        )

        assert_ssh_config_written(write_host_config, "localhost")
        validate_enterprise_remote.assert_called_once()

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
                        "run",
                        "--pull",
                        "never",
                        "-d",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "127.0.0.1:26090:22",
                        "-p",
                        "127.0.0.1:31381:9000",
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
        ]

    def test_multiple_clones(self, dda, helpers, mocker, temp_dir, host_user_args, app):
        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Start command checks the status
                1: CompletedProcess([], returncode=0, stdout="{}"),
                # Start method checks the status
                2: CompletedProcess([], returncode=0, stdout="{}"),
                # Capture image pull
                # Capture container run
                # Readiness check
                5: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                # Capture repo cloning
            },
        ) as calls:
            result = dda(
                "env",
                "dev",
                "start",
                "-r",
                "datadog-agent@tag",
                "-r",
                "ddoghq-sandbox/integrations-core",
                "--clone",
            )

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Pulling image: registry.datadoghq.com/agent-dev-env-linux
                Creating and starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                Cloning repository: datadog-agent@tag
                Cloning repository: ddoghq-sandbox/integrations-core
                """
            ),
        )

        assert_ssh_config_written(write_host_config, "localhost")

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
                        "run",
                        "--pull",
                        "never",
                        "-d",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "127.0.0.1:26090:22",
                        "-p",
                        "127.0.0.1:31381:9000",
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
                (
                    [
                        app.tools.ssh.path,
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
                        app.tools.ssh.path,
                        "-A",
                        "-q",
                        "-t",
                        "-p",
                        "26090",
                        "dd@localhost",
                        "--",
                        "cd /home/dd && git dd-clone ddoghq-sandbox/integrations-core",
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
        mocker.patch("dda.tools.ssh.SSH.write_host_config")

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
                    1: CompletedProcess([], returncode=0, stdout="{}"),
                    # Start method checks the status
                    2: CompletedProcess([], returncode=0, stdout="{}"),
                    # Capture container run
                    # Readiness check
                    4: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                    # Repo cloning
                    5: CompletedProcess([], returncode=0, stdout="{}"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "--clone", *volume_specs)

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Creating and starting container: dda-linux-container-default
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
                        "run",
                        "--pull",
                        "never",
                        "-d",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "127.0.0.1:26090:22",
                        "-p",
                        "127.0.0.1:31381:9000",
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
        mocker.patch("dda.tools.ssh.SSH.write_host_config")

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
                    1: CompletedProcess([], returncode=0, stdout="{}"),
                    # Start method checks the status
                    2: CompletedProcess([], returncode=0, stdout="{}"),
                    # Capture container run
                    # Readiness check
                    4: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                    # Repo cloning
                    5: CompletedProcess([], returncode=0, stdout="{}"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "--clone", *mount_specs)

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Creating and starting container: dda-linux-container-default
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
                        "run",
                        "--pull",
                        "never",
                        "-d",
                        "--name",
                        "dda-linux-container-default",
                        "-p",
                        "127.0.0.1:26090:22",
                        "-p",
                        "127.0.0.1:31381:9000",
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
        ]

    def test_no_secrets(self, dda, helpers, mocker, temp_dir):
        # `--no-secrets` prevents the container from receiving host credentials even when the host has `~/.aws`.
        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
        with (
            temp_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=0, stdout="{}"),
                    # Start method checks the status
                    2: CompletedProcess([], returncode=0, stdout="{}"),
                    # Capture container run
                    # Readiness check
                    4: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                    # Repo cloning
                    5: CompletedProcess([], returncode=0, stdout="{}"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "--clone", "--no-secrets")

        result.check(
            exit_code=0,
            output=helpers.dedent(
                """
                Creating and starting container: dda-linux-container-default
                Waiting for container: dda-linux-container-default
                Cloning repository: datadog-agent
                """
            ),
        )

        run_command = calls[0][0][0]
        # The ~/.aws mount is suppressed, but the non-secret AWS_* selectors are still forwarded.
        assert all("/home/dd/.aws" not in arg for arg in run_command)
        assert "AWS_PROFILE" in run_command
        assert all("/.shared/shell/codex" not in arg for arg in run_command)
        assert_ssh_config_written(write_host_config, "localhost")

    def test_codex_auth(self, dda, helpers, mocker, temp_dir):
        from dda.utils.container.model import Mount
        from dda.utils.process import EnvVars

        codex_home = temp_dir / "codex"
        codex_home.ensure_dir()
        codex_auth_file = codex_home / "auth.json"
        codex_auth_file.write_text("{}")

        mocker.patch("dda.tools.ssh.SSH.write_host_config")
        with (
            temp_dir.as_cwd(),
            EnvVars({"CODEX_HOME": str(codex_home)}),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=0, stdout="{}"),
                    # Start method checks the status
                    2: CompletedProcess([], returncode=0, stdout="{}"),
                    # Capture container run
                    # Readiness check
                    4: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                    # Repo cloning
                    5: CompletedProcess([], returncode=0, stdout="{}"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "--clone")

        result.check_exit_code(0)

        run_command = calls[0][0][0]
        mount = Mount(type="bind", source=str(codex_auth_file), path="/.shared/shell/codex/auth.json").as_csv()
        assert run_command[run_command.index(mount) - 1] == "--mount"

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

        mocker.patch("dda.tools.ssh.SSH.write_host_config")
        with (
            repo_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=0, stdout="{}"),
                    # Start method checks the status
                    2: CompletedProcess([], returncode=0, stdout="{}"),
                    # Capture container run
                    # Readiness check
                    4: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull")

        result.check_exit_code(0)

        run_command = calls[0][0][0]
        repo_mount_index = run_command.index(f"{repo_dir}:/repos/datadog-agent")
        assert run_command[repo_mount_index + 1 : repo_mount_index + 3] == [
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

        mocker.patch("dda.tools.ssh.SSH.write_host_config")
        with (
            repo_dir.as_cwd(),
            helpers.hybrid_patch(
                "subprocess.run",
                return_values={
                    # Start command checks the status
                    1: CompletedProcess([], returncode=0, stdout="{}"),
                    # Start method checks the status
                    2: CompletedProcess([], returncode=0, stdout="{}"),
                    # Capture container run
                    # Readiness check
                    4: CompletedProcess([], returncode=0, stdout="Server listening on :: port 22"),
                },
            ) as calls,
        ):
            result = dda("env", "dev", "start", "--no-pull", "-r", "datadog-agent", "-r", "integrations-core")

        result.check_exit_code(0)

        run_command = calls[0][0][0]
        git_dir_mount = f"{main_git_dir.resolve()}:{main_git_dir.resolve().as_posix()}"
        assert run_command.count(git_dir_mount) == 1
        assert run_command[run_command.index(git_dir_mount) - 1] == "-v"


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
                Cannot stop developer environment `linux-container` in state `nonexistent`, must be `started`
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
    def test_default(self, dda, helpers, mocker, mock_git_ssh_context, app):
        with helpers.hybrid_patch(
            "subprocess.run",
            return_values={
                # Stop command checks the status
                1: CompletedProcess([], returncode=0, stdout=json.dumps([{"State": {"Status": "running"}}])),
                # Capture ssh command
            },
        ) as calls:
            write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")

            result = dda("env", "dev", "shell")

        result.check(exit_code=0)

        assert_ssh_config_written(write_host_config, "localhost")
        mock_git_ssh_context.assert_not_called()
        assert calls == [
            (
                (
                    [
                        app.tools.ssh.path,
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

    def test_default(self, dda, helpers, mocker, app):
        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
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

        assert_ssh_config_written(write_host_config, "localhost")
        run.assert_called_once_with(
            [
                app.tools.ssh.path,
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
        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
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

        assert_ssh_config_written(write_host_config, "localhost")
        run.assert_called_once_with(
            [
                "code",
                "--remote",
                "ssh-remote+dd@localhost:26090",
                "/repos/datadog-agent",
            ],
        )

    def test_editor_flag(self, dda, helpers, mocker):
        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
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

        assert_ssh_config_written(write_host_config, "localhost")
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

        write_host_config = mocker.patch("dda.tools.ssh.SSH.write_host_config")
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

        assert_ssh_config_written(write_host_config, "localhost")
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
