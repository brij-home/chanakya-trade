"""
engine/telemetry.py
───────────────────
Institutional Observability, Fallback & Exception Telemetry for ChanakyaTrade.

Captures, persists, and analyzes:
  - LLM Failovers & Rate Limit Cooldowns (503, 429, Quota exhaustion)
  - Deterministic Quantitative Fallbacks (Rule-based vs LLM)
  - Market Data Fallbacks (Live Ticks vs EOD Historical vs Mock)
  - Broker Routing Failovers (Fyers -> Zerodha -> Mock)
  - System Exceptions & Edge Conditions

Provides structured self-learning summaries and actionable architectural recommendations.
"""

from __future__ import annotations
import logging

logger = logging.getLogger("engine.telemetry")


import json
import threading
import time
import traceback
import uuid
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from config.paths import app_data_path
from engine.telemetry_rules import (
    EVENT_API_RETRY,
    EVENT_BROKER_FAILOVER,
    EVENT_CODE_STALE,
    EVENT_DATA_FALLBACK,
    EVENT_EXCEPTION,
    EVENT_LLM_COOLDOWN,
    EVENT_LLM_FAILOVER,
    EVENT_QUANT_FALLBACK,
    MAX_BACKUP_FILES,
    MAX_LOG_SIZE_BYTES,
    VALID_EVENT_TYPES,
    TelemetryEvent,
    TelemetryLogHandler,
    _format_incident_dict,
    _make_event_sig,
    _parse_telemetry_event_dict,
    _resolve_event_priority,
    derive_priority,
    query_historical_events,
    sanitize_sensitive_data,
)

__all__ = [
    "EVENT_API_RETRY",
    "EVENT_BROKER_FAILOVER",
    "EVENT_CODE_STALE",
    "EVENT_DATA_FALLBACK",
    "EVENT_EXCEPTION",
    "EVENT_LLM_COOLDOWN",
    "EVENT_LLM_FAILOVER",
    "EVENT_QUANT_FALLBACK",
    "MAX_BACKUP_FILES",
    "MAX_LOG_SIZE_BYTES",
    "VALID_EVENT_TYPES",
    "TelemetryEvent",
    "TelemetryLogHandler",
    "clear_telemetry",
    "derive_priority",
    "get_error_incidents",
    "get_health_incidents_snapshot",
    "get_incident_counts",
    "get_prioritized_incidents",
    "get_recent_events",
    "get_telemetry_summary",
    "install_telemetry_log_handler",
    "query_historical_events",
    "record_event",
    "record_exception",
    "record_throttled_incident",
    "sanitize_sensitive_data",
    "sync_events_from_disk",
]


# ── In-Memory Ring Buffer & File Persistence ────────────────────────────────

_MAX_IN_MEMORY_EVENTS = 500
_events_buffer: deque[TelemetryEvent] = deque(maxlen=_MAX_IN_MEMORY_EVENTS)
_lock = threading.Lock()
_seen_event_sigs: deque[tuple[str, str, str, str]] = deque(maxlen=_MAX_IN_MEMORY_EVENTS * 2)
_seen_event_sig_set: set[tuple[str, str, str, str]] = set()
_seen_code_stale_boots: set[str] = set()
_disk_sync_offset: int = 0
_disk_sync_inode: Optional[tuple[int, int]] = None
_last_disk_sync_check_mono: float = 0.0


def _is_test_telemetry_isolation() -> bool:
    """True when running under tests with unredirected home dir so tests never pollute live OpsDeck logs."""
    import os

    is_test = bool(
        "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
    )
    if not is_test:
        return False
    try:
        from config.paths import DEFAULT_APP_DATA_DIR, app_data_dir

        return app_data_dir().resolve() == DEFAULT_APP_DATA_DIR.resolve()
    except Exception:
        return True


def _get_telemetry_file() -> Path:
    telemetry_dir = app_data_path("telemetry")
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    return telemetry_dir / "events.jsonl"


