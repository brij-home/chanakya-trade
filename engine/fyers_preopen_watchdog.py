"""Pre-open Fyers Prime auth watchdog (06:35-08:45 IST) with daily Telegram alert.

Prevents silent morning data loss (e.g. missing 09:15-13:08 IST capture) by:
  1. Verifying Fyers auth strictly after the daily 06:30 IST token reset boundary.
  2. Attempting headless TOTP refresh when credentials are configured.
  3. Sending at most ONE deduplicated audited Telegram alert per IST trading day
     if Fyers remains unauthenticated by 08:45 IST (skipped on holidays/tests).
"""

from __future__ import annotations

from datetime import datetime, time as dtime
import json
import logging
import os
import threading
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_path

logger = logging.getLogger("engine.fyers_preopen_watchdog")

_LOCK = threading.Lock()
_LAST_ALERTED_DATE: Optional[str] = None
_LAST_RETRY_DATE_HOUR: Optional[str] = None

PREOPEN_REFRESH_START = dtime(6, 35)
PREOPEN_ALERT_TIME = dtime(8, 45)
MARKET_OPEN_CUTOFF = dtime(9, 15)


def _alert_latch_path():
    p = app_data_path("cache") / "fyers_preopen_auth_alert.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _is_test_runner() -> bool:
    from config.env_flags import is_testing_env

    return is_testing_env()


def _was_alerted_today(today_str: str) -> bool:
    global _LAST_ALERTED_DATE
    if _LAST_ALERTED_DATE == today_str:
        return True
    try:
        path = _alert_latch_path()
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if str(data.get("last_alert_date", "")) == today_str:
                _LAST_ALERTED_DATE = today_str
                return True
    except Exception as exc:
        logger.debug("[FyersPreopenWatchdog] Latch read skipped: %s", exc)
    return False


def _record_alerted_today(today_str: str, reason: str, now_ist: datetime) -> None:
    global _LAST_ALERTED_DATE
    _LAST_ALERTED_DATE = today_str
    try:
        from engine.storage.atomic_json import atomic_write_json

        atomic_write_json(
            _alert_latch_path(),
            {
                "last_alert_date": today_str,
                "reason": str(reason or "")[:240],
                "alerted_at_ist": now_ist.isoformat(),
            },
            compact=True,
        )
    except Exception as exc:
        logger.debug("[FyersPreopenWatchdog] Latch write skipped: %s", exc)


def reset_all() -> None:
    """Reset in-memory watchdog latch state (for hermetic tests)."""
    global _LAST_ALERTED_DATE, _LAST_RETRY_DATE_HOUR
    with _LOCK:
        _LAST_ALERTED_DATE = None
        _LAST_RETRY_DATE_HOUR = None


