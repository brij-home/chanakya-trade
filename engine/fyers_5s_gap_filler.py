"""Off-market Fyers Prime 5S seconds-candle gap-filler.

Strictly patches missed intraday capture windows (e.g., 09:15-13:08 IST due to a late
auth login) using Fyers Prime's 30-day rolling `5S` historical endpoint without
impacting live-market DATA budgets or fabricating missing bars/symbols.
"""

from __future__ import annotations

from datetime import datetime, time as dtime, timedelta
import logging
import os
from typing import Any, Optional, Sequence

import pandas as pd

from config.constants import IST
from market.calendar import is_trading_day
from market.ohlcv_utils import ensure_tz_naive_index
from market.rule_schedule import derivative_close

logger = logging.getLogger("engine.fyers_5s_gap_filler")

PRIME_5S_MAX_LOOKBACK_DAYS = 30
DEFAULT_GAP_INDICES: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "SENSEX")


def _is_market_hours_now(now_ist: datetime) -> bool:
    if not is_trading_day(now_ist.date(), exchange="NSE"):
        return False
    return dtime(9, 15) <= now_ist.time() <= derivative_close(now_ist.date())


def _resolve_plan() -> str:
    plan = os.environ.get("FYERS_PLAN", "PRIME").upper().strip()
    try:
        from market.fyers_rate_gate import get_fyers_rate_gate

        diag = get_fyers_rate_gate().get_diagnostics() or {}
        if diag.get("plan"):
            plan = str(diag["plan"]).upper().strip()
    except Exception as exc:
        logger.debug("[Fyers5SGapFiller] RateGate plan lookup skipped: %s", exc)
    return plan


def _exchange_for_symbol(symbol: str) -> str:
    s = str(symbol or "").upper().strip()
    if s.startswith("BSE:"):
        return "BSE"
    if s.startswith("BFO:"):
        return "BFO"
    if s.startswith("NFO:"):
        return "NFO"
    bare = s.split(":", 1)[-1]
    if bare in ("SENSEX", "BANKEX") or bare.startswith(("SENSEX", "BANKEX")):
        return "BFO" if bare.endswith(("FUT", "CE", "PE")) else "BSE"
    if bare.endswith(("FUT", "CE", "PE")):
        return "NFO"
    return "NSE"


def resolve_default_gap_targets(
    roots: Sequence[str] = DEFAULT_GAP_INDICES,
    *,
    as_of: Optional[datetime] = None,
    include_futures: bool = True,
) -> list[str]:
    """Return index spot roots + master-listed front-month futures (zero guessed tickers)."""
    ref = as_of or datetime.now(IST)
    ref = ref.replace(tzinfo=IST) if ref.tzinfo is None else ref.astimezone(IST)
    targets: list[str] = []
    for raw in roots:
        clean = str(raw or "").upper().strip()
        if not clean:
            continue
        if clean not in targets:
            targets.append(clean)
        if include_futures and not clean.endswith(("FUT", "CE", "PE")):
            try:
                from market.contract_selection import get_listed_contracts

                futs = [c for c in get_listed_contracts(clean, as_of=ref) if c.option_type == "FUT"]
                if futs and futs[0].symbol not in targets:
                    targets.append(futs[0].symbol)
            except Exception as exc:
                logger.debug(
                    "[Fyers5SGapFiller] Front future lookup skipped for %s: %s", clean, exc
                )
    return targets


def _filter_to_window(
    df: pd.DataFrame,
    start_ist: datetime,
    end_ist: datetime,
) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    norm = ensure_tz_naive_index(df.copy(), tz_convert="Asia/Kolkata")
    if not isinstance(norm.index, pd.DatetimeIndex):
        return pd.DataFrame()
    s_naive = start_ist.astimezone(IST).replace(tzinfo=None)
    e_naive = end_ist.astimezone(IST).replace(tzinfo=None)
    return norm.loc[(norm.index >= s_naive) & (norm.index <= e_naive)]


