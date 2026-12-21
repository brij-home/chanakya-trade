"""
engine/telemetry_rules.py
─────────────────────────
Telemetry event model, priority classification rules, sanitization helpers,
and root logging bridge for OpsDeck observability.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from config.paths import app_data_path

rules_logger = logging.getLogger("engine.telemetry")

EVENT_LLM_FAILOVER = "LLM_FAILOVER"
EVENT_LLM_COOLDOWN = "LLM_COOLDOWN"
EVENT_QUANT_FALLBACK = "QUANT_FALLBACK"
EVENT_DATA_FALLBACK = "DATA_FALLBACK"
EVENT_BROKER_FAILOVER = "BROKER_FAILOVER"
EVENT_EXCEPTION = "EXCEPTION"
EVENT_API_RETRY = "API_RETRY"
EVENT_CODE_STALE = "CODE_STALE"

VALID_EVENT_TYPES = {
    EVENT_LLM_FAILOVER,
    EVENT_LLM_COOLDOWN,
    EVENT_QUANT_FALLBACK,
    EVENT_DATA_FALLBACK,
    EVENT_BROKER_FAILOVER,
    EVENT_EXCEPTION,
    EVENT_API_RETRY,
    EVENT_CODE_STALE,
}

MAX_LOG_SIZE_BYTES = 10 * 1024 * 1024
MAX_BACKUP_FILES = 5

_P3_AUDIT_KEYWORDS: tuple[str, ...] = (
    "VETO",
    "MILESTONE",
    "INTEGRITY GATE",
    "CODE -300",
    "-300",
    "CODE: -300",
    "INVALID_SYMBOLS",
    "INVALID SYMBOL",
    "INVALID SYMBOL PROVIDED",
    "PLEASE PROVIDE A VALID SYMBOL",
    "DELISTED",
    "EXPIRED",
    "SUPPRESS",
    "POLARIZATION",
    "REWRITING",
    "IN-FLIGHT WARNING",
    "NO PRICE DATA FOUND",
    "POSSIBLY DELISTED",
    "QUOTE NOT FOUND FOR SYMBOL",
    "FAILOVER TO FALLBACK",
    "THROTTLED OR HIGH DEMAND",
    "UNRESPONSIVE SECTOR SCOUT",
    "ZERO PACKETS RECEIVED",
    "DEAD TBT SCOUT",
    "REVOLVING IDLE",
    "EVICTING UNRESPONSIVE",
    "CONNECTION TO REMOTE HOST WAS LOST",
    "REMOTE HOST WAS LOST",
    "GOODBYE",
    "JSONDECODEERROR",
    "OPTIONS-CHAIN-V3",
    "PROTOCOLERROR",
    "REMOTE DISCONNECTED",
    "PROVIDER CALL EXCEEDED",
    "DEADLINE (ALERT-SCRUTINY)",
    "LLM CALL EXCEEDED",
    "FAST-LLM UNAVAILABLE",
    "SCAN CYCLE TIMEOUT",
    "SKIPPING HEDGE SPREAD",
    "EXACT CONTRACT HAS NO VALID ACTIVE LISTED MASTER LOT",
    "STRIKE CLOCK DISPATCH FAILED",
    "COULD NOT FIND LIQUID OTM HEDGE",
    "CAPACITY EXHAUSTED",
    "DISCARDED PHANTOM DIRTY TICK",
    "PHANTOM DIRTY TICK",
    "SILENCE WATCHDOG",
    "PACKET FREEZE DETECTED",
    "PROACTIVELY DROPPED INVALID SYMBOL",
    "EXECUTING FORCED MULTI-SOCKET POOL RECONNECT",
    "CONNECTION CLOSED NORMALLY",
    "CODE 1000",
    "CODE 1001",
    "CLOUDFLARE WEBSOCKET PROXY RESTARTING",
    "^TNX",
    "PING/PONG TIMED OUT",
    "WINERROR 10053",
    "WINERROR 10054",
    "FORCIBLY CLOSED BY THE REMOTE HOST",
    "RESET BY PEER",
    "RATE GATE DENIED PERMIT",
    "RATE GATE DENIED",
    "DENIED PERMIT",
    "EVALUATION TIMEOUT",
    "FILE LOCKED BEYOND RETRY BUDGET",
    "_PROACTORBASEPIPETRANSPORT._CALL_CONNECTION_LOST",
    "SYSTEM_MAINTENANCE",
    "DERIBIT OPTIONS API RETURNED 503",
    "COMPACTION SKIPPED",
)

_IGNORED_SOCKET_NOISE: tuple[str, ...] = (
    "RuntimeError: No response returned.",
    "Accept failed on a socket",
    "IocpProactor.accept",
    "Task exception was never retrieved",
    "Outbound network connection blocked during test",
    "_ProactorBasePipeTransport._call_connection_lost",
)

_EXTERNAL_NOISE_LOGGERS: tuple[str, ...] = (
    "yfinance",
    "urllib3",
    "websocket",
    "httpcore",
    "starlette",
    "fyerswebsocket",
    "fyersdatasocket",
    "fyerstbtsocket",
)


@dataclass
class TelemetryEvent:
    event_type: str
    component: str
    action_taken: str
    reason: str
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    details: dict[str, Any] = field(default_factory=dict)
    severity: str = "INFO"
    incident_id: Optional[str] = None
    priority: str = "P3"

    def to_dict(self) -> dict[str, Any]:
        for attempt in range(5):
            try:
                details_copy = (
                    dict(self.details) if isinstance(self.details, dict) else self.details
                )
                return {
                    "event_type": self.event_type,
                    "component": self.component,
                    "action_taken": self.action_taken,
                    "reason": self.reason,
                    "timestamp": self.timestamp,
                    "details": details_copy,
                    "severity": self.severity,
                    "incident_id": self.incident_id,
                    "priority": self.priority,
                }
            except RuntimeError:
                if attempt == 4:
                    return {
                        "event_type": self.event_type,
                        "component": self.component,
                        "action_taken": self.action_taken,
                        "reason": self.reason,
                        "timestamp": self.timestamp,
                        "details": {},
                        "severity": self.severity,
                        "incident_id": self.incident_id,
                        "priority": self.priority,
                    }
                time.sleep(0.005)
        return {}


def derive_priority(event_type: str, component: str, severity: str, reason: str) -> str:
    """Classify incident into institutional priority levels P0 (Critical) to P3 (Info)."""
    sev = (severity or "INFO").upper()
    comp = (component or "").upper()
    rsn = (reason or "").upper()

    if (
        event_type == EVENT_LLM_FAILOVER
        or any(k in rsn for k in _P3_AUDIT_KEYWORDS)
        or ("[AUTOALERTENGINE]" in rsn and "TIMEOUT (" in rsn and "PROCEEDING WITH" in rsn)
    ):
        return "P3"

    if (
        sev == "CRITICAL"
        or "ORDER" in comp
        or "EXECUTION" in comp
        or "FREEZE" in rsn
        or "CIRCUIT BREAKER" in rsn
        or "LOCKOUT" in rsn
    ):
        return "P0"
    if (
        event_type == EVENT_CODE_STALE
        or "CODE STALE" in rsn
        or "STALE BYTECODE" in rsn
        or "STALE IN-MEMORY BYTECODE" in rsn
    ):
        return "P3"
    if sev in ("ERROR", "WARNING") and (
        sev == "ERROR"
        or event_type in (EVENT_LLM_COOLDOWN, EVENT_DATA_FALLBACK, EVENT_QUANT_FALLBACK)
        or "RATE LIMIT" in rsn
        or "429" in rsn
        or "TIMEOUT" in rsn
        or "-360" in rsn
    ):
        return "P1"
    if sev == "WARNING" or event_type == EVENT_API_RETRY or "LATENCY" in rsn or "DEGRADED" in rsn:
        return "P2"
    return "P3"


def sanitize_sensitive_data(obj: Any) -> Any:
    """Recursively scrub tokens, passwords, and secret keys from logs and payloads."""
    sensitive_substrings = {
        "password",
        "secret",
        "token",
        "totp",
        "api_key",
        "key",
        "auth",
        "credential",
        "pin",
    }
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            k_lower = str(k).lower()
            cleaned[k] = (
                "***REDACTED***"
                if any(s in k_lower for s in sensitive_substrings)
                else sanitize_sensitive_data(v)
            )
        return cleaned
    if isinstance(obj, list):
        return [sanitize_sensitive_data(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(sanitize_sensitive_data(item) for item in obj)
    return obj


def _compact_details(d: Any, max_str_len: int = 250) -> Any:
    """Recursively truncate long strings in incident details to keep payload lightweight (<50 KB)."""
    if isinstance(d, dict):
        return {k: _compact_details(v, max_str_len) for k, v in d.items()}
    if isinstance(d, list):
        return [_compact_details(v, max_str_len) for v in d[:10]]
    if isinstance(d, str) and len(d) > max_str_len:
        return d[:max_str_len] + "... [truncated]"
    return d


def _resolve_event_priority(ev: Any) -> str:
    ev_type = getattr(ev, "event_type", "INCIDENT")
    comp = getattr(ev, "component", "SYSTEM")
    sev = getattr(ev, "severity", "INFO")
    rsn = getattr(ev, "reason", "")
    ev_prio = getattr(ev, "priority", None) or derive_priority(ev_type, comp, sev, rsn)
    ev.priority = ev_prio
    return ev_prio


def _format_incident_dict(ev: Any, ev_prio: str) -> dict[str, Any]:
    ev_dict = ev.to_dict()
    ev_dict["priority"] = ev_prio
    if isinstance(ev_dict.get("details"), dict):
        ev_dict["details"] = _compact_details(ev_dict["details"])
    return ev_dict


def _make_event_sig(ev: TelemetryEvent) -> tuple[str, str, str, str]:
    return (
        str(ev.timestamp or ""),
        str(ev.event_type or ""),
        str(ev.component or ""),
        str(ev.reason or "")[:80],
    )


def _parse_telemetry_event_dict(
    data: dict[str, Any], seen_stale_boots: set[str]
) -> Optional[TelemetryEvent]:
    """Parse one JSONL dict into a TelemetryEvent while filtering benign shutdown noise."""
    ev_type = data.get("event_type", "INCIDENT")
    comp = data.get("component", "SYSTEM")
    sev = data.get("severity", "INFO")
    rsn = str(data.get("reason", "") or "")
    if ev_type == EVENT_CODE_STALE:
        boot_key = str((data.get("details") or {}).get("boot_timestamp") or "")
        if boot_key in seen_stale_boots:
            return None
        seen_stale_boots.add(boot_key)
    if any(s in rsn for s in _IGNORED_SOCKET_NOISE):
        return None
    prio = data.get("priority") or derive_priority(ev_type, comp, sev, rsn)
    return TelemetryEvent(
        event_type=ev_type,
        component=comp,
        action_taken=data.get("action_taken", ""),
        reason=rsn,
        timestamp=data.get("timestamp") or datetime.now(timezone.utc).isoformat(),
        details=data.get("details", {}),
        severity=sev,
        incident_id=data.get("incident_id"),
        priority=prio,
    )


class TelemetryLogHandler(logging.Handler):
    """Automatic logging bridge: captures ERROR/CRITICAL logs and key warnings for OpsDeck."""

    _seen_hashes: dict[str, float] = {}

    def __init__(self, record_fn: Optional[Callable[..., Any]] = None) -> None:
        super().__init__()
        self._record_fn = record_fn

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name.startswith("engine.telemetry") or record.levelno < logging.WARNING:
                return

            msg = str(record.getMessage())
            rec_name = str(record.name or "")
            exc_msg = ""
            if record.exc_info and len(record.exc_info) >= 2 and record.exc_info[1] is not None:
                exc_obj = record.exc_info[1]
                exc_msg = f"{type(exc_obj).__name__}: {exc_obj}"
            elif getattr(record, "exc_text", None):
                exc_msg = str(record.exc_text)
            combined_msg = f"{msg}\n{exc_msg}".strip() if exc_msg else msg
            combined_upper = combined_msg.upper()

            import hashlib

            h = hashlib.md5(f"{record.name}:{msg}".encode("utf-8")).hexdigest()
            now_ts = time.time()
            last_ts = self._seen_hashes.get(h, 0.0)
            if now_ts - last_ts < 60.0:
                return
            self._seen_hashes[h] = now_ts
            if len(self._seen_hashes) > 500:
                cutoff = now_ts - 300.0
                self._seen_hashes = {k: v for k, v in self._seen_hashes.items() if v > cutoff}

            if any(
                s in msg
                for s in (
                    "Accept failed on a socket",
                    "IocpProactor.accept",
                    "RuntimeError: No response returned.",
                    "Outbound network connection blocked during test",
                )
            ) or (
                "_ProactorBasePipeTransport._call_connection_lost" in msg
                and any(
                    k in combined_upper
                    for k in (
                        "WINERROR 10054",
                        "WINERROR 10053",
                        "CONNECTIONRESETERROR",
                        "CONNECTIONABORTEDERROR",
                        "FORCIBLY CLOSED BY THE REMOTE HOST",
                    )
                )
            ):
                return

            is_external_noise = any(ign in rec_name.lower() for ign in _EXTERNAL_NOISE_LOGGERS)
            is_rate_limit = (
                "429" in combined_msg
                or "RATE LIMIT" in combined_upper
                or "TOO MANY REQUESTS" in combined_upper
            )

            prio = derive_priority("SYSTEM_LOG", record.name, record.levelname, combined_msg)
            if prio == "P3":
                severity, priority = "INFO", "P3"
            elif is_external_noise:
                if is_rate_limit:
                    severity, priority = "WARNING", "P2"
                else:
                    is_err = record.levelno >= logging.ERROR
                    severity = "WARNING" if is_err else "INFO"
                    priority = "P2" if is_err else "P3"
            elif record.levelno >= logging.ERROR:
                severity = "ERROR"
                priority = prio if prio in ("P0", "P1") else "P1"
            else:
                severity = "WARNING"
                priority = prio if prio in ("P2", "P3") else "P2"

            rec_fn = self._record_fn
            if rec_fn is None:
                from engine.telemetry import record_event as rec_fn

            rec_fn(
                event_type="SYSTEM_LOG",
                component=record.name,
                action_taken="LOG_RECORDED",
                reason=msg[:140],
                severity=severity,
                priority=priority,
                details={
                    "logger": record.name,
                    "level": record.levelname,
                    "message": msg,
                    "pathname": record.pathname,
                    "lineno": record.lineno,
                },
            )
        except Exception:
            self.handleError(record)


def query_historical_events(
    limit: int = 100,
    priority: Optional[str] = None,
    component: Optional[str] = None,
    event_type: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Query historical telemetry events directly from disk archives (newest first)."""
    results: list[dict[str, Any]] = []
    target_prio = priority.upper() if priority else None
    target_comp = component.lower() if component else None
    target_type = event_type.upper() if event_type else None

    telemetry_dir = app_data_path("telemetry")
    files_to_check = [telemetry_dir / "events.jsonl"]
    for i in range(1, MAX_BACKUP_FILES + 1):
        f = telemetry_dir / f"events.{i}.jsonl"
        if f.exists():
            files_to_check.append(f)

    for fpath in files_to_check:
        if not fpath.exists():
            continue
        try:
            lines = fpath.read_text(encoding="utf-8", errors="ignore").splitlines()
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except Exception:
                    continue

                ev_prio = data.get("priority")
                if not ev_prio or ev_prio not in ("P0", "P1", "P2", "P3"):
                    ev_prio = derive_priority(
                        data.get("event_type", "INCIDENT"),
                        data.get("component", "SYSTEM"),
                        data.get("severity", "INFO"),
                        data.get("reason", ""),
                    )
                    data["priority"] = ev_prio

                ev_type_upper = (data.get("event_type") or "").upper()
                if not target_type and ev_type_upper == "GG4_DECISION_TRACE":
                    continue
                if target_prio and ev_prio != target_prio:
                    continue
                if target_comp and target_comp not in (data.get("component") or "").lower():
                    continue
                if target_type and ev_type_upper != target_type:
                    continue

                results.append(data)
                if len(results) >= limit:
                    return results
        except Exception as e_suppressed:
            rules_logger.debug(f"[engine.telemetry] Non-fatal exception suppressed: {e_suppressed}")

    return results