def check_preopen_fyers_auth(
    *,
    now_dt: Optional[datetime] = None,
    force: bool = False,
    allow_refresh: bool = True,
    broker_factory: Any = None,
) -> dict[str, Any]:
    """Verify post-06:30 IST Fyers authentication and alert once by 08:45 IST if down."""
    global _LAST_RETRY_DATE_HOUR
    from market.calendar import is_trading_day

    now_ist = now_dt or datetime.now(IST)
    now_ist = now_ist.replace(tzinfo=IST) if now_ist.tzinfo is None else now_ist.astimezone(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    cur_t = now_ist.time()

    if not force:
        if not is_trading_day(now_ist.date(), exchange="NSE"):
            return {"status": "SKIPPED_NON_TRADING_DAY", "session_date": today_str}
        if cur_t < PREOPEN_REFRESH_START or cur_t >= MARKET_OPEN_CUTOFF:
            return {"status": "SKIPPED_OUTSIDE_WINDOW", "session_date": today_str}

    # Resolve Fyers broker cleanly without mutating credentials or env
    broker = None
    authenticated = False
    auth_error = ""
    try:
        if broker_factory is not None:
            broker = broker_factory()
        else:
            from brokers.fyers import FyersAPI

            broker = FyersAPI()
        authenticated = bool(broker.is_authenticated())
    except Exception as exc:
        auth_error = str(exc)[:200]
        logger.warning("[FyersPreopenWatchdog] Auth check failed: %s", exc)

    if authenticated:
        return {
            "status": "AUTHENTICATED",
            "session_date": today_str,
            "refreshed": False,
            "alert_sent": False,
        }

    # Attempt silent headless TOTP refresh when creds exist (once per hour unless forced)
    refreshed = False
    has_totp = bool(
        (os.environ.get("FYERS_FY_ID") or getattr(broker, "_fy_id", ""))
        and (os.environ.get("FYERS_TOTP_SECRET") or getattr(broker, "_totp_secret", ""))
        and (os.environ.get("FYERS_PIN") or getattr(broker, "_pin", ""))
    )
    retry_bucket = f"{today_str}:{now_ist.hour}"
    should_try_refresh = bool(
        allow_refresh
        and broker is not None
        and has_totp
        and (force or _LAST_RETRY_DATE_HOUR != retry_bucket)
    )
    if should_try_refresh:
        with _LOCK:
            _LAST_RETRY_DATE_HOUR = retry_bucket
        try:
            broker.complete_login()
            authenticated = bool(broker.is_authenticated())
            refreshed = authenticated
            if authenticated:
                try:
                    from brokers.session import _try_auto_restore_sessions

                    _try_auto_restore_sessions()
                except Exception as exc_restore:
                    logger.debug("[FyersPreopenWatchdog] Session restore note: %s", exc_restore)
                return {
                    "status": "REFRESHED",
                    "session_date": today_str,
                    "refreshed": True,
                    "alert_sent": False,
                }
        except Exception as exc_ref:
            auth_error = str(exc_ref)[:200]
            logger.warning("[FyersPreopenWatchdog] Headless refresh attempt failed: %s", exc_ref)

    # Before 08:45 IST (unless forced), stay quiet so transient early errors retry cleanly
    if not force and cur_t < PREOPEN_ALERT_TIME:
        return {
            "status": "UNAUTHENTICATED_RETRY_PENDING",
            "session_date": today_str,
            "refreshed": refreshed,
            "alert_sent": False,
            "error": auth_error or "Fyers token missing or expired post-06:30 IST",
        }

    # At/after 08:45 IST: log WARNING and emit at most ONE deduplicated Telegram alert/day
    reason = auth_error or "Fyers token missing or expired after 06:30 IST reset"
    logger.warning(
        "[FyersPreopenWatchdog] [ALERT] Fyers Prime still unauthenticated at %s IST (%s). "
        "Action required before 09:15 IST open to prevent morning tick/data gap.",
        now_ist.strftime("%H:%M"),
        reason,
    )

    with _LOCK:
        if _was_alerted_today(today_str):
            return {
                "status": "UNAUTHENTICATED_ALREADY_ALERTED",
                "session_date": today_str,
                "refreshed": refreshed,
                "alert_sent": False,
                "error": reason,
            }
        # Test runner never dispatches real Telegram notifications
        if _is_test_runner() and os.environ.get("CHANAKYA_ALLOW_WATCHDOG_TG_TEST") != "1":
            _record_alerted_today(today_str, reason, now_ist)
            return {
                "status": "UNAUTHENTICATED_ALERT_SUPPRESSED_TEST",
                "session_date": today_str,
                "refreshed": refreshed,
                "alert_sent": False,
                "error": reason,
            }

        alert_sent = False
        try:
            from bot.telegram_bot import dispatch_audited_system_push

            msg = (
                f"[PRE-OPEN AUTH ALERT] Fyers Prime NOT authenticated at "
                f"{now_ist.strftime('%H:%M')} IST ({today_str}).\n"
                f"Reason: {reason}\n"
                f"Please re-login before 09:15 IST to avoid missing morning ticks, TBT depth, "
                f"and option-chain warehouse capture."
            )
            res = dispatch_audited_system_push(
                msg,
                channel_source="preopen_fyers_auth_watchdog",
                parse_mode="HTML",
                bypass_dedup=True,
                wait=True,
            )
            alert_sent = bool(res)
            if alert_sent:
                _record_alerted_today(today_str, reason, now_ist)
        except Exception as exc_tg:
            logger.warning("[FyersPreopenWatchdog] Telegram alert dispatch failed: %s", exc_tg)

        return {
            "status": "UNAUTHENTICATED_ALERTED" if alert_sent else "UNAUTHENTICATED_ALERT_FAILED",
            "session_date": today_str,
            "refreshed": refreshed,
            "alert_sent": alert_sent,
            "error": reason,
        }
