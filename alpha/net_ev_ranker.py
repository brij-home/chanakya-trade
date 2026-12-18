"""
alpha/net_ev_ranker.py
──────────────────────
Unified Net-Expectancy-per-Tail-Risk ranker allowing asymmetric trend setups
(e.g., 35% win-rate at 3.5R) and defined-risk neutral/credit structures
(e.g., 75% win-rate at 0.5R) to compete fairly after realistic statutory costs
(Apr 2026 STT) and live L2 bid-ask + depth-sweep slippage.

Zero-hallucination invariant:
  - Missing ``calibrated_win_prob``, ``expected_win_r``, or ``expected_loss_r``
    strictly yields ``status='UNCALIBRATED'``, ``net_ev_r=0.0``, ``eligible=False``.
  - Never seeds assumed win-rate or payoff priors.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class NetEVEvaluation:
    strategy_id: str
    regime: str
    status: str  # "ELIGIBLE" | "NEGATIVE_EV" | "UNCALIBRATED"
    eligible: bool
    gross_ev_r: Optional[float]
    cost_drag_r: Optional[float]
    net_ev_r: float
    ev_per_tail_risk: float
    reason: str


def evaluate_net_ev_per_tail_risk(
    *,
    strategy_id: str,
    regime: str,
    calibrated_win_prob: Optional[float],
    expected_win_r: Optional[float],
    expected_loss_r: Optional[float],
    cost_drag_r: Optional[float],
    tail_risk_multiple: float = 1.0,
    min_net_ev_r: float = 0.10,
    regime_heat_scalar: float = 1.0,
) -> NetEVEvaluation:
    """Compute net expectancy in R-multiples scaled by tail-risk and regime heat."""
    if (
        calibrated_win_prob is None
        or expected_win_r is None
        or expected_loss_r is None
        or cost_drag_r is None
    ):
        return NetEVEvaluation(
            strategy_id=strategy_id,
            regime=regime,
            status="UNCALIBRATED",
            eligible=False,
            gross_ev_r=None,
            cost_drag_r=cost_drag_r,
            net_ev_r=0.0,
            ev_per_tail_risk=0.0,
            reason="Missing calibrated win probability, payoff distribution, or explicit friction drag.",
        )

    p_win = max(0.0, min(1.0, float(calibrated_win_prob)))
    win_r = max(0.0, float(expected_win_r))
    loss_r = max(0.0, float(expected_loss_r))
    friction_r = max(0.0, float(cost_drag_r))
    tail_mult = max(0.5, float(tail_risk_multiple))
    heat = max(0.0, min(1.0, float(regime_heat_scalar)))

    gross_ev = (p_win * win_r) - ((1.0 - p_win) * loss_r)
    net_ev = gross_ev - friction_r
    score = (net_ev / tail_mult) * heat
    ok = net_ev >= float(min_net_ev_r) and heat > 0.0

    return NetEVEvaluation(
        strategy_id=strategy_id,
        regime=regime,
        status="ELIGIBLE" if ok else "NEGATIVE_EV",
        eligible=ok,
        gross_ev_r=round(gross_ev, 4),
        cost_drag_r=round(friction_r, 4),
        net_ev_r=round(net_ev, 4),
        ev_per_tail_risk=round(score, 4),
        reason=(
            f"Net EV {net_ev:+.3f}R (gross {gross_ev:+.3f}R - friction {friction_r:.3f}R), "
            f"EV/tail={score:+.3f} at regime heat {heat:.2f}x."
        ),
    )


def rank_candidates_by_net_ev(candidates: list[NetEVEvaluation]) -> list[NetEVEvaluation]:
    """Return eligible candidates sorted descending by EV-per-tail-risk."""
    return sorted(
        [c for c in candidates if c.eligible],
        key=lambda c: c.ev_per_tail_risk,
        reverse=True,
    )
