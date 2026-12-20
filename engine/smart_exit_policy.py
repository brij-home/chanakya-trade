"""engine/smart_exit_policy.py — Unified Institutional Profit-Booking & Exit Policy SSOT.

Complements ``trade_lifecycle_manager.py`` and ``alert_decay_evaluator.py`` without
duplicating milestone tracking. Provides pure, side-effect-free exit decisions:
  1. Regime-conditional opposing OI/structural wall exits (book vs trail squeeze fuel).
  2. Theta-to-risk & structure-scaled option time-stop horizons (never blind 15/20m).
  3. Live IV-crush deterioration check (long options losing vega even if spot stalls).
  4. Post-Dec-7 0DTE 15:00-15:30 IST expiry VWAP convergence tightening using (T_rem/30)^3.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Optional, Sequence

from engine.expiry_vwap_tracker import compute_indicative_expiry_vwap


@dataclass(frozen=True)
class WallExitDecision:
    action: str  # BOOK_50_AT_WALL | TRAIL_THROUGH_WALL | HOLD | UNAVAILABLE
    distance_atr: Optional[float]
    wall_price: Optional[float]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_regime_aware_wall_exit(
    *,
    direction: str,
    spot: float,
    wall_price: Optional[float],
    atr_15m: Optional[float],
    net_gex_regime: str = "UNAVAILABLE",
    wall_oi_change: Optional[float] = None,
    mlofi_aligned: Optional[bool] = None,
    proximity_atr: float = 0.25,
) -> WallExitDecision:
    """Decide whether to scale out 50% at an opposing wall or trail through squeeze fuel."""
    if spot <= 0 or wall_price is None or wall_price <= 0 or atr_15m is None or atr_15m <= 0:
        return WallExitDecision("UNAVAILABLE", None, wall_price, "Missing spot, wall, or ATR.")

    is_bull = str(direction or "BULLISH").upper() in ("BULLISH", "LONG", "BUY")
    dist = (float(wall_price) - float(spot)) if is_bull else (float(spot) - float(wall_price))
    dist_atr = round(dist / float(atr_15m), 3)

    if dist_atr > proximity_atr or dist_atr < -0.50:
        return WallExitDecision("HOLD", dist_atr, float(wall_price), "Price not contesting wall.")

    gex_u = str(net_gex_regime or "UNAVAILABLE").upper()
    oi_unwinding = wall_oi_change is not None and float(wall_oi_change) < 0.0
    if gex_u == "NEGATIVE" and oi_unwinding and mlofi_aligned is not False:
        return WallExitDecision(
            "TRAIL_THROUGH_WALL",
            dist_atr,
            float(wall_price),
            "Negative GEX + unwinding OI writers + non-opposing MLOFI: trail for squeeze fuel.",
        )

    return WallExitDecision(
        "BOOK_50_AT_WALL",
        dist_atr,
        float(wall_price),
        "Opposing liquidity/OI wall contested without confirmed squeeze unwind: scale out 50%.",
    )


def compute_theta_scaled_time_stop_secs(
    *,
    is_0dte: bool,
    is_afternoon_0dte: bool,
    is_spread: bool = False,
    spot_struct_ok: bool = False,
    dte_days: Optional[int] = None,
    theta_per_day: Optional[float] = None,
    unit_risk_pts: Optional[float] = None,
) -> tuple[float, str]:
    """Compute option stagnation horizon scaled by structure, DTE, and theta-to-risk burn."""
    if is_spread:
        # Defined-risk vertical spreads offset most theta drag; allow structural runway.
        return 3600.0, "DEFINED_RISK_SPREAD_RUNWAY"

    if is_afternoon_0dte:
        return 480.0, "0DTE_AFTERNOON_THETA_CLIFF"
    if is_0dte:
        return 600.0, "0DTE_INTRADAY_DECAY"

    # When live theta and initial risk exist, burn rate = fraction of risk lost per 15m
    if (
        theta_per_day is not None
        and unit_risk_pts is not None
        and float(unit_risk_pts) > 0
        and float(theta_per_day) < 0
    ):
        burn_15m = abs(float(theta_per_day)) / 26.0  # ~26 x 15m bars per 6.5h session
        burn_frac_15m = burn_15m / float(unit_risk_pts)
        if burn_frac_15m >= 0.08:
            return 900.0, "HIGH_THETA_BURN_SCRATCH"
        if burn_frac_15m >= 0.04:
            return 1800.0, "MODERATE_THETA_RUNWAY"
        return 3600.0, "LOW_THETA_PATIENT_RUNWAY"

    if dte_days is not None and dte_days >= 3 and spot_struct_ok:
        return 3600.0, "MULTI_DAY_STRUCTURE_RUNWAY"
    if spot_struct_ok:
        return 2100.0, "THETA_STAGNATION"
    return 900.0, "THETA_STAGNATION"


def evaluate_iv_crush_deterioration(
    *,
    entry_iv: Optional[float],
    current_iv: Optional[float],
    pnl_pct: float,
    is_option_buyer: bool = True,
    crush_drop_pct: float = 18.0,
) -> dict[str, Any]:
    """Detect adverse post-event/intraday IV crush eroding a stagnant long option position."""
    if (
        not is_option_buyer
        or entry_iv is None
        or current_iv is None
        or float(entry_iv) <= 0
        or float(current_iv) <= 0
    ):
        return {"triggered": False, "status": "UNAVAILABLE", "iv_drop_pct": None}

    e_iv = float(entry_iv)
    c_iv = float(current_iv)
    drop_pct = ((e_iv - c_iv) / e_iv) * 100.0
    triggered = bool(drop_pct >= float(crush_drop_pct) and float(pnl_pct) <= 0.0)
    return {
        "triggered": triggered,
        "status": "IV_CRUSH_EXIT" if triggered else "OK",
        "iv_drop_pct": round(drop_pct, 2),
        "reason": (
            f"IV dropped {drop_pct:.1f}% ({e_iv:.2f} -> {c_iv:.2f}) while option P&L is {pnl_pct:+.1f}%."
            if triggered
            else "IV stable relative to entry."
        ),
    }


def evaluate_expiry_vwap_exit_tightening(
    underlying: str,
    *,
    samples: Optional[Sequence[tuple[float, float]]] = None,
    live_spot: Optional[float] = None,
    as_of_dt: Optional[datetime] = None,
    is_expiry: bool = True,
    in_profit: bool = False,
) -> dict[str, Any]:
    """Tighten/monetize 0DTE exits as arithmetic 30m settlement variance collapses as (T_rem/30)^3."""
    snap = compute_indicative_expiry_vwap(
        underlying,
        samples=samples,
        live_spot=live_spot,
        as_of_dt=as_of_dt,
        is_expiry=is_expiry,
    )
    if snap.status != "ACTIVE":
        return {"action": "NONE", "snapshot": snap.to_dict()}

    if snap.effective_variance_scale <= 0.037:  # <= 10 min remaining
        return {
            "action": "MONETIZE_PIN" if in_profit else "FLATTEN_PIN_RISK",
            "reason": (
                f"<=10m to expiry settlement ({snap.remaining_minutes:.1f}m left; "
                f"remaining variance scale {snap.effective_variance_scale:.4f})."
            ),
            "snapshot": snap.to_dict(),
        }
    if snap.effective_variance_scale <= 0.125:  # <= 15 min remaining
        return {
            "action": "TIGHTEN_TRAIL",
            "reason": (
                f"Expiry VWAP lock accelerated ({snap.locked_fraction * 100:.0f}% locked; "
                f"variance scale {snap.effective_variance_scale:.4f})."
            ),
            "snapshot": snap.to_dict(),
        }
    return {"action": "HOLD", "snapshot": snap.to_dict()}
