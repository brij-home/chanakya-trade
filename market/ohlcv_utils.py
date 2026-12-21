"""
market/ohlcv_utils.py
─────────────────────
Canonical OHLCV DataFrame & DatetimeIndex normalization helpers (SSOT).

Enforces AGENTS.md Invariant 13 (timezone-naive DatetimeIndex across pandas
computations) and eliminates duplicated column-casing / timestamp / dedup helpers
across analysis/ and engine/.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Optional

import numpy as np
import pandas as pd

logger = logging.getLogger("market.ohlcv_utils")

_INTRADAY_INTERVAL_SECONDS: dict[str, int] = {
    "5s": 5,
    "5second": 5,
    "5seconds": 5,
    "10s": 10,
    "10second": 10,
    "10seconds": 10,
    "15s": 15,
    "15second": 15,
    "15seconds": 15,
    "30s": 30,
    "30second": 30,
    "30seconds": 30,
    "45s": 45,
    "45second": 45,
    "45seconds": 45,
    "1m": 60,
    "1min": 60,
    "1minute": 60,
    "minute": 60,
    "2m": 120,
    "2minute": 120,
    "3m": 180,
    "3min": 180,
    "3minute": 180,
    "5m": 300,
    "5min": 300,
    "5minute": 300,
    "10m": 600,
    "10min": 600,
    "10minute": 600,
    "15m": 900,
    "15min": 900,
    "15minute": 900,
    "30m": 1800,
    "30min": 1800,
    "30minute": 1800,
    "60m": 3600,
    "60min": 3600,
    "60minute": 3600,
    "1h": 3600,
}

_NON_INTRADAY_INTERVALS = {"day", "1d", "d", "week", "1w", "1wk", "month", "1m_month", "1mo"}


def intraday_interval_seconds(interval: str) -> int:
    """Return candle duration in seconds for an intraday interval string (default 300s)."""
    key = str(interval or "5m").strip().lower()
    return _INTRADAY_INTERVAL_SECONDS.get(key, 300)


def pick_ohlcv_from_map(ohlcv_map: Optional[dict], *keys: str) -> Optional[pd.DataFrame]:
    """Return the first non-None DataFrame value from `ohlcv_map` without boolean evaluation of DataFrames."""
    if not isinstance(ohlcv_map, dict):
        return None
    for k in keys:
        val = ohlcv_map.get(k)
        if val is not None:
            return val
    return None


def is_intraday_ohlcv_fresh(
    df: Optional[pd.DataFrame],
    *,
    interval: str = "5m",
    exchange: str = "NSE",
    max_age_sec: Optional[float] = None,
    ref_dt: Optional[datetime] = None,
) -> bool:
    """Return True if intraday DataFrame's latest bar is fresh during open market hours.

    When the exchange is closed (weekends, holidays, off-hours), returns True for any
    non-empty DataFrame since the prior session's closing bar is expected.
    """
    if df is None or getattr(df, "empty", True):
        return False
    iv_key = str(interval or "5m").strip().lower()
    if iv_key in _NON_INTRADAY_INTERVALS:
        return True
    if not isinstance(df.index, pd.DatetimeIndex):
        return True

    try:
        from market.calendar import is_market_open
        from market.clock_sync import exchange_now_utc

        from config.constants import IST_ZONE as ist_zone

        now_ist = (
            ref_dt.astimezone(ist_zone)
            if (ref_dt is not None and getattr(ref_dt, "tzinfo", None) is not None)
            else (ref_dt if ref_dt is not None else exchange_now_utc().astimezone(ist_zone))
        )
        if not is_market_open(exchange=exchange, ref_dt=now_ist if ref_dt is not None else None):
            return True

        last_ts = df.index[-1]
        if hasattr(last_ts, "to_pydatetime"):
            last_ts = last_ts.to_pydatetime()
        if getattr(last_ts, "tzinfo", None) is not None:
            last_ts = last_ts.astimezone(ist_zone).replace(tzinfo=None)
        now_naive = now_ist.replace(tzinfo=None)

        intv_sec = intraday_interval_seconds(iv_key)
        eff_max_age = (
            float(max_age_sec)
            if max_age_sec is not None
            else max(intv_sec * 1.5, 15.0 if intv_sec < 60 else 90.0)
        )
        age_sec = (now_naive - last_ts).total_seconds()
        # Reject future-dated intraday bars (>60s clock skew) as non-fresh
        if age_sec < -60.0:
            return False
        return age_sec <= eff_max_age
    except Exception as exc_fresh:
        logger.debug(f"[ohlcv_utils] Freshness verification error: {exc_fresh}")
        return False


def get_fresh_ram_candles(
    symbol: str,
    *,
    timeframe: str = "5m",
    limit: int = 80,
    exchange: str = "NSE",
    max_age_sec: Optional[float] = None,
    fallback_to_warehouse: bool = False,
    min_bars: int = 1,
    allow_stale: bool = False,
) -> Optional[pd.DataFrame]:
    """Fetch RAM MarketMatrix candles only when meeting bar-count and open-market freshness checks."""
    try:
        from engine.market_matrix import get_market_matrix

        df = get_market_matrix().get_candles_df(
            symbol,
            timeframe=timeframe,
            limit=limit,
            fallback_to_warehouse=fallback_to_warehouse,
        )
        if df is None or len(df) < min_bars:
            return None
        if allow_stale or is_intraday_ohlcv_fresh(
            df, interval=timeframe, exchange=exchange, max_age_sec=max_age_sec
        ):
            return df
        return None
    except Exception:
        return None


def ensure_tz_naive_index(
    df: pd.DataFrame,
    *,
    tz_convert: Optional[str] = None,
) -> pd.DataFrame:
    """Return a shallow-copied DataFrame (if mutated) with a timezone-naive DatetimeIndex."""
    idx = df.index
    if not isinstance(idx, pd.DatetimeIndex):
        return df
    if getattr(idx, "tz", None) is not None:
        out = df.copy()
        if tz_convert:
            out.index = out.index.tz_convert(tz_convert).tz_localize(None)
        else:
            out.index = out.index.tz_localize(None)
        return out
    return df


def ensure_tz_naive_ts(
    ts: object,
    *,
    tz_convert: Optional[str] = None,
) -> Optional[pd.Timestamp]:
    """Coerce a timestamp-like scalar to a timezone-naive pd.Timestamp."""
    if ts is None:
        return None
    out = pd.Timestamp(ts)
    if getattr(out, "tz", None) is not None:
        if tz_convert:
            out = out.tz_convert(tz_convert)
        out = out.tz_localize(None)
    return out


def ensure_tz_naive_series(
    series: pd.Series,
    *,
    tz_convert: Optional[str] = None,
) -> pd.Series:
    """Coerce a datetime Series/DatetimeIndex series to timezone-naive."""
    dt_s = pd.to_datetime(series)
    if getattr(dt_s.dt, "tz", None) is not None:
        if tz_convert:
            dt_s = dt_s.dt.tz_convert(tz_convert)
        return dt_s.dt.tz_localize(None)
    return dt_s


def isolate_session_bars(
    df: Optional[pd.DataFrame],
    *,
    session_date: Optional[date] = None,
    ref_dt: Optional[datetime] = None,
    tz_convert: str = "Asia/Kolkata",
    fallback_to_latest_date: bool = False,
    fallback_to_input: bool = False,
) -> Optional[pd.DataFrame]:
    """
    Timezone-safe intraday session isolator.
    Converts any tz-aware DatetimeIndex to `tz_convert` (IST) before matching `session_date`
    (or `ref_dt.date()`), avoiding UTC date-boundary skew and stale cross-session bleed.
    """
    if df is None or getattr(df, "empty", True):
        return df
    if not isinstance(df.index, pd.DatetimeIndex):
        return df

    work = ensure_tz_naive_index(df, tz_convert=tz_convert)
    target_d = session_date
    if target_d is None and ref_dt is not None:
        if getattr(ref_dt, "tzinfo", None) is not None:
            from zoneinfo import ZoneInfo

            target_d = ref_dt.astimezone(ZoneInfo(tz_convert)).date()
        else:
            target_d = ref_dt.date()
    if target_d is None:
        target_d = work.index[-1].date()

    dates = work.index.date
    mask = dates == target_d
    if np.any(mask):
        return work.loc[mask]
    if fallback_to_latest_date and len(dates) > 0:
        latest_d = dates[-1]
        return work.loc[dates == latest_d]
    return work if fallback_to_input else work.iloc[0:0]


def normalize_ohlcv_df(
    df: Optional[pd.DataFrame],
    *,
    min_bars: int = 1,
    require_open: bool = True,
    coerce_numeric: bool = False,
    dropna_ohlc: bool = False,
    sort_index: bool = False,
    dedup_index: bool = False,
    tz_convert: Optional[str] = None,
    preserve_extra_cols: bool = False,
) -> Optional[pd.DataFrame]:
    """
    Canonical OHLCV DataFrame normalizer:
      - Normalizes column names to lowercase (`open`, `high`, `low`, `close`, `volume`).
      - Converts `ts` column to DatetimeIndex when present (DuckDB lake frames).
      - Strips timezone info on DatetimeIndex (with optional `tz_convert` first).
      - Fills missing `volume` with 0.0 and optionally missing `open` with `close`.
    """
    if df is None or getattr(df, "empty", True) or len(df) < min_bars:
        return None

    cols = {str(c).lower(): c for c in df.columns}
    if not {"high", "low", "close"}.issubset(cols.keys()):
        return None
    if require_open and "open" not in cols:
        return None

    if preserve_extra_cols:
        out = df.copy()
        out.columns = [str(c).lower() for c in out.columns]
        if "ts" in out.columns:
            idx = pd.to_datetime(out["ts"])
            if getattr(idx.dt, "tz", None) is not None:
                idx = (
                    idx.dt.tz_convert(tz_convert).dt.tz_localize(None)
                    if tz_convert
                    else idx.dt.tz_localize(None)
                )
            out.index = idx
            out = out.drop(columns=["ts"])
        elif not isinstance(out.index, pd.DatetimeIndex):
            out.index = pd.to_datetime(out.index)
        if "volume" not in out.columns:
            out["volume"] = 0.0
        if "open" not in out.columns:
            out["open"] = out["close"]
    else:

        def _col(name: str, fallback: Optional[str] = None) -> pd.Series:
            src = cols.get(name) or (cols.get(fallback) if fallback else None)
            if src is None:
                return pd.Series(0.0, index=df.index, dtype=float)
            s = df[src]
            return pd.to_numeric(s, errors="coerce") if coerce_numeric else s.astype(float)

        vol_s = (
            (
                pd.to_numeric(df[cols["volume"]], errors="coerce").fillna(0.0)
                if coerce_numeric
                else df[cols["volume"]].astype(float)
            )
            if "volume" in cols
            else pd.Series(0.0, index=df.index, dtype=float)
        )
        out = pd.DataFrame(
            {
                "open": _col("open", "close"),
                "high": _col("high"),
                "low": _col("low"),
                "close": _col("close"),
                "volume": vol_s,
            },
            index=df.index,
        )

    if dropna_ohlc:
        out = out.dropna(subset=["open", "high", "low", "close"])
        if len(out) < min_bars:
            return None

    out = ensure_tz_naive_index(out, tz_convert=tz_convert)
    if dedup_index:
        out = out[~out.index.duplicated(keep="last")]
    if sort_index:
        out = out.sort_index()
    return out


def resample_5m_to_15m(
    df_5m: Optional[pd.DataFrame],
    *,
    min_bars: int = 6,
) -> Optional[pd.DataFrame]:
    """Resample a DatetimeIndex 5m OHLCV frame into 15m bars without duplicate caller boilerplate."""
    if (
        df_5m is None
        or getattr(df_5m, "empty", True)
        or not isinstance(df_5m.index, pd.DatetimeIndex)
    ):
        return None
    agg_cols: dict[str, str] = {}
    close_col: Optional[str] = None
    for c_name in df_5m.columns:
        cl = str(c_name).lower()
        if cl == "open":
            agg_cols[c_name] = "first"
        elif cl == "high":
            agg_cols[c_name] = "max"
        elif cl == "low":
            agg_cols[c_name] = "min"
        elif cl == "close":
            agg_cols[c_name] = "last"
            close_col = c_name
        elif cl == "volume":
            agg_cols[c_name] = "sum"
    if close_col is None:
        return None
    out = df_5m.resample("15min").agg(agg_cols).dropna(subset=[close_col])
    return out if len(out) >= min_bars else None
