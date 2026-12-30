# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
"""Checks of the scripts and helper program that run inside Hyper-V guests.

None of this can run inside a real guest in CI, so the pieces are exercised where they can be:
the PowerShell is parsed (wherever PowerShell exists) and the C# helper is compiled and run against the real
proxy request handler on loopback (on Windows, where the .NET Framework compiler ships).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import HTTPServer
from pathlib import Path

import pytest

from dda.env.dev import browser_proxy
from dda.env.dev.types.hyper_v import (
    bootstrap_script,
    helper_refresh_script,
    helper_source,
    network_script,
)

POWERSHELL = shutil.which("pwsh") or shutil.which("powershell.exe")
needs_powershell = pytest.mark.skipif(POWERSHELL is None, reason="PowerShell is not installed")

_PARSE = r"""
$text = [Console]::In.ReadToEnd()
$errors = $null
$null = [System.Management.Automation.Language.Parser]::ParseInput($text, [ref]$null, [ref]$errors)
@($errors | ForEach-Object { "$($_.Extent.StartLineNumber): $($_.Message)" }) | ConvertTo-Json -Compress
"""


def _syntax_errors(script: str) -> list[str]:
    # The parser script is passed as a command and the script to check on stdin
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", _PARSE],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=True,
    )
    output = result.stdout.strip()
    if not output or output == "null":
        return []
    parsed = json.loads(output)
    return [parsed] if isinstance(parsed, str) else parsed


@needs_powershell
class TestPowerShellSyntax:
    def test_the_checker_finds_mistakes(self):
        assert _syntax_errors("function f { if ($x { } ")

    def test_bootstrap_script_with_everything_inlined(self):
        assert _syntax_errors(bootstrap_script()) == []

    def test_network_script(self):
        assert _syntax_errors(network_script({"address": "10.0.0.2", "prefix": 24, "it's": "quoted"})) == []

    def test_helper_refresh_script(self):
        script = helper_refresh_script({
            "source": helper_source(),
            "proxy_urls": ["http://h:1/open?token=t"],
            "hosts": [],
        })
        assert _syntax_errors(script) == []

    @pytest.mark.parametrize("name", ["windows_guest_helper.ps1", "windows_guest_network.ps1"])
    def test_each_inlined_function_alone(self, name):
        import importlib.resources

        text = importlib.resources.files("dda.env.dev.scripts").joinpath(name).read_text(encoding="utf-8")
        assert _syntax_errors(text) == []


# ---------------------------------------------------------------------------
# The helper program against the real request handler
# ---------------------------------------------------------------------------

CSC = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
windows_only = pytest.mark.skipif(
    sys.platform != "win32" or not CSC.is_file(), reason="needs the .NET Framework compiler"
)


@pytest.fixture(scope="module")
def helper_exe(tmp_path_factory):
    directory = tmp_path_factory.mktemp("helper")
    source = directory / "helper.cs"
    source.write_text(helper_source(), encoding="utf-8")
    exe = directory / "dda-open-url.exe"
    subprocess.run(
        [str(CSC), "/nologo", "/target:exe", f"/out:{exe}", str(source)],
        check=True,
        capture_output=True,
        timeout=120,
    )
    return exe


@pytest.fixture
def proxy(mocker, tmp_path):
    """The real handler, serving on an ephemeral loopback port, with the browser and tunnels replaced."""
    registry = tmp_path / "registrations.json"
    registry.write_text(json.dumps({"good": {"host": "h", "port": 22, "user": "u"}}), encoding="utf-8")
    mocker.patch.object(browser_proxy, "_registry_file", str(registry))
    opened: list[str] = []
    mocker.patch.object(browser_proxy, "_open_browser", opened.append)
    mocker.patch.object(browser_proxy, "_setup_port_forward")
    server = HTTPServer(("127.0.0.1", 0), browser_proxy._Handler)  # noqa: SLF001
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/open", opened
    finally:
        server.shutdown()
        server.server_close()


def _run_helper(exe: Path, conf: list[str], url: str, *, timeout: int = 60) -> subprocess.CompletedProcess:
    (exe.parent / "helper.conf").write_text("\r\n".join(conf) + "\r\n", encoding="utf-8")
    return subprocess.run([str(exe), url], capture_output=True, timeout=timeout, check=False)


@windows_only
class TestHelperProgram:
    def test_forwards_a_link_with_its_token(self, helper_exe, proxy):
        endpoint, opened = proxy
        result = _run_helper(helper_exe, [f"proxy={endpoint}?token=good"], "https://example.com/a?b=1&c=2")
        assert result.returncode == 0
        assert opened == ["https://example.com/a?b=1&c=2"]

    def test_an_unknown_token_is_refused(self, helper_exe, proxy):
        endpoint, opened = proxy
        result = _run_helper(helper_exe, [f"proxy={endpoint}?token=bad"], "https://example.com")
        assert result.returncode == 1
        assert opened == []

    def test_a_dead_first_address_fails_over_to_the_next(self, helper_exe, proxy):
        endpoint, opened = proxy
        conf = ["proxy=http://127.0.0.1:9/open?token=good", f"proxy={endpoint}?token=good"]
        assert _run_helper(helper_exe, conf, "https://example.com/x").returncode == 0
        assert opened == ["https://example.com/x"]

    def test_a_link_that_was_sent_is_never_sent_again_to_another_address(self, helper_exe, proxy):
        """The host opens a link before answering, which can take longer than it takes to fail over."""
        import time
        from http.server import BaseHTTPRequestHandler

        endpoint, opened = proxy
        slow_hits: list[str] = []

        class Slow(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                slow_hits.append(self.path)
                time.sleep(4)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        slow = HTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=slow.serve_forever, daemon=True).start()
        try:
            conf = [f"proxy=http://127.0.0.1:{slow.server_address[1]}/open?token=good", f"proxy={endpoint}?token=good"]
            assert _run_helper(helper_exe, conf, "https://example.com/slow").returncode == 0
        finally:
            slow.shutdown()
            slow.server_close()

        assert len(slow_hits) == 1
        assert opened == []

    def test_no_address_is_an_error(self, helper_exe):
        assert _run_helper(helper_exe, ["fallback="], "https://example.com").returncode == 1

    def test_only_allowed_hosts_are_forwarded(self, helper_exe, proxy, tmp_path):
        endpoint, opened = proxy
        marker = tmp_path / "local.txt"
        fallback = tmp_path / "browser.cmd"
        fallback.write_text(f'@echo %~1>"{marker}"\r\n', encoding="utf-8")
        conf = [f"proxy={endpoint}?token=good", f"fallback={fallback}", "host=*.example.com", "host=login.test"]

        assert _run_helper(helper_exe, conf, "https://a.example.com/p").returncode == 0
        assert _run_helper(helper_exe, conf, "https://login.test/").returncode == 0
        assert opened == ["https://a.example.com/p", "https://login.test/"]
        assert not marker.exists()

        assert _run_helper(helper_exe, conf, "https://other.test/p").returncode == 0
        for _ in range(100):
            if marker.exists() and marker.read_text().strip():
                break
            threading.Event().wait(0.1)
        assert marker.read_text().strip() == "https://other.test/p"
        assert len(opened) == 2

    def test_a_link_with_quotes_cannot_add_arguments_to_the_fallback(self, helper_exe, tmp_path):
        marker = tmp_path / "args.txt"
        fallback = tmp_path / "browser.cmd"
        fallback.write_text(f'@echo %*>"{marker}"\r\n', encoding="utf-8")
        conf = [f"fallback={fallback}", "host=never.test"]

        _run_helper(helper_exe, conf, 'https://x.test/" --evil "y')
        for _ in range(100):
            if marker.exists() and marker.read_text().strip():
                break
            threading.Event().wait(0.1)
        text = marker.read_text()
        assert text.count('"') == 2
        assert "--evil" in text  # only as part of the one quoted argument
