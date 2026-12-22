"""
engine/telemetry_ipc.py
───────────────────────
Zero-disk cross-platform IPC channel between ComputeWorkerRunner (server) and
FastAPI Control Plane (client):
  - Windows: Native Win32 Named Pipe (``\\\\.\\pipe\\chanakya_telemetry_<hash>``)
  - Linux / macOS / Docker: Unix Domain Socket (``<data_root>/run/telemetry.sock``)

Uses length-prefixed JSON bytes (``send_bytes`` / ``recv_bytes``) over stdlib
``multiprocessing.connection`` with HMAC authkey — zero pickle deserialization,
bounded payloads, per-client receive timeouts, and resilient auth-error handling.
"""

from __future__ import annotations

import hashlib
import json
import logging
import multiprocessing
import os
import secrets
import sys
import threading
import time
from multiprocessing.connection import Client, Listener
from pathlib import Path
from typing import Any, Callable, Optional

from config.paths import app_data_path

try:
    import orjson as _orjson
except ImportError:
    _orjson = None  # type: ignore[assignment]

logger = logging.getLogger("engine.telemetry_ipc")

_ENV_PIPE_OVERRIDE = "CHANAKYA_TELEMETRY_IPC_PATH"
_ENV_IPC_SECRET = "CHANAKYA_IPC_SECRET"
_MAX_IPC_PAYLOAD_BYTES = 16 * 1024 * 1024  # 16 MiB cap
_SERVER_RECV_TIMEOUT_SEC = 1.0


def get_ipc_endpoint() -> tuple[str, str]:
    """Return ``(address, family)`` for the local Named Pipe (Windows) or UDS (POSIX)."""
    override = os.environ.get(_ENV_PIPE_OVERRIDE, "").strip()
    if override:
        fam = (
            "AF_PIPE"
            if override.startswith("\\\\.\\pipe\\") or sys.platform == "win32"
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


def _load_or_create_local_ipc_secret() -> str:
    """Persist a CSPRNG secret under ``<data_root>/run/telemetry_ipc.key`` (0600)."""
    run_dir = app_data_path("run")
    run_dir.mkdir(parents=True, exist_ok=True)
    key_path = run_dir / "telemetry_ipc.key"
    try:
        if key_path.exists():
            existing = key_path.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                return existing
        token = secrets.token_hex(32)
        fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
        try:
            os.chmod(key_path, 0o600)
        except OSError as exc_chmod:
            logger.debug("[telemetry_ipc] Key chmod note: %s", exc_chmod)
        return token
    except OSError as exc:
        logger.warning(
            "[telemetry_ipc] Local keyfile unavailable (%s); using process-ephemeral key", exc
        )
        return secrets.token_hex(32)


def get_ipc_authkey() -> bytes:
    """Derive a deterministic 32-byte HMAC authkey for local IPC peers."""
    secret = (
        os.environ.get(_ENV_IPC_SECRET)
        or os.environ.get("SIDECAR_TOKEN")
        or os.environ.get("SESSION_SECRET")
        or _load_or_create_local_ipc_secret()
    )
    return hashlib.sha256(f"chanakya-ipc-v1:{secret}".encode("utf-8")).digest()


def _encode_json_frame(payload: dict[str, Any]) -> bytes:
    if _orjson is not None:
        return _orjson.dumps(payload, default=str)
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str).encode(
        "utf-8"
    )


def _decode_json_frame(raw: bytes) -> Optional[dict[str, Any]]:
    if not raw or len(raw) > _MAX_IPC_PAYLOAD_BYTES:
        return None
    if _orjson is not None:
        obj = _orjson.loads(raw)
    else:
        obj = json.loads(raw.decode("utf-8"))
    return obj if isinstance(obj, dict) else None


