"""
engine/futures_intel.py — Futures Basis, Rolling Z-Score & 4-Quadrant OI+CVD Intel
==================================================================================
Provides read-only futures microstructure intelligence to inform Index & Stock F&O
options setups (strictly ZERO_FUTURES_GATE compliant — never emits standalone futures signals).

Safety & Zero-Fabrication Guarantees:
  - Missing futures prices, OI, or history return status="UNAVAILABLE" / None metrics.
  - Basis Z-score stays None when < 10 historical basis observations exist.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional, Sequence

import numpy as np


@dataclass
class FuturesIntelReport:
    symbol: str
    status: str  # "AVAILABLE" | "UNAVAILABLE"
    spot: float
    futures_ltp: float
    basis_pts: float
    basis_bps: float
    annualized_basis_pct: Optional[float]
    basis_zscore: Optional[float]
    oi_regime_4q: str  # "LONG_BUILDUP" | "SHORT_COVERING" | "SHORT_BUILDUP" | "LONG_UNWINDING" | "NEUTRAL" | "UNAVAILABLE"
    cvd_aligned: Optional[bool]
    crowding_flag: Optional[str]
    rollover_share_pct: Optional[float]
    flags: list[str] = field(default_factory=list)
    summary: str = ""
    provenance: str = "READ_ONLY_FUTURES_CONTEXT"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_futures_basis_intel(
    symbol: str,
    *,
    spot: float,
    futures_ltp: float,
    dte_days: Optional[int] = None,
    historical_basis_bps: Optional[Sequence[float]] = None,
    fut_oi_curr: float = 0.0,
    fut_oi_prev: float = 0.0,
    price_change_pct: float = 0.0,
    cvd_delta: Optional[float] = None,
    next_month_oi: Optional[float] = None,
) -> FuturesIntelReport:
    """Compute Futures Basis, annualized CoC, Basis Z-Score, 4Q OI+CVD regime, and rollover %."""
    if spot <= 0 or futures_ltp <= 0:
        return FuturesIntelReport(
            symbol=symbol,
            status="UNAVAILABLE",
            spot=round(float(spot or 0.0), 2),
            futures_ltp=round(float(futures_ltp or 0.0), 2),
            basis_pts=0.0,
            basis_bps=0.0,
            annualized_basis_pct=None,
            basis_zscore=None,
            oi_regime_4q="UNAVAILABLE",
            cvd_aligned=None,
            crowding_flag=None,
            rollover_share_pct=None,
            summary=f"{symbol} futures basis UNAVAILABLE (missing live spot or futures LTP).",
        )

    basis_pts = round(float(futures_ltp) - float(spot), 2)
    basis_bps = round((basis_pts / float(spot)) * 10_000.0, 2)
    ann_basis: Optional[float] = None
    if dte_days is not None and dte_days > 0:
        ann_basis = round((basis_pts / float(spot)) * (365.0 / float(dte_days)) * 100.0, 2)

    basis_z: Optional[float] = None
    if historical_basis_bps is not None:
        clean_hist = [float(x) for x in historical_basis_bps if np.isfinite(float(x))]
        if len(clean_hist) >= 10:
            mu = float(np.mean(clean_hist))
            sd = float(np.std(clean_hist, ddof=1))
            if sd > 1e-6:
                basis_z = round((basis_bps - mu) / sd, 2)

    flags: list[str] = []
    crowding_flag: Optional[str] = None
    if basis_pts < 0:
        flags.append("FUTURES_BACKWARDATION_DISCOUNT")
    if basis_z is not None:
        if basis_z >= 2.0:
            flags.append("BASIS_PREMIUM_STRETCHED_LONG")
        elif basis_z <= -2.0:
            flags.append("BASIS_DISCOUNT_SQUEEZE_EXTREME")

    # 4-Quadrant Price + OI + CVD Classification
    oi_regime = "NEUTRAL"
    cvd_aligned: Optional[bool] = None
    has_oi = fut_oi_curr > 0 and fut_oi_prev > 0
    oi_chg_pct = ((fut_oi_curr - fut_oi_prev) / fut_oi_prev * 100.0) if has_oi else 0.0

    if not has_oi:
        oi_regime = "UNAVAILABLE"
    elif price_change_pct > 0.10 and oi_chg_pct > 0.50:
        oi_regime = "LONG_BUILDUP"
        if cvd_delta is not None:
            cvd_aligned = cvd_delta > 0
            if cvd_delta <= 0 and (basis_z is not None and basis_z >= 1.8):
                crowding_flag = "SPECULATIVE_LONG_BASIS_TRAP"
                flags.append("SPECULATIVE_LONG_BASIS_TRAP")
    elif price_change_pct > 0.10 and oi_chg_pct < -0.50:
        oi_regime = "SHORT_COVERING"
        if cvd_delta is not None:
            cvd_aligned = cvd_delta > 0
    elif price_change_pct < -0.10 and oi_chg_pct > 0.50:
        oi_regime = "SHORT_BUILDUP"
        if cvd_delta is not None:
            cvd_aligned = cvd_delta < 0
            if cvd_delta >= 0 and basis_pts < 0:
                crowding_flag = "SHORT_SQUEEZE_COIL"
                flags.append("SHORT_SQUEEZE_COIL")
    elif price_change_pct < -0.10 and oi_chg_pct < -0.50:
        oi_regime = "LONG_UNWINDING"
        if cvd_delta is not None:
            cvd_aligned = cvd_delta < 0

    rollover_pct: Optional[float] = None
    if next_month_oi is not None and next_month_oi >= 0 and fut_oi_curr > 0:
        tot_oi = float(fut_oi_curr) + float(next_month_oi)
        if tot_oi > 0:
            rollover_pct = round((float(next_month_oi) / tot_oi) * 100.0, 2)
            if rollover_pct >= 55.0:
                flags.append("ACTIVE_NEXT_MONTH_ROLLOVER")

    return FuturesIntelReport(
        symbol=symbol,
        status="AVAILABLE",
        spot=round(float(spot), 2),
        futures_ltp=round(float(futures_ltp), 2),
        basis_pts=basis_pts,
        basis_bps=basis_bps,
        annualized_basis_pct=ann_basis,
        basis_zscore=basis_z,
        oi_regime_4q=oi_regime,
        cvd_aligned=cvd_aligned,
        crowding_flag=crowding_flag,
        rollover_share_pct=rollover_pct,
        flags=flags,
        summary=(
            f"{symbol} Futures Basis: {basis_pts:+.2f} pts ({basis_bps:+.1f} bps"
            f"{f', Z={basis_z:+.2f}' if basis_z is not None else ''}), OI Regime={oi_regime}"
        ),
    )
