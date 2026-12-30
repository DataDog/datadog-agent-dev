# SPDX-FileCopyrightText: 2024-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import os
import sys
from functools import cached_property
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn

import msgspec

from dda.env.dev.interface import DeveloperEnvironmentConfig, DeveloperEnvironmentInterface
from dda.utils.fs import cp_r, temp_directory
from dda.utils.git.constants import GitEnvVars

DEFAULT_IMAGE = "registry.datadoghq.com/agent-dev-env-linux"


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
    headless: Annotated[
        bool,
        msgspec.Meta(
            extra={
                "help": "Use a headless image and native container exec without SSH, port publishing or host credentials",
            }
        ),
    ] = False
    image: Annotated[
        str,
        msgspec.Meta(
            extra={
                "help": "The container image to use",
            }
        ),
    ] = DEFAULT_IMAGE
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
                "help": "Do not share host credentials or secrets with the dev env",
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

        # The engine distinguishes a never-started container from a stopped one.
        self.__container_state: str | None = None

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
        from dda.utils.retry import wait_for

        if self.config.headless and self.config.clone:
            self.app.abort("Headless environments require a local checkout. Disable cloning to continue.")
        if self.config.headless and self.config.image == DEFAULT_IMAGE:
            self.app.abort("Select a compatible headless image with `--image`. The default image requires SSH.")

        if self.__container_state is None:
            self.status()
        container = self.container_name
        if self.__container_state == EnvironmentState.NONEXISTENT:
            from dda.config.constants import AppEnvVars
            from dda.utils.process import EnvVars

            if not self.config.no_pull:
                pull_command = ["pull", self.config.image]
                if self.config.arch is not None:
                    pull_command.extend(("--platform", f"linux/{self.config.arch}"))
                self.docker.wait(pull_command, message=f"Pulling image: {self.config.image}")

            self.shared_dir.ensure_dir()
            env = EnvVars()
            env["DD_SHELL"] = self.config.shell
            env[AppEnvVars.ENV_TYPE] = self.name
            env[AppEnvVars.ENV_MANAGER] = "dda"

            host_ids = []
            if sys.platform != "win32":
                host_ids = ["-e", f"HOST_UID={os.getuid()}", "-e", f"HOST_GID={os.getgid()}"]

            command = ["create", "--pull", "never", "--name", self.container_name]
            if self.config.headless:
                # A tmpfs is empty on every boot, unlike files in the writable container layer.
                command.extend(("--init", "--tmpfs", "/run/dda", *host_ids))
                command.extend(("-e", "DD_SHELL", "-e", AppEnvVars.ENV_TYPE, "-e", AppEnvVars.ENV_MANAGER))
                # Container engines can automatically inject local proxy URLs, including credentials.
                for proxy in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY"):
                    command.extend(("-e", f"{proxy}=", "-e", f"{proxy.lower()}="))
            else:
                self._write_xdg_open_script()
                command.extend((
                    "-p",
                    f"{self.ssh_port}:22",
                    "-p",
                    f"{self.mcp_port}:9000",
                    "-v",
                    "/var/run/docker.sock:/var/run/docker.sock",
                    "--add-host",
                    "host.docker.internal:host-gateway",
                    *host_ids,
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
                ))
                env["BROWSER"] = "xdg-open"
                env[AppEnvVars.TELEMETRY_USER_MACHINE_ID] = self.app.telemetry.user.machine_id
                if self.app.telemetry.api_key is not None:
                    env[AppEnvVars.TELEMETRY_API_KEY] = self.app.telemetry.api_key
                if self.app.config.tools.git.author.name:
                    env[GitEnvVars.AUTHOR_NAME] = self.app.config.tools.git.author.name
                if self.app.config.tools.git.author.email:
                    env[GitEnvVars.AUTHOR_EMAIL] = self.app.config.tools.git.author.email

            if self.config.arch is not None:
                command.extend(("--platform", f"linux/{self.config.arch}"))

            command.extend(("-v", f"{self.shared_dir}:/.shared"))

            if not self.config.headless:
                for shared_shell_file in self.shell.collect_shared_files():
                    unix_path = shared_shell_file.relative_to(self.global_shared_dir).as_posix()
                    command.extend(("-v", f"{shared_shell_file}:/.shared/{unix_path}"))

            for mount in self.data_volumes:
                command.extend(("--mount", mount.as_csv()))

            for mount in self.cache_volumes:
                command.extend(("--mount", mount.as_csv()))

            if not self.config.headless and not self.config.no_secrets:
                self._add_secret_mounts(command)

            if not self.config.clone:
                from dda.utils.fs import Path

                repos_path = Path.cwd().parent
                mounted_git_dirs: set[Path] = set()
                for repo_spec in self.config.repos:
                    repo = repo_spec.split("@")[0]
                    repo_path = repos_path / repo
                    if not repo_path.is_dir():
                        self.app.abort(f"Local repository not found: {repo}")

                    command.extend(("-v", f"{repo_path}:{self.repo_path(repo)}"))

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

            with self.app.status(f"Creating container: {self.container_name}"):
                container = self.docker.capture(command, env=env).strip()
            try:
                self.save_config()
            except (OSError, KeyboardInterrupt):
                # Only roll back the container we created, even if its name has been reused.
                self.docker.wait(["rm", container], message=f"Removing unconfigured container: {self.container_name}")
                raise

        self.docker.wait(["start", container], message=f"Starting container: {self.container_name}")
        if not self.config.headless and self.__container_state in {"exited", "paused"}:
            self.ensure_browser_proxy_started()
            return

        with self.app.status(f"Waiting for container: {self.container_name}"):
            try:
                wait_for(self.check_readiness, timeout=120 if self.config.headless else 30, interval=0.3)
            except RuntimeError as error:
                if not self.config.headless:
                    raise
                self.app.abort(str(error))

        if self.config.headless:
            return

        self.ensure_browser_proxy_started()
        self.ensure_ssh_config()

        if self.config.clone:
            for repo_spec in self.config.repos:
                repo, _, ref = repo_spec.partition("@")
                if ref:
                    clone_command = ["git", "dd-clone", repo, ref]
                    wait_message = f"Cloning repository: {repo}@{ref}"
                else:
                    clone_command = ["git", "dd-clone", repo]
                    wait_message = f"Cloning repository: {repo}"

                self.app.subprocess.wait(self.construct_command(clone_command), message=wait_message)

    def stop(self) -> None:
        self.docker.wait(
            ["stop", "-t", "0", self.container_name],
            message=f"Stopping container: {self.container_name}",
        )

    def remove(self) -> None:
        self.docker.wait(["rm", "-f", self.container_name], message=f"Removing container: {self.container_name}")

    def remove_config(self) -> None:
        # Cache volumes outlive their container. Retain only the engine and volume selectors.
        if self.config_file.is_file():
            selectors = {"cli": self.config.cli, "headless": self.config.headless, "arch": self.config.arch}
            self.cache_config_file.write_atomic(msgspec.json.encode(selectors), "wb")
        super().remove_config()

    def status(self) -> EnvironmentStatus:
        import json

        from dda.env.models import EnvironmentState, EnvironmentStatus

        output = self.docker.capture(["container", "inspect", self.container_name], check=False)
        items = json.loads(output)
        if not items:
            # Docker also prints [] for an unreachable daemon. Confirm absence before switching engines.
            names = self.docker.capture([
                "ps",
                "--all",
                "--filter",
                f"name={self.container_name}",
                "--format",
                "{{.Names}}",
            ])
            if self.container_name in names.splitlines():
                self.app.abort(f"Cannot inspect existing container: {self.container_name}")
            self.__container_state = EnvironmentState.NONEXISTENT
            return EnvironmentStatus(state=EnvironmentState.NONEXISTENT)

        inspection = items[0]

        # https://docs.docker.com/reference/api/engine/version/v1.47/#tag/Container/operation/ContainerList
        # https://docs.podman.io/en/latest/_static/api.html?version=v5.0#tag/containers-(compat)/operation/ContainerList
        state_data = inspection["State"]
        status = state_data["Status"].lower()
        self.__container_state = status
        if status == "running":
            state = EnvironmentState.STARTED
            if self.config.headless:
                ready = self.docker.capture(
                    ["exec", "--user", "dd", self.container_name, "cat", "/run/dda/ready"], check=False
                )
                if ready.strip() != "ready":
                    state = EnvironmentState.STARTING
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

        return EnvironmentStatus(state=state)

    def launch_shell(self, *, repo: str | None = None) -> NoReturn:
        if self.config.headless:
            command = self.construct_command([self.config.shell, "-l"], cwd=self.repo_path(repo))
        else:
            self.ensure_ssh_config()
            self.ensure_browser_proxy_started()
            command = self.ssh_base_command()
            command.append(self.shell.get_login_command(cwd=self.repo_path(repo)))
        process = self.app.subprocess.attach(command, check=False)
        self.app.abort(code=process.returncode)

    def code(self, *, editor: EditorInterface, repo: str | None = None) -> None:
        if self.config.headless:
            self.app.abort("Headless environments do not support SSH editors. Use `dda env dev shell` instead.")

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
        if self.config.headless:
            # Inherit the caller's actual streams, including piped stdin, without an intermediate PTY.
            self.app.subprocess.attach(self.construct_command(command, cwd=self.repo_path(repo)))
            return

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

    def get_volume_name(self, key: str) -> str:
        name = f"dda-env-dev-{self.name}-{key}"
        if self.config.headless:
            name += "-headless"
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

        if self.config.headless:
            args = [self.docker.path, "exec", "-i"]
            if sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty():
                args.append("-t")
            return [*args, "--user", "dd", "--workdir", cwd, self.container_name, *command]

        ssh_command = self.ssh_base_command()
        ssh_command.append(self.shell.format_command(command, cwd=cwd))
        return ssh_command

    def check_readiness(self) -> None:
        if self.config.headless:
            from dda.env.models import EnvironmentState
            from dda.utils.retry import FailFastError

            state = self.status().state
            if state == EnvironmentState.STARTED:
                return
            if state != EnvironmentState.STARTING:
                logs = self.docker.capture(["logs", self.container_name], cross_streams=True, check=False)
                msg = f"Headless container `{self.container_name}` failed to start ({state}): {logs}"
                raise FailFastError(RuntimeError(msg))
            msg = f"Waiting for the headless image to initialize /run/dda/ready in `{self.container_name}`"
            raise RuntimeError(msg)

        # The `docker logs` command outputs to stderr
        output = self.docker.capture(["logs", self.container_name], cross_streams=True)
        if "Server listening on :: port 22" not in output:
            msg = f"Container `{self.container_name}` is not ready: {output}"
            raise RuntimeError(msg)

    def ssh_base_command(self) -> list[str]:
        from dda.utils.ssh import ssh_base_command

        return ssh_base_command("dd@localhost", self.ssh_port)

    def ensure_ssh_config(self) -> None:
        from dda.env.ssh import ensure_ssh_config

        return ensure_ssh_config(self.hostname)

    def repo_path(self, repo: str | None) -> str:
        if repo is None:
            repo = self.default_repo

        return f"/repos/{repo}"

    def _container_cp(self, source: str, destination: str, *args: Any) -> None:
        """Runs a `cp -r` command inside the context of the container"""
        self.run_command(["cp", "-r", *self._transfer_paths(source, destination), *args])

    def _container_mv(self, source: str, destination: str, *args: Any) -> None:
        """Runs a `mv` command inside the context of the container"""
        self.run_command(["mv", *self._transfer_paths(source, destination), *args])

    def _transfer_paths(self, source: str, destination: str) -> tuple[str, str]:
        # Only SSH sends paths through a remote shell. Container exec takes literal arguments.
        if self.config.headless:
            return source, destination
        return f'"{source}"', f'"{destination}"'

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
