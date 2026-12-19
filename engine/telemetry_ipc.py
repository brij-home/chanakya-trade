"""
engine/telemetry_ipc.py
───────────────────────
Zero-disk cross-platform IPC channel between ComputeWorkerRunner (server) and
FastAPI Control Plane (client):
  - Windows: Native Win32 Named Pipe (``\\\\.\\pipe\\chanakya_telemetry_<hash>``)
  - Linux / macOS / Docker: Unix Domain Socket (``<data_root>/run/telemetry.sock``)

Replaces the 2-second full 50-depth JSON fsync loop (1,800 disk writes/hr) for
live ephemeral telemetry while keeping durable events/commands in SQLite WAL.
Uses Python stdlib ``multiprocessing.connection`` with HMAC authkey (zero new deps).
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import time
from multiprocessing.connection import Client, Listener
from pathlib import Path
from typing import Any, Callable, Optional

from config.paths import app_data_path

logger = logging.getLogger("engine.telemetry_ipc")

_ENV_PIPE_OVERRIDE = "CHANAKYA_TELEMETRY_IPC_PATH"
_ENV_IPC_SECRET = "CHANAKYA_IPC_SECRET"


def get_ipc_endpoint() -> tuple[str, str]:
    """Return ``(address, family)`` for the local Named Pipe (Windows) or UDS (POSIX)."""
    override = os.environ.get(_ENV_PIPE_OVERRIDE, "").strip()
    if override:
        fam = (
            "AF_PIPE"
            if override.startswith(r"\\.\pipe\\") or sys.platform == "win32"
            else "AF_UNIX"
        )
        return override, fam

    data_root_tag = hashlib.sha256(str(app_data_path(".").resolve()).encode("utf-8")).hexdigest()[
        :10
    ]
    if sys.platform == "win32":
        return rf"\\.\pipe\chanakya_telemetry_{data_root_tag}", "AF_PIPE"
    sock_dir = app_data_path("run")
    sock_dir.mkdir(parents=True, exist_ok=True)
    return str(sock_dir / f"telemetry_{data_root_tag}.sock"), "AF_UNIX"


def get_ipc_authkey() -> bytes:
    """Derive a deterministic 32-byte HMAC authkey for local IPC peers."""
    secret = (
        os.environ.get(_ENV_IPC_SECRET)
        or os.environ.get("SIDECAR_TOKEN")
        or os.environ.get("SESSION_SECRET")
        or str(app_data_path(".").resolve())
    )
    return hashlib.sha256(f"chanakya-ipc-v1:{secret}".encode("utf-8")).digest()


class TelemetryIPCServer:
    """Lightweight background server serving in-memory telemetry snapshots over Named Pipe / UDS."""

    def __init__(
        self,
        snapshot_provider: Callable[[], dict[str, Any]],
        *,
        address: Optional[str] = None,
        family: Optional[str] = None,
    ) -> None:
        self._snapshot_provider = snapshot_provider
        default_addr, default_fam = get_ipc_endpoint()
        self.address = address or default_addr
        self.family = family or default_fam
        self._authkey = get_ipc_authkey()
        self._listener: Optional[Listener] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        if self.family == "AF_UNIX":
            sock_p = Path(self.address)
            sock_p.parent.mkdir(parents=True, exist_ok=True)
            if sock_p.exists():
                try:
                    sock_p.unlink()
                except OSError as exc:
                    logger.debug("[telemetry_ipc] Stale socket cleanup note: %s", exc)
        try:
            self._listener = Listener(self.address, family=self.family, authkey=self._authkey)
        except OSError as exc:
            logger.warning(
                "[telemetry_ipc] Failed binding %s (%s): %s", self.address, self.family, exc
            )
            return False
        if self.family == "AF_UNIX":
            try:
                os.chmod(self.address, 0o600)
            except OSError as exc_chmod:
                logger.debug("[telemetry_ipc] Socket chmod note: %s", exc_chmod)
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._serve_loop,
            daemon=True,
            name="TelemetryIPC-Server",
        )
        self._thread.start()
        logger.info("[telemetry_ipc] Listening on %s (%s)", self.address, self.family)
        return True

    def _serve_loop(self) -> None:
        while not self._stop_event.is_set() and self._listener is not None:
            try:
                conn = self._listener.accept()
            except (OSError, EOFError):
                if self._stop_event.is_set():
                    break
                time.sleep(0.05)
                continue
            try:
                with conn:
                    req = conn.recv()
                    if isinstance(req, dict) and req.get("op") == "ping":
                        conn.send({"ok": True, "ts": time.time(), "pid": os.getpid()})
                    else:
                        snap = self._snapshot_provider()
                        conn.send({"ok": True, "snapshot": snap})
            except Exception as exc_cli:
                logger.debug("[telemetry_ipc] Client exchange note: %s", exc_cli)

    def stop(self) -> None:
        self._stop_event.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError as exc_close:
                logger.debug("[telemetry_ipc] Listener close note: %s", exc_close)
            self._listener = None
        if self.family == "AF_UNIX":
            try:
                Path(self.address).unlink(missing_ok=True)
            except OSError as exc_unlink:
                logger.debug("[telemetry_ipc] Socket unlink note: %s", exc_unlink)


def fetch_telemetry_via_ipc(
    *,
    timeout_sec: float = 0.25,
    address: Optional[str] = None,
    family: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Fetch latest telemetry snapshot over Named Pipe / UDS without touching disk."""
    default_addr, default_fam = get_ipc_endpoint()
    addr = address or default_addr
    fam = family or default_fam
    if fam == "AF_UNIX" and not Path(addr).exists():
        return None
    try:
        conn = Client(addr, family=fam, authkey=get_ipc_authkey())
        try:
            conn.send({"op": "snapshot"})
            if conn.poll(timeout_sec):
                resp = conn.recv()
                if (
                    isinstance(resp, dict)
                    and resp.get("ok")
                    and isinstance(resp.get("snapshot"), dict)
                ):
                    return resp["snapshot"]
        finally:
            conn.close()
    except (OSError, EOFError, ValueError) as exc:
        logger.debug("[telemetry_ipc] IPC fetch unavailable (%s): %s", addr, exc)
    return None
