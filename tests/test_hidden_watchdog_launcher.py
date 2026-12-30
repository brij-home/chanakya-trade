"""Tests for zero-console hidden launcher and Windows subprocess hiding hygiene."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

from scripts import run_hidden

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_build_hidden_popen_kwargs_windows_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """On win32, build_hidden_popen_kwargs sets CREATE_NO_WINDOW and SW_HIDE STARTUPINFO."""
    fake_si = MagicMock()
    fake_si.dwFlags = 0
    fake_si.wShowWindow = 99
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001, raising=False)
    monkeypatch.setattr(subprocess, "SW_HIDE", 0, raising=False)
    monkeypatch.setattr(subprocess, "STARTUPINFO", lambda: fake_si, raising=False)

    kwargs = run_hidden.build_hidden_popen_kwargs(platform_name="win32")

    assert kwargs["creationflags"] == 0x08000000
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.PIPE
    assert kwargs["close_fds"] is True
    assert kwargs["startupinfo"] is fake_si
    assert fake_si.dwFlags & 0x00000001
    assert fake_si.wShowWindow == 0


def test_build_hidden_popen_kwargs_posix() -> None:
    """On non-Windows platforms, Windows-only creationflags/startupinfo are omitted."""
    kwargs = run_hidden.build_hidden_popen_kwargs(platform_name="linux")
    assert "creationflags" not in kwargs
    assert "startupinfo" not in kwargs
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_run_hidden_success_writes_no_log(tmp_path: Path) -> None:
    """Healthy exit-0 invocations must not create or write the failure log."""
    log_path = tmp_path / "nested" / "watchdog.log"
    rc = run_hidden.run_hidden(
        [sys.executable, "-c", "print('ok')"],
        log_path=log_path,
        timeout=15.0,
    )
    assert rc == 0
    assert not log_path.exists()


def test_run_hidden_nonzero_logs_diagnostics(tmp_path: Path) -> None:
    """Non-zero exit codes propagate cleanly and append stderr tail to log."""
    log_path = tmp_path / "nested" / "watchdog.log"
    rc = run_hidden.run_hidden(
        [sys.executable, "-c", "import sys; sys.stderr.write('boom-err'); raise SystemExit(7)"],
        log_path=log_path,
        timeout=15.0,
    )
    assert rc == 7
    content = log_path.read_text(encoding="utf-8")
    assert "EXIT 7" in content
    assert "boom-err" in content


def test_run_hidden_timeout_returns_124_and_logs(tmp_path: Path) -> None:
    """Timeouts return exit 124 and log diagnostic details."""
    log_path = tmp_path / "watchdog.log"
    rc = run_hidden.run_hidden(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        log_path=log_path,
        timeout=0.3,
    )
    assert rc == 124
    assert "TIMEOUT" in log_path.read_text(encoding="utf-8")


def test_run_hidden_missing_command_returns_2(tmp_path: Path) -> None:
    log_path = tmp_path / "watchdog.log"
    rc = run_hidden.run_hidden([], log_path=log_path)
    assert rc == 2
    assert "missing command" in log_path.read_text(encoding="utf-8")


def test_run_hidden_parse_args_strips_separator() -> None:
    ns = run_hidden.parse_args(
        ["--log", "a.log", "--timeout", "30", "--", "powershell.exe", "-File", "w.ps1"]
    )
    assert ns.log == Path("a.log")
    assert ns.timeout == 30.0
    assert ns.command == ["powershell.exe", "-File", "w.ps1"]


def test_code_provenance_uses_create_no_window_on_win32(tmp_path: Path) -> None:
    """CodeProvenanceSentinel git calls pass CREATE_NO_WINDOW on Windows."""
    from engine.code_provenance import CodeProvenanceSentinel

    fake_res = MagicMock(returncode=0, stdout="abc1234\n")
    with (
        patch("engine.code_provenance.sys.platform", "win32"),
        patch("engine.code_provenance.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True),
        patch("engine.code_provenance.subprocess.run", return_value=fake_res) as mock_run,
    ):
        sentinel = CodeProvenanceSentinel(root_dir=tmp_path)
        assert sentinel._git_commit == "abc1234"
        assert mock_run.call_count == 3
        for call in mock_run.call_args_list:
            assert call.kwargs.get("creationflags") == 0x08000000


def test_watchdog_and_installer_scripts_harden_window_suppression() -> None:
    """Static guard ensuring watchdog never regresses to slow/visible invocations."""
    watchdog_text = (REPO_ROOT / "scripts" / "watchdog.ps1").read_text(encoding="utf-8")
    watchdog_code = "\n".join(
        line for line in watchdog_text.splitlines() if not line.lstrip().startswith("#")
    )
    assert "Test-NetConnection" not in watchdog_code
    assert "& powershell" not in watchdog_code
    assert "CreateNoWindow = $true" in watchdog_code
    assert "TcpClient" in watchdog_code

    installer_text = (REPO_ROOT / "scripts" / "register_watchdog.ps1").read_text(encoding="utf-8")
    assert "pythonw.exe" in installer_text
    assert "run_hidden.py" in installer_text
    assert "-Hidden" in installer_text
    assert "Monday,Tuesday,Wednesday,Thursday,Friday" in installer_text

    for js_rel in ("macos-app/src/main/index.js", "macos-app/src/main/pythonBootstrap.js"):
        js_text = (REPO_ROOT / js_rel).read_text(encoding="utf-8")
        assert "windowsHide: true" in js_text
