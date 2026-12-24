"""engine/option_chain_archiver.py — Active-Session Index Option-Chain Snapshot Archiver.

Closes the TickWarehouse data gap (0 archived `option_chains/` snapshots) by capturing
canonical NSE/BSE index option chains with live bid/ask/OI/IV/Greeks/spot/VIX into
`tick_warehouse/date=YYYYMMDD/option_chains/<SYM>/` on a rate-gate-safe cadence during
active derivative sessions only.

Safety & hygiene invariants:
  - Strictly skips weekends, exchange holidays, and off-market hours (`rule_schedule`).
  - Strictly honors `config.discovery_policy`.
  - Never fabricates quotes/IV/Greeks; unavailable chains are logged cleanly and skipped.
  - Exposes `reset_all()` for hermetic test isolation.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, time as dt_time
from typing import Any, Optional, Sequence

from config.constants import BSE_INDEX_OPTION_ROOTS, IST
from config.discovery_policy import allows_context_symbol, get_discovery_policy
from market.calendar import is_trading_day
from market.rule_schedule import derivative_close

logger = logging.getLogger("engine.option_chain_archiver")

DEFAULT_ARCHIVE_INDICES: tuple[str, ...] = (
    "NIFTY",
    "BANKNIFTY",
    "SENSEX",
    "FINNIFTY",
    "MIDCPNIFTY",
)
_MIN_ARCHIVE_INTERVAL_SEC: float = 300.0
_LOCK = threading.Lock()
_LAST_RUN_MONOTONIC: float = 0.0


def reset_all() -> None:
    """Reset in-memory throttle state (for hermetic tests/session rollover)."""
    global _LAST_RUN_MONOTONIC
    with _LOCK:
        _LAST_RUN_MONOTONIC = 0.0


def _is_active_derivative_session(now_dt: datetime) -> bool:
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)
    else:
        now_dt = now_dt.astimezone(IST)
    if not is_trading_day(now_dt.date(), exchange="NSE"):
        return False
    cur_t = now_dt.time()
    return dt_time(9, 15) <= cur_t <= derivative_close(now_dt.date())


def archive_active_index_option_chains(
    *,
    symbols: Optional[Sequence[str]] = None,
    min_interval_sec: float = _MIN_ARCHIVE_INTERVAL_SEC,
    now_dt: Optional[datetime] = None,
    force: bool = False,
) -> dict[str, Any]:
    """Capture and persist live index option-chain snapshots into TickWarehouse during live hours."""
    global _LAST_RUN_MONOTONIC
    ref_dt = now_dt or datetime.now(IST)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=IST)
    else:
        ref_dt = ref_dt.astimezone(IST)

    if not force and not _is_active_derivative_session(ref_dt):
        return {
            "status": "SKIPPED_OFF_MARKET",
            "captured": {},
            "as_of": ref_dt.isoformat(),
        }

    now_mono = time.monotonic()
    with _LOCK:
        if (
            not force
            and _LAST_RUN_MONOTONIC > 0.0
            and (now_mono - _LAST_RUN_MONOTONIC) < float(min_interval_sec)
        ):
            return {
                "status": "THROTTLED",
                "captured": {},
                "as_of": ref_dt.isoformat(),
            }
        _LAST_RUN_MONOTONIC = now_mono

    policy = get_discovery_policy()
    targets = tuple(str(s).upper().strip() for s in (symbols or DEFAULT_ARCHIVE_INDICES) if s)
    captured: dict[str, int] = {}
    errors: dict[str, str] = {}

    from engine.tick_warehouse import get_tick_warehouse
    from market.options import get_options_chain

    wh = get_tick_warehouse()
    ts_ms = int(ref_dt.timestamp() * 1000)

    vix_val: Optional[float] = None
    try:
        from analysis.regime_governor import _fresh_live_vix

        _v = _fresh_live_vix(max_age_seconds=60.0)
        if _v is not None and float(_v) > 0:
            vix_val = float(_v)
    except Exception as exc_v:
        logger.debug("[OptionChainArchiver] Live VIX unavailable: %s", exc_v)

    for sym in targets:
        exch_pref = "BSE" if sym in BSE_INDEX_OPTION_ROOTS else "NSE"
        if not allows_context_symbol(f"{exch_pref}:{sym}") and policy.fno_only:
            continue
        try:
            chain = get_options_chain(sym, max_strikes=14)
            if not chain:
                captured[sym] = 0
                continue
            spot_val: Optional[float] = None
            for c in chain[:3]:
                cand = getattr(c, "spot", None) or getattr(c, "underlying_price", None)
                if cand and float(cand) > 0:
                    spot_val = float(cand)
                    break
            written = wh.record_option_chain_snapshot(
                underlying=sym,
                contracts=chain,
                spot=spot_val,
                vix=vix_val,
                provider="fyers_prime",
                timestamp_ms=ts_ms,
            )
            captured[sym] = int(written)
        except Exception as exc:
            logger.warning("[OptionChainArchiver] Failed archiving %s: %s", sym, exc)
            errors[sym] = str(exc)[:180]

    total_rows = sum(captured.values())
    return {
        "status": "SUCCESS"
        if (total_rows > 0 and not errors)
        else ("PARTIAL" if total_rows > 0 else "EMPTY"),
        "as_of": ref_dt.isoformat(),
        "total_rows": total_rows,
        "captured": captured,
        "errors": errors,
    }
