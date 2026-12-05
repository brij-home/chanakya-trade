"""
engine/margin_engine.py
───────────────────────
Real-Time SEBI 2026 Margin Engine & Expiry Day Extreme Loss Margin (ELM) Sentinel.

Implements the official SEBI F&O Framework & Clearing Corporation (NSE Clearing / ICCL)
margin constraints:
  1. Upfront Premium Mandate:
     - 100% upfront premium cash required for option buyers (intraday broker leverage is prohibited).
  2. Expiry Day Extreme Loss Margin (ELM):
     - Additional 2.0% Extreme Loss Margin on short option positions on expiry date:
       Additional ELM = 0.02 * (Spot Price * Quantity)
  3. Expiry Calendar Spread Margin Trap Detector:
     - Calendar spread margin relief is eliminated on expiry day for the expiring contract leg,
       spiking margin requirements to standalone unhedged levels.
  4. Pre-Trade Capital & Margin Solvency Gate:
     - Verifies broker available cash against Total Required Margin + Buffer before execution.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional, Any

from engine.charges import SegmentType, OrderSide

logger = logging.getLogger("engine.margin_engine")

# Canonical default baseline SPAN and Exposure percentages (NSE F&O averages)
DEFAULT_INDEX_SPAN_PCT: float = 0.10  # ~10% SPAN for Nifty/Sensex
DEFAULT_INDEX_EXPOSURE_PCT: float = 0.02  # 2% Exposure margin
DEFAULT_STOCK_SPAN_PCT: float = 0.15  # ~15% SPAN for F&O equities
DEFAULT_STOCK_EXPOSURE_PCT: float = 0.035  # 3.5% Exposure margin
SEBI_EXPIRY_ADDITIONAL_ELM_PCT: float = 0.02  # 2.0% additional ELM on expiry day


@dataclass
class MarginRequirement:
    """Detailed margin requirements for an order intent."""

    symbol: str
    segment: SegmentType
    side: OrderSide
    quantity: int
    price: float  # execution price or option premium
    underlying_spot: float
    notional_value: float  # underlying_spot * quantity
    upfront_premium: float  # cash needed for option buyers
    span_margin: float
    exposure_margin: float
    expiry_additional_elm: float  # SEBI 2% ELM on short options on expiry day
    total_margin_required: float
    is_expiry_day: bool
    is_short_option: bool
    is_calendar_spread_trap: bool
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "segment": self.segment,
            "side": self.side,
            "quantity": self.quantity,
            "price": round(self.price, 2),
            "underlying_spot": round(self.underlying_spot, 2),
            "notional_value": round(self.notional_value, 2),
            "upfront_premium": round(self.upfront_premium, 2),
            "span_margin": round(self.span_margin, 2),
            "exposure_margin": round(self.exposure_margin, 2),
            "expiry_additional_elm": round(self.expiry_additional_elm, 2),
            "total_margin_required": round(self.total_margin_required, 2),
            "is_expiry_day": self.is_expiry_day,
            "is_short_option": self.is_short_option,
            "is_calendar_spread_trap": self.is_calendar_spread_trap,
            "warnings": self.warnings,
        }


def _is_index(clean_symbol: str) -> bool:
    """Check if the instrument is an index derivative."""
    idx_set = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"}
    return any(clean_symbol.startswith(idx) for idx in idx_set)


def calculate_order_margin(
    symbol: str,
    price: float,
    quantity: int,
    segment: SegmentType,
    side: OrderSide,
    underlying_spot: Optional[float] = None,
    is_expiry_day: bool = False,
    is_calendar_spread: bool = False,
    custom_span_pct: Optional[float] = None,
) -> MarginRequirement:
    """
    Calculate statutory SEBI 2026 pre-trade margin requirement for an order.

    Args:
        symbol: Instrument symbol (e.g. 'NIFTY24OCT24500CE' or 'RELIANCE').
        price: Price per share or option contract premium.
        quantity: Total shares/contracts.
        segment: 'EQUITY_DELIVERY', 'EQUITY_INTRADAY', 'FUTURES', or 'OPTIONS'.
        side: 'BUY' or 'SELL'.
        underlying_spot: Spot price of the underlying asset (defaults to price if cash).
        is_expiry_day: True if today is the contract's expiration day.
        is_calendar_spread: True if the order forms part of a calendar spread.
        custom_span_pct: Optional override for broker-specific SPAN %.
    """
    clean_sym = symbol.upper().replace("NSE:", "").replace("BSE:", "").strip()
    spot = float(underlying_spot if underlying_spot is not None and underlying_spot > 0 else price)
    notional = float(spot * quantity)
    warnings: list[str] = []

    upfront_premium = 0.0
    span_margin = 0.0
    exposure_margin = 0.0
    expiry_additional_elm = 0.0
    is_short_opt = False
    is_cal_trap = False

    # 1. Cash Equity Segments
    if segment == "EQUITY_DELIVERY":
        # 100% upfront delivery value
        upfront_premium = float(price * quantity)
        total_required = upfront_premium

    elif segment == "EQUITY_INTRADAY":
        # Standard MIS margin: ~20% (5x leverage)
        margin_pct = 0.20
        total_required = float(price * quantity * margin_pct)

    # 2. Futures Segment
    elif segment == "FUTURES":
        is_idx = _is_index(clean_sym)
        span_rate = custom_span_pct or (
            DEFAULT_INDEX_SPAN_PCT if is_idx else DEFAULT_STOCK_SPAN_PCT
        )
        expo_rate = DEFAULT_INDEX_EXPOSURE_PCT if is_idx else DEFAULT_STOCK_EXPOSURE_PCT

        span_margin = float(notional * span_rate)
        exposure_margin = float(notional * expo_rate)
        total_required = span_margin + exposure_margin

    # 3. Options Segment
    elif segment == "OPTIONS":
        if side == "BUY":
            # SEBI Rule: 100% upfront cash for option buyers, zero broker leverage
            upfront_premium = float(price * quantity)
            total_required = upfront_premium
        else:
            # Short Option Position: Requires SPAN + Exposure + Expiry ELM
            is_short_opt = True
            is_idx = _is_index(clean_sym)
            span_rate = custom_span_pct or (
                DEFAULT_INDEX_SPAN_PCT if is_idx else DEFAULT_STOCK_SPAN_PCT
            )
            expo_rate = DEFAULT_INDEX_EXPOSURE_PCT if is_idx else DEFAULT_STOCK_EXPOSURE_PCT

            span_margin = float(notional * span_rate)
            exposure_margin = float(notional * expo_rate)

            # SEBI 2026 Expiry Day Rule: +2.0% Extreme Loss Margin
            if is_expiry_day:
                expiry_additional_elm = float(notional * SEBI_EXPIRY_ADDITIONAL_ELM_PCT)
                warnings.append(
                    f"[SEBI 2026 Mandate] Expiry day 2.0% Extreme Loss Margin (ELM) applied: "
                    f"+₹{expiry_additional_elm:,.2f} on short notional ₹{notional:,.2f}."
                )

            # Calendar Spread Trap: Margin relief revoked on expiry day
            if is_calendar_spread and is_expiry_day:
                is_cal_trap = True
                warnings.append(
                    "[SEBI 2026 Calendar Spread Mandate] Calendar spread margin relief is REVOKED on expiry day "
                    "for expiring legs. Standalone unhedged margin is enforced."
                )

            total_required = span_margin + exposure_margin + expiry_additional_elm

    else:
        total_required = float(price * quantity)

    return MarginRequirement(
        symbol=symbol,
        segment=segment,
        side=side,
        quantity=quantity,
        price=price,
        underlying_spot=spot,
        notional_value=notional,
        upfront_premium=upfront_premium,
        span_margin=span_margin,
        exposure_margin=exposure_margin,
        expiry_additional_elm=expiry_additional_elm,
        total_margin_required=total_required,
        is_expiry_day=is_expiry_day,
        is_short_option=is_short_opt,
        is_calendar_spread_trap=is_cal_trap,
        warnings=warnings,
    )


def validate_margin_solvency(
    margin_req: MarginRequirement,
    available_cash: float,
    buffer_pct: float = 0.05,
) -> tuple[bool, str]:
    """
    Validate whether the trader's available broker cash satisfies the required margin
    plus a safety liquidity buffer (default 5%).

    Returns:
        (is_solvent, message)
    """
    min_required = margin_req.total_margin_required * (1.0 + buffer_pct)
    if available_cash >= min_required:
        return (
            True,
            f"Solvent: Available cash ₹{available_cash:,.2f} exceeds required margin ₹{margin_req.total_margin_required:,.2f} (with 5% buffer).",
        )

    shortfall = min_required - available_cash
    reason = (
        f"MARGIN SHORTFALL: Required capital ₹{min_required:,.2f} (including 5% safety buffer) "
        f"exceeds available cash ₹{available_cash:,.2f}. Deficit: ₹{shortfall:,.2f}."
    )
    if margin_req.expiry_additional_elm > 0:
        reason += f" Includes SEBI 2% Expiry ELM of ₹{margin_req.expiry_additional_elm:,.2f}."

    return (False, reason)


@dataclass
class OptionSpreadLeg:
    """Single option leg input for multi-leg defined-risk spread margin evaluation."""

    symbol: str
    side: OrderSide
    option_type: str  # "CE" | "PE"
    strike: float
    quantity: int
    price: float
    expiry: str = ""


@dataclass
class SpreadMarginRequirement:
    """Aggregate multi-leg margin requirement with SEBI expiry ELM and calendar trap checks."""

    underlying: str
    underlying_spot: float
    total_legs: int
    unhedged_margin_inr: float
    hedged_margin_inr: float
    hedge_margin_benefit_inr: float
    expiry_additional_elm_inr: float
    net_premium_flow_inr: float  # positive = net credit, negative = net debit
    max_defined_loss_inr: Optional[float]
    capital_efficiency_ratio: float
    is_defined_risk: bool
    is_expiry_day: bool
    is_calendar_spread_trap: bool
    warnings: list[str] = field(default_factory=list)


def calculate_spread_margin(
    legs: list[OptionSpreadLeg],
    *,
    underlying_spot: float,
    is_expiry_day: bool = False,
    is_calendar_spread: bool = False,
    custom_span_pct: Optional[float] = None,
) -> SpreadMarginRequirement:
    """
    Calculate multi-leg F&O spread margin preserving SEBI 2026 expiry rules.

    - Same-expiry covered option verticals/condors receive defined-risk hedge relief
      over unhedged SPAN+Exposure margin while keeping full exposure reserve + expiry ELM.
    - Calendar spreads on expiry day suffer total hedge-relief revocation (trap safeguard).
    - Short-option 2.0% Expiry ELM applies strictly on expiring short notional without waiver.
    """
    if not legs:
        raise ValueError("calculate_spread_margin requires at least one OptionSpreadLeg")
    spot = float(underlying_spot or 0.0)
    if spot <= 0:
        raise ValueError("calculate_spread_margin requires a positive underlying_spot")

    warnings: list[str] = []
    standalone_reqs: list[MarginRequirement] = []
    net_prem_flow = 0.0
    total_elm = 0.0
    expiries = {str(leg.expiry or "").strip() for leg in legs if str(leg.expiry or "").strip()}
    detected_calendar = bool(is_calendar_spread or len(expiries) > 1)

    for leg in legs:
        req = calculate_order_margin(
            symbol=leg.symbol,
            price=float(leg.price),
            quantity=int(leg.quantity),
            segment="OPTIONS",
            side=leg.side,
            underlying_spot=spot,
            is_expiry_day=is_expiry_day,
            is_calendar_spread=detected_calendar,
            custom_span_pct=custom_span_pct,
        )
        standalone_reqs.append(req)
        total_elm += req.expiry_additional_elm
        warnings.extend(req.warnings)
        leg_prem = float(leg.price) * abs(int(leg.quantity))
        net_prem_flow += leg_prem if str(leg.side).upper() == "SELL" else -leg_prem

    unhedged_total = round(sum(r.total_margin_required for r in standalone_reqs), 2)

    if detected_calendar and is_expiry_day:
        warnings.append(
            "[SEBI 2026 Calendar Trap] Cross-expiry hedge relief disabled on expiry day; "
            "full standalone unhedged margin + 2% ELM enforced."
        )
        return SpreadMarginRequirement(
            underlying=legs[0].symbol,
            underlying_spot=spot,
            total_legs=len(legs),
            unhedged_margin_inr=unhedged_total,
            hedged_margin_inr=unhedged_total,
            hedge_margin_benefit_inr=0.0,
            expiry_additional_elm_inr=round(total_elm, 2),
            net_premium_flow_inr=round(net_prem_flow, 2),
            max_defined_loss_inr=None,
            capital_efficiency_ratio=1.0,
            is_defined_risk=False,
            is_expiry_day=is_expiry_day,
            is_calendar_spread_trap=True,
            warnings=warnings,
        )

    # Evaluate defined-risk matching by option type (CE vs PE) within same expiry
    total_defined_risk = 0.0
    is_fully_defined = True
    residual_short_margin = 0.0
    total_exposure_reserve = 0.0

    for opt_t in ("CE", "PE"):
        buys = [
            leg
            for leg in legs
            if str(leg.option_type).upper() == opt_t and str(leg.side).upper() == "BUY"
        ]
        sells = [
            leg
            for leg in legs
            if str(leg.option_type).upper() == opt_t and str(leg.side).upper() == "SELL"
        ]
        long_qty = sum(abs(int(leg.quantity)) for leg in buys)
        short_qty = sum(abs(int(leg.quantity)) for leg in sells)
        if short_qty == 0:
            # Pure long options pay upfront premium
            total_defined_risk += sum(float(leg.price) * abs(int(leg.quantity)) for leg in buys)
            continue
        if long_qty < short_qty or not buys:
            is_fully_defined = False
            # Add standalone SPAN+Exposure for uncovered portion
            for s_leg, req in zip(legs, standalone_reqs):
                if str(s_leg.option_type).upper() == opt_t and str(s_leg.side).upper() == "SELL":
                    residual_short_margin += req.span_margin + req.exposure_margin
            continue

        # Covered spread: conservative worst-case intrinsic width across strikes
        max_short_strike_gap = max(
            abs(float(s.strike) - float(b.strike)) for s in sells for b in buys
        )
        total_defined_risk += max_short_strike_gap * short_qty
        # Keep exposure margin buffer for short legs even when defined-risk
        for s_leg, req in zip(legs, standalone_reqs):
            if str(s_leg.option_type).upper() == opt_t and str(s_leg.side).upper() == "SELL":
                total_exposure_reserve += req.exposure_margin

    if is_fully_defined:
        # Floor hedged requirement by net defined loss - net credit (plus upfront long debit)
        max_loss = max(0.0, total_defined_risk - max(0.0, net_prem_flow)) + max(0.0, -net_prem_flow)
        hedged_total = min(
            unhedged_total,
            round(max_loss + total_exposure_reserve + total_elm, 2),
        )
        max_defined_loss_val: Optional[float] = round(max_loss, 2)
    else:
        hedged_total = round(
            residual_short_margin
            + total_elm
            + sum(
                float(leg.price) * abs(int(leg.quantity))
                for leg in legs
                if str(leg.side).upper() == "BUY"
            ),
            2,
        )
        hedged_total = min(unhedged_total, hedged_total)
        max_defined_loss_val = None

    benefit = round(max(0.0, unhedged_total - hedged_total), 2)
    eff_ratio = round(unhedged_total / max(1.0, hedged_total), 3)

    return SpreadMarginRequirement(
        underlying=legs[0].symbol,
        underlying_spot=spot,
        total_legs=len(legs),
        unhedged_margin_inr=unhedged_total,
        hedged_margin_inr=hedged_total,
        hedge_margin_benefit_inr=benefit,
        expiry_additional_elm_inr=round(total_elm, 2),
        net_premium_flow_inr=round(net_prem_flow, 2),
        max_defined_loss_inr=max_defined_loss_val,
        capital_efficiency_ratio=eff_ratio,
        is_defined_risk=is_fully_defined,
        is_expiry_day=is_expiry_day,
        is_calendar_spread_trap=False,
        warnings=warnings,
    )


def compute_capital_efficiency_metrics(
    spread_margin: SpreadMarginRequirement,
    *,
    available_cash: float,
    expected_gross_pnl_inr: float,
    estimated_tco_inr: float = 0.0,
    holding_days: float = 1.0,
    min_roc_threshold_pct: float = 0.15,
) -> dict[str, Any]:
    """
    Evaluate deployment capital efficiency post-SEBI ELM and execution TCO.

    Computes net expected return on required margin, margin utilization %,
    expiry-ELM capital drag %, and annualized capital efficiency score.
    """
    req_margin = max(1.0, float(spread_margin.hedged_margin_inr))
    cash = max(1.0, float(available_cash))
    net_pnl = float(expected_gross_pnl_inr) - float(estimated_tco_inr)
    rom_pct = (net_pnl / req_margin) * 100.0
    days = max(0.5, float(holding_days))
    ann_rom_pct = rom_pct * (252.0 / days)
    util_pct = (req_margin / cash) * 100.0
    elm_drag_pct = (spread_margin.expiry_additional_elm_inr / req_margin) * 100.0
    return {
        "required_margin_inr": round(req_margin, 2),
        "hedge_margin_saved_inr": round(spread_margin.hedge_margin_benefit_inr, 2),
        "capital_efficiency_ratio": spread_margin.capital_efficiency_ratio,
        "margin_utilization_pct": round(util_pct, 2),
        "expiry_elm_drag_pct": round(elm_drag_pct, 2),
        "net_expected_pnl_inr": round(net_pnl, 2),
        "return_on_margin_pct": round(rom_pct, 3),
        "annualized_rom_pct": round(ann_rom_pct, 2),
        "is_efficient": (net_pnl > 0)
        and (rom_pct >= float(min_roc_threshold_pct))
        and (util_pct <= 95.0),
    }
