"""engine/alert_economics.py — Capital-aware option vehicle & cost-viability evaluator (SSOT).

Designed for manual alert-driven execution across external broker accounts (Fyers, Zerodha,
Flattrade, etc.) without depending on live broker cash balances. Reuses canonical lot sizes
from `market.instruments.get_fno_lot_size` and effective-dated charges from `engine.charges`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Optional

from config.constants import (
    MAX_FRICTION_TO_STOP_RATIO,
    MAX_NAKED_OPTION_SL_PCT,
    MIN_RR_BY_HORIZON,
    get_alert_broker_tariff,
    get_alert_reference_capital_inr,
)
from engine.charges import calculate_transaction_charges
from market.instruments import canonical_symbol, get_fno_lot_size


@dataclass(frozen=True)
class AlertEconomicsVerdict:
    symbol: str
    horizon: str
    capital_inr: float
    broker_tariff: str
    lot_size: int
    one_r_budget_inr: float
    single_lot_risk_inr: float
    roundtrip_charges_inr: float
    estimated_slippage_inr: float
    total_friction_inr: float
    friction_to_stop_ratio: float
    min_required_rr: float
    recommended_vehicle: (
        str  # NAKED_OPTION | DEFINED_RISK_SPREAD | STALK_PULLBACK | NO_TRADE_ECONOMICS
    )
    viable: bool
    reason: str
    exit_policy: str = "FIXED_2R_NO_SCALE"
    exit_target_r: float = 2.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_roundtrip_charges(
    option_premium: float,
    lot_size: int,
    exchange: str,
    tariff: str,
    trade_date: Optional[date],
    legs: int = 1,
) -> float:
    broker_arg = "flattrade" if tariff == "FLATTRADE" else "fyers"
    plan_arg = None if tariff == "FLATTRADE" else tariff
    buy_leg = calculate_transaction_charges(
        price=option_premium,
        quantity=lot_size,
        segment="OPTIONS",
        side="BUY",
        exchange=exchange,
        broker=broker_arg,
        broker_plan=plan_arg,
        trade_date=trade_date,
    )
    sell_leg = calculate_transaction_charges(
        price=option_premium,
        quantity=lot_size,
        segment="OPTIONS",
        side="SELL",
        exchange=exchange,
        broker=broker_arg,
        broker_plan=plan_arg,
        trade_date=trade_date,
    )
    return round(float(buy_leg.total_charges + sell_leg.total_charges) * max(1, int(legs)), 2)


def evaluate_option_vehicle_economics(
    symbol: str,
    option_premium: float,
    option_sl_pts: float,
    *,
    horizon: str = "INTRADAY",
    expiry_date: Optional[date] = None,
    trade_date: Optional[date] = None,
    vix: Optional[float] = None,
    dte: Optional[int] = None,
    capital_inr: Optional[float] = None,
    broker_tariff: Optional[str] = None,
    max_risk_pct: Optional[float] = None,
    spread_max_risk_inr: Optional[float] = None,
    estimated_slippage_pts_rt: float = 2.0,
) -> AlertEconomicsVerdict:
    """Select viable option vehicle strictly respecting reference capital, lot size, and Apr-2026 STT."""
    clean = canonical_symbol(symbol).upper()
    exch = "BFO" if clean in ("SENSEX", "BANKEX") else "NFO"
    hz = str(horizon or "INTRADAY").upper().strip()
    cap = (
        float(capital_inr) if capital_inr and capital_inr > 0 else get_alert_reference_capital_inr()
    )
    tariff = (broker_tariff or get_alert_broker_tariff()).upper().strip()
    lot_size = int(get_fno_lot_size(clean, expiry_date=expiry_date))

    risk_pct = (
        float(max_risk_pct)
        if max_risk_pct and max_risk_pct > 0
        else (0.015 if hz in ("SWING", "POSITIONAL") else 0.01)
    )
    one_r_budget = round(cap * risk_pct, 2)

    if option_premium <= 0 or option_sl_pts <= 0 or lot_size <= 0:
        return AlertEconomicsVerdict(
            symbol=clean,
            horizon=hz,
            capital_inr=cap,
            broker_tariff=tariff,
            lot_size=max(0, lot_size),
            one_r_budget_inr=one_r_budget,
            single_lot_risk_inr=0.0,
            roundtrip_charges_inr=0.0,
            estimated_slippage_inr=0.0,
            total_friction_inr=0.0,
            friction_to_stop_ratio=0.0,
            min_required_rr=MIN_RR_BY_HORIZON["INTRADAY_NAKED"],
            recommended_vehicle="NO_TRADE_ECONOMICS",
            viable=False,
            reason="Missing or non-positive option premium, stop width, or lot size.",
        )

    single_lot_risk = round(float(option_sl_pts) * lot_size, 2)
    charges_1leg = _resolve_roundtrip_charges(
        option_premium=option_premium,
        lot_size=lot_size,
        exchange=exch,
        tariff=tariff,
        trade_date=trade_date,
        legs=1,
    )
    slip_inr = round(max(0.0, float(estimated_slippage_pts_rt)) * lot_size, 2)
    total_friction = round(charges_1leg + slip_inr, 2)
    friction_ratio = round(total_friction / max(single_lot_risk, 1e-6), 4)

    # Penny option floor (< INR 25): empirical 790-episode audit showed 69% of all historical loss
    # (-40.6R / -58.5R, -0.259R avg) originated from sub-INR-25 option premiums.
    if hz == "INTRADAY" and option_premium < 25.0:
        return AlertEconomicsVerdict(
            symbol=clean,
            horizon=hz,
            capital_inr=cap,
            broker_tariff=tariff,
            lot_size=lot_size,
            one_r_budget_inr=one_r_budget,
            single_lot_risk_inr=single_lot_risk,
            roundtrip_charges_inr=charges_1leg,
            estimated_slippage_inr=slip_inr,
            total_friction_inr=total_friction,
            friction_to_stop_ratio=friction_ratio,
            min_required_rr=MIN_RR_BY_HORIZON["INTRADAY_NAKED"],
            recommended_vehicle="NO_TRADE_ECONOMICS",
            viable=False,
            reason=(
                f"Penny option premium INR {option_premium:.1f} below INR 25.0 viability floor "
                "(empirical loss cluster; shadow-track only)."
            ),
        )

    # Wide-SL intraday guard (>= 18% of option premium): real 10-day multi-leg replay (Dec 10-23,
    # n=25) showed negative expectancy across naked, debit, credit & ratio structures. Downgrade
    # to STALK_PULLBACK instead of converting losing entries into spreads.
    option_sl_pct = float(option_sl_pts) / max(float(option_premium), 1e-6)
    if hz == "INTRADAY" and option_sl_pct >= MAX_NAKED_OPTION_SL_PCT:
        return AlertEconomicsVerdict(
            symbol=clean,
            horizon=hz,
            capital_inr=cap,
            broker_tariff=tariff,
            lot_size=lot_size,
            one_r_budget_inr=one_r_budget,
            single_lot_risk_inr=single_lot_risk,
            roundtrip_charges_inr=charges_1leg,
            estimated_slippage_inr=slip_inr,
            total_friction_inr=total_friction,
            friction_to_stop_ratio=friction_ratio,
            min_required_rr=MIN_RR_BY_HORIZON["INTRADAY_NAKED"],
            recommended_vehicle="STALK_PULLBACK",
            viable=False,
            reason=(
                f"Wide option SL {option_sl_pct * 100:.1f}% >= {MAX_NAKED_OPTION_SL_PCT * 100:.0f}%: "
                "negative expectancy across naked & spread structures; stalk pullback into 10-18% SL."
            ),
        )

    # Swing / Positional lane (2-10 DTE preferred) defaults to defined-risk spreads at 2L INR.
    if hz in ("SWING", "POSITIONAL"):
        min_rr = (
            MIN_RR_BY_HORIZON["SWING_SPREAD"]
            if hz == "SWING"
            else MIN_RR_BY_HORIZON["POSITIONAL_SPREAD"]
        )
        eff_risk = (
            float(spread_max_risk_inr)
            if spread_max_risk_inr and spread_max_risk_inr > 0
            else single_lot_risk
        )
        if eff_risk > one_r_budget * 1.67:
            return AlertEconomicsVerdict(
                symbol=clean,
                horizon=hz,
                capital_inr=cap,
                broker_tariff=tariff,
                lot_size=lot_size,
                one_r_budget_inr=one_r_budget,
                single_lot_risk_inr=eff_risk,
                roundtrip_charges_inr=charges_1leg * 2.0,
                estimated_slippage_inr=slip_inr,
                total_friction_inr=round(charges_1leg * 2.0 + slip_inr, 2),
                friction_to_stop_ratio=round(
                    (charges_1leg * 2.0 + slip_inr) / max(eff_risk, 1e-6), 4
                ),
                min_required_rr=min_rr,
                recommended_vehicle="NO_TRADE_ECONOMICS",
                viable=False,
                reason=f"{hz} risk INR {eff_risk:,.0f} exceeds capital risk ceiling (INR {one_r_budget * 1.67:,.0f}).",
            )
        return AlertEconomicsVerdict(
            symbol=clean,
            horizon=hz,
            capital_inr=cap,
            broker_tariff=tariff,
            lot_size=lot_size,
            one_r_budget_inr=one_r_budget,
            single_lot_risk_inr=eff_risk,
            roundtrip_charges_inr=round(charges_1leg * 2.0, 2),
            estimated_slippage_inr=slip_inr,
            total_friction_inr=round(charges_1leg * 2.0 + slip_inr, 2),
            friction_to_stop_ratio=round((charges_1leg * 2.0 + slip_inr) / max(eff_risk, 1e-6), 4),
            min_required_rr=min_rr,
            recommended_vehicle="DEFINED_RISK_SPREAD",
            viable=True,
            reason=f"{hz} defined-risk index spread (2-10 DTE target window) fits INR {cap:,.0f} capital.",
        )

    # Intraday dual-track: prefer spread whenever low VIX (< canonical VIX_COMPRESSED_MAX), stop > 1R budget, or friction > 12% of stop.
    from config.quant_policy import VIX_COMPRESSED_MAX

    spread_reasons: list[str] = []
    if vix is not None and vix > 0 and vix < VIX_COMPRESSED_MAX:
        spread_reasons.append(f"low VIX ({vix:.1f} < {VIX_COMPRESSED_MAX:.1f})")
    if single_lot_risk > one_r_budget:
        spread_reasons.append(
            f"1-lot stop risk INR {single_lot_risk:,.0f} > 1R budget INR {one_r_budget:,.0f}"
        )
    if friction_ratio > MAX_FRICTION_TO_STOP_RATIO:
        spread_reasons.append(
            f"friction {friction_ratio * 100:.1f}% of stop exceeds {MAX_FRICTION_TO_STOP_RATIO * 100:.0f}% cap"
        )
    if clean == "MIDCPNIFTY" and option_sl_pts < 20.0:
        spread_reasons.append(
            f"MIDCPNIFTY stop {option_sl_pts:.1f} pts inside noise zone (<20 pts)"
        )
    if dte == 0 and option_premium < 25.0:
        spread_reasons.append(f"0DTE low premium INR {option_premium:.1f} (< INR 25 floor)")

    if spread_reasons:
        eff_risk = (
            float(spread_max_risk_inr)
            if spread_max_risk_inr and spread_max_risk_inr > 0
            else single_lot_risk
        )
        if spread_max_risk_inr is not None and eff_risk > one_r_budget * 2.0:
            return AlertEconomicsVerdict(
                symbol=clean,
                horizon=hz,
                capital_inr=cap,
                broker_tariff=tariff,
                lot_size=lot_size,
                one_r_budget_inr=one_r_budget,
                single_lot_risk_inr=eff_risk,
                roundtrip_charges_inr=round(charges_1leg * 2.0, 2),
                estimated_slippage_inr=slip_inr,
                total_friction_inr=round(charges_1leg * 2.0 + slip_inr, 2),
                friction_to_stop_ratio=round(
                    (charges_1leg * 2.0 + slip_inr) / max(eff_risk, 1e-6), 4
                ),
                min_required_rr=MIN_RR_BY_HORIZON["INTRADAY_SPREAD"],
                recommended_vehicle="NO_TRADE_ECONOMICS",
                viable=False,
                reason="Spread max risk exceeds 2R capital limit; zero-lot enforced.",
            )
        return AlertEconomicsVerdict(
            symbol=clean,
            horizon=hz,
            capital_inr=cap,
            broker_tariff=tariff,
            lot_size=lot_size,
            one_r_budget_inr=one_r_budget,
            single_lot_risk_inr=eff_risk,
            roundtrip_charges_inr=round(charges_1leg * 2.0, 2),
            estimated_slippage_inr=slip_inr,
            total_friction_inr=round(charges_1leg * 2.0 + slip_inr, 2),
            friction_to_stop_ratio=round((charges_1leg * 2.0 + slip_inr) / max(eff_risk, 1e-6), 4),
            min_required_rr=MIN_RR_BY_HORIZON["INTRADAY_SPREAD"],
            recommended_vehicle="DEFINED_RISK_SPREAD",
            viable=True,
            reason="Prefer defined-risk spread: " + "; ".join(spread_reasons) + ".",
        )

    return AlertEconomicsVerdict(
        symbol=clean,
        horizon=hz,
        capital_inr=cap,
        broker_tariff=tariff,
        lot_size=lot_size,
        one_r_budget_inr=one_r_budget,
        single_lot_risk_inr=single_lot_risk,
        roundtrip_charges_inr=charges_1leg,
        estimated_slippage_inr=slip_inr,
        total_friction_inr=total_friction,
        friction_to_stop_ratio=friction_ratio,
        min_required_rr=MIN_RR_BY_HORIZON["INTRADAY_NAKED"],
        recommended_vehicle="NAKED_OPTION",
        viable=True,
        reason=(
            f"Naked option viable: 1-lot risk INR {single_lot_risk:,.0f} <= 1R INR {one_r_budget:,.0f}, "
            f"friction {friction_ratio * 100:.1f}% of stop; 1-lot exit: hold full lot for -1R/+2R (no partial scale)."
        ),
        exit_policy="FIXED_2R_NO_SCALE",
        exit_target_r=MIN_RR_BY_HORIZON["INTRADAY_NAKED"],
    )
