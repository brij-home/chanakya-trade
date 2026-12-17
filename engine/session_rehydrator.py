"""
engine/session_rehydrator.py
────────────────────────────
Midday & pre-open restart recovery for `MarketMatrix` intraday bars.

Recovery sequence (09:15 IST -> derivative_close):
  1. Replay today's persisted ticks (`YYYYMMDD`) from `TickWarehouse` into 1m bars
     and seed `MarketMatrix` (`1m` cascades automatically into `3m`, `5m`, `15m`).
  2. For active desk index roots (`NIFTY`, `BANKNIFTY`, `SENSEX`, `FINNIFTY`, `MIDCPNIFTY`),
     if `09:15 IST` opening bars or recent bars (`> 6m` lag) are still missing in
     `MarketMatrix` after TickWarehouse replay, execute one bounded 5m backfill
     via `market.history.get_ohlcv` and write it back to `MarketMatrix`.
"""

from __future__ import annotations

from datetime import datetime, time as dtime
import logging
import threading
from typing import Any, Optional, Sequence

from config.constants import BSE_INDEX_OPTION_ROOTS, IST
from engine.alert_identity import canonical_alert_symbol

logger = logging.getLogger("engine.session_rehydrator")

_REHYDRATE_LOCK = threading.Lock()
_LAST_REHYDRATED_DATE: Optional[str] = None

_WS_TICK_ALIASES: dict[str, tuple[str, ...]] = {
    "NIFTY": ("NSE:NIFTY50-INDEX", "NSE:NIFTY 50", "NIFTY"),
    "BANKNIFTY": ("NSE:NIFTYBANK-INDEX", "NSE:NIFTY BANK", "BANKNIFTY"),
    "FINNIFTY": ("NSE:FINNIFTY-INDEX", "NSE:NIFTY FIN SERVICE", "FINNIFTY"),
    "MIDCPNIFTY": ("NSE:MIDCPNIFTY-INDEX", "NSE:NIFTY MID SELECT", "MIDCPNIFTY"),
    "SENSEX": ("BSE:SENSEX-INDEX", "BSE:SENSEX", "SENSEX"),
    "BANKEX": ("BSE:BANKEX-INDEX", "BSE:BANKEX", "BANKEX"),
    "INDIAVIX": ("NSE:INDIAVIX-INDEX", "NSE:INDIA VIX", "INDIAVIX"),
}


def _resolve_active_rehydrate_roots(symbols: Optional[Sequence[str]] = None) -> list[str]:
    """Return deduplicated canonical symbols prioritized for session recovery."""
    if symbols:
        out: list[str] = []
        seen: set[str] = set()
        for s in symbols:
            c = canonical_alert_symbol(str(s or "")).upper()
            if c and c not in seen:
                seen.add(c)
                out.append(c)
        return out

    from config.discovery_policy import get_discovery_policy, resolve_desk_index_roots

    policy = get_discovery_policy()
    roots = list(
        resolve_desk_index_roots(
            policy, fallback=("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
        )
    )
    if "INDIAVIX" not in roots:
        roots.append("INDIAVIX")
    # Also include active front-month Index Futures for zero-volume spot VWAP/CVD overlays
    try:
        from engine.index_flow_proxy import resolve_front_month_index_future

        for base_r in list(roots):
            if base_r == "INDIAVIX":
                continue
            fut_r = resolve_front_month_index_future(base_r)
            if fut_r and fut_r not in roots:
                roots.append(fut_r)
    except Exception as exc_fut_res:
        logger.debug("[SessionRehydrator] Index future resolution skipped: %s", exc_fut_res)
    return roots


def _has_complete_today_bars(
    matrix: Any,
    clean_sym: str,
    now_ist: datetime,
    *,
    max_lag_minutes: float = 6.0,
) -> bool:
    """Return True if MarketMatrix already holds today's 09:15+ bars up to ~now."""
    try:
        df_5m = matrix.get_candles_df(clean_sym, timeframe="5m", limit=120)
    except Exception:
        return False
    if df_5m is None or getattr(df_5m, "empty", True):
        return False

    from market.ohlcv_utils import isolate_session_bars

    df_today = isolate_session_bars(
        df_5m, ref_dt=now_ist, tz_convert="Asia/Kolkata", fallback_to_input=False
    )
    if df_today is None or len(df_today) < 2:
        return False

    try:
        first_t = df_today.index[0].time()
        last_dt = df_today.index[-1].to_pydatetime()
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=IST)
        else:
            last_dt = last_dt.astimezone(IST)
        lag_min = max(0.0, (now_ist - last_dt).total_seconds() / 60.0)
        return first_t <= dtime(9, 25) and lag_min <= max_lag_minutes
    except Exception:
        return False


