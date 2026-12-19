"""
engine/storage/atomic_json.py
─────────────────────────────
Canonical crash-safe atomic JSON & rotating JSONL persistence primitives.

Replaces scattered raw `write_text(json.dumps(...))` and unsafe fallback
overwrites across the codebase with a single durable pattern:
  1. Write payload to a PID + timestamp tagged sibling temp file.
  2. Flush buffers and `os.fsync()` before renaming.
  3. Atomically rename into place via `os.replace()` with Windows
     antivirus/indexer `PermissionError` backoff. Never falls back to
     direct non-atomic truncation of the target file.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional, Union

logger = logging.getLogger("engine.storage.atomic_json")

PathLike = Union[str, Path]

_TEMP_SEQ = itertools.count()
_JSONL_LOCKS_GUARD = threading.Lock()
_JSONL_LOCKS: dict[Path, threading.Lock] = {}


def _get_jsonl_lock(path: Path) -> threading.Lock:
    resolved = path.resolve()
    with _JSONL_LOCKS_GUARD:
        lock = _JSONL_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _JSONL_LOCKS[resolved] = lock
        return lock


def _replace_with_windows_retry(
    src: Path,
    dst: Path,
    *,
    retries: int = 5,
    retry_delay_s: float = 0.03,
) -> None:
    for attempt in range(max(1, retries)):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(retry_delay_s * (attempt + 1))


def atomic_write_text(
    target: PathLike,
    content: str,
    *,
    encoding: str = "utf-8",
    fsync: bool = True,
    retries: int = 5,
    retry_delay_s: float = 0.03,
) -> Path:
    """Atomically write UTF-8 text via sibling temp file, fsync, and os.replace()."""
    target_path = Path(target)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target_path.with_name(
        f"{target_path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{next(_TEMP_SEQ)}_{time.time_ns()}"
    )

    try:
        with open(temp_path, "w", encoding=encoding) as fh:
            fh.write(content)
            fh.flush()
            if fsync:
                try:
                    os.fsync(fh.fileno())
                except OSError as exc_fsync:
                    # Virtual/in-memory or restricted filesystems may reject fsync.
                    logger.debug("[atomic_json] fsync skipped for %s: %s", temp_path, exc_fsync)

        _replace_with_windows_retry(
            temp_path, target_path, retries=retries, retry_delay_s=retry_delay_s
        )
        return target_path
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink(missing_ok=True)
            except OSError as exc_unlink:
                logger.debug("[atomic_json] temp unlink note for %s: %s", temp_path, exc_unlink)


def atomic_write_json(
    target: PathLike,
    payload: Any,
    *,
    indent: Optional[int] = 2,
    compact: bool = False,
    default: Optional[Callable[[Any], Any]] = str,
    ensure_ascii: bool = False,
    sort_keys: bool = False,
    fsync: bool = True,
    retries: int = 5,
    retry_delay_s: float = 0.03,
) -> Path:
    """Serialize *payload* to JSON and write atomically to *target*."""
    if compact:
        serialized = json.dumps(
            payload,
            separators=(",", ":"),
            default=default,
            ensure_ascii=ensure_ascii,
            sort_keys=sort_keys,
        )
    else:
        serialized = json.dumps(
            payload,
            indent=indent,
            default=default,
            ensure_ascii=ensure_ascii,
            sort_keys=sort_keys,
        )
    return atomic_write_text(
        target,
        serialized,
        fsync=fsync,
        retries=retries,
        retry_delay_s=retry_delay_s,
    )


def atomic_read_json(
    target: PathLike,
    default: Any = None,
    *,
    expected_type: Optional[type] = None,
) -> Any:
    """Safely load JSON from *target*, returning *default* if missing, empty, or corrupt."""
    target_path = Path(target)
    if not target_path.exists():
        return default
    try:
        raw = target_path.read_text(encoding="utf-8").strip()
        if not raw:
            return default
        data = json.loads(raw)
        if expected_type is not None and not isinstance(data, expected_type):
            logger.warning(
                "[atomic_json] Type mismatch reading %s: expected %s, got %s",
                target_path,
                expected_type.__name__,
                type(data).__name__,
            )
            return default
        return data
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("[atomic_json] Failed reading %s: %s", target_path, exc)
        return default


def _rotate_jsonl_if_needed(target_path: Path, max_bytes: int, max_backups: int) -> None:
    if max_bytes <= 0 or not target_path.exists():
        return
    try:
        if target_path.stat().st_size < max_bytes:
            return
        backups = max(1, int(max_backups))
        for idx in range(backups, 0, -1):
            src = (
                target_path
                if idx == 1
                else target_path.with_name(f"{target_path.stem}.{idx - 1}{target_path.suffix}")
            )
            dst = target_path.with_name(f"{target_path.stem}.{idx}{target_path.suffix}")
            if src.exists():
                _replace_with_windows_retry(src, dst)
    except OSError as exc:
        logger.warning("[atomic_json] JSONL rotation failed for %s: %s", target_path, exc)


def append_jsonl_record(
    target: PathLike,
    record: Any,
    *,
    max_bytes: Optional[int] = None,
    max_backups: int = 3,
    default: Optional[Callable[[Any], Any]] = str,
    fsync: bool = False,
) -> Path:
    """Append a single JSON line atomically under a per-path lock with size-based rotation."""
    target_path = Path(target)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, default=default, ensure_ascii=False, separators=(",", ":")) + "\n"
    path_lock = _get_jsonl_lock(target_path)
    from engine.file_lock import file_lock

    with path_lock, file_lock(target_path, timeout_s=2.0):
        if max_bytes is not None and max_bytes > 0:
            _rotate_jsonl_if_needed(target_path, max_bytes, max_backups)

        with open(target_path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            if fsync:
                try:
                    os.fsync(fh.fileno())
                except OSError as exc_fsync:
                    logger.debug(
                        "[atomic_json] JSONL fsync skipped for %s: %s", target_path, exc_fsync
                    )
    return target_path