def _remember_event_sig_unlocked(ev: TelemetryEvent) -> bool:
    """Register event signature under _lock; return False if already present."""
    sig = _make_event_sig(ev)
    if sig in _seen_event_sig_set:
        return False
    if len(_seen_event_sigs) == _seen_event_sigs.maxlen:
        oldest = _seen_event_sigs.popleft()
        _seen_event_sig_set.discard(oldest)
    _seen_event_sigs.append(sig)
    _seen_event_sig_set.add(sig)
    return True


def _load_recent_events_from_disk(limit: int = 250) -> None:
    """
    Safely pre-populate in-memory ring buffer with recent incidents from disk on startup.
    Guarantees zero operational amnesia across process restarts while keeping startup fast and bounded.
    """
    global _disk_sync_offset, _disk_sync_inode
    try:
        if _is_test_telemetry_isolation():
            return
        target_file = _get_telemetry_file()
        if not target_file.exists():
            return
        loaded: list[TelemetryEvent] = []
        seen_code_stale_boots: set[str] = set()
        st = target_file.stat()
        with target_file.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if not isinstance(data, dict):
                        continue
                    ev = _parse_telemetry_event_dict(data, seen_code_stale_boots)
                    if ev is None:
                        continue
                    loaded.append(ev)
                    if len(loaded) > limit * 2:
                        loaded = loaded[-limit:]
                except Exception:
                    continue
        with _lock:
            _events_buffer.clear()
            _seen_event_sigs.clear()
            _seen_event_sig_set.clear()
            _seen_code_stale_boots.clear()
            _seen_code_stale_boots.update(seen_code_stale_boots)
            for ev in loaded[-limit:]:
                _remember_event_sig_unlocked(ev)
                _events_buffer.append(ev)
            _disk_sync_offset = int(st.st_size)
            _disk_sync_inode = (int(st.st_dev), int(st.st_ino))
    except Exception as e_suppressed:
        logger.debug(f"[engine.telemetry] Non-fatal exception suppressed: {e_suppressed}")


def sync_events_from_disk(*, min_interval_sec: float = 0.75) -> int:
    """Incrementally tail events.jsonl written by peer processes (e.g., Compute -> Control)."""
    import os

    global _disk_sync_offset, _disk_sync_inode, _last_disk_sync_check_mono
    if (
        _is_test_telemetry_isolation()
        and os.environ.get("CHANAKYA_FORCE_TELEMETRY_DISK_SYNC_TEST") != "1"
    ):
        return 0
    now_m = time.monotonic()
    if min_interval_sec > 0.0 and (now_m - _last_disk_sync_check_mono) < min_interval_sec:
        return 0
    _last_disk_sync_check_mono = now_m

    try:
        target_file = _get_telemetry_file()
        if not target_file.exists():
            with _lock:
                _disk_sync_offset = 0
                _disk_sync_inode = None
            return 0
        st = target_file.stat()
        cur_inode = (int(st.st_dev), int(st.st_ino))
        cur_size = int(st.st_size)
    except Exception as exc_stat:
        logger.debug(f"[engine.telemetry] Telemetry disk stat skipped: {exc_stat}")
        return 0

    with _lock:
        if _disk_sync_inode == cur_inode and cur_size == _disk_sync_offset:
            return 0
        start_offset = (
            _disk_sync_offset
            if (_disk_sync_inode == cur_inode and cur_size > _disk_sync_offset)
            else 0
        )
        added = 0
        try:
            with target_file.open("rb") as fb:
                fb.seek(start_offset)
                chunk = fb.read()
            if not chunk:
                _disk_sync_inode = cur_inode
                _disk_sync_offset = cur_size
                return 0
            last_nl = chunk.rfind(b"\n")
            if last_nl < 0:
                return 0
            complete = chunk[: last_nl + 1]
            new_offset = start_offset + len(complete)
            for raw_line in complete.decode("utf-8", errors="ignore").splitlines():
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    data = json.loads(raw_line)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                ev = _parse_telemetry_event_dict(data, _seen_code_stale_boots)
                if ev is None:
                    continue
                if _remember_event_sig_unlocked(ev):
                    _events_buffer.append(ev)
                    added += 1
            _disk_sync_inode = cur_inode
            _disk_sync_offset = new_offset
        except Exception as exc_tail:
            logger.debug(f"[engine.telemetry] Telemetry tail sync skipped: {exc_tail}")
            return 0
        return added


