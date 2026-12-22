"""Shared cross-process auth backoff, Retry-After parsing, and jitter helpers.

Used by active broker adapters (Fyers Prime & Flattrade Pi Connect v2) so login
throttles (HTTP 429 / WAF / INVALID_SESSION) survive restarts and are shared
across control-plane and compute-worker processes without hammering auth endpoints.
"""

from __future__ import annotations

import email.utils
import json
import logging
import os
import random
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from config.paths import app_data_path

logger = logging.getLogger("brokers.auth_backoff")


def parse_retry_after_sec(
    headers_or_resp: Any,
    *,
    min_sec: float = 1.0,
    max_sec: float = 1200.0,
) -> Optional[float]:
    """Parse HTTP ``Retry-After`` header (numeric seconds or HTTP-date).

    Returns ``None`` when absent or unparseable.
    """
    headers: Optional[Mapping[str, Any]] = None
    if headers_or_resp is None:
        return None
    if isinstance(headers_or_resp, Mapping) or hasattr(headers_or_resp, "get"):
        headers = getattr(headers_or_resp, "headers", None) or headers_or_resp
    if not headers or not hasattr(headers, "get"):
        return None

    raw = headers.get("Retry-After")
    if raw is None:
        raw = headers.get("retry-after")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None

    parsed: Optional[float] = None
    try:
        parsed = float(text)
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(text)
            if dt is not None:
                parsed = dt.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            parsed = None

    if parsed is None or parsed != parsed:  # NaN guard
        return None
    return max(float(min_sec), min(float(parsed), float(max_sec)))


def compute_jittered_backoff(
    base_sec: float,
    failure_count: int,
    *,
    max_sec: float = 1200.0,
    max_exp: int = 3,
    jitter_frac: float = 0.15,
) -> float:
    """Compute capped exponential backoff with positive jitter (0..jitter_frac)."""
    exp = min(max(0, int(failure_count) - 1), max(0, int(max_exp)))
    raw = min(float(base_sec) * (2**exp), float(max_sec))
    if jitter_frac <= 0:
        return raw
    jitter = raw * random.uniform(0.0, float(jitter_frac))
    return min(raw + jitter, float(max_sec))


class AuthBackoffStore:
    """Thread-safe + cross-process persisted broker auth cooldown store."""

    def __init__(self, broker_key: str, *, state_path: Optional[Path] = None) -> None:
        self.broker_key = str(broker_key).strip().lower()
        self._explicit_path = state_path is not None
        self._state_path = state_path
        self._lock = threading.Lock()
        self._backoff_until: float = 0.0
        self._failure_count: int = 0
        self._last_error: str = ""
        self._last_status_code: Optional[int] = None
        self._last_attempt_ts: float = 0.0
        self._last_seen_mtime_ns: int = 0
        self._last_check_mono: float = 0.0

    def _path(self) -> Path:
        return (
            self._state_path
            if self._state_path is not None
            else app_data_path(f"{self.broker_key}_auth_state.json")
        )

    def _should_persist(self) -> bool:
        return self._explicit_path or ("PYTEST_CURRENT_TEST" not in os.environ)

    def _refresh_from_disk_locked(self, *, force: bool = False) -> None:
        if not self._should_persist():
            return
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_check_mono) < 1.0:
            return
        self._last_check_mono = now_mono
        p = self._path()
        try:
            st = p.stat()
        except OSError:
            return
        if not force and st.st_mtime_ns == self._last_seen_mtime_ns:
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("[AuthBackoff:%s] Ignored unreadable state file: %s", self.broker_key, exc)
            return
        if not isinstance(data, dict):
            return
        disk_until = float(data.get("backoff_until_epoch") or 0.0)
        disk_failures = int(data.get("failure_count") or 0)
        disk_err = str(data.get("last_error") or "")
        disk_code = data.get("last_status_code")
        disk_attempt = float(data.get("last_attempt_epoch") or 0.0)
        self._last_seen_mtime_ns = st.st_mtime_ns
        if disk_until == 0.0 and disk_failures == 0:
            # Sibling process explicitly cleared backoff after successful login
            self._backoff_until = 0.0
            self._failure_count = 0
            self._last_error = ""
            self._last_status_code = None
            self._last_attempt_ts = disk_attempt or self._last_attempt_ts
        elif disk_until >= self._backoff_until:
            self._backoff_until = disk_until
            self._failure_count = max(self._failure_count, disk_failures)
            self._last_error = disk_err or self._last_error
            self._last_status_code = (
                int(disk_code) if isinstance(disk_code, int) else self._last_status_code
            )
            self._last_attempt_ts = max(self._last_attempt_ts, disk_attempt)

    def _write_disk_locked(self) -> None:
        if not self._should_persist():
            return
        p = self._path()
        payload = {
            "broker": self.broker_key,
            "backoff_until_epoch": round(self._backoff_until, 3),
            "failure_count": int(self._failure_count),
            "last_error": str(self._last_error)[:400],
            "last_status_code": self._last_status_code,
            "last_attempt_epoch": round(self._last_attempt_ts, 3),
            "updated_at_epoch": round(time.time(), 3),
        }
        tmp_path: Optional[Path] = None
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self.broker_key}_auth_", suffix=".tmp", dir=str(p.parent)
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(str(tmp_path), str(p))
            try:
                self._last_seen_mtime_ns = p.stat().st_mtime_ns
            except OSError as exc_stat:
                logger.debug(
                    "[AuthBackoff:%s] State stat refresh note: %s", self.broker_key, exc_stat
                )
        except OSError as exc:
            logger.debug("[AuthBackoff:%s] Failed writing state file: %s", self.broker_key, exc)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError as exc_unlink:
                    logger.debug(
                        "[AuthBackoff:%s] Temp file cleanup note: %s", self.broker_key, exc_unlink
                    )

    def remaining(self, *, force_disk: bool = False) -> float:
        with self._lock:
            self._refresh_from_disk_locked(force=force_disk)
            return max(0.0, self._backoff_until - time.time())

    def mark_attempt(self) -> None:
        with self._lock:
            self._last_attempt_ts = time.time()

    def record_failure(
        self,
        error: str,
        *,
        cooldown_sec: float,
        status_code: Optional[int] = None,
    ) -> float:
        with self._lock:
            self._refresh_from_disk_locked(force=True)
            self._failure_count += 1
            self._last_error = str(error or "")[:400]
            self._last_status_code = status_code
            now = time.time()
            self._last_attempt_ts = self._last_attempt_ts or now
            target = now + max(1.0, float(cooldown_sec))
            if target > self._backoff_until:
                self._backoff_until = target
            self._write_disk_locked()
            return max(0.0, self._backoff_until - now)

    def reset(self) -> None:
        with self._lock:
            self._backoff_until = 0.0
            self._failure_count = 0
            self._last_error = ""
            self._last_status_code = None
            self._write_disk_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_from_disk_locked(force=False)
            rem = max(0.0, self._backoff_until - time.time())
            return {
                "active": rem > 0.0,
                "remaining_sec": round(rem, 1),
                "failure_count": int(self._failure_count),
                "last_status_code": self._last_status_code,
                "last_error": self._last_error if rem > 0.0 or self._failure_count > 0 else "",
            }

    def clear_memory_only(self) -> None:
        """Test helper resetting in-memory cache without touching unrelated files."""
        with self._lock:
            self._backoff_until = 0.0
            self._failure_count = 0
            self._last_error = ""
            self._last_status_code = None
            self._last_attempt_ts = 0.0
            self._last_seen_mtime_ns = 0
            self._last_check_mono = 0.0