def backfill_5s_gap_window(
    gap_start_ist: datetime,
    gap_end_ist: datetime,
    *,
    symbols: Optional[Sequence[str]] = None,
    include_atm_options_for: Optional[Sequence[str]] = None,
    atm_strikes_per_side: int = 1,
    now_dt: Optional[datetime] = None,
    force_market_hours: bool = False,
    dry_run: bool = False,
    broker: Any = None,
    warehouse: Any = None,
) -> dict[str, Any]:
    """Backfill missed intraday windows with real Fyers Prime 5S candles (idempotent)."""
    now_ist = now_dt or datetime.now(IST)
    now_ist = now_ist.replace(tzinfo=IST) if now_ist.tzinfo is None else now_ist.astimezone(IST)
    start_ist = (
        gap_start_ist.replace(tzinfo=IST)
        if gap_start_ist.tzinfo is None
        else gap_start_ist.astimezone(IST)
    )
    end_ist = (
        gap_end_ist.replace(tzinfo=IST)
        if gap_end_ist.tzinfo is None
        else gap_end_ist.astimezone(IST)
    )

    if start_ist >= end_ist:
        return {"status": "INVALID_WINDOW", "error": "gap_start_ist must precede gap_end_ist"}

    plan = _resolve_plan()
    if plan != "PRIME":
        return {
            "status": "SKIPPED_PLAN_NOT_PRIME",
            "plan": plan,
            "error": "Fyers Prime required for 5S seconds-candle historical backfill",
        }

    if not force_market_hours and _is_market_hours_now(now_ist):
        return {
            "status": "SKIPPED_MARKET_HOURS",
            "as_of": now_ist.isoformat(),
            "error": "Refusing 5S historical backfill during live NSE/NFO session without force",
        }

    floor_ist = now_ist - timedelta(days=PRIME_5S_MAX_LOOKBACK_DAYS)
    if end_ist < floor_ist:
        return {
            "status": "OUT_OF_PRIME_30D_WINDOW",
            "floor_ist": floor_ist.isoformat(),
            "gap_end_ist": end_ist.isoformat(),
            "results": {},
        }
    clamped = False
    if start_ist < floor_ist:
        start_ist = floor_ist
        clamped = True

    from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

    if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
        return {"status": "SKIPPED_CIRCUIT_OPEN", "results": {}}

    if broker is None:
        from brokers.fyers import FyersAPI

        broker = FyersAPI()
    if not getattr(broker, "_is_mock", False) and not broker.is_authenticated():
        return {"status": "UNAVAILABLE_UNAUTHENTICATED", "results": {}}

    if warehouse is None:
        from engine.historical_warehouse import HistoricalWarehouse

        warehouse = HistoricalWarehouse()

    target_list = list(symbols) if symbols else resolve_default_gap_targets(as_of=end_ist)
    target_list = list(dict.fromkeys(str(s).strip() for s in target_list if str(s).strip()))

    results: dict[str, dict[str, Any]] = {}
    spot_close_anchors: dict[str, float] = {}
    total_fetched = 0
    total_saved = 0

    def _fetch_one(sym: str) -> dict[str, Any]:
        nonlocal total_fetched, total_saved
        exch = _exchange_for_symbol(sym)
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
            return {"status": "SKIPPED_CIRCUIT_OPEN", "fetched": 0, "saved": 0}
        try:
            existing_df = warehouse.load_bars(sym, interval="5s", days=PRIME_5S_MAX_LOOKBACK_DAYS)
            existing_win = _filter_to_window(existing_df, start_ist, end_ist)
            existing_cnt = int(len(existing_win))
        except Exception:
            existing_cnt = 0

        if dry_run:
            return {
                "status": "DRY_RUN",
                "exchange": exch,
                "existing_in_window": existing_cnt,
                "fetched": 0,
                "saved": 0,
            }

        try:
            raw_rows = broker.get_historical_data(
                symbol=sym,
                exchange=exch,
                interval="5s",
                from_date=start_ist,
                to_date=end_ist + timedelta(minutes=1),
            )
        except Exception as exc:
            logger.warning("[Fyers5SGapFiller] 5S fetch failed for %s: %s", sym, exc)
            return {
                "status": "ERROR",
                "exchange": exch,
                "error": str(exc)[:180],
                "fetched": 0,
                "saved": 0,
            }

        if not raw_rows:
            return {
                "status": "NO_DATA",
                "exchange": exch,
                "existing_in_window": existing_cnt,
                "fetched": 0,
                "saved": 0,
            }

        df_raw = pd.DataFrame(raw_rows)
        if "date" in df_raw.columns:
            df_raw["date"] = pd.to_datetime(df_raw["date"], utc=True)
            df_raw = df_raw.set_index("date")
        df_win = _filter_to_window(df_raw, start_ist, end_ist)
        fetched_cnt = int(len(df_win))
        total_fetched += fetched_cnt
        if df_win.empty:
            return {
                "status": "EMPTY_AFTER_WINDOW_FILTER",
                "exchange": exch,
                "existing_in_window": existing_cnt,
                "fetched": 0,
                "saved": 0,
            }

        # Record real anchor price from the fetched 5S bars for optional ATM option discovery
        bare_key = sym.upper().split(":", 1)[-1]
        if bare_key in DEFAULT_GAP_INDICES and "close" in df_win.columns:
            last_close = float(df_win["close"].iloc[-1] or 0.0)
            if last_close > 0:
                spot_close_anchors[bare_key] = last_close

        saved_cnt = int(
            warehouse.save_bars(sym, interval="5s", df=df_win, provider="fyers_prime_5s_gapfill")
        )
        total_saved += saved_cnt
        return {
            "status": "OK",
            "exchange": exch,
            "existing_in_window": existing_cnt,
            "fetched": fetched_cnt,
            "saved": saved_cnt,
            "first_bar": str(df_win.index[0]),
            "last_bar": str(df_win.index[-1]),
        }

    for sym in target_list:
        results[sym] = _fetch_one(sym)

    # Optional master-listed ATM option backfill strictly anchored to fetched real spot prices
    if include_atm_options_for and not dry_run:
        from market.contract_selection import get_listed_contracts, paired_option_grid

        for und in include_atm_options_for:
            und_u = str(und or "").upper().strip()
            anchor = spot_close_anchors.get(und_u)
            if not anchor or anchor <= 0:
                continue
            try:
                contracts = get_listed_contracts(und_u, as_of=end_ist)
                opt_syms = paired_option_grid(
                    contracts,
                    anchor,
                    strikes_per_side=max(0, int(atm_strikes_per_side)),
                    max_expiries=1,
                )
                for osym in opt_syms:
                    if osym not in results:
                        results[osym] = _fetch_one(osym)
            except Exception as exc_opt:
                logger.debug(
                    "[Fyers5SGapFiller] ATM option discovery skipped for %s: %s", und_u, exc_opt
                )

    return {
        "status": "DRY_RUN" if dry_run else ("OK" if total_saved > 0 or not results else "EMPTY"),
        "plan": plan,
        "clamped_to_30d_floor": clamped,
        "gap_start_ist": start_ist.isoformat(),
        "gap_end_ist": end_ist.isoformat(),
        "symbols_count": len(results),
        "total_fetched_bars": total_fetched,
        "total_saved_bars": total_saved,
        "results": results,
    }