# Pre-warm buffer from disk
_load_recent_events_from_disk(limit=250)


def _rotate_logs_if_needed(target_file: Path) -> None:
    """Rotate events.jsonl into events.1.jsonl ... events.5.jsonl if size exceeds cap."""
    if not target_file.exists():
        return
    try:
        if target_file.stat().st_size >= MAX_LOG_SIZE_BYTES:
            # Shift older backups
            for i in range(MAX_BACKUP_FILES - 1, 0, -1):
                old_f = target_file.parent / f"events.{i}.jsonl"
                new_f = target_file.parent / f"events.{i + 1}.jsonl"
                if old_f.exists():
                    if i + 1 > MAX_BACKUP_FILES:
                        old_f.unlink(missing_ok=True)
                    else:
                        old_f.replace(new_f)
            # Move current log to .1
            target_file.replace(target_file.parent / "events.1.jsonl")
    except Exception as e_suppressed:
        logger.debug(f"[engine.telemetry] Non-fatal exception suppressed: {e_suppressed}")


def record_event(
    event_type: str,
    component: str,
    action_taken: str,
    reason: str,
    details: Optional[dict[str, Any]] = None,
    severity: str = "INFO",
    incident_id: Optional[str] = None,
    priority: Optional[str] = None,
) -> TelemetryEvent:
    """
    Record a fallback, failover, or exception event.

    Thread-safe, size-rotated disk append with in-memory ring buffer.
    """
    clean_details = sanitize_sensitive_data(details or {})
    resolved_priority = priority or derive_priority(event_type, component, severity, reason)
    event = TelemetryEvent(
        event_type=event_type,
        component=component,
        action_taken=action_taken,
        reason=str(reason),
        details=clean_details,
        severity=severity,
        incident_id=incident_id,
        priority=resolved_priority,
    )

    test_isolated = _is_test_telemetry_isolation()
    with _lock:
        _remember_event_sig_unlocked(event)
        _events_buffer.append(event)
        if not test_isolated:
            try:
                target_file = _get_telemetry_file()
                _rotate_logs_if_needed(target_file)
                with target_file.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(event.to_dict()) + "\n")
            except Exception as e_suppressed:
                # Observability logging should never crash the caller
                logger.debug(f"[engine.telemetry] Non-fatal exception suppressed: {e_suppressed}")

    # Real-time SSE dispatch for critical/high priority incidents
    if resolved_priority in ("P0", "P1") and not test_isolated:
        try:
            from web.sse import event_bus

            event_bus.publish_sync(
                "system",
                {
                    "type": "system_incident",
                    "incident": event.to_dict(),
                },
            )
        except Exception as e_suppressed:
            logger.debug(f"[engine.telemetry] Non-fatal exception suppressed: {e_suppressed}")

    return event


def record_exception(
    component: str,
    error: BaseException,
    action_taken: str = "Interception & Diagnostic Capture",
    context: Optional[dict[str, Any]] = None,
    severity: str = "ERROR",
) -> dict[str, Any]:
    """
    Record an unhandled exception with full stack trace, system vitals, and unique incident_id.
    """
    err_str = str(error)
    # Ignore spurious Starlette SSE client disconnect artifacts
    if (
        "No response returned" in err_str
        and context
        and (
            "stream" in context.get("path", "")
            or "text/event-stream" in str(context.get("headers", {}).get("accept", "")).lower()
        )
    ):
        return {
            "incident_id": "DISCONNECT-IGNORED",
            "error_type": type(error).__name__,
            "error_message": err_str,
        }

    now = datetime.now(timezone.utc)
    incident_id = f"ERR-{now.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
    tb_str = "".join(traceback.format_exception(type(error), error, error.__traceback__))

    # Capture system memory and SSD status at the moment of failure
    vitals = {}
    try:
        from engine.memory_guard import get_memory_status

        vitals = get_memory_status().to_dict()
    except Exception as e_suppressed:
        logger.debug(f"[engine.telemetry] Non-fatal exception suppressed: {e_suppressed}")

    details = {
        "incident_id": incident_id,
        "error_type": type(error).__name__,
        "error_message": str(error),
        "traceback": tb_str,
        "context": context or {},
        "system_vitals": vitals,
    }

    record_event(
        event_type=EVENT_EXCEPTION,
        component=component,
        action_taken=action_taken,
        reason=f"{type(error).__name__}: {str(error)[:120]}",
        details=details,
        severity=severity,
        incident_id=incident_id,
    )

    return {
        "incident_id": incident_id,
        "error_type": type(error).__name__,
        "error_message": str(error),
        "timestamp": now.isoformat(),
        "traceback": tb_str,
        "system_vitals": vitals,
    }


