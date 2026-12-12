# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
"""Browser proxy daemon — shared across all dev containers.

Serves a minimal HTTP endpoint that opens URLs in the host's default browser.
Started once on the host; all containers share the same instance.

* Binds to ``0.0.0.0`` so Docker containers can reach it via
  ``host.docker.internal``.
* Accepts ``GET /open?url=<url>&ssh_port=<port>`` and opens only
  ``http``/``https`` URLs.
* When the URL contains a ``redirect_uri`` pointing at ``localhost:{port}``,
  an SSH local-port-forward is established *before* the browser opens so that
  the auth callback from the browser reaches the container service.
* ``ssh_port`` is supplied per-request (embedded in each container's
  xdg-open script) so the single daemon can serve multiple containers.
* Guests that are not containers (e.g. Hyper-V VMs) instead send an opaque ``token``. The daemon
  resolves it through the registrations file (``--registry``) to a fixed SSH destination, so a
  request can never choose where the daemon connects. Unknown tokens are rejected.
"""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer

log = logging.getLogger(__name__)

# Maximum depth when recursing into nested redirect parameters.
_MAX_REDIRECT_DEPTH = 5

# How long to keep an SSH tunnel alive after it is established (seconds).
_TUNNEL_LIFETIME = 300

# How long to wait for SSH to bind the callback port (seconds).
_TUNNEL_BIND_TIMEOUT = 5.0

# Set by ``serve`` to the JSON file mapping tokens to SSH destinations.
_registry_file: str | None = None

# Distinctive option present on every tunnel we spawn so orphans can be identified.
_TUNNEL_TAG = "SetEnv=DDA_BROWSER_PROXY=1"


@dataclass(frozen=True)
class _Target:
    """Where to open SSH tunnels for one guest."""

    host: str
    port: int
    user: str
    identity_file: str | None = None
    known_hosts_file: str | None = None
    # Where the guest's callback server is reached from the guest itself. Windows guests need an explicit
    # address because `localhost` may resolve to IPv6 first, with no fallback, while apps listen on IPv4.
    callback_host: str = "localhost"
    # Looks the guest up in known_hosts by this name rather than its address, which may change
    host_key_alias: str | None = None

    @property
    def key(self) -> tuple[str, int]:
        return (self.host, self.port)

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}"


def _lookup_token(token: str) -> _Target | None:
    if not _registry_file:
        return None
    try:
        with open(_registry_file, encoding="utf-8") as f:
            entry = json.load(f).get(token)
        if not isinstance(entry, dict):
            return None
        return _Target(
            host=str(entry["host"]),
            port=int(entry["port"]),
            user=str(entry["user"]),
            identity_file=entry.get("identity_file"),
            known_hosts_file=entry.get("known_hosts_file"),
            callback_host=str(entry.get("callback_host") or "localhost"),
            host_key_alias=entry.get("host_key_alias"),
        )
    except (OSError, ValueError, KeyError, TypeError):
        log.exception("could not read registrations")
        return None


# On Windows, a console program started by a program that has no console, such as the pythonw that runs this daemon
# from the logon task, opens a console window of its own. Tunnels should never be visible. The flag does not exist
# on other platforms, where 0 means no special behavior.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Maps (ssh_port, callback_port) → live SSH Popen for that tunnel.
# Keyed by both ports so tunnels from different containers to the same
# callback port are tracked independently.
_active_tunnels: dict[tuple[tuple[str, int], int], subprocess.Popen] = {}
_tunnel_lock = threading.Lock()

# Cleared while the startup sweep for orphaned tunnels runs, so a new tunnel is never swept by mistake.
_sweep_done = threading.Event()
_sweep_done.set()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/open":
            params = urllib.parse.parse_qs(parsed.query)
            status = self._handle_open_request(params)
            self.send_response(status)
        else:
            self.send_response(200)
        self.end_headers()

    @staticmethod
    def _handle_open_request(params: dict[str, list[str]]) -> int:
        urls = params.get("url", [])
        if not urls:
            log.warning("open request missing url parameter")
            return 200

        url = urls[0]
        if not url.startswith(("http://", "https://")):
            log.warning("rejected non-http(s) url: %s", url)
            return 200

        tokens = params.get("token", [])
        if tokens:
            target = _lookup_token(tokens[0])
            if target is None:
                log.warning("rejected request with unknown token")
                return 403
        else:
            ssh_ports = params.get("ssh_port", [])
            try:
                target = _Target("localhost", int(ssh_ports[0]), "dd") if ssh_ports else None
            except ValueError:
                target = None

        log.info("open request: url=%s target=%s", url, target.key if target else None)
        _handle_open(url, target)
        return 200

    def log_message(self, fmt: str, *args: object) -> None:  # noqa: PLR6301
        log.debug(fmt, *args)


