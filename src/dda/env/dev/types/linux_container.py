# SPDX-FileCopyrightText: 2024-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import os
import sys
from functools import cached_property
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn

import msgspec

from dda.env.dev.interface import (
    DeveloperEnvironmentConfig,
    DeveloperEnvironmentInterface,
    RepositorySpec,
    is_enterprise_github_owner,
)
from dda.utils.fs import cp_r, temp_directory


def _make_xdg_open_script(proxy_port: int, ssh_port: int) -> str:
    """Return the xdg-open script with both ports substituted.

    The ports are substituted into the script rather than read from the environment so it stays
    self-contained for the tools that invoke it, and so the single shared daemon knows which
    container to tunnel back to for OAuth callbacks.
    """
    import importlib.resources

    template = (
        importlib.resources.files("dda.env.dev.scripts")
        .joinpath("xdg_open_template.py.template")
        .read_text(encoding="utf-8")
    )
    return template.format(proxy_port=proxy_port, ssh_port=ssh_port)


def get_worktree_git_dirs(repo_path: Path) -> list[Path]:
    """Return the Git directories to mount if `repo_path` is a linked Git worktree.

    This is the main repository's Git directory (the common directory), followed by the worktree's own Git
    directory when it is not located inside the common directory.

    Only worktrees whose `.git` file contains an absolute `gitdir:` path are supported, since that path
    can be mounted unchanged into the container. Windows host paths cannot, so they are ignored.
    """
    from dda.utils.fs import Path

    if sys.platform == "win32":
        return []

    git_file = repo_path / ".git"
    if not git_file.is_file():
        return []

    prefix, _, git_dir_value = git_file.read_text(encoding="utf-8").strip().partition(":")
    git_dir = Path(git_dir_value.strip())
    if prefix != "gitdir" or not git_dir.is_absolute():
        return []

    # Only linked worktrees have a `commondir` file, submodules do not
    commondir_file = git_dir / "commondir"
    if not commondir_file.is_file():
        return []

    common_dir = Path(commondir_file.read_text(encoding="utf-8").strip())
    if not common_dir.is_absolute():
        common_dir = git_dir / common_dir

    common_dir = common_dir.resolve()
    git_dir = git_dir.resolve()
    if git_dir.is_relative_to(common_dir):
        return [common_dir]

    # Git must open the worktree's own Git directory before it can read `commondir`
    return [common_dir, git_dir]


if TYPE_CHECKING:
    from dda.env.models import EnvironmentStatus
    from dda.env.shells.interface import Shell
    from dda.tools.docker import Docker
    from dda.utils.container.model import Mount
    from dda.utils.editors.interface import EditorInterface
    from dda.utils.fs import Path


class LinuxContainerConfig(DeveloperEnvironmentConfig):
    image: Annotated[
        str,
        msgspec.Meta(
            extra={
                "help": "The container image to use",
            }
        ),
    ] = "registry.datadoghq.com/agent-dev-env-linux"
    no_pull: Annotated[
        bool,
        msgspec.Meta(
            extra={
                "help": "Prevent pulling the image before every container creation",
            }
        ),
    ] = False
    cli: Annotated[
        str,
        msgspec.Meta(
            extra={
                "help": "The name or absolute path of the container manager e.g. `docker` or `podman`",
            }
        ),
    ] = "docker"
    shell: Annotated[
        Literal["bash", "nu", "zsh"],
        msgspec.Meta(
            extra={
                "help": "The name of the shell to use e.g. `zsh` or `nu`",
            }
        ),
    ] = "zsh"
    arch: Annotated[
        str | None,
        msgspec.Meta(
            extra={
                "help": "The architecture to use e.g. `amd64` or `arm64`",
            }
        ),
    ] = None
    no_secrets: Annotated[
        bool,
        msgspec.Meta(
            extra={
                "params": ["--no-secrets"],
                "help": "Do not mount host credential or secret files in the developer environment.",
            }
        ),
    ] = False
    # This parameter stores the raw volume specifications as provided by the user.
    # Use the `extra_mounts` property to get the list of extra mounts as Mount objects.
    extra_volume_specs: Annotated[
        list[str],
        msgspec.Meta(
            extra={
                "params": ["-v", "--volume"],
                "help": (
                    """\
Additional host directories to be mounted into the dev env. This option may be supplied multiple
times, and has the same syntax as the `-v/--volume` flag of `docker run`. Examples:

- `./some-repo:/repos/some-repo`
- `/tmp/some-location:/location:ro`
- `~/projects:/projects:ro`
"""
                ),
            }
        ),
    ] = msgspec.field(default_factory=list)
    extra_mount_specs: Annotated[
        list[str],
        msgspec.Meta(
            extra={
                "params": ["-m", "--mount"],
                "help": (
                    """\
Additional mounts to be added to the dev env. These can be either bind mounts from the host or Docker volume mounts.
This option may be supplied multiple times, and has the same syntax as the `-m/--mount` flag of `docker run`. Examples:

- `type=bind,src=/tmp/some-location,dst=/location`
- `type=volume,src=some-volume,dst=/location`
- `type=bind,src=/tmp/some-location,dst=/location,bind-propagation=rslave`
"""
                ),
            }
        ),
    ] = msgspec.field(default_factory=list)


