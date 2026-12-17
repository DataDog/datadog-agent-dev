# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
"""Lifecycle management for the browser proxy daemon that is shared by all developer environments."""

from __future__ import annotations

import contextlib
import json
import socket
import sys
import time
from functools import cached_property
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dda.cli.application import Application
    from dda.config.model.storage import StorageDirs
    from dda.utils.fs import Path

# Matches the command line of the daemon however it was started (this class or a scheduled task)
DAEMON_MODULE = "dda.env.dev.browser_proxy"

# The daemon sweeps for orphaned tunnels before it listens, which is slow on Windows
STARTUP_TIMEOUT = 45


def can_connect(address: str, port: int, timeout: float = 1) -> bool:
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return True
    except OSError:
        return False


class BrowserProxyManager:
    def __init__(self, app: Application) -> None:
        self.__app = app

    @cached_property
    def port(self) -> int:
        from dda.utils.network.protocols import derive_service_port

        return derive_service_port("dda-browser-proxy")

    @cached_property
    def pid_file(self) -> Path:
        return self.__storage_dir.data / "server.pid"

    @cached_property
    def log_file(self) -> Path:
        return self.__storage_dir.data / "browser-proxy.log"

    @cached_property
    def registry_file(self) -> Path:
        """The JSON file that maps guest tokens to SSH destinations."""
        return self.__storage_dir.data / "registrations.json"

    def is_running(self) -> bool:
        return can_connect("127.0.0.1", self.port)

    def ensure_started(self, *, wait: bool = True, tokens: bool = False) -> None:
        """
        Start the daemon unless it is already answering, regardless of who started it.

        By default this waits until the daemon answers and aborts if it never does. With `wait` disabled it returns
        right after starting the daemon, unless a daemon it started earlier is still starting up.

        With `tokens` enabled, a daemon that predates token registrations, one that was started without the
        registry file, is replaced, because it would refuse every guest.
        """
        if self.is_running():
            if not tokens or self.serves_registrations():
                return

            self.__app.display_waiting("Restarting the browser proxy to use the current registrations")
            self.__kill_daemons()
        elif not wait and self.__pid_file_process_alive():
            return
        else:
            self.__app.display_waiting("Starting the browser proxy")

        self.__spawn()
        if not wait:
            return

        deadline = time.monotonic() + STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            if self.is_running():
                return
            time.sleep(0.5)

        self.__app.abort(f"The browser proxy did not start, see the log at {self.log_file}")

    def serves_registrations(self) -> bool:
        """Whether every running daemon was started with this registry file."""
        registry = str(self.registry_file)
        commands = self.daemon_commands()
        return bool(commands) and all(
            "--registry" in command and command[command.index("--registry") + 1 :][:1] == [registry]
            for command in commands
        )

    def start(self) -> None:
        if self.is_running():
            self.__app.abort("The browser proxy is already running")

        self.ensure_started()
        self.__app.display_success(f"The browser proxy is running on port {self.port}")

    def stop(self) -> None:
        stopped = self.__kill_daemons()
        self.__close_tunnels()
        if not stopped:
            self.__app.display_warning("The browser proxy is not running")
            return

        self.__app.display_success("The browser proxy was stopped")

    def status(self) -> None:
        pids = self.daemon_pids()
        if self.is_running():
            self.__app.display_success(f"The browser proxy is running on port {self.port}")
            if pids:
                self.__app.display(f"Process ID: {', '.join(map(str, pids))}")
        elif pids:
            self.__app.display_warning(f"The browser proxy process exists but is not answering on port {self.port}")
        else:
            self.__app.display_warning("The browser proxy is not running")

        registrations = self.registrations()
        if registrations:
            self.__app.display("Registered environments:")
            for entry in registrations.values():
                self.__app.display(
                    f"  {entry.get('environment', 'unknown')} -> {entry.get('user')}@{entry.get('host')}"
                )
        else:
            self.__app.display("No environments are registered for token-based forwarding")

    def show_log(self) -> None:
        if not self.log_file.is_file():
            self.__app.display_warning("No logs available")
            return

        import shutil

        with self.log_file.open(encoding="utf-8") as f:
            shutil.copyfileobj(f, sys.stdout)

    @staticmethod
    def daemon_commands() -> list[list[str]]:
        """The command line of every running daemon, found by command line so it works for any start method."""
        import psutil

        commands = []
        for process in psutil.process_iter(["pid", "cmdline"]):
            try:
                command = process.info["cmdline"] or []
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if DAEMON_MODULE in command:
                commands.append(command)

        return commands

    @staticmethod
    def daemon_pids() -> list[int]:
        """Process IDs of every running daemon."""
        import psutil

        pids = set()
        for process in psutil.process_iter(["pid", "cmdline"]):
            try:
                command = process.info["cmdline"] or []
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if DAEMON_MODULE in command:
                pids.add(process.info["pid"])

        return sorted(pids)

    def registrations(self) -> dict[str, dict]:
        if not self.registry_file.is_file():
            return {}
        try:
            return dict(json.loads(self.registry_file.read_text(encoding="utf-8")))
        except ValueError:
            return {}

    def daemon_command(self) -> list[str]:
        return [
            sys.executable,
            "-m",
            DAEMON_MODULE,
            str(self.port),
            "--log-file",
            str(self.log_file),
            "--registry",
            str(self.registry_file),
        ]

    def __spawn(self) -> None:
        pid = self.__app.subprocess.spawn_daemon(self.daemon_command())
        self.pid_file.write_text(str(pid), encoding="utf-8")

    def __remove_pid_file(self) -> None:
        if self.pid_file.is_file():
            self.pid_file.unlink()

    def __kill_daemons(self) -> bool:
        """Stop every daemon. Returns whether there was one."""
        import psutil

        pids = self.daemon_pids()
        for pid in pids:
            with contextlib.suppress(psutil.NoSuchProcess):
                psutil.Process(pid).kill()

        self.__remove_pid_file()
        return bool(pids)

    def __close_tunnels(self) -> None:
        """
        Close the SSH tunnels that the daemon opened for OAuth callbacks. They are separate processes that are closed
        by a timer inside the daemon, so stopping the daemon would otherwise leave them holding their ports.
        """
        from dda.env.dev.browser_proxy import _kill_orphaned_tunnels

        # Looking at every process is slow on Windows
        self.__app.display_waiting("Closing the callback tunnels")
        _kill_orphaned_tunnels()

    def __pid_file_process_alive(self) -> bool:
        """Whether the daemon this class started last is still around, perhaps still starting up."""
        import psutil

        if not self.pid_file.is_file():
            return False

        try:
            process = psutil.Process(int(self.pid_file.read_text(encoding="utf-8").strip()))
            return process.is_running() and DAEMON_MODULE in " ".join(process.cmdline())
        except (ValueError, psutil.NoSuchProcess, psutil.AccessDenied):
            return False

    @cached_property
    def __storage_dir(self) -> StorageDirs:
        dirs = self.__app.config.storage.join("browser-proxy")
        dirs.data.ensure_dir()
        return dirs