def rehydrate_intraday_session(
    *,
    symbols: Optional[Sequence[str]] = None,
    now_dt: Optional[datetime] = None,
    allow_rest_gap_fill: bool = True,
) -> dict[str, Any]:
    """Replay today's TickWarehouse 1m ticks into MarketMatrix and gap-fill missing index bars."""
    now_ist = now_dt or datetime.now(IST)
    if now_ist.tzinfo is None:
        now_ist = now_ist.replace(tzinfo=IST)
    else:
        now_ist = now_ist.astimezone(IST)

    today_yyyymmdd = now_ist.strftime("%Y%m%d")
    targets = _resolve_active_rehydrate_roots(symbols)

    from engine.market_matrix import get_market_matrix
    from engine.tick_warehouse import get_tick_warehouse

    matrix = get_market_matrix()
    wh = get_tick_warehouse()

    replayed_syms = 0
    replayed_bars = 0
    gap_filled_syms = 0
    gap_filled_bars = 0

    # Pre-seed 2-day 5m history from local HistoricalWarehouse Parquet first (0 REST)
    if symbols is None:
        try:
            from engine.historical_warehouse import HistoricalWarehouse

            hw = HistoricalWarehouse()
            for clean_sym in targets:
                if clean_sym == "INDIAVIX":
                    continue
                hw_sym = clean_sym.split(":", 1)[-1] if ":" in clean_sym else clean_sym
                try:
                    df_hw = hw.load_bars(hw_sym, interval="5minute", days=2)
                    if df_hw is not None and not df_hw.empty:
                        matrix.seed_historical_candles(clean_sym, "5m", df_hw, merge=True)
                except Exception as exc_hw_sym:
                    logger.debug(
                        "[SessionRehydrator] HistoricalWarehouse skip %s: %s",
                        clean_sym,
                        exc_hw_sym,
                    )
        except Exception as exc_hw:
            logger.debug("[SessionRehydrator] HistoricalWarehouse warmup skipped: %s", exc_hw)

    for clean_sym in targets:
        if ":" in clean_sym and "FUT" in clean_sym.upper():
            aliases = (clean_sym, clean_sym.split(":", 1)[-1])
        else:
            aliases = _WS_TICK_ALIASES.get(clean_sym, (f"NSE:{clean_sym}-EQ", clean_sym))
        for cand in aliases:
            try:
                df_1m = wh.build_seconds_bars(cand, interval_sec=60, date_str=today_yyyymmdd)
            except Exception as exc_tw:
                logger.debug(
                    "[SessionRehydrator] TickWarehouse read skipped (%s): %s", cand, exc_tw
                )
                df_1m = None
            if df_1m is not None and not df_1m.empty:
                added = matrix.seed_historical_candles(clean_sym, "1m", df_1m)
                if added > 0:
                    replayed_syms += 1
                    replayed_bars += added
                break

    if allow_rest_gap_fill and now_ist.weekday() < 5 and now_ist.time() >= dtime(9, 20):
        from market.history import get_ohlcv
        from market.rule_schedule import derivative_close

        if now_ist.time() <= derivative_close(now_ist.date()):
            for clean_sym in targets:
                if clean_sym == "INDIAVIX":
                    continue
                if _has_complete_today_bars(matrix, clean_sym, now_ist):
                    continue
                if (
                    clean_sym.startswith("BFO:")
                    or clean_sym.startswith("BSE:")
                    or (canonical_alert_symbol(clean_sym).upper() in BSE_INDEX_OPTION_ROOTS)
                ):
                    exch = "BFO" if "FUT" in clean_sym.upper() else "BSE"
                elif clean_sym.startswith("NFO:") or "FUT" in clean_sym.upper():
                    exch = "NFO"
                else:
                    exch = "NSE"
                try:
                    df_5m = get_ohlcv(
                        clean_sym,
                        exchange=exch,
                        interval="5minute",
                        days=2,
                        include_live_candle=True,
                    )
                    if df_5m is not None and not df_5m.empty:
                        added_gf = matrix.seed_historical_candles(
                            clean_sym, "5m", df_5m, merge=True
                        )
                        if added_gf > 0:
                            gap_filled_syms += 1
                            gap_filled_bars += added_gf
                except Exception as exc_gf:
                    logger.debug(
                        "[SessionRehydrator] Intraday gap-fill skipped for %s: %s",
                        clean_sym,
                        exc_gf,
                    )

    logger.info(
        "[SessionRehydrator] Rehydrated %d symbols (%d 1m TickWarehouse bars) + gap-filled %d symbols (%d 5m bars).",
        replayed_syms,
        replayed_bars,
        gap_filled_syms,
        gap_filled_bars,
    )
    return {
        "status": "SUCCESS",
        "replayed_symbols": replayed_syms,
        "replayed_bars": replayed_bars,
        "gap_filled_symbols": gap_filled_syms,
        "gap_filled_bars": gap_filled_bars,
        "targets": targets,
    }


def ensure_session_rehydrated(
    *,
    now_dt: Optional[datetime] = None,
    allow_rest_gap_fill: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Single-flight, once-per-day wrapper so boot/scheduler/scanner never race or duplicate."""
    global _LAST_REHYDRATED_DATE
    now_ist = now_dt or datetime.now(IST)
    today_yyyymmdd = (
        now_ist.replace(tzinfo=IST) if now_ist.tzinfo is None else now_ist.astimezone(IST)
    ).strftime("%Y%m%d")

    with _REHYDRATE_LOCK:
        if not force and _LAST_REHYDRATED_DATE == today_yyyymmdd:
            return {"status": "ALREADY_REHYDRATED", "date": today_yyyymmdd}
        res = rehydrate_intraday_session(now_dt=now_ist, allow_rest_gap_fill=allow_rest_gap_fill)
        _LAST_REHYDRATED_DATE = today_yyyymmdd
        return res


def is_session_rehydrated(now_dt: Optional[datetime] = None) -> bool:
    """Return True once intraday session rehydration has finished for the active IST date."""
    now_ist = now_dt or datetime.now(IST)
    today_yyyymmdd = (
        now_ist.replace(tzinfo=IST) if now_ist.tzinfo is None else now_ist.astimezone(IST)
    ).strftime("%Y%m%d")
    return _LAST_REHYDRATED_DATE == today_yyyymmdd