def rollup_5s_to_intraday(
    symbols: Optional[Sequence[str]] = None,
    *,
    timeframes: Sequence[str] = ("1m", "5m"),
    days: int = PRIME_5S_MAX_LOOKBACK_DAYS,
    start_ist: Optional[datetime] = None,
    end_ist: Optional[datetime] = None,
    warehouse: Any = None,
) -> dict[str, Any]:
    """Resample real 5S bars into causal IST-aligned 1m/5m OHLCV bars in HistoricalWarehouse."""
    if warehouse is None:
        from engine.historical_warehouse import HistoricalWarehouse

        warehouse = HistoricalWarehouse()

    tf_freq_map = {"1m": "1min", "3m": "3min", "5m": "5min", "15m": "15min", "30m": "30min"}
    valid_tfs = [tf for tf in timeframes if tf in tf_freq_map]
    if not valid_tfs:
        return {"status": "INVALID_TIMEFRAMES", "results": {}}

    if symbols is None:
        five_s_dir = warehouse.base_dir / "5s"
        if not five_s_dir.exists():
            return {"status": "EMPTY", "results": {}}
        target_syms = sorted(
            {
                p.stem if p.is_file() else p.name
                for p in five_s_dir.iterdir()
                if p.is_dir() or p.suffix == ".parquet"
            }
        )
    else:
        target_syms = list(dict.fromkeys(str(s).strip() for s in symbols if str(s).strip()))

    out: dict[str, dict[str, int]] = {}
    total_saved = 0
    for sym in target_syms:
        df_5s = warehouse.load_bars(sym, interval="5s", days=max(1, int(days)))
        if df_5s is None or df_5s.empty:
            continue
        norm = ensure_tz_naive_index(df_5s.copy(), tz_convert="Asia/Kolkata").sort_index()
        if start_ist is not None:
            s_naive = (
                start_ist.astimezone(IST).replace(tzinfo=None) if start_ist.tzinfo else start_ist
            )
            norm = norm.loc[norm.index >= s_naive]
        if end_ist is not None:
            e_naive = end_ist.astimezone(IST).replace(tzinfo=None) if end_ist.tzinfo else end_ist
            norm = norm.loc[norm.index <= e_naive]
        if norm.empty:
            continue

        sym_counts: dict[str, int] = {}
        for tf in valid_tfs:
            freq = tf_freq_map[tf]
            agg = (
                norm.resample(freq, label="left", closed="left")
                .agg(
                    {
                        "open": "first",
                        "high": "max",
                        "low": "min",
                        "close": "last",
                        "volume": "sum",
                    }
                )
                .dropna(subset=["open", "high", "low", "close"])
            )
            if not agg.empty:
                saved = int(
                    warehouse.save_bars(sym, interval=tf, df=agg, provider="fyers_prime_5s_rollup")
                )
                sym_counts[tf] = saved
                total_saved += saved
        if sym_counts:
            out[sym] = sym_counts

    return {
        "status": "OK" if total_saved > 0 else "EMPTY",
        "symbols_rolled": len(out),
        "total_saved_bars": total_saved,
        "timeframes": valid_tfs,
        "results": out,
    }
