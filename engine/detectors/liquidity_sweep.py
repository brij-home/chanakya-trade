"""engine/detectors/liquidity_sweep.py — Facade delegating to ``unified_sweep`` SSOT."""

from __future__ import annotations

import logging
from datetime import date
from typing import Optional

import pandas as pd

from engine.alert_model import AutoAlert
from engine.detectors.unified_sweep import calc_wilder_atr, detect_unified_liquidity_sweep
from engine.option_resolver import resolve_option_contract

logger = logging.getLogger("chanakya.detectors.liquidity_sweep")


def _calc_atr(df: pd.DataFrame, period: int = 14) -> float:
    """Computes canonical Wilder ATR via ``analysis.technical`` SSOT."""
    return calc_wilder_atr(df, period=period)


def _get_order_book_imbalance_hint(symbol: str) -> Optional[float]:
    """Inspect Fyers TBT 50-level Depth Order Book Imbalance if available."""
    try:
        from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol

        tradable = resolve_tradable_tbt_symbol(symbol) or symbol
        depth = fyers_tbt_manager.get_50_depth(tradable, allow_rest_fallback=False)
        if isinstance(depth, dict) and depth.get("status") not in (
            "UNAVAILABLE",
            "STALE",
            "ERROR",
            None,
        ):
            obi = depth.get("obi_50")
            if obi is not None:
                return float(obi)
    except Exception as exc_obi:
        logger.debug("[liquidity_sweep] TBT OBI check skipped: %s", exc_obi)
    return None


def detect_predator_liquidity_sweep(
    symbol: str,
    df: pd.DataFrame,
    ltp: Optional[float] = None,
    vwap: Optional[float] = None,
    exchange: str = "NSE",
    rvol: float = 1.0,
    obi_50: Optional[float] = None,
    session_date: Optional[date] = None,
    time_horizon: str = "INTRADAY",
    pdh: Optional[float] = None,
    pdl: Optional[float] = None,
    change_pct: Optional[float] = None,
) -> Optional[AutoAlert]:
    """Thin backward-compatible facade over ``detect_unified_liquidity_sweep``."""
    return detect_unified_liquidity_sweep(
        symbol=symbol,
        df=df,
        mode="PREDATOR_SWEEP",
        ltp=ltp,
        vwap=vwap,
        exchange=exchange,
        rvol=rvol,
        obi_50=obi_50,
        session_date=session_date,
        time_horizon=time_horizon,
        pdh=pdh,
        pdl=pdl,
        change_pct=change_pct,
        atr_fn=_calc_atr,
        option_resolver_fn=resolve_option_contract,
        obi_hint_fn=_get_order_book_imbalance_hint,
    )