class TelemetryIPCServer:
    """Lightweight background server serving in-memory JSON telemetry over Named Pipe / UDS."""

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

    def _handle_client(self, conn: Any) -> None:
        try:
            with conn:
                if not conn.poll(_SERVER_RECV_TIMEOUT_SEC):
                    logger.debug("[telemetry_ipc] Client request timed out")
                    return
                req = _decode_json_frame(conn.recv_bytes(_MAX_IPC_PAYLOAD_BYTES))
                if req is None:
                    conn.send_bytes(_encode_json_frame({"ok": False, "error": "invalid_request"}))
                elif req.get("op") == "ping":
                    conn.send_bytes(
                        _encode_json_frame({"ok": True, "ts": time.time(), "pid": os.getpid()})
                    )
                else:
                    snap = self._snapshot_provider()
                    conn.send_bytes(_encode_json_frame({"ok": True, "snapshot": snap}))
        except (
            multiprocessing.AuthenticationError,
            OSError,
            EOFError,
            ValueError,
            json.JSONDecodeError,
        ) as exc_cli:
            logger.debug("[telemetry_ipc] Client exchange note: %s", exc_cli)

    def _serve_loop(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="TelemetryIPC-Req") as pool:
            while not self._stop_event.is_set() and self._listener is not None:
                try:
                    conn = self._listener.accept()
                except (multiprocessing.AuthenticationError, OSError, EOFError) as exc_acc:
                    if self._stop_event.is_set():
                        break
                    logger.warning("[telemetry_ipc] Rejected/failed IPC accept: %s", exc_acc)
                    time.sleep(0.05)
                    continue
                pool.submit(self._handle_client, conn)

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
    """Fetch latest JSON telemetry snapshot over Named Pipe / UDS without touching disk."""
    default_addr, default_fam = get_ipc_endpoint()
    addr = address or default_addr
    fam = family or default_fam
    if fam == "AF_UNIX" and not Path(addr).exists():
        return None
    try:
        conn = Client(addr, family=fam, authkey=get_ipc_authkey())
        try:
            conn.send_bytes(_encode_json_frame({"op": "snapshot"}))
            if conn.poll(timeout_sec):
                resp = _decode_json_frame(conn.recv_bytes(_MAX_IPC_PAYLOAD_BYTES))
                if (
                    isinstance(resp, dict)
                    and resp.get("ok")
                    and isinstance(resp.get("snapshot"), dict)
                ):
                    return resp["snapshot"]
        finally:
            conn.close()
    except (
        multiprocessing.AuthenticationError,
        OSError,
        EOFError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        logger.debug("[telemetry_ipc] IPC fetch unavailable (%s): %s", addr, exc)
    return None


_IPC_CACHE_LOCK = threading.Lock()
_IPC_CACHE_MAX_KEYS = 16
# key=(addr, fam) -> (expires_at_mono, snapshot_or_none)
_IPC_CACHE: dict[tuple[str, str], tuple[float, Optional[dict[str, Any]]]] = {}


def reset_ipc_cache() -> int:
    """Clear cached IPC telemetry snapshots (test isolation & explicit invalidation)."""
    with _IPC_CACHE_LOCK:
        cleared = len(_IPC_CACHE)
        _IPC_CACHE.clear()
        return cleared


def reset_all() -> int:
    """Uniform test-isolation reset hook."""
    return reset_ipc_cache()


_IPC_INFLIGHT: dict[tuple[str, str], threading.Event] = {}


def fetch_telemetry_via_ipc_cached(
    *,
    timeout_sec: float = 0.15,
    ttl_sec: float = 0.5,
    neg_ttl_sec: float = 0.5,
    address: Optional[str] = None,
    family: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Single-flight TTL-cached wrapper around fetch_telemetry_via_ipc().

    Releases _IPC_CACHE_LOCK before Named Pipe I/O so concurrent callers coalesce
    without stalling cache hits for other keys or blocking on serial lock acquisition.
    """
    default_addr, default_fam = get_ipc_endpoint()
    addr = address or default_addr
    fam = family or default_fam
    key = (addr, fam)
    now_m = time.monotonic()

    is_leader = False
    wait_ev: Optional[threading.Event] = None
    with _IPC_CACHE_LOCK:
        cached = _IPC_CACHE.get(key)
        if cached is not None and now_m < cached[0]:
            return cached[1]
        wait_ev = _IPC_INFLIGHT.get(key)
        if wait_ev is None:
            wait_ev = threading.Event()
            _IPC_INFLIGHT[key] = wait_ev
            is_leader = True

    if not is_leader and wait_ev is not None:
        wait_ev.wait(timeout=max(0.2, float(timeout_sec) + 0.1))
        with _IPC_CACHE_LOCK:
            cached = _IPC_CACHE.get(key)
            if cached is not None:
                return cached[1]
        return None

    snap: Optional[dict[str, Any]] = None
    try:
        snap = fetch_telemetry_via_ipc(timeout_sec=timeout_sec, address=addr, family=fam)
        ttl = max(0.05, float(ttl_sec if snap is not None else neg_ttl_sec))
        with _IPC_CACHE_LOCK:
            if len(_IPC_CACHE) >= _IPC_CACHE_MAX_KEYS and key not in _IPC_CACHE:
                _IPC_CACHE.pop(next(iter(_IPC_CACHE)), None)
            _IPC_CACHE[key] = (time.monotonic() + ttl, snap)
        return snap
    finally:
        with _IPC_CACHE_LOCK:
            ev = _IPC_INFLIGHT.pop(key, None)
            if ev is not None:
                ev.set()
