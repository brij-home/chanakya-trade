"""
engine/shared_executors.py
──────────────────────────
Centralized bounded daemon ThreadPoolExecutors (SSOT) preventing per-request /
per-scan OS thread creation churn and guaranteeing orthogonal pool isolation
so nested callers (e.g., AI orchestration -> tool execution) never self-deadlock.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Optional

logger = logging.getLogger("chanakya.shared_executors")

_POOL_LOCK = threading.Lock()
_IO_EXECUTOR: Optional[ThreadPoolExecutor] = None
_SCAN_EXECUTOR: Optional[ThreadPoolExecutor] = None
_AI_EXECUTOR: Optional[ThreadPoolExecutor] = None
_AI_PENDING_LOCK = threading.Lock()
_AI_PENDING_COUNT = 0
_AI_PENDING_ENQUEUED: deque[float] = deque()
_AI_MAX_PENDING_DEFAULT = 16


def _emit_ai_queue_sample(depth: int, cap: int, oldest_age_ms: float) -> None:
    try:
        from engine.observability import get_registry

        get_registry().record_queue_sample(
            "ai_executor",
            depth=depth,
            oldest_age_ms=oldest_age_ms,
            capacity=cap,
            warn_age_ms=10000.0,
        )
    except Exception as exc_obs:
        logger.debug("[SharedExecutors] Queue telemetry emit skipped: %s", exc_obs)


def _is_alive(pool: Optional[ThreadPoolExecutor]) -> bool:
    return pool is not None and not getattr(pool, "_shutdown", False)


def get_io_executor(max_workers: int = 12) -> ThreadPoolExecutor:
    """Shared bounded executor for blocking HTTP / SQLite / yfinance I/O."""
    global _IO_EXECUTOR
    if not _is_alive(_IO_EXECUTOR):
        with _POOL_LOCK:
            if not _is_alive(_IO_EXECUTOR):
                _IO_EXECUTOR = ThreadPoolExecutor(
                    max_workers=max(4, int(max_workers)),
                    thread_name_prefix="CT-IO",
                )
    assert _IO_EXECUTOR is not None
    return _IO_EXECUTOR


def get_scan_executor(max_workers: int = 8) -> ThreadPoolExecutor:
    """Shared bounded executor for detector & depth-radar scan fan-outs."""
    global _SCAN_EXECUTOR
    if not _is_alive(_SCAN_EXECUTOR):
        with _POOL_LOCK:
            if not _is_alive(_SCAN_EXECUTOR):
                _SCAN_EXECUTOR = ThreadPoolExecutor(
                    max_workers=max(4, int(max_workers)),
                    thread_name_prefix="CT-Scan",
                )
    assert _SCAN_EXECUTOR is not None
    return _SCAN_EXECUTOR


def get_ai_executor(max_workers: int = 8) -> ThreadPoolExecutor:
    """Shared bounded executor for DAG & multi-agent LLM orchestration."""
    global _AI_EXECUTOR
    if not _is_alive(_AI_EXECUTOR):
        with _POOL_LOCK:
            if not _is_alive(_AI_EXECUTOR):
                _AI_EXECUTOR = ThreadPoolExecutor(
                    max_workers=max(4, int(max_workers)),
                    thread_name_prefix="CT-AI",
                )
    assert _AI_EXECUTOR is not None
    return _AI_EXECUTOR


def submit_ai_bounded(
    fn: Callable[..., Any],
    *args: Any,
    max_pending: int = _AI_MAX_PENDING_DEFAULT,
    **kwargs: Any,
) -> Optional[Future[Any]]:
    """Submit an async AI task with a hard pending queue cap (returns None when saturated)."""
    global _AI_PENDING_COUNT
    cap = max(1, int(max_pending))
    enq_ts = time.monotonic()
    with _AI_PENDING_LOCK:
        if _AI_PENDING_COUNT >= cap:
            oldest_age_ms = (
                (enq_ts - _AI_PENDING_ENQUEUED[0]) * 1000.0 if _AI_PENDING_ENQUEUED else 0.0
            )
            cur_depth = _AI_PENDING_COUNT
            logger.debug(
                "[SharedExecutors] AI pending queue saturated (%d/%d); skipping task",
                _AI_PENDING_COUNT,
                cap,
            )
            _emit_ai_queue_sample(cur_depth, cap, oldest_age_ms)
            return None
        _AI_PENDING_COUNT += 1
        _AI_PENDING_ENQUEUED.append(enq_ts)
        cur_depth = _AI_PENDING_COUNT
        oldest_age_ms = (enq_ts - _AI_PENDING_ENQUEUED[0]) * 1000.0
    _emit_ai_queue_sample(cur_depth, cap, oldest_age_ms)

    def _run() -> Any:
        global _AI_PENDING_COUNT
        try:
            return fn(*args, **kwargs)
        finally:
            now_done = time.monotonic()
            with _AI_PENDING_LOCK:
                _AI_PENDING_COUNT = max(0, _AI_PENDING_COUNT - 1)
                if _AI_PENDING_ENQUEUED:
                    _AI_PENDING_ENQUEUED.popleft()
                rem_depth = _AI_PENDING_COUNT
                rem_age_ms = (
                    (now_done - _AI_PENDING_ENQUEUED[0]) * 1000.0 if _AI_PENDING_ENQUEUED else 0.0
                )
            _emit_ai_queue_sample(rem_depth, cap, rem_age_ms)

    try:
        return get_ai_executor().submit(_run)
    except RuntimeError:
        with _AI_PENDING_LOCK:
            _AI_PENDING_COUNT = max(0, _AI_PENDING_COUNT - 1)
            if _AI_PENDING_ENQUEUED:
                _AI_PENDING_ENQUEUED.pop()
        return None


def shutdown_shared_executors(wait: bool = False) -> None:
    """Deterministically shut down shared executors during process teardown."""
    global _IO_EXECUTOR, _SCAN_EXECUTOR, _AI_EXECUTOR
    with _POOL_LOCK:
        for attr_name, pool in (
            ("io", _IO_EXECUTOR),
            ("scan", _SCAN_EXECUTOR),
            ("ai", _AI_EXECUTOR),
        ):
            if pool is not None:
                try:
                    pool.shutdown(wait=wait, cancel_futures=not wait)
                except Exception as exc:
                    logger.debug("[SharedExecutors] %s shutdown note: %s", attr_name, exc)
        _IO_EXECUTOR = None
        _SCAN_EXECUTOR = None
        _AI_EXECUTOR = None


def reset_all() -> None:
    """Reset hook for test isolation."""
    global _AI_PENDING_COUNT
    shutdown_shared_executors(wait=False)
    with _AI_PENDING_LOCK:
        _AI_PENDING_COUNT = 0
        _AI_PENDING_ENQUEUED.clear()
