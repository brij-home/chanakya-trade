"""
engine/detectors/index_call_setup.py
──────────────────────────────────────
SMC-Driven Bullish Index Options Detector (thin facade delegating to `index_directional.py`).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from analysis.technical import atr_array  # noqa: F401
from config.constants import FNO_INDEX_ROOTS  # noqa: F401
from engine.alert_model import AutoAlert
from engine.detectors.index_directional import detect_index_directional
from engine.detectors.index_directional_core import (  # noqa: F401
    audit_directional_option_liquidity_and_friction,
    compute_synthetic_spot_anchored_stop,
    dampen_choppy_directional_confidence,
    evaluate_institutional_flow_confluence,
)


def detect_index_call_setup(
    underlying: str,
    spot: float,
    chain: list[Any],
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    prev_day_high: Optional[float] = None,
    prev_day_low: Optional[float] = None,
    prev_week_low: Optional[float] = None,
    ohlcv_5m: Optional[Any] = None,
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
    prev_close: Optional[float] = None,
    quotes_map: Optional[dict[str, Any]] = None,
) -> list[AutoAlert]:
    """Scan for institutional CALL entry setups via unified `detect_index_directional`."""
    return detect_index_directional(
        direction="BULLISH",
        underlying=underlying,
        spot=spot,
        chain=chain,
        vwap=vwap,
        day_high=day_high,
        day_low=day_low,
        prev_day_high=prev_day_high,
        prev_day_low=prev_day_low,
        prev_week_level=prev_week_low,
        ohlcv_5m=ohlcv_5m,
        ref_time=ref_time,
        ignore_time_gate=ignore_time_gate,
        prev_close=prev_close,
        quotes_map=quotes_map,
    )
