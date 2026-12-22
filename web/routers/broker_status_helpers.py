"""Shared broker diagnostic status helpers (email masking, funds shaping, split-mode WS overlay)."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("chanakya.web.routers.broker_status_helpers")


def compute_fyers_token_expiry_meta(token_path: Optional[Path] = None) -> dict[str, Any]:
    """Compute Fyers daily 06:30 IST token expiry metadata honestly from persisted session JSON."""
    from config.constants import IST
    from config.paths import app_data_path

    path = Path(token_path) if token_path is not None else app_data_path("fyers.json")
    now = time.time()
    dt_now = datetime.fromtimestamp(now, tz=IST)
    today_reset = dt_now.replace(hour=6, minute=30, second=0, microsecond=0)
    next_reset = today_reset if dt_now < today_reset else today_reset + timedelta(days=1)

    base: dict[str, Any] = {
        "token_reset_rule_ist": "06:30",
        "token_expires_at_ist": None,
        "token_ttl_seconds": None,
        "token_expired": None,
        "auth_backoff_active": False,
        "auth_backoff_remaining_sec": 0.0,
        "auth_last_error": "",
    }
    try:
        from brokers.fyers_parts.transport import get_fyers_auth_backoff_snapshot

        snap = get_fyers_auth_backoff_snapshot()
        base["auth_backoff_active"] = bool(snap.get("active"))
        base["auth_backoff_remaining_sec"] = float(snap.get("remaining_sec") or 0.0)
        base["auth_last_error"] = str(snap.get("last_error") or "")
    except Exception as exc_ab:
        logger.debug("Fyers auth backoff snapshot skipped: %s", exc_ab)
    if not path.exists():
        return base
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ts = float(data.get("timestamp") or 0)
        if ts <= 0:
            return base
        dt_tok = datetime.fromtimestamp(ts, tz=IST)
        latest_reset = today_reset if dt_now >= today_reset else today_reset - timedelta(days=1)
        expired = (now - ts >= 86400) or (dt_tok < latest_reset)
        if expired:
            return {
                **base,
                "token_expires_at_ist": latest_reset.isoformat(),
                "token_ttl_seconds": 0,
                "token_expired": True,
            }
        ttl = max(0, int((next_reset - dt_now).total_seconds()))
        return {
            **base,
            "token_expires_at_ist": next_reset.isoformat(),
            "token_ttl_seconds": ttl,
            "token_expired": False,
        }
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.debug("Fyers token expiry metadata unavailable: %s", exc)
        return base


def resolve_broker_rtt_ms(broker_key: str) -> Optional[float]:
    """Return latest measured API/WS round-trip latency in ms if available, else None (never synthetic)."""
    key = (broker_key or "").strip().lower()
    if key == "fyers":
        try:
            from market.fyers_rate_gate import fyers_rate_gate

            for attr in ("last_rtt_ms", "avg_rtt_ms", "latency_ms"):
                val = getattr(fyers_rate_gate, attr, None)
                if isinstance(val, (int, float)) and val >= 0:
                    return round(float(val), 1)
        except Exception as exc:
            logger.debug("Fyers RTT lookup skipped: %s", exc)
    return None


def mask_email(email: str) -> str:
    """Mask email address (e.g. pallaviag2020@gmail.com -> pxxxxxxxxxx20@gxxxl.com)."""
    raw = str(email or "").strip()
    if not raw or "@" not in raw:
        return raw
    local, _, domain = raw.partition("@")
    if len(local) <= 3:
        masked_local = f"{local[:1]}***"
    else:
        masked_local = f"{local[0]}{'x' * max(3, len(local) - 3)}{local[-2:]}"
    if "." in domain:
        d_name, _, d_tld = domain.partition(".")
        masked_domain = (
            f"{d_name[0]}{'x' * max(2, len(d_name) - 2)}{d_name[-1]}.{d_tld}"
            if len(d_name) > 2
            else f"{d_name[:1]}xx.{d_tld}"
        )
    else:
        masked_domain = f"{domain[:1]}***"
    return f"{masked_local}@{masked_domain}"


def extract_profile_field(profile: Any, attr: str, dict_key: str | None = None) -> str:
    if hasattr(profile, attr):
        return str(getattr(profile, attr, "") or "")
    if isinstance(profile, dict):
        return str(profile.get(dict_key or attr, "") or "")
    return ""


def extract_funds_summary(funds: Any) -> dict[str, float]:
    def _num(key: str) -> float:
        if hasattr(funds, key):
            return float(getattr(funds, key, 0.0) or 0.0)
        if isinstance(funds, dict):
            return float(funds.get(key, 0.0) or 0.0)
        return 0.0

    return {
        "available_cash": _num("available_cash"),
        "used_margin": _num("used_margin"),
        "total_balance": _num("total_balance"),
    }


def resolve_fyers_ws_telemetry(ws_manager: Any) -> tuple[bool, int, str]:
    from config.runtime_profile import is_broker_ws_delegated_to_compute

    ws_connected = bool(ws_manager.connected)
    cached_ticks_count = len(ws_manager.get_all_ticks())
    telemetry_source = "LOCAL"
    if is_broker_ws_delegated_to_compute():
        try:
            from engine.compute_telemetry import read_fresh_compute_telemetry

            comp_tel = read_fresh_compute_telemetry()
            comp_slots = (
                ((comp_tel or {}).get("ws_arbiter") or {}).get("active_slots")
                if isinstance(comp_tel, dict)
                else None
            )
            if isinstance(comp_slots, list):
                ws_connected = "L1_DATA" in comp_slots
                telemetry_source = "SPLIT_COMPUTE"
        except Exception as exc_tel:
            logger.debug("Fyers compute telemetry overlay skipped: %s", exc_tel)
    return ws_connected, cached_ticks_count, telemetry_source


def resolve_flattrade_ws_telemetry(
    flattrade: Any, stream_status: Any
) -> tuple[dict[str, Any], str]:
    from config.runtime_profile import is_broker_ws_delegated_to_compute

    ws_sock = getattr(getattr(flattrade, "_ws", None), "sock", None)
    subs = list(getattr(flattrade, "_subscriptions", set()))
    ws_payload: dict[str, Any] = {
        "connected": bool(ws_sock and getattr(ws_sock, "connected", False)),
        "state": stream_status.state,
        "subscriptions_count": len(subs),
        "last_event_at": stream_status.last_event_at,
        "dropped_events": stream_status.dropped_events,
        "subscriptions": subs[:50],
    }
    telemetry_source = "LOCAL"
    if is_broker_ws_delegated_to_compute():
        try:
            from engine.compute_telemetry import read_fresh_compute_telemetry

            comp_tel = read_fresh_compute_telemetry()
            comp_ft_ws = comp_tel.get("flattrade_ws") if isinstance(comp_tel, dict) else None
            if isinstance(comp_ft_ws, dict):
                ws_payload = dict(comp_ft_ws)
                telemetry_source = "SPLIT_COMPUTE"
        except Exception as exc_ft_tel:
            logger.debug("Flattrade compute telemetry overlay skipped: %s", exc_ft_tel)
    return ws_payload, telemetry_source
