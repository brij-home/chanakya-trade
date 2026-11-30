"""
engine/index_flow_proxy.py
──────────────────────────
Read-only Flow & Multi-Bar CVD Proxy for Zero-Volume Spot Indices (NSE/BSE).

Why this module exists:
  Cash spot index feeds (`NSE:NIFTY50-INDEX`, `NSE:NIFTYBANK-INDEX`, `BSE:SENSEX-INDEX`, etc.)
  publish OHLC price updates with `volume == 0` and zero Level-2 depth. Running CVD divergence
  or VSA directly on spot index bars therefore silently evaluates to zero or triggers false
  `NO_DEMAND` / `NO_SUPPLY` states.

Contract compliance (`docs/SAFETY_CONTRACTS.md` & `ZERO_FUTURES_GATE`):
  1. Strictly READ-ONLY telemetry backing Index Options (`CE`/`PE`/Spreads) — NEVER emits
     domestic futures trade signals or orders.
  2. Explicit provenance tagging (`SPOT_SUPPLIED_VOLUME` | `FUTURES_REAL_TICK_CVD` |
     `FUTURES_AND_CONSTITUENT_PROXY` | `CONSTITUENT_BASKET_PROXY` | `UNAVAILABLE`).
  3. Zero fabricated placeholder volumes (`1000.0`). Returns `UNAVAILABLE` if no real futures
     or constituent flow exists.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import pandas as pd

from engine.alert_identity import canonical_alert_symbol
from engine.option_resolver import is_index_symbol

logger = logging.getLogger("engine.index_flow_proxy")


def resolve_front_month_index_future(symbol: str) -> str:
    """Resolve spot index symbol (NSE or BSE) to active near-month Index Future without failing closed incorrectly."""
    clean = canonical_alert_symbol(symbol).upper()
    if not is_index_symbol(clean):
        return ""
    try:
        from market.fyers_tbt_manager import _resolve_index_future

        nse_fut = _resolve_index_future(clean)
        if nse_fut:
            return nse_fut
    except Exception as e_nse:
        logger.debug(f"[IndexFlowProxy] NSE future resolution skipped for {clean}: {e_nse}")

    try:
        from config.constants import IST
        from datetime import datetime
        from market.contract_selection import get_listed_contracts

        now_dt = datetime.now(IST)
        futs = [
            c
            for c in get_listed_contracts(clean, as_of=now_dt)
            if getattr(c, "option_type", "") == "FUT"
        ]
        if futs:
            return str(futs[0].symbol)
    except Exception as e_gen:
        logger.debug(
            f"[IndexFlowProxy] Contract master future resolution skipped for {clean}: {e_gen}"
        )
    return ""


def resolve_index_flow_dataframe(
    symbol: str,
    spot_bars: Optional[pd.DataFrame],
    *,
    timeframe: str = "5m",
    quotes_map: Optional[dict[str, Any]] = None,
    allow_rest_futures: bool = True,
) -> tuple[Optional[pd.DataFrame], str, dict[str, Any]]:
    """
    Returns an augmented OHLCV(+CVD) DataFrame paired with explicit provenance:
      - If `spot_bars` already contains real positive volume, returns it unchanged (`SPOT_SUPPLIED_VOLUME`).
      - For zero-volume spot indices, overlays aligned Front-Month Futures volume/tick-delta from
        RAM `MarketMatrix` (preferred) or `get_ohlcv(fut_sym)` (when allowed), plus read-only
        weighted constituent lead-lag context from `engine.feature_bus`.
    """
    clean = canonical_alert_symbol(symbol).upper()
    meta: dict[str, Any] = {
        "symbol": clean,
        "futures_symbol": None,
        "constituent_imbalance_score": None,
        "constituent_direction": "NEUTRAL",
    }

    if spot_bars is not None and len(spot_bars) > 0:
        cols = {str(c).lower(): c for c in spot_bars.columns}
        if "volume" in cols:
            vol_sum = float(spot_bars[cols["volume"]].astype(float).clip(lower=0.0).sum())
            if vol_sum > 0:
                prov = (
                    "REAL_TICK_CVD"
                    if ("delta" in cols or ("buy_volume" in cols and "sell_volume" in cols))
                    else "SPOT_SUPPLIED_VOLUME"
                )
                return spot_bars, prov, meta

    if not is_index_symbol(clean):
        return spot_bars, "UNAVAILABLE", meta

    # Always inspect weighted constituent basket posture read-only when index is tracked
    try:
        from engine.feature_bus import INDEX_CONSTITUENT_WEIGHTS, compute_constituent_lead_lag

        if clean in INDEX_CONSTITUENT_WEIGHTS:
            lead = compute_constituent_lead_lag(clean, quotes_map=quotes_map)
            if isinstance(lead, dict) and lead.get("status") == "AVAILABLE":
                meta["constituent_imbalance_score"] = lead.get("weighted_move_pct")
                meta["constituent_direction"] = str(lead.get("direction") or "NEUTRAL").upper()
                meta["constituent_breadth_pct"] = lead.get("advancing_weight_pct")
    except Exception as e_ll:
        logger.debug(f"[IndexFlowProxy] Constituent lead-lag note for {clean}: {e_ll}")

    fut_sym = resolve_front_month_index_future(clean)
    meta["futures_symbol"] = fut_sym or None
    fut_df: Optional[pd.DataFrame] = None
    fut_source = ""

    # 1. Zero-latency RAM MarketMatrix tick-delta bars for active front-month Index Future
    if fut_sym:
        try:
            from engine.market_matrix import get_market_matrix

            mm = get_market_matrix()
            ram_fut = mm.get_candles_cvd_df(fut_sym, timeframe=timeframe, limit=120)
            if (ram_fut is None or ram_fut.empty) and fut_sym != clean:
                # Check canonical short key if futures stream keyed under FUT symbol
                short_fut = fut_sym.split(":", 1)[-1]
                ram_fut = mm.get_candles_cvd_df(short_fut, timeframe=timeframe, limit=120)
            if ram_fut is not None and not ram_fut.empty and float(ram_fut["volume"].sum()) > 0:
                fut_df = ram_fut
                has_tick_cvd = (
                    "delta" in ram_fut.columns
                    and "delta_provenance" in ram_fut.columns
                    and any(str(x) == "REAL_TICK_CVD" for x in ram_fut["delta_provenance"])
                )
                fut_source = "FUTURES_REAL_TICK_CVD" if has_tick_cvd else "FUTURES_OHLCV_PROXY"
        except Exception as e_mm:
            logger.debug(f"[IndexFlowProxy] MarketMatrix futures lookup skipped: {e_mm}")

    is_test_env = (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )

    # 2. Historical/Live broker OHLCV fallback for futures (live/production only unless patched)
    if (fut_df is None or fut_df.empty) and fut_sym and allow_rest_futures and not is_test_env:
        try:
            from market.history import get_ohlcv

            exch_fut = "BFO" if clean in ("SENSEX", "BANKEX") else "NFO"
            iv = (
                "5minute"
                if timeframe == "5m"
                else ("15minute" if timeframe == "15m" else timeframe)
            )
            hist_f = get_ohlcv(
                fut_sym, exchange=exch_fut, interval=iv, days=2, include_live_candle=True
            )
            if (
                hist_f is not None
                and not hist_f.empty
                and "volume" in {str(c).lower() for c in hist_f.columns}
            ):
                v_c = "volume" if "volume" in hist_f.columns else "Volume"
                if float(hist_f[v_c].astype(float).sum()) > 0:
                    fut_df = hist_f
                    fut_source = "FUTURES_OHLCV_PROXY"
        except Exception as e_hist:
            logger.debug(f"[IndexFlowProxy] Futures OHLCV fetch skipped for {fut_sym}: {e_hist}")

    if fut_df is not None and not fut_df.empty:
        # Align futures volume / delta onto spot bars if spot_bars given, else use futures directly
        if spot_bars is None or spot_bars.empty:
            return fut_df, fut_source, meta

        merged = spot_bars.copy()
        f_cols = {str(c).lower(): c for c in fut_df.columns}
        v_col_f = f_cols.get("volume", "volume")
        merged_v = fut_df[v_col_f].reindex(
            merged.index, method="nearest", tolerance=pd.Timedelta(minutes=5)
        )
        if merged_v.isna().all() and len(fut_df) == len(merged):
            merged["volume"] = fut_df[v_col_f].to_numpy(dtype=float)
            for extra_c in ("delta", "buy_volume", "sell_volume", "cvd"):
                if extra_c in f_cols:
                    merged[extra_c] = fut_df[f_cols[extra_c]].to_numpy(dtype=float)
        else:
            merged["volume"] = merged_v.fillna(0.0).to_numpy(dtype=float)
            for extra_c in ("delta", "buy_volume", "sell_volume", "cvd"):
                if extra_c in f_cols:
                    aligned = fut_df[f_cols[extra_c]].reindex(
                        merged.index, method="nearest", tolerance=pd.Timedelta(minutes=5)
                    )
                    merged[extra_c] = aligned.fillna(0.0).to_numpy(dtype=float)
        if float(merged["volume"].sum()) > 0:
            prov = (
                "FUTURES_REAL_TICK_CVD"
                if fut_source == "FUTURES_REAL_TICK_CVD"
                else "FUTURES_AND_CONSTITUENT_PROXY"
            )
            return merged, prov, meta

    if meta.get("constituent_imbalance_score") is not None:
        return spot_bars, "CONSTITUENT_BASKET_ONLY_NO_BAR_VOLUME", meta

    return spot_bars, "UNAVAILABLE", meta