PROGRAMMING_ERROR_TYPES = (ImportError, AttributeError, NameError, TypeError, SyntaxError)
_THROTTLED_INCIDENT_TIMES: dict[str, float] = {}


def record_throttled_incident(
    component: str,
    exc: BaseException,
    *,
    action_taken: str = "Operational fallback triggered",
    reason_prefix: str = "",
    dedup_key: Optional[str] = None,
    cooldown_sec: float = 120.0,
    reraise_programming: bool = True,
) -> Optional[dict[str, Any]]:
    """Surface programming errors as P1/re-raise and emit deduplicated P2 telemetry for operational fallbacks."""
    if isinstance(exc, PROGRAMMING_ERROR_TYPES):
        res = record_exception(
            component=component,
            error=exc,
            action_taken=f"{action_taken} [PROGRAMMING_BUG]",
            context={"reason_prefix": reason_prefix} if reason_prefix else None,
            severity="ERROR",
        )
        if reraise_programming:
            raise exc
        return res

    key = dedup_key or f"{component}:{type(exc).__name__}:{reason_prefix[:60]}"
    now_m = time.monotonic()
    with _lock:
        last_m = _THROTTLED_INCIDENT_TIMES.get(key)
        if last_m is not None and (now_m - last_m) < float(cooldown_sec):
            return None
        if len(_THROTTLED_INCIDENT_TIMES) > 512:
            oldest_key = min(_THROTTLED_INCIDENT_TIMES, key=lambda k: _THROTTLED_INCIDENT_TIMES[k])
            _THROTTLED_INCIDENT_TIMES.pop(oldest_key, None)
        _THROTTLED_INCIDENT_TIMES[key] = now_m

    reason = (
        f"{reason_prefix + ': ' if reason_prefix else ''}{type(exc).__name__}: {str(exc)[:180]}"
    )
    record_event(
        event_type=EVENT_EXCEPTION,
        component=component,
        action_taken=action_taken,
        reason=reason,
        severity="WARNING",
        priority="P2",
    )
    return {"dedup_key": key, "reason": reason}


def get_error_incidents(limit: int = 50) -> list[dict[str, Any]]:
    """Return recent error and exception incidents formatted for review and fixing."""
    sync_events_from_disk()
    with _lock:
        events = list(_events_buffer)

    events.reverse()
    incidents = []
    for ev in events:
        if ev.event_type == EVENT_EXCEPTION or ev.severity in ("ERROR", "CRITICAL"):
            incidents.append(ev.to_dict())
            if len(incidents) >= limit:
                break
    return incidents


