"""engine/detectors/turtle_soup.py — Facade delegating to ``unified_sweep`` SSOT."""

from __future__ import annotations

from datetime import date
from typing import Optional

import pandas as pd

from engine.alert_model import AutoAlert
from engine.detectors.unified_sweep import calc_wilder_atr, detect_unified_liquidity_sweep
from engine.option_resolver import resolve_option_contract


def _calc_atr(df: pd.DataFrame, period: int = 14) -> float:
    """Computes canonical Wilder ATR via ``analysis.technical`` SSOT."""
    return calc_wilder_atr(df, period=period)


def detect_turtle_soup_sweep(
    symbol: str,
    df: pd.DataFrame,
    ltp: Optional[float] = None,
    vwap: Optional[float] = None,
    exchange: str = "NSE",
    rvol: float = 1.0,
    session_date: Optional[date] = None,
    time_horizon: str = "INTRADAY",
    change_pct: Optional[float] = None,
) -> Optional[AutoAlert]:
    """Thin backward-compatible facade over ``detect_unified_liquidity_sweep``."""
    return detect_unified_liquidity_sweep(
        symbol=symbol,
        df=df,
        mode="TURTLE_SOUP_SWEEP",
        ltp=ltp,
        vwap=vwap,
        exchange=exchange,
        rvol=rvol,
        session_date=session_date,
        time_horizon=time_horizon,
        change_pct=change_pct,
        atr_fn=_calc_atr,
        option_resolver_fn=resolve_option_contract,
    )
