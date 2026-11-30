"""
engine/horizon_policy.py — Single Authority for Intraday vs Swing Horizon Specifications
======================================================================================
Centralizes horizon-specific risk, target envelope, option DTE/delta, chase, and
overnight-gap governance across SCALP, INTRADAY, SWING_SHORT, SWING_MID, and POSITIONAL.

Zero Fabrication Guarantee:
  - Missing daily OHLC bars for overnight-gap sizing return status="UNAVAILABLE"
    with neutral size scale 1.0 rather than inventing gap statistics.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class HorizonSpec:
    """Calibrated operational and option-selection parameters for a trading horizon."""

    horizon: str
    is_intraday: bool
    min_dte: int
    preferred_delta_band: tuple[float, float]
    stop_atr_mult: float
    target_cap_mode: str  # "SESSION_ADR_CAPPED" | "MULTI_DAY_ATR"
    holding_days_est: float
    max_chase_atr_mult: float
    rvol_mode: str  # "TOD_INTRADAY" | "DAILY_SMA"
    overnight_gap_haircut: float
    theta_decay_budget_pct: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_HORIZON_SPECS: dict[str, HorizonSpec] = {
    "SCALP": HorizonSpec(
        horizon="SCALP",
        is_intraday=True,
        min_dte=0,
        preferred_delta_band=(0.45, 0.65),
        stop_atr_mult=0.65,
        target_cap_mode="SESSION_ADR_CAPPED",
        holding_days_est=0.20,
        max_chase_atr_mult=0.75,
        rvol_mode="TOD_INTRADAY",
        overnight_gap_haircut=1.0,
        theta_decay_budget_pct=25.0,
    ),
    "INTRADAY": HorizonSpec(
        horizon="INTRADAY",
        is_intraday=True,
        min_dte=0,
        preferred_delta_band=(0.40, 0.58),
        stop_atr_mult=1.0,
        target_cap_mode="SESSION_ADR_CAPPED",
        holding_days_est=0.45,
        max_chase_atr_mult=0.90,
        rvol_mode="TOD_INTRADAY",
        overnight_gap_haircut=1.0,
        theta_decay_budget_pct=25.0,
    ),
    "SWING_SHORT": HorizonSpec(
        horizon="SWING_SHORT",
        is_intraday=False,
        min_dte=5,
        preferred_delta_band=(0.55, 0.78),
        stop_atr_mult=1.5,
        target_cap_mode="MULTI_DAY_ATR",
        holding_days_est=3.0,
        max_chase_atr_mult=1.25,
        rvol_mode="DAILY_SMA",
        overnight_gap_haircut=0.85,
        theta_decay_budget_pct=30.0,
    ),
    "SWING_MID": HorizonSpec(
        horizon="SWING_MID",
        is_intraday=False,
        min_dte=12,
        preferred_delta_band=(0.62, 0.85),
        stop_atr_mult=1.8,
        target_cap_mode="MULTI_DAY_ATR",
        holding_days_est=10.0,
        max_chase_atr_mult=1.40,
        rvol_mode="DAILY_SMA",
        overnight_gap_haircut=0.78,
        theta_decay_budget_pct=35.0,
    ),
    "POSITIONAL": HorizonSpec(
        horizon="POSITIONAL",
        is_intraday=False,
        min_dte=20,
        preferred_delta_band=(0.65, 0.90),
        stop_atr_mult=2.2,
        target_cap_mode="MULTI_DAY_ATR",
        holding_days_est=22.0,
        max_chase_atr_mult=1.60,
        rvol_mode="DAILY_SMA",
        overnight_gap_haircut=0.70,
        theta_decay_budget_pct=40.0,
    ),
}


def resolve_horizon_spec(
    horizon: Optional[str] = None,
    *,
    timeframe: Optional[str] = None,
    alert_type: Optional[str] = None,
) -> HorizonSpec:
    """Resolve canonical HorizonSpec from explicit horizon, timeframe, or alert_type."""
    h_u = str(horizon or "").upper().strip()
    if h_u in _HORIZON_SPECS:
        return _HORIZON_SPECS[h_u]
    if h_u in ("SWING", "BTST", "MULTI_DAY"):
        return _HORIZON_SPECS["SWING_SHORT"]
    if h_u in ("LONG_TERM", "MULTIBAGGER"):
        return _HORIZON_SPECS["POSITIONAL"]

    tf_u = str(timeframe or "").lower().strip()
    if tf_u in ("1m", "3m", "5m"):
        return _HORIZON_SPECS["SCALP"]
    if tf_u in ("15m", "30m", "intraday"):
        return _HORIZON_SPECS["INTRADAY"]
    if tf_u in ("1h", "60m", "2h", "4h"):
        return _HORIZON_SPECS["SWING_SHORT"]
    if tf_u in ("day", "1d", "daily"):
        return _HORIZON_SPECS["SWING_MID"]
    if tf_u in ("week", "1w", "weekly"):
        return _HORIZON_SPECS["POSITIONAL"]

    at_u = str(alert_type or "").upper()
    if any(k in at_u for k in ("SCALP", "GAMMA_UNPIN", "0DTE", "MICRO")):
        return _HORIZON_SPECS["SCALP"]
    if any(k in at_u for k in ("MULTIBAGGER", "COMPOUNDER")):
        return _HORIZON_SPECS["POSITIONAL"]
    if any(k in at_u for k in ("SWING_INFLECTION", "DARVAS", "SMC_OB")) and tf_u == "day":
        return _HORIZON_SPECS["SWING_SHORT"]
    return _HORIZON_SPECS["INTRADAY"]


def compute_overnight_gap_risk(
    df_daily: Optional[pd.DataFrame], lookback: int = 40
) -> dict[str, Any]:
    """Compute causal overnight open-vs-prior-close gap distribution for swing sizing."""
    if df_daily is None or len(df_daily) < 20:
        return {
            "status": "UNAVAILABLE",
            "sample_days": 0,
            "gap_p95_pct": None,
            "gap_median_pct": None,
            "recommended_size_scale": 1.0,
        }
    cols = {str(c).lower(): c for c in df_daily.columns}
    if "open" not in cols or "close" not in cols:
        return {
            "status": "UNAVAILABLE",
            "sample_days": 0,
            "gap_p95_pct": None,
            "gap_median_pct": None,
            "recommended_size_scale": 1.0,
        }

    opens = pd.to_numeric(df_daily[cols["open"]], errors="coerce").astype(float)
    prev_close = pd.to_numeric(df_daily[cols["close"]], errors="coerce").astype(float).shift(1)
    gaps = (
        ((opens - prev_close).abs() / prev_close.clip(lower=1e-6) * 100.0).dropna().tail(lookback)
    )
    if len(gaps) < 15:
        return {
            "status": "UNAVAILABLE",
            "sample_days": int(len(gaps)),
            "gap_p95_pct": None,
            "gap_median_pct": None,
            "recommended_size_scale": 1.0,
        }

    p95 = round(float(np.percentile(gaps.values, 95)), 2)
    med = round(float(np.median(gaps.values)), 2)
    # Haircut sizing proportionally when historical overnight gap exceeds 2.0%
    size_scale = round(min(1.0, max(0.35, 2.0 / max(2.0, p95))), 2)
    return {
        "status": "AVAILABLE",
        "sample_days": int(len(gaps)),
        "gap_p95_pct": p95,
        "gap_median_pct": med,
        "recommended_size_scale": size_scale,
    }