# ---------------------------------------------------------------------------
# Core open logic
# ---------------------------------------------------------------------------


def _handle_open(url: str, target: _Target | None) -> None:
    parsed = urllib.parse.urlparse(url)
    redirect = _find_redirect_url(urllib.parse.parse_qs(parsed.query))

    if redirect is not None and _is_localhost(redirect.hostname or ""):
        port = redirect.port or (443 if redirect.scheme == "https" else 80)
        log.info("detected OAuth callback redirect to localhost:%d", port)
        if target is not None:
            _setup_port_forward(target, port)
        else:
            log.warning("no SSH target provided — skipping port forward for callback port %d", port)

    _open_browser(url)


def _find_redirect_url(
    params: dict[str, list[str]],
    depth: int = 0,
) -> urllib.parse.ParseResult | None:
    """Return the first localhost redirect URL found in *params*, or None."""
    if depth > _MAX_REDIRECT_DEPTH:
        return None
    for key in ("redirect_uri", "redirect_url", "redirect"):
        values = params.get(key)
        value = values[0] if values else None
        if value:
            with contextlib.suppress(Exception):
                return urllib.parse.urlparse(value)
    # Recurse into nested URL-valued query parameters.
    for values in params.values():
        for v in values:
            with contextlib.suppress(Exception):
                nested = urllib.parse.urlparse(v)
                if nested.query:
                    found = _find_redirect_url(urllib.parse.parse_qs(nested.query), depth + 1)
                    if found is not None:
                        return found
    return None


def _is_localhost(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}  # noqa: S104


# ---------------------------------------------------------------------------
# SSH port-forward helpers
# ---------------------------------------------------------------------------

# Cmdline markers that identify an SSH tunnel spawned by this daemon.
_TUNNEL_MARKERS = (_TUNNEL_TAG, "-L")


def _is_our_tunnel(cmdline: list[str], target: _Target, callback_port: int) -> bool:
    """Return True if *cmdline* belongs to a tunnel we would have spawned."""
    joined = " ".join(cmdline)
    return (
        _TUNNEL_TAG in joined
        and target.destination in cmdline
        and f"-p\x00{target.port}" in "\x00".join(cmdline)
        and f"127.0.0.1:{callback_port}:{target.callback_host}:{callback_port}" in joined
    )


def _kill_tunnel_process(proc: subprocess.Popen | None) -> None:
    """Terminate *proc*, escalating to SIGKILL if it does not exit within 1 s."""
    if proc is None:
        return
    with contextlib.suppress(Exception):
        proc.terminate()
    for _ in range(20):
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    with contextlib.suppress(Exception):
        proc.kill()


def _kill_orphaned_tunnels(target: _Target | None = None, callback_port: int | None = None) -> None:
    """Kill SSH tunnel processes left over from a previous daemon instance.

    When called at startup (both args None) it sweeps all processes that match
    our tunnel markers.  When called before setting up a specific tunnel it
    targets only processes matching that exact ``(target, callback_port)`` pair.
    """
    try:
        import psutil
    except ImportError:
        return

    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = proc.info["name"] or ""
            cmdline: list[str] = proc.info["cmdline"] or []
            if "ssh" not in name.lower() and not any("ssh" in c for c in cmdline[:2]):
                continue
            joined = " ".join(cmdline)
            if not all(m in joined for m in _TUNNEL_MARKERS):
                continue
            if target is not None and callback_port is not None and not _is_our_tunnel(cmdline, target, callback_port):
                continue
            log.info("killing orphaned tunnel pid=%d cmdline=%s", proc.pid, joined)
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass


def _ssh_tunnel_command(target: _Target, callback_port: int) -> list[str]:
    command = [
        shutil.which("ssh") or "ssh",
        "-N",
        "-q",
        "-F",
        "none",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        _TUNNEL_TAG,
    ]
    if target.known_hosts_file:
        command.extend(["-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={target.known_hosts_file}"])
        if target.host_key_alias:
            command.extend(["-o", f"HostKeyAlias={target.host_key_alias}"])
    else:
        command.extend(["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"])
    if target.identity_file:
        command.extend(["-o", "IdentitiesOnly=yes", "-i", target.identity_file])
    command.extend([
        "-p",
        str(target.port),
        "-L",
        f"127.0.0.1:{callback_port}:{target.callback_host}:{callback_port}",
        target.destination,
    ])
    return command