def get_recent_events(
    limit: int = 50,
    event_type: Optional[str] = None,
    severity: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return the most recent telemetry events matching optional filters."""
    sync_events_from_disk()
    with _lock:
        events = list(_events_buffer)

    # Reverse to return newest first
    events.reverse()

    filtered = []
    for ev in events:
        if event_type and ev.event_type != event_type:
            continue
        if severity and ev.severity != severity:
            continue
        filtered.append(ev.to_dict())
        if len(filtered) >= limit:
            break

    return filtered


def get_telemetry_summary() -> dict[str, Any]:
    """
    Generate an institutional telemetry summary with failure pattern diagnosis
    and actionable engineering recommendations.
    """
    sync_events_from_disk()
    with _lock:
        events = list(_events_buffer)

    total_events = len(events)
    type_counts = Counter(ev.event_type for ev in events)
    component_counts = Counter(ev.component for ev in events)
    severity_counts = Counter(ev.severity for ev in events)

    # Extract common error patterns
    error_reasons = Counter()
    for ev in events:
        if ev.severity in ("WARNING", "ERROR", "CRITICAL") or ev.event_type in (
            EVENT_LLM_COOLDOWN,
            EVENT_EXCEPTION,
        ):
            # Shorten reason to top 60 chars
            short_reason = ev.reason[:60] if ev.reason else "Unknown"
            error_reasons[short_reason] += 1

    # Formulate recommendations
    recommendations = []
    if type_counts.get(EVENT_LLM_COOLDOWN, 0) > 3:
        recommendations.append(
            "Frequent LLM cooldowns detected: Consider adding additional pooled API keys or switching AI_FAST_MODEL to a higher quota tier (e.g. gemini-3.5-flash-lite / Groq)."
        )
    if type_counts.get(EVENT_DATA_FALLBACK, 0) > 5:
        recommendations.append(
            "Frequent market data fallbacks to EOD: Verify broker API credentials or SEBI IPv4 whitelisting if live trading during market hours."
        )
    if type_counts.get(EVENT_QUANT_FALLBACK, 0) > 0:
        recommendations.append(
            f"Deterministic quantitative fallback executed {type_counts[EVENT_QUANT_FALLBACK]} time(s): Protected user experience from LLM network timeout."
        )
    if not recommendations:
        recommendations.append(
            "System running smoothly. All telemetry indicators within normal operational bounds."
        )

    return {
        "status": "HEALTHY" if severity_counts.get("CRITICAL", 0) == 0 else "DEGRADED",
        "total_events_captured": total_events,
        "event_breakdown": dict(type_counts),
        "component_breakdown": dict(component_counts),
        "severity_breakdown": dict(severity_counts),
        "top_error_patterns": dict(error_reasons.most_common(5)),
        "recommendations": recommendations,
        "recent_fallbacks": [ev.to_dict() for ev in reversed(events[-10:])],
    }


def get_health_incidents_snapshot(
    limit: int = 100,
    priority: Optional[str] = None,
    component: Optional[str] = None,
    since_timestamp: Optional[str] = None,
    active_window_minutes: int = 15,
) -> tuple[dict[str, int], dict[str, int], list[dict[str, Any]]]:
    """
    Single-pass snapshot returning (total_counts, active_counts, prioritized_incidents).
    Replaces 3 separate rolling-buffer scans on /api/system/health-hub.
    """
    sync_events_from_disk()
    with _lock:
        events = list(_events_buffer)

    total_counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    active_counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    incidents: list[dict[str, Any]] = []

    now = datetime.now(timezone.utc)
    since_str = str(since_timestamp) if since_timestamp is not None else None
    target_prio = priority.upper() if priority else None
    target_comp = component.lower() if component else None
    active_cutoff_sec = float(active_window_minutes) * 60.0

    for ev in reversed(events):
        if getattr(ev, "event_type", "") == "GG4_DECISION_TRACE":
            continue
        ts_str = getattr(ev, "timestamp", None)
        if since_str is not None and ts_str and str(ts_str) < since_str:
            continue

        ev_prio = _resolve_event_priority(ev)
        total_counts[ev_prio] = total_counts.get(ev_prio, 0) + 1

        is_active = True
        if ts_str:
            try:
                ts = datetime.fromisoformat(ts_str)
                if (now - ts).total_seconds() > active_cutoff_sec:
                    is_active = False
            except Exception as e_suppressed:
                logger.debug(f"[engine.telemetry] Non-fatal exception suppressed: {e_suppressed}")
        if is_active:
            active_counts[ev_prio] = active_counts.get(ev_prio, 0) + 1

        if len(incidents) < limit:
            if target_prio and ev_prio != target_prio:
                continue
            if target_comp and target_comp not in (getattr(ev, "component", "") or "").lower():
                continue
            incidents.append(_format_incident_dict(ev, ev_prio))

    return total_counts, active_counts, incidents


def get_prioritized_incidents(
    limit: int = 100,
    priority: Optional[str] = None,
    component: Optional[str] = None,
    since_timestamp: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return incidents matching priority, component, and since_timestamp filters, sorted newest first."""
    sync_events_from_disk()
    with _lock:
        events = list(_events_buffer)

    events.reverse()
    results = []
    target_prio = priority.upper() if priority else None
    target_comp = component.lower() if component else None

    for ev in events:
        if getattr(ev, "event_type", "") == "GG4_DECISION_TRACE":
            continue
        if since_timestamp is not None:
            ts_str = getattr(ev, "timestamp", None)
            if ts_str and str(ts_str) < str(since_timestamp):
                continue
        ev_prio = _resolve_event_priority(ev)
        if target_prio and ev_prio != target_prio:
            continue
        if target_comp and target_comp not in (ev.component or "").lower():
            continue
        results.append(_format_incident_dict(ev, ev_prio))
        if len(results) >= limit:
            break
    return results


def get_incident_counts(
    window_minutes: Optional[int] = None,
    since_timestamp: Optional[str] = None,
) -> dict[str, int]:
    """Return counts of events segregated by priority level.

    Args:
        window_minutes: If specified, counts only events occurring within the
            last N minutes (for active system health evaluation). If None,
            counts all events in the in-memory rolling buffer.
        since_timestamp: If specified, counts only events occurring at or after
            this ISO timestamp.
    """
    sync_events_from_disk()
    with _lock:
        events = list(_events_buffer)
    counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    now = datetime.now(timezone.utc)

    for ev in events:
        if getattr(ev, "event_type", "") == "GG4_DECISION_TRACE":
            continue
        ts_str = getattr(ev, "timestamp", None)
        if since_timestamp is not None:
            if ts_str and str(ts_str) < str(since_timestamp):
                continue
        if window_minutes is not None:
            if ts_str:
                try:
                    ts = datetime.fromisoformat(ts_str)
                    if (now - ts).total_seconds() > window_minutes * 60:
                        continue
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.telemetry] Non-fatal exception suppressed: {e_suppressed}"
                    )
        p = _resolve_event_priority(ev)
        counts[p] = counts.get(p, 0) + 1
    return counts


