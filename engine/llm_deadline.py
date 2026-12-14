"""Bounded caller-side deadlines for untrusted external LLM calls.

Python cannot safely terminate a provider call blocked in a thread. This helper
returns at the caller deadline, runs at most MAX_INFLIGHT daemon calls at once,
and refuses new calls while all slots remain occupied by stalled providers.
Provider-level HTTP timeouts are still required to reclaim a slot promptly.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")
MAX_INFLIGHT = 4
_slots = threading.BoundedSemaphore(MAX_INFLIGHT)
_llm_deadline_tls = threading.local()
_COOLDOWN_LOCK = threading.Lock()
_LABEL_TIMEOUT_STREAK: dict[str, int] = {}
_LABEL_COOLDOWN_UNTIL: dict[str, float] = {}


def is_label_in_cooldown(label: str) -> bool:
    """Return True if consecutive external LLM timeouts activated a cooldown window for `label`."""
    with _COOLDOWN_LOCK:
        return time.monotonic() < float(_LABEL_COOLDOWN_UNTIL.get(label, 0.0) or 0.0)


def record_label_timeout(label: str, *, threshold: int = 2, cooldown_sec: float = 60.0) -> bool:
    """Record a timeout for `label`; activate cooldown once `threshold` consecutive timeouts hit."""
    with _COOLDOWN_LOCK:
        streak = int(_LABEL_TIMEOUT_STREAK.get(label, 0) or 0) + 1
        _LABEL_TIMEOUT_STREAK[label] = streak
        if streak >= max(1, int(threshold)):
            _LABEL_COOLDOWN_UNTIL[label] = time.monotonic() + max(1.0, float(cooldown_sec))
            return True
    return False


def reset_label_cooldown(label: str) -> None:
    """Clear timeout streak and active cooldown for `label`."""
    with _COOLDOWN_LOCK:
        _LABEL_TIMEOUT_STREAK.pop(label, None)
        _LABEL_COOLDOWN_UNTIL.pop(label, None)


def run_with_deadline_cooled(
    call: Callable[[], T],
    *,
    timeout: float,
    label: str,
    threshold: int = 2,
    cooldown_sec: float = 60.0,
) -> T:
    """Run ``call`` via ``run_with_deadline`` with a consecutive-timeout cooldown circuit breaker."""
    if is_label_in_cooldown(label):
        raise TimeoutError(f"LLM cooldown active for {label}")
    try:
        res = run_with_deadline(call, timeout=timeout, label=label)
        reset_label_cooldown(label)
        return res
    except Exception as exc:
        if isinstance(exc, TimeoutError) or "deadline" in str(exc).lower():
            if record_label_timeout(label, threshold=threshold, cooldown_sec=cooldown_sec):
                logger.warning(
                    "[llm_deadline] Cooldown (%.0fs) active for %s after %d consecutive timeouts.",
                    cooldown_sec,
                    label,
                    threshold,
                )
        raise


def get_llm_thread_remaining() -> float | None:
    """Return remaining seconds on the active run_with_deadline budget for this thread, or None."""
    dl = getattr(_llm_deadline_tls, "deadline", None)
    if dl is None:
        return None
    return dl - time.monotonic()


def reset_deadline_slots() -> None:
    """Reset the semaphore to initial MAX_INFLIGHT slots (for test isolation)."""
    global _slots
    _slots = threading.BoundedSemaphore(MAX_INFLIGHT)


def run_with_deadline(call: Callable[[], T], *, timeout: float, label: str) -> T:
    """Run ``call`` without allowing its worker to extend caller wall time."""
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite positive number")
    sem = _slots
    if not sem.acquire(blocking=False):
        raise TimeoutError(
            f"LLM call capacity exhausted; {MAX_INFLIGHT} provider calls are still in flight"
        )

    completed = threading.Event()
    result: dict[str, object] = {}
    deadline_monotonic = time.monotonic() + float(timeout)

    def _invoke() -> None:
        prev_dl = getattr(_llm_deadline_tls, "deadline", None)
        _llm_deadline_tls.deadline = deadline_monotonic
        try:
            result["value"] = call()
        except Exception as exc:
            result["error"] = exc
        finally:
            _llm_deadline_tls.deadline = prev_dl
            completed.set()
            try:
                sem.release()
            except ValueError:
                logger.debug("[llm_deadline] Slot already released or reset")

    worker = threading.Thread(
        target=_invoke,
        name=f"llm-deadline-{label[:40]}",
        daemon=True,
    )
    try:
        worker.start()
    except Exception:
        sem.release()
        raise

    if not completed.wait(timeout):
        logger.warning("[llm_deadline] Provider call exceeded %.3fs deadline: %s", timeout, label)
        raise TimeoutError(f"LLM call exceeded {timeout:.3f}s deadline ({label})")
    if "error" in result:
        raise result["error"]  # type: ignore[misc]
    return result.get("value")  # type: ignore[return-value]