def _setup_port_forward(target: _Target, callback_port: int) -> None:
    """Bind ``127.0.0.1:{callback_port}`` on the host and forward it to the
    guest's ``localhost:{callback_port}`` via SSH local port forwarding.

    Serialised per ``(target, callback_port)`` pair.  Any orphaned SSH tunnel
    process for that pair is killed before a new one is started so that a daemon
    restart never leaves a stale tunnel blocking the port.
    """
    _sweep_done.wait(timeout=120)
    tunnel_key = (target.key, callback_port)
    with _tunnel_lock:
        existing = _active_tunnels.get(tunnel_key)
        if existing is not None and existing.poll() is None:
            log.info("reusing existing tunnel %s -> callback_port=%d", target.key, callback_port)
            return

        # Kill any orphaned SSH process holding this port from a previous daemon. Scanning every process is
        # slow on Windows, so only do it when something is actually holding the port.
        if not _port_is_free(callback_port):
            _kill_orphaned_tunnels(target, callback_port)

        log.info("establishing SSH tunnel %s -> callback_port=%d", target.key, callback_port)
        proc = subprocess.Popen(
            _ssh_tunnel_command(target, callback_port),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=_NO_WINDOW,
        )

        if not _wait_for_port_bound(proc, callback_port):
            stderr_output = proc.stderr.read().decode(errors="replace").strip() if proc.stderr else ""
            log.warning(
                "failed to bind callback_port=%d (%s)%s",
                callback_port,
                target.key,
                f": {stderr_output}" if stderr_output else "",
            )
            _kill_tunnel_process(proc)
            return

        log.info("tunnel established %s -> callback_port=%d", target.key, callback_port)
        _active_tunnels[tunnel_key] = proc

    def _cleanup() -> None:
        time.sleep(_TUNNEL_LIFETIME)
        with _tunnel_lock:
            _kill_tunnel_process(proc)
            _active_tunnels.pop(tunnel_key, None)
        log.info("tunnel expired %s -> callback_port=%d", target.key, callback_port)

    threading.Thread(target=_cleanup, daemon=True).start()


def _port_is_free(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))
    except OSError:
        return False
    return True


def _wait_for_port_bound(proc: subprocess.Popen, port: int) -> bool:
    """Return True once *our* ssh process has bound *port* on 127.0.0.1.

    Detection strategy: try to bind the port ourselves — if that raises
    EADDRINUSE we know *something* holds it.  We then confirm it is our SSH
    process and not a pre-existing listener by waiting up to 500 ms for SSH to
    exit.  With ``ExitOnForwardFailure=yes``, SSH exits within ~100-300 ms of
    starting if it could not bind the port (either pre-occupied or auth failure).
    If SSH is still alive after that window, it is the port owner.
    """
    deadline = time.monotonic() + _TUNNEL_BIND_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False  # ssh exited — auth failure or pre-occupied port
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
            # Still bindable — ssh not ready yet
            time.sleep(0.05)
        except OSError:
            # Port is taken by something.  SSH may have just started and not
            # yet had time to fail.  Poll for up to 500 ms: if SSH exits it
            # did not own the port; if it stays alive it bound the port itself.
            for _ in range(10):
                if proc.poll() is not None:
                    return False
                time.sleep(0.05)
            return proc.poll() is None
    return False


# ---------------------------------------------------------------------------
# Browser open
# ---------------------------------------------------------------------------


def _open_browser(url: str) -> None:
    import webbrowser

    log.info("opening browser: %s", url)
    webbrowser.open(url)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def serve(port: int, log_file: str | None = None, registry: str | None = None) -> None:
    global _registry_file  # noqa: PLW0603
    _registry_file = registry
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_file) if log_file else logging.StreamHandler(),
        ],
    )
    log.info("browser proxy starting on port %d", port)
    # Scanning every process is slow on Windows, so listen right away and sweep in the background
    _sweep_done.clear()

    def _sweep() -> None:
        try:
            _kill_orphaned_tunnels()
        finally:
            _sweep_done.set()

    threading.Thread(target=_sweep, daemon=True).start()
    HTTPServer(("0.0.0.0", port), _Handler).serve_forever()  # noqa: S104


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("port", type=int)
    parser.add_argument("--log-file", default=None)
    parser.add_argument("--registry", default=None)
    args = parser.parse_args()
    serve(args.port, log_file=args.log_file, registry=args.registry)
