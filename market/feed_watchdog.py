"""
market/feed_watchdog.py
───────────────────────
Independent Cross-Feed Outage & Reference-Price Divergence Watchdog.

Implements docs/FNO_DESK_ROADMAP.md §5.3:
  - Compares Fyers Primary quotes against an authenticated secondary broker
    (e.g. Flattrade HOT_STANDBY) on the exact same instrument & timestamps.
  - Preserves exact provider identities, prices, timestamps, and divergence (bps).
  - NEVER averages incompatible sources, NEVER synthesizes missing ticks, and
    NEVER triggers silent automatic execution failover.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from config.constants import IST
from market.single_flight_cache import SingleFlightCache

logger = logging.getLogger("market.feed_watchdog")

DEFAULT_WATCHDOG_SYMBOLS: tuple[str, ...] = (
    "NSE:NIFTY 50",
    "NSE:NIFTY BANK",
    "BSE:SENSEX",
)
DEFAULT_DIVERGENCE_BPS_THRESHOLD = 25.0
_WATCHDOG_CACHE_LOCK = threading.Lock()
_LAST_WATCHDOG_REPORT: tuple[float, dict[str, Any]] = (0.0, {})
_WATCHDOG_SF_CACHE: SingleFlightCache[dict[str, Any]] = SingleFlightCache(
    soft_ttl=2.0,
    hard_ttl=3.0,
    max_size=16,
    name="feed_watchdog",
    flight_timeout=12.0,
)


def reset_watchdog_state() -> None:
    """Clear cached watchdog report/divergence veto state (safe for test isolation & resets)."""
    global _LAST_WATCHDOG_REPORT
    with _WATCHDOG_CACHE_LOCK:
        _LAST_WATCHDOG_REPORT = (0.0, {})
    _WATCHDOG_SF_CACHE.clear()


reset_all = reset_watchdog_state


def _is_date_only_utc_midnight(ts_val: Any) -> bool:
    """Return True if timestamp is an exact 00:00:00 UTC sentinel (e.g. Fyers REST index `tt`)."""
    if not ts_val:
        return False
    try:
        dt = (
            ts_val
            if isinstance(ts_val, datetime)
            else datetime.fromisoformat(str(ts_val).replace("Z", "+00:00"))
        )
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        return (
            dt_utc.hour == 0
            and dt_utc.minute == 0
            and dt_utc.second == 0
            and dt_utc.microsecond == 0
        )
    except (TypeError, ValueError):
        return False


def _extract_quote_price_and_meta(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {
            "price": None,
            "provenance": "UNAVAILABLE",
            "data_state": "UNAVAILABLE",
            "timestamp": None,
            "age_seconds": None,
        }
    if isinstance(raw, dict):
        ltp = raw.get("last_price", raw.get("ltp"))
        data_state = str(raw.get("data_state") or "UNKNOWN")
        prov = str(raw.get("provenance") or raw.get("source") or data_state)
        exch_ts = raw.get("exchange_timestamp")
        recv_ts = raw.get("received_at") or raw.get("timestamp") or raw.get("receipt_ts")
        age_sec = raw.get("age_seconds")
    else:
        ltp = getattr(raw, "last_price", getattr(raw, "ltp", None))
        data_state = str(getattr(raw, "data_state", "UNKNOWN"))
        prov = str(getattr(raw, "provenance", None) or getattr(raw, "source", data_state))
        exch_ts = getattr(raw, "exchange_timestamp", None)
        recv_ts = (
            getattr(raw, "received_at", None)
            or getattr(raw, "timestamp", None)
            or getattr(raw, "receipt_ts", None)
        )
        age_sec = getattr(raw, "age_seconds", None)
    # Fyers REST sends midnight UTC (`00:00:00+00:00`) as `tt` for index quotes; fall back
    # to `received_at` when available so live cross-feed divergence isn't masked as TIMESTAMP_SKEW.
    if exch_ts and recv_ts and _is_date_only_utc_midnight(exch_ts):
        ts = recv_ts
    else:
        ts = exch_ts or recv_ts
    try:
        px = float(ltp) if ltp is not None else None
        if px is not None and px <= 0:
            px = None
    except (TypeError, ValueError):
        px = None
    try:
        age_val = round(float(age_sec), 2) if age_sec is not None else None
    except (TypeError, ValueError):
        age_val = None
    ts_str = ts.isoformat() if isinstance(ts, datetime) else (str(ts) if ts else None)
    return {
        "price": px,
        "provenance": prov,
        "data_state": data_state,
        "timestamp": ts_str,
        "age_seconds": age_val,
    }


def _fetch_broker_quotes_direct(broker: Any, instruments: list[str]) -> dict[str, Any]:
    if broker is None or not instruments:
        return {}
    try:
        if hasattr(broker, "get_quote"):
            res = broker.get_quote(instruments)
            return res if isinstance(res, dict) else {}
    except Exception as exc:
        logger.debug("[FeedWatchdog] Broker quote fetch skipped: %s", exc)
    return {}


def check_feed_watchdog(
    instruments: Optional[list[str]] = None,
    *,
    divergence_bps_threshold: float = DEFAULT_DIVERGENCE_BPS_THRESHOLD,
    force_refresh: bool = False,
    use_cache: Optional[bool] = None,
) -> dict[str, Any]:
    """Compare primary data broker vs independent standby broker on exact instruments."""
    targets = [
        str(s).strip() for s in (instruments or list(DEFAULT_WATCHDOG_SYMBOLS)) if str(s).strip()
    ]
    is_test_env = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    should_cache = (not is_test_env) if use_cache is None else bool(use_cache)

    def _compute() -> dict[str, Any]:
        return _compute_feed_watchdog_uncached(
            targets=targets,
            divergence_bps_threshold=divergence_bps_threshold,
        )

    if not should_cache:
        return _compute()

    cache_key = f"{','.join(targets)}|{float(divergence_bps_threshold):.2f}"
    return _WATCHDOG_SF_CACHE.get_or_fetch_sync(
        cache_key,
        _compute,
        force_refresh=force_refresh,
    )


def _compute_feed_watchdog_uncached(
    *,
    targets: list[str],
    divergence_bps_threshold: float,
) -> dict[str, Any]:
    from brokers.session import get_all_brokers, get_data_broker, get_data_broker_key

    now_ist = datetime.now(IST)
    t0 = time.perf_counter()

    pri_key = get_data_broker_key() or "fyers"
    try:
        pri_broker = get_data_broker()
    except Exception as exc_pri:
        logger.debug("[FeedWatchdog] Primary broker lookup skipped: %s", exc_pri)
        pri_broker = None

    all_brokers = {}
    try:
        all_brokers = get_all_brokers() or {}
    except Exception as exc_all:
        logger.debug("[FeedWatchdog] Registered brokers lookup skipped: %s", exc_all)
        all_brokers = {}

    sec_key: Optional[str] = None
    sec_broker: Any = None
    for k, b in all_brokers.items():
        if k == pri_key or getattr(b, "_is_mock", False):
            continue
        try:
            if hasattr(b, "is_authenticated") and b.is_authenticated():
                sec_key = k
                sec_broker = b
                break
        except Exception as exc_auth_chk:
            logger.debug("[FeedWatchdog] Standby auth probe skipped for %s: %s", k, exc_auth_chk)
            continue

    pri_quotes = _fetch_broker_quotes_direct(pri_broker, targets)
    sec_quotes = _fetch_broker_quotes_direct(sec_broker, targets) if sec_broker is not None else {}

    comparisons: list[dict[str, Any]] = []
    divergence_alerts = 0
    primary_outages = 0
    primary_ok = 0

    for inst in targets:
        p_meta = _extract_quote_price_and_meta(pri_quotes.get(inst))
        s_meta = _extract_quote_price_and_meta(sec_quotes.get(inst))
        p_px, p_prov, p_ts = p_meta["price"], p_meta["provenance"], p_meta["timestamp"]
        s_px, s_prov, s_ts = s_meta["price"], s_meta["provenance"], s_meta["timestamp"]

        bps_diff: Optional[float] = None
        ts_skew_sec: Optional[float] = None
        if p_ts and s_ts:
            try:
                _p_dt = datetime.fromisoformat(str(p_ts).replace("Z", "+00:00"))
                _s_dt = datetime.fromisoformat(str(s_ts).replace("Z", "+00:00"))
                if _p_dt.tzinfo is None:
                    _p_dt = _p_dt.replace(tzinfo=timezone.utc)
                if _s_dt.tzinfo is None:
                    _s_dt = _s_dt.replace(tzinfo=timezone.utc)
                ts_skew_sec = round(abs((_p_dt - _s_dt).total_seconds()), 2)
            except (TypeError, ValueError):
                ts_skew_sec = None

        if (
            p_px is not None
            and s_px is not None
            and p_px > 0
            and (ts_skew_sec is None or ts_skew_sec <= 30.0)
        ):
            bps_diff = round(abs(p_px - s_px) / p_px * 10_000.0, 2)

        if p_px is not None:
            primary_ok += 1

        if p_px is None and s_px is not None:
            sym_status = "PRIMARY_STALE_OR_OUTAGE"
            primary_outages += 1
        elif p_px is None and s_px is None:
            sym_status = "BOTH_UNAVAILABLE"
        elif s_px is None:
            sym_status = "PRIMARY_ONLY_STANDBY_UNAVAILABLE"
        elif ts_skew_sec is not None and ts_skew_sec > 30.0:
            sym_status = "TIMESTAMP_SKEW"
        elif bps_diff is not None and bps_diff > float(divergence_bps_threshold):
            sym_status = "DIVERGENCE_WARNING"
            divergence_alerts += 1
        else:
            sym_status = "HEALTHY"

        comparisons.append(
            {
                "instrument": inst,
                "status": sym_status,
                "primary": {
                    "provider": pri_key,
                    "price": p_px,
                    "provenance": p_prov,
                    "data_state": p_meta["data_state"],
                    "timestamp": p_ts,
                    "age_seconds": p_meta["age_seconds"],
                },
                "standby": {
                    "provider": sec_key or "NONE",
                    "price": s_px,
                    "provenance": s_prov if sec_key else "UNAVAILABLE",
                    "data_state": s_meta["data_state"] if sec_key else "UNAVAILABLE",
                    "timestamp": s_ts,
                    "age_seconds": s_meta["age_seconds"] if sec_key else None,
                },
                "divergence_bps": bps_diff,
                "timestamp_skew_seconds": ts_skew_sec,
            }
        )

    if primary_outages > 0:
        overall_status = "PRIMARY_OUTAGE_DETECTED"
    elif divergence_alerts > 0:
        overall_status = "DIVERGENCE_WARNING"
    elif primary_ok == 0:
        overall_status = "PRIMARY_UNAVAILABLE"
    elif sec_broker is None:
        overall_status = "STANDBY_UNAVAILABLE"
    else:
        overall_status = "HEALTHY"

    result = {
        "status": overall_status,
        "as_of": now_ist.isoformat(),
        "primary_provider": pri_key,
        "standby_provider": sec_key,
        "auto_execution_failover": False,
        "divergence_bps_threshold": float(divergence_bps_threshold),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "comparisons": comparisons,
    }
    with _WATCHDOG_CACHE_LOCK:
        global _LAST_WATCHDOG_REPORT
        _LAST_WATCHDOG_REPORT = (time.monotonic(), result)
    return result


def has_recent_divergence_veto(
    broker_key: str = "flattrade",
    *,
    divergence_veto_ttl_sec: float = 180.0,
) -> bool:
    """Return True if a recent feed-watchdog check flagged cross-feed divergence on `broker_key`."""
    sec_norm = str(broker_key or "").strip().lower()
    if not sec_norm:
        return False
    with _WATCHDOG_CACHE_LOCK:
        ts, report = _LAST_WATCHDOG_REPORT
    if report and (time.monotonic() - ts) <= divergence_veto_ttl_sec:
        if report.get("standby_provider") != sec_norm:
            return False
        if report.get("status") == "DIVERGENCE_WARNING":
            return True
        return any(
            isinstance(c, dict) and c.get("status") == "DIVERGENCE_WARNING"
            for c in (report.get("comparisons") or [])
        )
    return False


def is_standby_healthy_for_offload(
    broker_key: str = "flattrade",
    *,
    divergence_veto_ttl_sec: float = 180.0,
    min_deadline_budget_sec: float = 4.0,
) -> bool:
    """Return True if standby broker is authenticated, has >=4s deadline headroom,
    is unthrottled, and has no recent cross-feed divergence veto.
    """
    sec_norm = str(broker_key or "").strip().lower()
    if not sec_norm or sec_norm == "mock":
        return False

    try:
        from market.fyers_rate_gate import get_thread_rate_deadline

        dl = get_thread_rate_deadline()
        if (
            dl is not None
            and dl > 0
            and (float(dl) - time.monotonic()) < float(min_deadline_budget_sec)
        ):
            return False
    except ImportError:
        raise
    except Exception as exc_dl:
        logger.debug("[FeedWatchdog] Thread deadline check skipped: %s", exc_dl)

    try:
        from brokers.session import get_standby_data_brokers

        standbys = get_standby_data_brokers()
        if sec_norm not in standbys:
            return False
    except ImportError:
        raise
    except Exception as exc_sb:
        logger.debug("[FeedWatchdog] Standby lookup skipped: %s", exc_sb)
        return False

    # Veto offloading if a recent cross-feed divergence check flagged > threshold bps
    if has_recent_divergence_veto(sec_norm, divergence_veto_ttl_sec=divergence_veto_ttl_sec):
        return False

    sec_broker = standbys.get(sec_norm)
    if sec_broker is not None:
        auth_fn = getattr(sec_broker, "is_authenticated", None)
        if callable(auth_fn):
            try:
                if not auth_fn():
                    return False
            except Exception as exc_auth:
                logger.warning(
                    "[FeedWatchdog] Standby auth probe failed for %s: %s", sec_norm, exc_auth
                )
                return False

    if sec_norm == "flattrade":
        try:
            from contextlib import nullcontext
            from datetime import datetime
            from config.constants import IST
            from market.flattrade_rate_gate import get_flattrade_rate_gate
            from market.rule_schedule import derivative_close

            now_ist = datetime.now(IST)
            if (
                sec_broker is not None
                and now_ist.time() >= derivative_close(now_ist.date())
                and not getattr(sec_broker, "_ws_connected", True)
            ):
                return False
            rg = get_flattrade_rate_gate()
            if getattr(rg, "_cooldown_until", 0.0) > time.time():
                return False
            with getattr(rg, "_lock", None) or nullcontext():
                if len(getattr(rg, "_waiters", ())) >= 2:
                    return False
        except ImportError:
            raise
        except Exception as exc_ft:
            logger.debug("[FeedWatchdog] Flattrade rate gate check skipped: %s", exc_ft)
    return True
