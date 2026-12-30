#!/usr/bin/env python3
"""
scripts/run_hidden.py
─────────────────────
Zero-console Windows GUI-safe launcher for scheduled tasks and background scripts.

Intended to be invoked with `pythonw.exe` (PE subsystem WINDOWS_GUI) so Windows
Task Scheduler never allocates a visible console host window (0 ms flash), while
still launching console child processes (e.g. powershell.exe) with CREATE_NO_WINDOW
and STARTF_USESHOWWINDOW/SW_HIDE, propagating the child exit code, and logging
diagnostics only on failure/timeout (zero disk churn on healthy exit 0 ticks).

Usage:
    pythonw.exe scripts/run_hidden.py [--log PATH] [--timeout SECONDS] -- <cmd> [args...]
"""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import subprocess
import sys
from typing import Optional, Sequence

MAX_LOG_OUTPUT_CHARS = 2000


def build_hidden_popen_kwargs(platform_name: Optional[str] = None) -> dict[str, object]:
    """Return subprocess kwargs that suppress console windows on Windows."""
    plat = platform_name if platform_name is not None else sys.platform
    kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "close_fds": True,
    }
    if plat == "win32":
        create_no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        startupinfo = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
        startupinfo.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
        startupinfo.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["creationflags"] = create_no_window
        kwargs["startupinfo"] = startupinfo
    return kwargs


def _append_log(log_path: Optional[Path], message: str) -> None:
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"[{ts}] [run_hidden] {message}\n")
    except OSError:
        # pythonw.exe has no console stderr; avoid crashing after child completed.
        pass


def _tail_text(data: bytes | str | None, limit: int = MAX_LOG_OUTPUT_CHARS) -> str:
    if not data:
        return ""
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
    text = text.strip()
    if len(text) > limit:
        return "..." + text[-limit:]
    return text


def run_hidden(
    cmd: Sequence[str],
    *,
    log_path: Optional[Path] = None,
    timeout: Optional[float] = 240.0,
    cwd: Optional[Path] = None,
) -> int:
    """Execute cmd completely hidden on Windows and return its exit code."""
    if not cmd:
        _append_log(log_path, "ERROR missing command after '--'")
        return 2

    kwargs = build_hidden_popen_kwargs()
    if cwd is not None:
        kwargs["cwd"] = str(cwd)

    try:
        res = subprocess.run(
            list(cmd),
            timeout=timeout,
            check=False,
            **kwargs,  # type: ignore[arg-type]
        )
    except subprocess.TimeoutExpired as exc:
        out_tail = _tail_text(exc.stdout)
        err_tail = _tail_text(exc.stderr)
        _append_log(
            log_path,
            f"TIMEOUT after {timeout}s cmd={list(cmd)} stdout={out_tail!r} stderr={err_tail!r}",
        )
        return 124
    except OSError as exc:
        _append_log(log_path, f"ERROR launch failed cmd={list(cmd)}: {exc}")
        return 1

    if res.returncode != 0:
        out_tail = _tail_text(res.stdout)
        err_tail = _tail_text(res.stderr)
        _append_log(
            log_path,
            f"EXIT {res.returncode} cmd={list(cmd)} stdout={out_tail!r} stderr={err_tail!r}",
        )
    return int(res.returncode)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run a command with zero console window popup on Windows."
    )
    parser.add_argument("--log", type=Path, default=None, help="Optional failure log path.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=240.0,
        help="Execution timeout in seconds (0 disables timeout).",
    )
    parser.add_argument("--cwd", type=Path, default=None, help="Working directory for child.")
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Command and arguments to run (preceded by '--').",
    )
    ns = parser.parse_args(argv)
    if ns.command and ns.command[0] == "--":
        ns.command = ns.command[1:]
    return ns


def main(argv: Optional[Sequence[str]] = None) -> int:
    ns = parse_args(argv)
    timeout = None if ns.timeout is not None and ns.timeout <= 0 else ns.timeout
    return run_hidden(ns.command, log_path=ns.log, timeout=timeout, cwd=ns.cwd)


if __name__ == "__main__":
    raise SystemExit(main())
