"""
engine/market_data_bus.py
─────────────────────────
Unified Cache-First Market Data Bus for Detectors & Scanners.

Read order (strictly cache-first with write-back on miss):
  - OHLCV: Cycle `ohlcv_map` -> `MarketMatrix` RAM -> SQLite `eod_store` (daily)
           -> single-flight `market.history.get_ohlcv` (writes back to `ohlcv_map` + `MarketMatrix`).
  - Chains: Cycle `chains_map` -> `OptionsChainManager.get_cached_chain`
            -> single-flight `market.options.get_options_chain` (writes back to `chains_map`).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from engine.alert_identity import canonical_alert_symbol
from market.ohlcv_utils import pick_ohlcv_from_map, resample_5m_to_15m

logger = logging.getLogger("engine.market_data_bus")

_TF_MAP: dict[str, tuple[str, str]] = {
    "1m": ("1m", "1minute"),
    "1min": ("1m", "1minute"),
    "1minute": ("1m", "1minute"),
    "minute": ("1m", "1minute"),
    "3m": ("3m", "3minute"),
    "3min": ("3m", "3minute"),
    "3minute": ("3m", "3minute"),
    "5m": ("5m", "5minute"),
    "5min": ("5m", "5minute"),
    "5minute": ("5m", "5minute"),
    "15m": ("15m", "15minute"),
    "15min": ("15m", "15minute"),
    "15minute": ("15m", "15minute"),
    "day": ("day", "day"),
    "1d": ("day", "day"),
    "daily": ("day", "day"),
}


def get_ohlcv_cached_first(
    symbol: str,
    *,
    exchange: str = "NSE",
    interval: str = "5m",
    days: int = 3,
    min_bars: int = 1,
    ohlcv_map: Optional[dict[str, Any]] = None,
    allow_rest_fallback: bool = True,
    include_live_candle: bool = True,
) -> Any:
    """Return OHLCV from cycle cache / MarketMatrix / EOD store first, fetching + caching on miss."""
    clean = canonical_alert_symbol(symbol).upper()
    iv_norm = str(interval or "5m").lower().strip()
    tf_alias, hist_interval = _TF_MAP.get(iv_norm, (iv_norm, iv_norm))

    # 1. Cycle snapshot map (O(1) RAM)
    if ohlcv_map is not None:
        keys = [
            f"{symbol}:{tf_alias}",
            f"{clean}:{tf_alias}",
            f"{clean}:{iv_norm}",
            f"{exchange}:{clean}:{tf_alias}",
        ]
        if tf_alias == "day":
            keys.extend([clean, f"{exchange}:{clean}", f"NSE:{clean}"])
        hit = pick_ohlcv_from_map(ohlcv_map, *keys)
        if hit is not None and len(hit) >= min_bars:
            return hit

        if tf_alias == "15m":
            df_5m_hit = pick_ohlcv_from_map(
                ohlcv_map, f"{symbol}:5m", f"{clean}:5m", f"{exchange}:{clean}:5m"
            )
            df_15_res = resample_5m_to_15m(df_5m_hit, min_bars=min_bars)
            if df_15_res is not None:
                ohlcv_map[f"{clean}:15m"] = df_15_res
                return df_15_res

    # 2. In-RAM MarketMatrix (for intraday bars)
    if tf_alias in ("1m", "3m", "5m", "15m"):
        try:
            from engine.market_matrix import get_market_matrix
            from market.ohlcv_utils import is_intraday_ohlcv_fresh

            mm = get_market_matrix()
            mm_df = mm.get_candles_df(clean, timeframe=tf_alias, limit=max(30, int(days) * 75))
            if (
                mm_df is not None
                and len(mm_df) >= min_bars
                and is_intraday_ohlcv_fresh(mm_df, interval=hist_interval, exchange=exchange)
            ):
                if ohlcv_map is not None:
                    ohlcv_map.setdefault(f"{clean}:{tf_alias}", mm_df)
                return mm_df
            if tf_alias == "15m":
                mm_5m = mm.get_candles_df(clean, timeframe="5m", limit=max(60, int(days) * 75))
                if mm_5m is not None and is_intraday_ohlcv_fresh(
                    mm_5m, interval="5minute", exchange=exchange
                ):
                    mm_15 = resample_5m_to_15m(mm_5m, min_bars=min_bars)
                    if mm_15 is not None and len(mm_15) >= min_bars:
                        if ohlcv_map is not None:
                            ohlcv_map.setdefault(f"{clean}:15m", mm_15)
                        return mm_15
        except Exception as exc_mm:
            logger.debug("[MarketDataBus] MarketMatrix lookup skipped for %s: %s", clean, exc_mm)

    # 3. Local SQLite EOD store (for daily bars, 0 REST)
    if tf_alias == "day":
        try:
            from engine.eod_store import get_cached_ohlcv_batch

            cached_d = get_cached_ohlcv_batch([clean], days=days) or {}
            df_d = cached_d.get(clean)
            if df_d is not None and len(df_d) >= min_bars:
                if ohlcv_map is not None:
                    ohlcv_map.setdefault(f"{clean}:day", df_d)
                return df_d
        except Exception as exc_eod:
            logger.debug("[MarketDataBus] EOD cache lookup skipped for %s: %s", clean, exc_eod)

    if not allow_rest_fallback:
        return None

    # 4. Centralized fetch with write-back to cycle map + MarketMatrix
    try:
        from market.history import get_ohlcv

        try:
            df_fetched = get_ohlcv(
                symbol,
                exchange=exchange,
                interval=hist_interval,
                days=days,
                include_live_candle=include_live_candle,
                copy=False,
            )
        except TypeError:
            try:
                df_fetched = get_ohlcv(
                    symbol,
                    exchange=exchange,
                    interval=hist_interval,
                    days=days,
                    include_live_candle=include_live_candle,
                )
            except TypeError:
                df_fetched = get_ohlcv(
                    symbol,
                    exchange=exchange,
                    interval=hist_interval,
                    days=days,
                )
        if df_fetched is not None and len(df_fetched) > 0:
            if ohlcv_map is not None:
                ohlcv_map[f"{clean}:{tf_alias}"] = df_fetched
            if tf_alias in ("1m", "3m", "5m", "15m"):
                try:
                    from engine.market_matrix import get_market_matrix

                    get_market_matrix().seed_historical_candles(
                        clean, tf_alias, df_fetched, merge=True
                    )
                except Exception as exc_seed:
                    logger.debug(
                        "[MarketDataBus] MarketMatrix write-back skipped for %s: %s",
                        clean,
                        exc_seed,
                    )
        return df_fetched
    except Exception as exc_hist:
        logger.debug("[MarketDataBus] History fetch failed for %s: %s", clean, exc_hist)
        return None


def _coerce_contracts(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if hasattr(raw, "contracts"):
        return list(getattr(raw, "contracts") or [])
    return list(raw) if isinstance(raw, (list, tuple, set)) else []


def get_chain_cached_first(
    symbol: str,
    *,
    chains_map: Optional[dict[str, Any]] = None,
    allow_rest_fallback: bool = True,
    max_age_sec: Optional[float] = None,
) -> list[Any]:
    """Return option chain from cycle `chains_map` -> `oc_manager` RAM -> single-flight fetch."""
    clean = canonical_alert_symbol(symbol).upper()
    if chains_map is not None:
        cached_m = _coerce_contracts(chains_map.get(symbol) or chains_map.get(clean))
        if cached_m:
            return cached_m

    try:
        from market.oc_manager import get_oc_manager

        ocm = get_oc_manager()
        raw_ocm = (
            ocm.get_cached_chain(clean)
            if max_age_sec is None
            else ocm.get_cached_chain(clean, max_age_sec=max_age_sec)
        )
        ocm_chain = _coerce_contracts(raw_ocm)
        if ocm_chain:
            if chains_map is not None:
                chains_map[symbol] = ocm_chain
                chains_map[clean] = ocm_chain
            return ocm_chain
    except Exception as exc_ocm:
        logger.debug("[MarketDataBus] OCM cache lookup skipped for %s: %s", clean, exc_ocm)

    if not allow_rest_fallback:
        return []

    try:
        from market.options import get_options_chain

        fetched = _coerce_contracts(get_options_chain(symbol))
        if fetched and chains_map is not None:
            chains_map[symbol] = fetched
            chains_map[clean] = fetched
        return fetched
    except Exception as exc_opt:
        logger.debug("[MarketDataBus] Option chain fetch failed for %s: %s", clean, exc_opt)
        return []
