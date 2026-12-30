"""
alpha/vrp.py
────────────
Phase 3 Volatility Risk Premium (VRP) Alpha Sleeve.

Strictly honest provenance & ZERO_FUTURES_POLICY compliant:
- Returns status="UNAVAILABLE" if live/chain IV or historical bars are missing.
- Expresses VRP trades exclusively via defined-risk Options structures
  (`IRON_CONDOR` when VRP is richly positive in non-shock regimes;
   `DEBIT_SPREAD` when IV is cheap relative to realized volatility).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class VRPSleeveSignal:
    symbol: str
    status: str  # "ACTIVE" | "NEUTRAL" | "UNAVAILABLE"
    structure: str  # "IRON_CONDOR" | "DEBIT_SPREAD" | "NO_TRADE"
    vehicle: str  # Strictly "NFO:OPT" / "BFO:OPT"
    iv_atm_30d: Optional[float]
    rv_20d: Optional[float]
    vrp_spread: Optional[float]
    term_slope: Optional[float]
    iv_skew_25d: Optional[float]
    edge_score: float
    rationale: str


def extract_atm_iv(
    chain_contracts: Optional[list],
    spot: float,
    *,
    expiry_date: Optional[str] = None,
    fallback_iv: Optional[float] = None,
) -> Optional[float]:
    """Return robust median ATM implied volatility (%) near spot without OTM wing distortion."""
    if not chain_contracts:
        return float(fallback_iv) if fallback_iv is not None and float(fallback_iv) > 0 else None

    rows: list[tuple[float, float]] = []
    all_ivs: list[float] = []
    exp_filter = str(expiry_date or "").strip()
    for c in chain_contracts:
        raw_iv = c.get("iv") if isinstance(c, dict) else getattr(c, "iv", None)
        if raw_iv is None:
            continue
        try:
            iv_val = float(raw_iv)
        except (TypeError, ValueError):
            continue
        if iv_val <= 0 or not np.isfinite(iv_val):
            continue
        norm_iv = iv_val * 100.0 if iv_val < 1.5 else iv_val
        all_ivs.append(norm_iv)

        c_exp = str(
            (c.get("expiry") if isinstance(c, dict) else getattr(c, "expiry", None)) or ""
        ).strip()
        if exp_filter and c_exp and c_exp != exp_filter:
            continue

        raw_k = c.get("strike") if isinstance(c, dict) else getattr(c, "strike", None)
        try:
            k_val = float(raw_k) if raw_k is not None else 0.0
        except (TypeError, ValueError):
            k_val = 0.0
        if spot > 0 and k_val > 0:
            dist = abs(k_val - float(spot)) / float(spot)
            rows.append((dist, norm_iv))

    if rows:
        rows.sort(key=lambda item: item[0])
        near = [iv for dist, iv in rows if dist <= 0.025]
        pool = near[:6] if len(near) >= 2 else [iv for _, iv in rows[:6]]
        if pool:
            return round(float(np.median(pool)), 3)

    if all_ivs:
        return round(float(np.median(all_ivs)), 3)
    return float(fallback_iv) if fallback_iv is not None and float(fallback_iv) > 0 else None


def compute_realized_vol_20d(bars_df: Optional[pd.DataFrame]) -> Optional[float]:
    """Compute causal annualized close-to-close realized volatility (%) over last 20 bars."""
    if bars_df is None or len(bars_df) < 21:
        return None
    cols = {str(c).lower(): c for c in bars_df.columns}
    if "close" not in cols:
        return None
    close = pd.to_numeric(bars_df[cols["close"]], errors="coerce").dropna().astype(float)
    if len(close) < 21:
        return None
    log_rets = np.log(close / close.shift(1)).dropna().tail(20)
    if len(log_rets) < 15:
        return None
    from alpha.regime_hmm import infer_annualization_factor

    ann_factor = infer_annualization_factor(close.index)
    rv = float(log_rets.std(ddof=1) * np.sqrt(ann_factor) * 100.0)
    return round(rv, 3) if np.isfinite(rv) and rv > 0 else None


def evaluate_vrp_sleeve(
    *,
    symbol: str,
    bars_df: Optional[pd.DataFrame],
    iv_atm_30d: Optional[float],
    iv_7d: Optional[float] = None,
    iv_skew_25d: Optional[float] = None,
    regime: str = "BALANCED_CHOP",
    min_short_vol_vrp: float = 3.0,
    max_long_vol_vrp: float = -2.0,
    exchange: str = "NFO",
) -> VRPSleeveSignal:
    """Evaluate causal VRP sleeve cleanly for defined-risk Indian index/stock options."""
    sym = str(symbol or "").upper().strip()
    exch_opt = (
        "BFO:OPT"
        if (exchange.upper() in ("BFO", "BSE") or sym in ("SENSEX", "BANKEX"))
        else "NFO:OPT"
    )

    rv_20d = compute_realized_vol_20d(bars_df)
    if (
        iv_atm_30d is None
        or not np.isfinite(iv_atm_30d)
        or float(iv_atm_30d) <= 0
        or rv_20d is None
    ):
        return VRPSleeveSignal(
            symbol=sym,
            status="UNAVAILABLE",
            structure="NO_TRADE",
            vehicle=exch_opt,
            iv_atm_30d=float(iv_atm_30d) if iv_atm_30d is not None else None,
            rv_20d=rv_20d,
            vrp_spread=None,
            term_slope=None,
            iv_skew_25d=float(iv_skew_25d) if iv_skew_25d is not None else None,
            edge_score=0.0,
            rationale="Missing honest ATM IV or >= 21 historical bars for RV20 calculation.",
        )

    iv_val = float(iv_atm_30d)
    vrp = round(iv_val - rv_20d, 3)
    slope = round(float(iv_7d) - iv_val, 3) if (iv_7d is not None and np.isfinite(iv_7d)) else None
    reg_u = str(regime or "BALANCED_CHOP").upper().strip()

    if reg_u == "MACRO_SHOCK":
        return VRPSleeveSignal(
            symbol=sym,
            status="NEUTRAL",
            structure="DEBIT_SPREAD" if vrp < 0 else "NO_TRADE",
            vehicle=exch_opt,
            iv_atm_30d=round(iv_val, 3),
            rv_20d=rv_20d,
            vrp_spread=vrp,
            term_slope=slope,
            iv_skew_25d=iv_skew_25d,
            edge_score=0.35 if vrp < 0 else 0.0,
            rationale=f"MACRO_SHOCK blocks short-vol Iron Condor carry (VRP={vrp:+.2f} pts).",
        )

    if vrp >= min_short_vol_vrp and reg_u in ("BALANCED_CHOP", "VOLATILITY_EXPANSION_EXPIRY"):
        score = float(np.clip(0.50 + (vrp - min_short_vol_vrp) * 0.06, 0.50, 0.95))
        return VRPSleeveSignal(
            symbol=sym,
            status="ACTIVE",
            structure="IRON_CONDOR",
            vehicle=exch_opt,
            iv_atm_30d=round(iv_val, 3),
            rv_20d=rv_20d,
            vrp_spread=vrp,
            term_slope=slope,
            iv_skew_25d=iv_skew_25d,
            edge_score=round(score, 4),
            rationale=f"Positive VRP carry ({iv_val:.1f}% IV vs {rv_20d:.1f}% RV, +{vrp:.2f} pts) favors defined-risk Iron Condor.",
        )

    if vrp <= max_long_vol_vrp:
        score = float(np.clip(0.50 + abs(vrp - max_long_vol_vrp) * 0.06, 0.50, 0.92))
        return VRPSleeveSignal(
            symbol=sym,
            status="ACTIVE",
            structure="DEBIT_SPREAD",
            vehicle=exch_opt,
            iv_atm_30d=round(iv_val, 3),
            rv_20d=rv_20d,
            vrp_spread=vrp,
            term_slope=slope,
            iv_skew_25d=iv_skew_25d,
            edge_score=round(score, 4),
            rationale=f"Negative VRP ({iv_val:.1f}% IV < {rv_20d:.1f}% RV, {vrp:.2f} pts) indicates underpriced options -> Debit Spread.",
        )

    return VRPSleeveSignal(
        symbol=sym,
        status="NEUTRAL",
        structure="NO_TRADE",
        vehicle=exch_opt,
        iv_atm_30d=round(iv_val, 3),
        rv_20d=rv_20d,
        vrp_spread=vrp,
        term_slope=slope,
        iv_skew_25d=iv_skew_25d,
        edge_score=0.0,
        rationale=f"VRP inside neutral band ({vrp:+.2f} pts).",
    )


def recommend_vrp_vehicle(
    vrp_spread: Optional[float],
    *,
    is_monthly_only: bool = False,
    credit_min_vrp: float = 0.50,
    debit_max_vrp: float = -0.30,
) -> dict[str, object]:
    """Advisory vehicle routing tag from IV-RV spread (fail-closed on unavailable VRP)."""
    if vrp_spread is None or not np.isfinite(float(vrp_spread)):
        return {
            "bias": "UNAVAILABLE",
            "preferred_vehicle": "UNAVAILABLE",
            "limit_only_required": bool(is_monthly_only),
            "advisory_only": True,
        }
    v = float(vrp_spread)
    if v >= float(credit_min_vrp):
        bias, vehicle = "CREDIT_OR_FLY_FAVORED", "DEFINED_RISK_CREDIT_OR_FLY"
    elif v <= float(debit_max_vrp):
        bias, vehicle = "DEBIT_OR_CONVEX_FAVORED", "DEFINED_RISK_DEBIT_SPREAD"
    else:
        bias, vehicle = "NEUTRAL_BALANCED", "REGIME_DEPENDENT_SPREAD"
    return {
        "bias": bias,
        "preferred_vehicle": vehicle,
        "vrp_spread": round(v, 3),
        "limit_only_required": bool(is_monthly_only),
        "advisory_only": True,
    }
