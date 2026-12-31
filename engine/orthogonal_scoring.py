"""engine/orthogonal_scoring.py — 6-Pillar Orthogonal Scoring, Structure Router & CB-Last Finalizer.

Eliminates correlated double-counting (RVOL/VWAP/VIX/OBI/RRG scored 5-7x across legacy layers)
by normalizing evidence into 6 strictly orthogonal pillars with:
  - Honest UNAVAILABLE masking (missing pillars are excluded and weights re-normalized—never
    imputed as neutral 0.50).
  - Exact Bull/Bear/Neutral mirror symmetry.
  - Cost-aware option payoff routing (LONG_OPTION vs DEBIT_SPREAD vs DEFINED_RISK_NEUTRAL vs NO_TRADE).
  - Guaranteed CB-last confidence application (no post-CB floor or ratchet can erase probation).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional

from config.quant_policy import (
    MAX_OPTION_RISK_PCT_OF_PREMIUM,
    VIX_ELEVATED_MAX,
    VIX_NORMAL_MAX,
    VPIN_TOXIC_VETO,
    compute_spread_mandate_spot_limit,
)

# Orthogonal pillar weights (sum = 1.00 across all 6 available pillars)
PILLAR_WEIGHTS: dict[str, float] = {
    "structure_location": 0.20,
    "participation_momentum": 0.20,
    "microstructure_flow": 0.20,
    "options_surface": 0.15,
    "cross_asset_breadth": 0.15,
    "event_execution_risk": 0.10,
}


@dataclass(frozen=True)
class OrthogonalScoreReport:
    direction: str
    pillar_scores: dict[str, Optional[float]]
    available_pillars: int
    composite_alignment: Optional[float]  # [-1.0, +1.0] signed directional alignment
    conviction_score: Optional[int]  # 0..100 raw (before CB)
    final_confidence: Optional[int]  # 0..100 strictly after CB multiplier
    cb_multiplier: float
    hard_veto_reason: Optional[str]
    recommended_structure: str  # LONG_OPTION | DEBIT_SPREAD | DEFINED_RISK_NEUTRAL | NO_TRADE
    routing_reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clamp_signed(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    f = float(val)
    if f != f:  # NaN
        return None
    return max(-1.0, min(1.0, f))


def apply_cb_discount_last(raw_confidence: int, cb_multiplier: float) -> int:
    """Apply detector circuit-breaker multiplier strictly LAST (zero post-CB floor override)."""
    m = max(0.0, float(cb_multiplier))
    if m <= 0.0:
        return 0
    if m < 1.0:
        return max(1, min(92, int(round(int(raw_confidence) * m))))
    return max(0, min(99, int(raw_confidence)))


def compute_skew_aware_wing_bias(iv_skew_25d: Optional[float]) -> dict[str, Any]:
    """Derive asymmetric short-delta wing bias from 25d put-minus-call IV skew (Almeida et al.).

    Steep positive skew (rich puts, cheap calls) tilts short-vol structures to sell slightly
    wider/safer calls and harvest elevated put skew rather than blind symmetric deltas.
    """
    if iv_skew_25d is None or (iv_skew_25d != iv_skew_25d):
        return {"skew_regime": "UNAVAILABLE", "call_delta_adj": 0.0, "put_delta_adj": 0.0}
    sk = float(iv_skew_25d)
    if sk >= 3.0:
        return {"skew_regime": "RICH_PUT_SKEW", "call_delta_adj": -0.03, "put_delta_adj": 0.02}
    if sk <= -1.5:
        return {"skew_regime": "UPSIDE_CALL_SKEW", "call_delta_adj": 0.02, "put_delta_adj": -0.03}
    return {"skew_regime": "BALANCED_SKEW", "call_delta_adj": 0.0, "put_delta_adj": 0.0}


def route_optimal_structure(
    *,
    direction: str,
    spot: float,
    spot_sl_distance: Optional[float] = None,
    option_risk_pct: Optional[float] = None,
    live_vix: Optional[float] = None,
    vrp: Optional[float] = None,
    vrp_percentile: Optional[float] = None,
    edge_to_cost_ratio: Optional[float] = None,
    min_edge_to_cost_ratio: float = 4.0,
    is_pullback: bool = False,
    dte: Optional[int] = None,
    net_gex_regime: str = "UNAVAILABLE",
    is_wide_cpr: bool = False,
    bocpd_break: bool = False,
    net_ev_positive: bool = True,
    hard_veto_reason: Optional[str] = None,
) -> tuple[str, str]:
    """Cost-aware option structure router separating direction thesis from option profitability."""
    if hard_veto_reason:
        return "NO_TRADE", hard_veto_reason
    if not net_ev_positive:
        return "NO_TRADE", "NET_EV_NON_POSITIVE_AFTER_COSTS"
    if edge_to_cost_ratio is not None and float(edge_to_cost_ratio) < float(min_edge_to_cost_ratio):
        return (
            "NO_TRADE",
            f"EDGE_TO_COST_{float(edge_to_cost_ratio):.2f}X_BELOW_{float(min_edge_to_cost_ratio):.1f}X",
        )

    dir_u = str(direction or "").upper().strip()
    if dir_u == "NEUTRAL":
        if net_gex_regime == "POSITIVE" and not bocpd_break:
            return "DEFINED_RISK_NEUTRAL", "POSITIVE_GEX_LOW_CHANGEPOINT"
        if is_wide_cpr and not bocpd_break:
            return "DEFINED_RISK_NEUTRAL", "WIDE_CPR_PINNING_REGIME"
        return "NO_TRADE", "NEUTRAL_WITHOUT_PIN_OR_VRP_SUPPORT"

    # Rich VRP directional pullback favors defined-risk CREDIT_VERTICAL (S2 archetype)
    if (
        is_pullback
        and not bocpd_break
        and (
            (vrp_percentile is not None and vrp_percentile >= 65.0)
            or (vrp is not None and vrp >= 2.5)
        )
    ):
        return "CREDIT_VERTICAL", "RICH_VRP_PULLBACK_THETA_CARRY"

    # Directional spread mandate via volatility-normalized spot risk, premium risk, or VIX
    daily_iv = (
        (live_vix / 100.0 / (252.0**0.5)) if (live_vix is not None and live_vix > 0) else None
    )
    spot_lim = (
        compute_spread_mandate_spot_limit(spot, daily_iv_decimal=daily_iv) if spot > 0 else None
    )
    if spot_sl_distance is not None and spot_lim is not None and spot_sl_distance > spot_lim:
        return (
            "DEBIT_SPREAD",
            f"SPOT_SL_{spot_sl_distance:.1f}_EXCEEDS_0.35X_EXP_MOVE_{spot_lim:.1f}",
        )
    if option_risk_pct is not None and option_risk_pct > MAX_OPTION_RISK_PCT_OF_PREMIUM:
        return "DEBIT_SPREAD", f"OPTION_RISK_{option_risk_pct:.1f}PCT_EXCEEDS_28PCT"
    if live_vix is not None and live_vix > VIX_NORMAL_MAX:
        tag = "TAIL_VIX" if live_vix > VIX_ELEVATED_MAX else "ELEVATED_VIX"
        return "DEBIT_SPREAD", f"{tag}_{live_vix:.1f}_IV_CRUSH_PROTECTION"
    if vrp is not None and vrp >= 4.0:
        return "DEBIT_SPREAD", f"RICH_VRP_{vrp:+.1f}_MITIGATE_VEGA_BLEED"
    if dte is not None and dte == 0:
        return "DEBIT_SPREAD", "0DTE_THETA_AND_GAMMA_DEFINED_RISK"

    return "LONG_OPTION", "TIGHT_RISK_LOW_VRP_CONVEX_EXPOSURE"


def compute_orthogonal_score(
    *,
    direction: str,
    structure_location: Optional[float] = None,
    participation_momentum: Optional[float] = None,
    microstructure_flow: Optional[float] = None,
    options_surface: Optional[float] = None,
    cross_asset_breadth: Optional[float] = None,
    event_execution_risk: Optional[float] = None,
    vpin: Optional[float] = None,
    is_event_blocked: bool = False,
    is_fno_banned: bool = False,
    spread_acceptable: bool = True,
    cb_multiplier: float = 1.0,
    spot: float = 0.0,
    spot_sl_distance: Optional[float] = None,
    option_risk_pct: Optional[float] = None,
    live_vix: Optional[float] = None,
    vrp: Optional[float] = None,
    dte: Optional[int] = None,
    net_gex_regime: str = "UNAVAILABLE",
    is_wide_cpr: bool = False,
    bocpd_break: bool = False,
    net_ev_positive: bool = True,
) -> OrthogonalScoreReport:
    """Score a candidate once across 6 orthogonal pillars with strict Bull/Bear mirror symmetry."""
    dir_u = str(direction or "NEUTRAL").upper().strip()
    sign = (
        1.0
        if dir_u in ("BULLISH", "LONG", "BUY")
        else (-1.0 if dir_u in ("BEARISH", "SHORT", "SELL") else 0.0)
    )

    pillars: dict[str, Optional[float]] = {
        "structure_location": _clamp_signed(structure_location),
        "participation_momentum": _clamp_signed(participation_momentum),
        "microstructure_flow": _clamp_signed(microstructure_flow),
        "options_surface": _clamp_signed(options_surface),
        "cross_asset_breadth": _clamp_signed(cross_asset_breadth),
        "event_execution_risk": _clamp_signed(event_execution_risk),
    }

    hard_veto: Optional[str] = None
    if is_fno_banned:
        hard_veto = "FNO_BAN_PERIOD"
    elif is_event_blocked:
        hard_veto = "EVENT_RISK_SHIELD_VETO"
    elif not spread_acceptable:
        hard_veto = "OPTION_SPREAD_UNACCEPTABLE"
    elif vpin is not None and vpin >= VPIN_TOXIC_VETO and dir_u != "NEUTRAL":
        hard_veto = f"TOXIC_VPIN_{vpin:.2f}"

    w_sum = 0.0
    score_sum = 0.0
    avail = 0
    for key, w in PILLAR_WEIGHTS.items():
        val = pillars[key]
        if val is not None:
            w_sum += w
            score_sum += w * val
            avail += 1

    if avail < 2 or w_sum <= 0.0:
        # Never emit high conviction from a single pillar (missing-data renormalization inflation)
        composite: Optional[float] = None
        raw_conf: Optional[int] = None
        final_conf: Optional[int] = None
    else:
        composite = round(score_sum / w_sum, 4)
        # Map directional alignment in [-1, +1] symmetrically to [0, 100]; cap neutral at 80
        if sign != 0.0:
            aligned = composite * sign
            raw_conf = int(round(max(0.0, min(100.0, 50.0 + 45.0 * aligned))))
        else:
            raw_conf = int(round(max(0.0, min(80.0, 50.0 + 30.0 * (1.0 - abs(composite))))))
        final_conf = apply_cb_discount_last(raw_conf, cb_multiplier)

    struct, reason = route_optimal_structure(
        direction=dir_u,
        spot=spot,
        spot_sl_distance=spot_sl_distance,
        option_risk_pct=option_risk_pct,
        live_vix=live_vix,
        vrp=vrp,
        dte=dte,
        net_gex_regime=net_gex_regime,
        is_wide_cpr=is_wide_cpr,
        bocpd_break=bocpd_break,
        net_ev_positive=net_ev_positive,
        hard_veto_reason=hard_veto,
    )

    return OrthogonalScoreReport(
        direction=dir_u,
        pillar_scores=pillars,
        available_pillars=avail,
        composite_alignment=composite,
        conviction_score=raw_conf,
        final_confidence=final_conf,
        cb_multiplier=float(cb_multiplier),
        hard_veto_reason=hard_veto,
        recommended_structure=struct,
        routing_reason=reason,
    )
