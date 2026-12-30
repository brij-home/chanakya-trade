"""engine/spread_tco_gate.py — SSOT Multi-Leg Credit-Spread TCO & Penny-Wing Gate.

Shared identically by live/paper `PaperShadowExecutor` and offline `research.gg4_session`
replay so backtest and execution enforce the exact same Apr-2026 STT + Fyers Prime +
exchange tick-spread cost discipline.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Optional, Sequence

from config.constants import IST
from config.quant_policy import (
    MIN_SPREAD_SHORT_LEG_PREMIUM,
    get_min_spread_credit_to_tco_ratio,
    get_min_spread_long_wing_premium,
)
from engine.charges import calculate_transaction_charges
from market.instruments import round_to_tick


def estimate_spread_roundtrip_tco_inr(
    legs: Sequence[tuple[float, int, str]],
    *,
    exchange: str,
    trade_date: Optional[date] = None,
    broker: str = "FYERS",
    broker_plan: str = "PRIME",
) -> float:
    """Estimate round-trip brokerage + statutory charges + 1-tick/side spread drag (INR).

    Each item in ``legs`` is ``(price, quantity, open_side)``.
    """
    eff_date = trade_date or datetime.now(IST).date()
    total = 0.0
    for raw_px, raw_qty, raw_side in legs:
        px = round_to_tick(max(0.05, float(raw_px or 0.05)), 0.05, mode="nearest", min_tick=True)
        qty = max(1, int(raw_qty or 1))
        open_side = "BUY" if str(raw_side).upper() == "BUY" else "SELL"
        close_side = "SELL" if open_side == "BUY" else "BUY"
        total += float(
            calculate_transaction_charges(
                price=px,
                quantity=qty,
                segment="OPTIONS",
                side=open_side,
                exchange=exchange,
                broker=broker,
                broker_plan=broker_plan,
                trade_date=eff_date,
            ).total_charges
        )
        total += float(
            calculate_transaction_charges(
                price=px,
                quantity=qty,
                segment="OPTIONS",
                side=close_side,
                exchange=exchange,
                broker=broker,
                broker_plan=broker_plan,
                trade_date=eff_date,
            ).total_charges
        )
        total += 0.05 * qty
    return round(total, 2)


def evaluate_credit_spread_tco_gate(
    legs: Sequence[tuple[float, int, str]],
    *,
    gross_credit_inr: float,
    exchange: str,
    trade_date: Optional[date] = None,
    broker: str = "FYERS",
    broker_plan: str = "PRIME",
    min_ratio: Optional[float] = None,
    min_short_prem: float = MIN_SPREAD_SHORT_LEG_PREMIUM,
    min_long_prem: Optional[float] = None,
    short_leg_labels: Optional[Sequence[str]] = None,
) -> tuple[bool, Optional[str], float, float]:
    """Return ``(passed, skip_reason_or_none, est_rt_tco_inr, credit_to_tco_ratio)``."""
    eff_ratio = float(get_min_spread_credit_to_tco_ratio() if min_ratio is None else min_ratio)
    eff_long_floor = float(
        get_min_spread_long_wing_premium() if min_long_prem is None else min_long_prem
    )
    for idx, (raw_px, _qty, raw_side) in enumerate(legs):
        side_u = str(raw_side).upper()
        px_f = float(raw_px)
        lbl = (
            str(short_leg_labels[idx])
            if short_leg_labels is not None and idx < len(short_leg_labels)
            else f"LEG{idx + 1}"
        )
        if side_u == "SELL" and px_f < float(min_short_prem):
            return (
                False,
                f"SHORT_LEG_BELOW_FLOOR:{lbl}@{px_f:.2f}<{float(min_short_prem):.2f}",
                0.0,
                0.0,
            )
        if side_u == "BUY" and eff_long_floor > 0.0 and px_f < eff_long_floor:
            return (
                False,
                f"LONG_WING_BELOW_FLOOR:{lbl}@{px_f:.2f}<{eff_long_floor:.2f}",
                0.0,
                0.0,
            )
    est_tco = estimate_spread_roundtrip_tco_inr(
        legs,
        exchange=exchange,
        trade_date=trade_date,
        broker=broker,
        broker_plan=broker_plan,
    )
    ratio = (float(gross_credit_inr) / est_tco) if est_tco > 0 else 999.0
    if ratio < eff_ratio:
        return (
            False,
            f"SPREAD_TCO_RATIO_GATE:credit={float(gross_credit_inr):.0f}<{eff_ratio:.1f}x_tco={est_tco:.0f}({ratio:.2f}x)",
            est_tco,
            round(ratio, 4),
        )
    return True, None, est_tco, round(ratio, 4)
