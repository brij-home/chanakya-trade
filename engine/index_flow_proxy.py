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
    if not (is_index_symbol(clean) or clean == "NIFTYNXT50"):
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
            if isinstance(lead, dict) and lead.get("status") == "CAS_FROZEN":
                meta["constituent_status"] = "CAS_FROZEN"
                meta["constituent_cas_frozen"] = True
                meta["constituent_direction"] = "NEUTRAL"
            elif isinstance(lead, dict) and lead.get("status") == "AVAILABLE":
                meta["constituent_status"] = "AVAILABLE"
                meta["constituent_imbalance_score"] = lead.get("weighted_impulse_pct")
                meta["constituent_direction"] = str(lead.get("lead_bias") or "NEUTRAL").upper()
                meta["constituent_breadth_pct"] = lead.get("bullish_vwap_weight_pct")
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
                prov_vals = (
                    [str(x) for x in ram_fut["delta_provenance"].tolist()]
                    if "delta_provenance" in ram_fut.columns
                    else []
                )
                has_tick_cvd = (
                    "delta" in ram_fut.columns
                    and bool(prov_vals)
                    and all(x == "REAL_TICK_CVD" for x in prov_vals)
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
                    try:
                        from engine.market_matrix import get_market_matrix

                        get_market_matrix().seed_historical_candles(
                            fut_sym, timeframe, hist_f, merge=True
                        )
                    except Exception as e_wb:
                        logger.debug(f"[IndexFlowProxy] MarketMatrix write-back skipped: {e_wb}")
        except Exception as e_hist:
            logger.debug(f"[IndexFlowProxy] Futures OHLCV fetch skipped for {fut_sym}: {e_hist}")

    if fut_df is not None and not fut_df.empty:
        # Align futures volume / delta onto spot bars strictly backward (as-of, no look-ahead)
        if spot_bars is None or spot_bars.empty:
            return fut_df, fut_source, meta

        merged = spot_bars.copy()
        f_cols = {str(c).lower(): c for c in fut_df.columns}
        v_col_f = f_cols.get("volume", "volume")
        from market.ohlcv_utils import ensure_tz_naive_index

        fut_sorted = ensure_tz_naive_index(fut_df.sort_index(), tz_convert="Asia/Kolkata")
        merged = ensure_tz_naive_index(merged, tz_convert="Asia/Kolkata")

        # Strictly backward as-of alignment (never method="nearest" or positional fallback)
        tol = pd.Timedelta(minutes=5)
        aligned_vol = fut_sorted[v_col_f].reindex(merged.index, method="ffill", tolerance=tol)
        valid_bars = int(aligned_vol.notna().sum())
        total_bars = len(merged)
        cov_ratio = round(valid_bars / total_bars, 4) if total_bars > 0 else 0.0
        meta["futures_coverage_ratio"] = cov_ratio
        meta["futures_missing_bars"] = max(0, total_bars - valid_bars)

        if valid_bars == 0 or cov_ratio < 0.70:
            meta["futures_alignment_status"] = "UNAVAILABLE_INSUFFICIENT_ASOF_COVERAGE"
            if meta.get("constituent_imbalance_score") is not None:
                return spot_bars, "CONSTITUENT_BASKET_ONLY_NO_BAR_VOLUME", meta
            return spot_bars, "UNAVAILABLE", meta

        # Preserve NaN for missing bars (do not coerce absent volume/delta to 0.0)
        merged["volume"] = aligned_vol.to_numpy(dtype=float)
        merged["flow_asof_available"] = aligned_vol.notna().to_numpy(dtype=bool)
        for extra_c in ("delta", "buy_volume", "sell_volume", "cvd"):
            if extra_c in f_cols:
                aligned = fut_sorted[f_cols[extra_c]].reindex(
                    merged.index, method="ffill", tolerance=tol
                )
                merged[extra_c] = aligned.to_numpy(dtype=float)
        if float(aligned_vol.dropna().sum()) > 0:
            if fut_source == "FUTURES_REAL_TICK_CVD" and cov_ratio == 1.0:
                prov = "FUTURES_REAL_TICK_CVD"
            elif fut_source == "FUTURES_REAL_TICK_CVD":
                prov = "FUTURES_PARTIAL_TICK_CVD_PROXY"
            else:
                prov = "FUTURES_AND_CONSTITUENT_PROXY"
            return merged, prov, meta

    if meta.get("constituent_imbalance_score") is not None:
        return spot_bars, "CONSTITUENT_BASKET_ONLY_NO_BAR_VOLUME", meta

    return spot_bars, "UNAVAILABLE", meta


def get_index_flow_proxy(
    symbol: str,
    *,
    timeframe: str = "5m",
    spot_bars: Optional[pd.DataFrame] = None,
    quotes_map: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Read-only structured summary adapter for AI tools and diagnostics."""
    clean = canonical_alert_symbol(symbol).upper()
    df_out, prov, meta = resolve_index_flow_dataframe(
        clean,
        spot_bars,
        timeframe=timeframe,
        quotes_map=quotes_map,
        allow_rest_futures=False,
    )
    if df_out is None or df_out.empty or prov == "UNAVAILABLE":
        return {
            "status": "UNAVAILABLE",
            "symbol": clean,
            "timeframe": timeframe,
            "provenance": prov,
            **meta,
        }
    cols = {str(c).lower(): c for c in df_out.columns}
    delta_col = cols.get("delta")
    cvd_col = cols.get("cvd")
    vol_col = cols.get("volume")
    latest_delta = (
        round(float(df_out[delta_col].dropna().iloc[-1]), 2)
        if delta_col and not df_out[delta_col].dropna().empty
        else None
    )
    latest_cvd = (
        round(float(df_out[cvd_col].dropna().iloc[-1]), 2)
        if cvd_col and not df_out[cvd_col].dropna().empty
        else None
    )
    latest_vol = (
        round(float(df_out[vol_col].dropna().iloc[-1]), 2)
        if vol_col and not df_out[vol_col].dropna().empty
        else None
    )
    return {
        "status": "AVAILABLE",
        "symbol": clean,
        "timeframe": timeframe,
        "provenance": prov,
        "latest_delta": latest_delta,
        "cvd": latest_cvd,
        "latest_volume": latest_vol,
        **meta,
    }