class LinuxContainer(DeveloperEnvironmentInterface[LinuxContainerConfig]):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

        self.__latest_status: EnvironmentStatus | None = None

    @classmethod
    def config_class(cls) -> type[LinuxContainerConfig]:
        return LinuxContainerConfig

    @cached_property
    def docker(self) -> Docker:
        from dda.tools.docker import Docker

        docker = Docker(self.app)
        docker.path = self.config.cli
        return docker

    def start(self) -> None:
        from dda.env.models import EnvironmentState

        _ = self.repository_specs
        status = self.__latest_status if self.__latest_status is not None else self.status()
        if status.state == EnvironmentState.STOPPED:
            self.docker.wait(["start", self.container_name], message=f"Starting container: {self.container_name}")
            self.ensure_browser_proxy_started()
        else:
            from dda.config.constants import AppEnvVars
            from dda.env.dev.git_ssh import CONTEXT_DIR_NAME, write_git_ssh_context
            from dda.utils.process import EnvVars
            from dda.utils.retry import wait_for

            host_repositories = self._host_repositories()
            enterprise_error = write_git_ssh_context(self.app, self.shared_dir / CONTEXT_DIR_NAME)
            self._validate_enterprise_access(enterprise_error)
            if not self.config.no_pull:
                pull_command = ["pull", self.config.image]
                if self.config.arch is not None:
                    pull_command.extend(("--platform", f"linux/{self.config.arch}"))
                self.docker.wait(pull_command, message=f"Pulling image: {self.config.image}")

            self.shared_dir.ensure_dir()
            self._write_xdg_open_script()
            command = [
                "run",
                "--pull",
                "never",
                "-d",
                "--name",
                self.container_name,
                "-p",
                f"127.0.0.1:{self.ssh_port}:22",
                "-p",
                f"127.0.0.1:{self.mcp_port}:9000",
                "-v",
                "/var/run/docker.sock:/var/run/docker.sock",
            ]
            command.extend((
                "--add-host",
                "host.docker.internal:host-gateway",
            ))
            if sys.platform != "win32":
                command.extend((
                    "-e",
                    f"HOST_UID={os.getuid()}",
                    "-e",
                    f"HOST_GID={os.getgid()}",
                ))
            command.extend((
                "-e",
                "BROWSER",
                "-v",
                f"{self._xdg_open_script_path}:/usr/local/bin/xdg-open:ro",
            ))

            # These forwarded env vars reach SSH `run`/`shell` sessions, not just the daemon, because
            # the image persists them to /etc/environment and pam_env loads them per session.
            command.extend((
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
            ))

            if self.config.arch is not None:
                command.extend(("--platform", f"linux/{self.config.arch}"))

            command.extend(("-v", f"{self.shared_dir}:/.shared"))

            for shared_shell_file in self.shell.collect_shared_files():
                unix_path = shared_shell_file.relative_to(self.global_shared_dir).as_posix()
                command.extend(("-v", f"{shared_shell_file}:/.shared/{unix_path}"))

            for mount in self.data_volumes:
                command.extend(("--mount", mount.as_csv()))

            for mount in self.cache_volumes:
                command.extend(("--mount", mount.as_csv()))

            if not self.config.no_secrets:
                self._add_secret_mounts(command)

            mounted_git_dirs: set[Path] = set()
            for repository, repo_path in host_repositories.items():
                command.extend(("-v", f"{repo_path}:{self.repo_path(repository.name)}"))

                # A Git worktree's `.git` file points to an absolute path that is usually inside the main
                # repository's Git directory, so mount the required Git directories at the same paths to keep
                # Git working in the container. Worktrees of the same repository share a common directory, and
                # Docker rejects duplicate mount destinations.
                for git_dir in get_worktree_git_dirs(repo_path):
                    if git_dir not in mounted_git_dirs:
                        mounted_git_dirs.add(git_dir)
                        command.extend(("-v", f"{git_dir}:{git_dir.as_posix()}"))

            for mount_spec in self.config.extra_mount_specs:
                command.extend(("--mount", mount_spec))

            for volume_spec in self.config.extra_volume_specs:
                command.extend(("--volume", volume_spec))

            command.append(self.config.image)

            env = EnvVars()
            env["DD_SHELL"] = self.config.shell
            env["BROWSER"] = "xdg-open"
            env[AppEnvVars.ENV_TYPE] = self.name
            env[AppEnvVars.ENV_MANAGER] = "dda"
            env[AppEnvVars.TELEMETRY_USER_MACHINE_ID] = self.app.telemetry.user.machine_id
            if self.app.telemetry.api_key is not None:
                env[AppEnvVars.TELEMETRY_API_KEY] = self.app.telemetry.api_key
            self.docker.wait(
                command,
                message=f"Creating and starting container: {self.container_name}",
                env=env,
            )

            with self.app.status(f"Waiting for container: {self.container_name}"):
                wait_for(self.check_readiness, timeout=30, interval=0.3)

            self.ensure_browser_proxy_started()
            self.ensure_ssh_config()

            if self.config.clone:
                for repository in self.repository_specs:
                    if repository.ref:
                        clone_command = ["git", "dd-clone", repository.clone_name, repository.ref]
                        wait_message = f"Cloning repository: {repository.clone_name}@{repository.ref}"
                    else:
                        clone_command = ["git", "dd-clone", repository.clone_name]
                        wait_message = f"Cloning repository: {repository.clone_name}"

                    self.app.subprocess.wait(self.construct_command(clone_command), message=wait_message)

    def stop(self) -> None:
        self.docker.wait(
            ["stop", "-t", "0", self.container_name],
            message=f"Stopping container: {self.container_name}",
        )

    def remove(self) -> None:
        self.docker.wait(["rm", "-f", self.container_name], message=f"Removing container: {self.container_name}")

    def status(self) -> EnvironmentStatus:
        import json

        from dda.env.models import EnvironmentState, EnvironmentStatus

        output = self.docker.capture(["inspect", self.container_name], check=False)
        items = json.loads(output)
        if not items:
            return EnvironmentStatus(state=EnvironmentState.NONEXISTENT)

        inspection = items[0]

        # https://docs.docker.com/reference/api/engine/version/v1.47/#tag/Container/operation/ContainerList
        # https://docs.podman.io/en/latest/_static/api.html?version=v5.0#tag/containers-(compat)/operation/ContainerList
        state_data = inspection["State"]
        status = state_data["Status"].lower()
        if status == "running":
            state = EnvironmentState.STARTED
        elif status in {"created", "paused"}:
            state = EnvironmentState.STOPPED
        elif status == "exited":
            state = EnvironmentState.ERROR if state_data["ExitCode"] == 1 else EnvironmentState.STOPPED
        elif status == "restarting":
            state = EnvironmentState.STARTING
        elif status == "removing":
            state = EnvironmentState.STOPPING
        else:
            state = EnvironmentState.UNKNOWN

        status = EnvironmentStatus(state=state)
        self.__latest_status = status
        return status

    def launch_shell(self, *, repo: str | None = None) -> NoReturn:
        self.ensure_ssh_config()
        self.ensure_browser_proxy_started()
        ssh_command = self.ssh_command(self.shell.get_login_command(cwd=self.repo_path(repo)))
        process = self.app.subprocess.attach(ssh_command, check=False)
        self.app.abort(code=process.returncode)

    def code(self, *, editor: EditorInterface, repo: str | None = None) -> None:
        if editor.name not in {"vscode", "cursor"}:
            self.app.abort(f"Unsupported editor: {editor.name}")

        self.ensure_ssh_config()
        self.ensure_browser_proxy_started()
        repo_path = self.repo_path(repo)

        # TODO: Currently, we do not support aggregating local commands from multiple repositories as a single tool
        #       so we assume for the purposes of MCP that only one repository is open at a time. We should extend
        #       the MCP server to support multiple repositories. Documentation for extending the MCP server is here:
        #       https://ofek.dev/pycli-mcp/api/
        self.app.subprocess.wait(
            self.construct_command(["dda", "self", "mcp-server", "stop"], cwd=repo_path),
            message="Stopping MCP server",
        )
        self.app.subprocess.wait(
            self.construct_command(["dda", "self", "mcp-server", "start"], cwd=repo_path),
            message="Starting MCP server",
        )

        editor.open_via_ssh(server=self.hostname, port=self.ssh_port, path=repo_path)

    def run_command(self, command: list[str], *, repo: str | None = None) -> None:
        self.ensure_ssh_config()
        self.ensure_browser_proxy_started()
        self.app.subprocess.run(self.construct_command(command, cwd=self.repo_path(repo)))

    def remove_cache(self) -> None:
        volumes = set(self.cache_volume_names())
        output = self.docker.capture(["volume", "ls", "--format", "{{.Name}}"])
        volumes.intersection_update(output.splitlines())

        if not volumes:
            return

        command = ["volume", "rm", *sorted(volumes)]
        self.docker.wait(command, message="Removing cache")

    def cache_size(self) -> int:
        import re

        from binary import BinaryUnits, convert_units

        volumes = dict.fromkeys(self.cache_volume_names(), 0)
        with self.app.status("Calculating cache size"):
            output = self.docker.capture(
                ["system", "df", "-v", "--format", '{{range .Volumes}}{{printf "%s %s" .Name .Size}}\n{{end}}'],
            )

        # 4B, 1.23MB, etc.
        size_pattern = re.compile(r"([\d.]+)(\w+)")
        for line in output.splitlines():
            name, size = line.split()
            if name in volumes and (match := size_pattern.match(size)) is not None:
                value, unit = match.groups()
                value_in_bytes = convert_units(
                    float(value),
                    unit=getattr(BinaryUnits, unit.upper()),
                    to=BinaryUnits.B,
                    exact=True,
                )[0]
                volumes[name] = int(value_in_bytes)

        return sum(volumes.values())

    @cached_property
    def hostname(self) -> str:
        return "localhost"

    @cached_property
    def ssh_port(self) -> int:
        from dda.utils.network.protocols import derive_service_port

        return derive_service_port(f"{self.container_name}-ssh")

    @cached_property
    def mcp_port(self) -> int:
        from dda.utils.network.protocols import derive_service_port

        return derive_service_port(f"{self.container_name}-mcp")

    @cached_property
    def _xdg_open_script_path(self) -> Any:
        return self.storage_dirs.data / "bin" / "xdg-open"

    @cached_property
    def home_dir(self) -> str:
        return "/home/dd"

    @cached_property
    def container_name(self) -> str:
        return f"dda-{self.name}-{self.instance}"

    @cached_property
    def shell(self) -> Shell:
        from dda.env.shells import get_shell

        return get_shell(self.config.shell)(self.global_shared_dir)

    @cached_property
    def data_volumes(self) -> list[Mount]:
        from dda.utils.container.model import Mount

        return [
            # Root data directory
            Mount(type="volume", path="/var/lib/dd", source=self.get_volume_name("data")),
        ]

    @cached_property
    def cache_volumes(self) -> list[Mount]:
        from dda.utils.container.model import Mount

        return [
            # Root cache directory
            Mount(type="volume", path="/var/cache/dd", source=self.get_volume_name("cache")),
        ]

    def cache_volume_names(self) -> list[str]:
        return [volume.source for volume in self.cache_volumes if volume.source is not None]

    @cached_property
    def repository_specs(self) -> tuple[RepositorySpec, ...]:
        try:
            repositories = tuple(RepositorySpec.parse(value) for value in self.config.repos)
        except ValueError as error:
            self.app.abort(str(error))

        names: set[str] = set()
        for repository in repositories:
            normalized_name = repository.name.casefold()
            if normalized_name in names:
                self.app.abort(f"Multiple configured repositories use the local name `{repository.name}`.")
            names.add(normalized_name)

        return repositories

    def get_volume_name(self, key: str) -> str:
        name = f"dda-env-dev-{self.name}-{key}"
        if self.config.arch is not None:
            name += f"-{self.config.arch}"
        return name

    def _add_secret_mounts(self, command: list[str]) -> None:
        from dda.utils.container.model import Mount
        from dda.utils.fs import Path

        # Share ~/.aws read-write so the container can refresh its SSO token cache.
        aws_dir = Path.home() / ".aws"
        if aws_dir.is_dir():
            command.extend((
                "--mount",
                Mount(type="bind", source=str(aws_dir), path=f"{self.home_dir}/.aws").as_csv(),
            ))

        # Share the Codex CLI credentials read-write so the container can refresh its tokens. The image
        # links every file under `/.shared/shell/codex` into its own `CODEX_HOME` at startup.
        codex_home = Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else Path.home() / ".codex"
        codex_auth_file = codex_home / "auth.json"
        if codex_auth_file.is_file():
            command.extend((
                "--mount",
                Mount(type="bind", source=str(codex_auth_file), path="/.shared/shell/codex/auth.json").as_csv(),
            ))

    def _write_xdg_open_script(self) -> None:
        self._xdg_open_script_path.parent.ensure_dir()
        # The script is mounted into and executed by the Linux container, so force LF line endings.
        # Without `newline="\n"`, `write_text` on a Windows host emits CRLF and the
        # `#!/usr/bin/env python3` shebang resolves to a nonexistent `python3\r` interpreter.
        self._xdg_open_script_path.write_text(
            _make_xdg_open_script(self.browser_proxy_port, self.ssh_port), encoding="utf-8", newline="\n"
        )
        os.chmod(self._xdg_open_script_path, 0o755)  # noqa: S103

    def construct_command(self, command: list[str], *, cwd: str | None = None) -> list[str]:
        if cwd is None:
            cwd = self.home_dir

        return self.ssh_command(self.shell.format_command(command, cwd=cwd))

    def check_readiness(self) -> None:
        # The `docker logs` command outputs to stderr
        output = self.docker.capture(["logs", self.container_name], cross_streams=True)
        if "Server listening on :: port 22" not in output:
            msg = f"Container `{self.container_name}` is not ready: {output}"
            raise RuntimeError(msg)

    def ssh_command(self, remote_command: str | None = None) -> list[str]:
        return self.app.tools.ssh.get_command(
            "dd@localhost",
            port=self.ssh_port,
            forward_agent=True,
            quiet=True,
            allocate_tty=True,
            remote_command=remote_command,
        )

    def ensure_ssh_config(self) -> None:
        self.app.tools.ssh.write_host_config(
            self.hostname,
            {
                "StrictHostKeyChecking": "no",
                "ForwardAgent": "yes",
                "UserKnownHostsFile": "/dev/null",
                # Prevent passing local config, only supported on OpenSSH 8.7+ https://www.openssh.com/txt/release-8.7
                "SetEnv": ["TERM=xterm-256color"],
            },
        )

    def repo_path(self, repo: str | None) -> str:
        if repo is None:
            repo = self.default_repo
        else:
            try:
                repo = RepositorySpec.parse(repo).name
            except ValueError as error:
                self.app.abort(str(error))

        return f"/repos/{repo}"

    def _host_repositories(self) -> dict[RepositorySpec, Path]:
        if self.config.clone:
            return {}

        from dda.utils.fs import Path

        repos_path = Path.cwd().parent
        repositories = {}
        for repository in self.repository_specs:
            repo_path = repos_path / repository.name
            if not repo_path.is_dir():
                self.app.abort(f"Local repository not found: {repository.name}")
            if is_enterprise_github_owner(repository.owner):
                self._validate_enterprise_remote(repository, repo_path)
            repositories[repository] = repo_path

        return repositories

    def _validate_enterprise_remote(self, repository: RepositorySpec, repo_path: Path) -> None:
        origin = self.app.tools.git.capture(
            ["config", "--local", "--get", "remote.origin.url"],
            cwd=repo_path,
            check=False,
        ).strip()
        full_name = repository.full_name
        expected = f"https://github.com/{full_name}"
        if self._normalize_repository_url(origin) != expected:
            self.app.abort(
                f"Mounted enterprise repository `{full_name}` must use the canonical HTTPS origin `{expected}` "
                "so the developer environment can select its Git identity before translating network operations "
                f'to SSH. Run `git -C "{repo_path}" remote set-url origin {expected}` on the host.'
            )

        push_urls = self.app.tools.git.capture(
            ["config", "--local", "--get-all", "remote.origin.pushurl"],
            cwd=repo_path,
            check=False,
        ).splitlines()
        invalid_push_urls = [url for url in push_urls if self._normalize_repository_url(url) != expected]
        if invalid_push_urls:
            self.app.abort(
                f"Mounted enterprise repository `{full_name}` has a noncanonical push URL: "
                f"{', '.join(f'`{url}`' for url in invalid_push_urls)}. Remove explicit push URLs with "
                f'`git -C "{repo_path}" config --local --unset-all remote.origin.pushurl` so pushes use the '
                "canonical origin."
            )

    @staticmethod
    def _normalize_repository_url(url: str) -> str:
        normalized_url = url.rstrip("/")
        if normalized_url.casefold().endswith(".git"):
            normalized_url = normalized_url[:-4]
        return normalized_url

    def _validate_enterprise_access(self, reason: str | None) -> None:
        if reason is None:
            return

        unavailable_owners = sorted({
            repository.owner for repository in self.repository_specs if is_enterprise_github_owner(repository.owner)
        })
        if unavailable_owners:
            owners = ", ".join(f"`{owner}`" for owner in unavailable_owners)
            self.app.abort(
                f"Enterprise repository access is unavailable for {owners}. {reason} Create the conventional public-key "
                "selector or load its selected key into the host SSH agent before starting the developer environment."
            )

    def _container_cp(self, source: str, destination: str, *args: Any) -> None:
        """Runs a `cp -r` command inside the context of the container"""
        self.run_command(["cp", "-r", f'"{source}"', f'"{destination}"', *args])

    def _container_mv(self, source: str, destination: str, *args: Any) -> None:
        """Runs a `mv` command inside the context of the container"""
        self.run_command(["mv", f'"{source}"', f'"{destination}"', *args])

    def export_path(
        self,
        source: str,
        destination: Path,
    ) -> None:
        from os.path import basename
        from shutil import move

        # 0. Ensure that both paths are absolute, knowing source represents a path in the container
        if not source.startswith("/"):
            msg = "source must be an absolute path in the container filesystem"
            raise ValueError(msg)

        destination = destination.resolve()

        # 1. Create a temporary directory within the shared directory
        with temp_directory(self.shared_dir) as wd:
            # 2. Run `cp -r` inside the container to copy from inside the container into that shared directory
            # NOTE: When running `cp -r folder1 folder2`, the _contents_ of `folder1` are copied into `folder2`
            # We want instead to copy such that `folder1` is moved into `folder2`: `folder2/folder1`
            # To accomplish this, we explicitly add the basename of the source to the destination
            self._container_cp(source, f"/.shared/{wd.name}/{basename(source)}")
            # 3. shutil.move that source into the final destination
            move(wd / basename(source), destination)

    def import_path(
        self,
        source: Path,
        destination: str,
    ) -> None:
        # 0. Ensure that both paths are absolute, knowing destination represents a path in the container
        if not destination.startswith("/"):
            msg = "destination must be an absolute path in the container filesystem"
            raise ValueError(msg)

        source = source.resolve()

        # 1. Create a temporary directory within the shared directory
        with temp_directory(self.shared_dir) as wd:
            # 2. Copy the source into the temporary directory using cp_r
            # NOTE: Same as above, we add the basename to the destination so it works as expected with directories
            cp_r(source, wd / source.name)
            # 3. mv from the shared directory into the final destination inside the container
            self._container_mv(f"/.shared/{wd.name}/{source.name}", destination)