def clear_telemetry() -> None:
    """Clear in-memory and disk telemetry logs."""
    global _disk_sync_offset, _disk_sync_inode, _last_disk_sync_check_mono
    with _lock:
        _events_buffer.clear()
        _seen_event_sigs.clear()
        _seen_event_sig_set.clear()
        _seen_code_stale_boots.clear()
        _disk_sync_offset = 0
        _disk_sync_inode = None
        _last_disk_sync_check_mono = 0.0
        TelemetryLogHandler._seen_hashes.clear()
        try:
            telemetry_dir = app_data_path("telemetry")
            target_file = telemetry_dir / "events.jsonl"
            if target_file.exists():
                target_file.unlink()
            for i in range(1, MAX_BACKUP_FILES + 1):
                bf = telemetry_dir / f"events.{i}.jsonl"
                if bf.exists():
                    bf.unlink()
        except Exception as e_suppressed:
            logger.debug(f"[engine.telemetry] Non-fatal exception suppressed: {e_suppressed}")


_telemetry_handler_installed = False


def install_telemetry_log_handler() -> None:
    """Attach TelemetryLogHandler to the root logger to bridge all logs to OpsDeck."""
    global _telemetry_handler_installed
    if _telemetry_handler_installed:
        return
    try:
        handler = TelemetryLogHandler(record_fn=record_event)
        handler.setLevel(logging.WARNING)
        logging.getLogger().addHandler(handler)
        _telemetry_handler_installed = True
    except Exception as exc:
        logger.debug(f"[engine.telemetry] Could not attach log handler: {exc}")


# Auto-install log handler on module load
install_telemetry_log_handler()
