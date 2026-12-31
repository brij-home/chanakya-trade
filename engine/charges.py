"""
engine/charges.py
─────────────────
Effective-dated Indian Market Transaction Cost Engine.

Calculates statutory taxes, exchange fees, SEBI turnover fees, stamp duty,
and brokerage charges across NSE/BSE Cash and NFO F&O segments.

Used identically across:
  - Pre-order tickets & margin calculations
  - Paper trading simulation
  - Backtesting engines (vectorized & event-driven)
  - Post-trade reconciliation & P&L accounting

Statutory Rates (Effective 2024–2026 Finance Act / SEBI schedules; Apr 1, 2026 STT revision):
  - STT:
      • Equity Delivery : 0.1% on Buy and Sell turnover
      • Equity Intraday : 0.025% on Sell turnover
      • Futures         : 0.05% on Sell turnover (0.02% prior to 2026-04-01)
      • Options         : 0.15% on Sell premium turnover & exercise intrinsic (0.1%/0.125% prior to 2026-04-01)
  - Exchange Turnover Charges (True-to-Label; BSE Notices 20261217-21 & 20261217-22 eff. 2027-01-01):
      • NSE Cash        : 0.00297% (₹297 / crore) + NSE IPFT ₹10 / crore (0.0001%)
      • NSE Futures     : 0.00173% (₹173 / crore) + NSE IPFT ₹10 / crore (0.0001%)
      • NSE Options     : 0.03503% (on premium)   + NSE IPFT ₹50 / crore (0.0005%)
      • BSE Cash        : 0.003%   (₹300 / crore from 2027-01-01; 0.00375% / ₹375 prior)
      • BSE Options     : 0.0355%  (₹3,550 / crore on premium from 2027-01-01; 0.0325% prior; no NSE IPFT)
      • BSE Futures     : 0.0000%  (SENSEX / BANKEX / Equity Futures)
  - GST: 18% on (Brokerage + Exchange Turnover Charges + SEBI Turnover Fee + NSE IPFT)
  - SEBI Turnover Fee : ₹10 / crore (0.0001%) on turnover
  - Stamp Duty (Buy side only):
      • Equity Delivery : 0.015% (₹1,500 / crore)
      • Equity Intraday : 0.003% (₹300 / crore)
      • Futures         : 0.002% (₹200 / crore)
      • Options         : 0.003% (₹300 / crore on premium)
  - Brokerage:
      • Options         : Flat per executed order (FYERS Standard ₹20, FYERS Prime ₹10 API eff. 2026-12-24 / ₹15 web or prior, Flattrade ₹0)
      • Equity Intraday & Futures: min(0.03%, flat cap) or ₹0 for equity delivery / zero-brokerage plan.

Tax estimation, F&O Section 44AB turnover, and Rich display helpers live in
``engine/charges_tax_and_display.py`` and are re-exported here verbatim.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Literal

from engine.charges_tax_and_display import (  # noqa: F401
    CapitalGainsEstimate,
    calculate_capital_gains_tax,
    calculate_fo_turnover,
    print_fo_turnover,
    print_tax_estimate,
    print_tax_harvesting,
    print_transaction_charges,
    suggest_tax_loss_harvesting,
)

SegmentType = Literal["EQUITY_DELIVERY", "EQUITY_INTRADAY", "FUTURES", "OPTIONS"]
OrderSide = Literal["BUY", "SELL"]


@dataclass
class TransactionCostBreakdown:
    """Detailed statutory and broker cost breakdown for an Indian market order."""

    segment: SegmentType
    side: OrderSide
    notional_turnover: Decimal
    brokerage: Decimal
    stt: Decimal
    exchange_charges: Decimal
    gst: Decimal
    stamp_duty: Decimal
    sebi_charges: Decimal
    total_charges: Decimal
    effective_pct: Decimal  # total charges as % of turnover
    ipft_charges: Decimal = Decimal("0.00")
    exchange: str = "NSE"
    broker_plan: str = "STANDARD"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "segment": self.segment,
            "side": self.side,
            "exchange": self.exchange,
            "broker_plan": self.broker_plan,
            "notional_turnover": float(self.notional_turnover),
            "brokerage": float(self.brokerage),
            "stt": float(self.stt),
            "exchange_charges": float(self.exchange_charges),
            "ipft_charges": float(self.ipft_charges),
            "gst": float(self.gst),
            "stamp_duty": float(self.stamp_duty),
            "sebi_charges": float(self.sebi_charges),
            "total_charges": float(self.total_charges),
            "effective_pct": float(self.effective_pct),
        }


def _round_currency(val: Decimal | float) -> Decimal:
    """Round to 2 decimal places (paisa)."""
    return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _resolve_flat_fee(
    broker: str | None,
    broker_plan: str | None,
    broker_flat_fee: float | None,
    *,
    trade_date=None,
    order_channel: str = "API",
) -> tuple[Decimal, str]:
    """Resolve flat per-order brokerage cap and normalized tariff label.

    FYERS Prime API orders dropped from ₹15 to ₹10 per executed order effective
    2026-12-24 (FYERS Notice Board); Web/App orders remain ₹15.
    """
    from datetime import date

    b_u = (broker or "").upper().strip()
    p_u = (broker_plan or "").upper().strip()
    ch_u = (order_channel or "API").upper().strip()
    if b_u == "FLATTRADE":
        return Decimal("0.00"), "FLATTRADE_ZERO"
    if p_u == "PRIME":
        prime_api_10 = (
            ch_u == "API" and isinstance(trade_date, date) and trade_date >= date(2026, 12, 24)
        )
        default_prime = Decimal("10.00") if prime_api_10 else Decimal("15.00")
        fee = default_prime if broker_flat_fee is None else Decimal(str(broker_flat_fee))
        return fee, "PRIME"
    if p_u == "STANDARD":
        fee = Decimal("20.00") if broker_flat_fee is None else Decimal(str(broker_flat_fee))
        return fee, "STANDARD"
    if p_u:
        raise ValueError(f"Unknown broker_plan {broker_plan!r}")
    fee = Decimal("20.00") if broker_flat_fee is None else Decimal(str(broker_flat_fee))
    return fee, ("ZERO_BROKERAGE" if fee == Decimal("0") else "STANDARD")


def calculate_transaction_charges(
    price: float | Decimal,
    quantity: int,
    segment: SegmentType = "EQUITY_DELIVERY",
    side: OrderSide = "BUY",
    brokerage_rate: float | None = None,  # None = use segment/broker tariff schedule
    broker_flat_fee: float | None = None,
    trade_date=None,
    option_exercised: bool = False,
    intrinsic_value: float | None = None,
    exchange: str = "NSE",
    broker: str | None = None,
    broker_plan: str | None = None,
    order_channel: str = "API",
) -> TransactionCostBreakdown:
    """
    Calculate full statutory Indian transaction costs for an order leg.

    Args:
        price: Price per share/contract (or option premium).
        quantity: Total quantity (shares or contracts).
        segment: EQUITY_DELIVERY, EQUITY_INTRADAY, FUTURES, or OPTIONS.
        side: BUY or SELL.
        brokerage_rate: Custom brokerage % (if variable).
        broker_flat_fee: Explicit flat brokerage fee override (defaults by broker_plan: ₹20 Standard / ₹10 Prime API eff. 2026-12-24 [₹15 web or prior] / ₹0 Flattrade).
        exchange: NSE / NFO / BSE / BFO / MCX / CDS.
        broker: Optional broker key (e.g. 'fyers', 'flattrade').
        broker_plan: Optional account tariff ('STANDARD', 'PRIME').
        order_channel: Order channel ('API' default, or 'WEB'/'APP').
    """
    from datetime import date, datetime
    from config.constants import IST

    if trade_date is None:
        as_of = datetime.now(IST).date()
    elif isinstance(trade_date, str):
        raw_d = trade_date.strip()
        if len(raw_d) != 10:
            raise ValueError(f"Malformed trade_date {trade_date!r}; expected YYYY-MM-DD")
        as_of = date.fromisoformat(raw_d)
    elif isinstance(trade_date, date) and not isinstance(trade_date, datetime):
        as_of = trade_date
    else:
        raise ValueError("trade_date must be a calendar date or YYYY-MM-DD string")

    revised = as_of >= date(2026, 4, 1)
    bse_revised = as_of >= date(2027, 1, 1)  # BSE Notices 20261217-21 & 20261217-22
    exch_u = (exchange or "NSE").upper().strip()
    if exch_u in ("NFO", "NSE_FO"):
        exch_u = "NSE"
    elif exch_u in ("BFO", "BSE_FO"):
        exch_u = "BSE"

    flat_fee_dec, resolved_plan = _resolve_flat_fee(
        broker,
        broker_plan,
        broker_flat_fee,
        trade_date=as_of,
        order_channel=order_channel,
    )
    p = Decimal(str(price))
    q = Decimal(str(abs(quantity)))
    turnover = p * q

    if turnover <= Decimal("0") and not (
        option_exercised and intrinsic_value and intrinsic_value > 0
    ):
        return TransactionCostBreakdown(
            segment=segment,
            side=side,
            notional_turnover=Decimal("0.00"),
            brokerage=Decimal("0.00"),
            stt=Decimal("0.00"),
            exchange_charges=Decimal("0.00"),
            gst=Decimal("0.00"),
            stamp_duty=Decimal("0.00"),
            sebi_charges=Decimal("0.00"),
            total_charges=Decimal("0.00"),
            effective_pct=Decimal("0.00"),
            ipft_charges=Decimal("0.00"),
            exchange=exch_u,
            broker_plan=resolved_plan,
        )

    # 1. Brokerage calculation
    if segment == "EQUITY_DELIVERY":
        if brokerage_rate is not None:
            brokerage = min(turnover * Decimal(str(brokerage_rate)), flat_fee_dec)
        else:
            brokerage = Decimal("0.00")
    elif segment in ("OPTIONS", "OPT"):
        # Options: Flat per executed order (FYERS Standard ₹20 / Prime ₹10 API eff. 2026-12-24 [₹15 web/prior] / Flattrade ₹0)
        if brokerage_rate is not None:
            brokerage = min(turnover * Decimal(str(brokerage_rate)), flat_fee_dec)
        else:
            brokerage = flat_fee_dec
    else:
        rate = Decimal("0.0003") if brokerage_rate is None else Decimal(str(brokerage_rate))
        brokerage = min(turnover * rate, flat_fee_dec)

    # 2. Securities Transaction Tax (STT / CTT)
    stt = Decimal("0.00")
    if segment == "EQUITY_DELIVERY":
        stt = turnover * Decimal("0.001")
    elif segment == "EQUITY_INTRADAY":
        if side == "SELL":
            stt = turnover * Decimal("0.00025")
    elif segment in ("FUTURES", "FUT"):
        if side == "SELL":
            stt = turnover * (Decimal("0.0005") if revised else Decimal("0.0002"))
    elif segment in ("OPTIONS", "OPT"):
        if option_exercised:
            if intrinsic_value is None or intrinsic_value < 0:
                raise ValueError("Exercise STT requires nonnegative intrinsic_value per unit")
            stt = (
                Decimal(str(intrinsic_value))
                * q
                * (Decimal("0.0015") if revised else Decimal("0.00125"))
            )
        elif side == "SELL":
            stt = turnover * (Decimal("0.0015") if revised else Decimal("0.001"))
    elif segment == "COMMODITY":
        if side == "SELL":
            stt = turnover * Decimal("0.0001")
    elif segment == "CURRENCY":
        stt = Decimal("0.00")

    # 3. Exchange Turnover Charges & NSE IPFT (True-to-label NSE vs BSE rates)
    ipft_charges = Decimal("0.00")
    if exch_u == "BSE":
        bse_cash_rate = Decimal("0.00003") if bse_revised else Decimal("0.0000375")
        bse_opt_rate = Decimal("0.000355") if bse_revised else Decimal("0.000325")
        if segment in ("EQUITY_DELIVERY", "EQUITY_INTRADAY", "EQUITY"):
            exchange_charges = turnover * bse_cash_rate  # ₹300/Cr from 2027-01-01 (₹375 prior)
        elif segment in ("FUTURES", "FUT"):
            exchange_charges = Decimal("0.00")
        elif segment in ("OPTIONS", "OPT"):
            exchange_charges = turnover * bse_opt_rate  # ₹3,550/Cr from 2027-01-01 (₹3,250 prior)
        else:
            exchange_charges = turnover * bse_cash_rate
    elif segment in ("EQUITY_DELIVERY", "EQUITY_INTRADAY", "EQUITY"):
        exchange_charges = turnover * Decimal("0.0000297")  # 0.00297%
        ipft_charges = turnover * Decimal("0.000001")  # ₹10 / crore
    elif segment in ("FUTURES", "FUT"):
        exchange_charges = turnover * Decimal("0.0000173")  # 0.00173%
        ipft_charges = turnover * Decimal("0.000001")  # ₹10 / crore
    elif segment in ("OPTIONS", "OPT"):
        exchange_charges = turnover * Decimal("0.0003503")  # 0.03503% on premium
        ipft_charges = turnover * Decimal("0.000005")  # ₹50 / crore on premium
    elif segment == "COMMODITY":
        exchange_charges = turnover * Decimal("0.000021")  # MCX ~0.0021%
    elif segment == "CURRENCY":
        exchange_charges = turnover * Decimal("0.000009")  # CDS ~0.0009%
    else:
        exchange_charges = turnover * Decimal("0.0000297")

    # 4. SEBI Turnover Charges (₹10 / crore = 0.0001%)
    sebi_charges = turnover * Decimal("0.000001")

    # 5. GST (18% on Brokerage + Exchange Charges + SEBI Turnover Fee + NSE IPFT)
    gst = (brokerage + exchange_charges + sebi_charges + ipft_charges) * Decimal("0.18")

    # 6. Stamp Duty (Buy side only)
    stamp_duty = Decimal("0.00")
    if side == "BUY":
        if segment == "EQUITY_DELIVERY":
            stamp_duty = turnover * Decimal("0.00015")  # 0.015%
        elif segment in ("EQUITY_INTRADAY", "EQUITY"):
            stamp_duty = turnover * Decimal("0.00003")  # 0.003%
        elif segment in ("FUTURES", "FUT"):
            stamp_duty = turnover * Decimal("0.00002")  # 0.002%
        elif segment in ("OPTIONS", "OPT"):
            stamp_duty = turnover * Decimal("0.00003")  # 0.003% on premium
        elif segment == "COMMODITY":
            stamp_duty = turnover * Decimal("0.00002")  # 0.002%
        elif segment == "CURRENCY":
            stamp_duty = turnover * Decimal("0.000001")  # 0.0001%
        else:
            stamp_duty = turnover * Decimal("0.00003")

    b_rounded = _round_currency(brokerage)
    stt_rounded = _round_currency(stt)
    ex_rounded = _round_currency(exchange_charges)
    ipft_rounded = _round_currency(ipft_charges)
    gst_rounded = _round_currency(gst)
    sd_rounded = _round_currency(stamp_duty)
    sebi_rounded = _round_currency(sebi_charges)

    total = (
        b_rounded
        + stt_rounded
        + ex_rounded
        + ipft_rounded
        + gst_rounded
        + sd_rounded
        + sebi_rounded
    )
    effective_pct = (
        _round_currency((total / turnover) * Decimal("100"))
        if turnover > Decimal("0")
        else Decimal("0.00")
    )

    return TransactionCostBreakdown(
        segment=segment,
        side=side,
        notional_turnover=_round_currency(turnover),
        brokerage=b_rounded,
        stt=stt_rounded,
        exchange_charges=ex_rounded,
        gst=gst_rounded,
        stamp_duty=sd_rounded,
        sebi_charges=sebi_rounded,
        total_charges=_round_currency(total),
        effective_pct=effective_pct,
        ipft_charges=ipft_rounded,
        exchange=exch_u,
        broker_plan=resolved_plan,
    )


def calculate_roundtrip_charges(
    entry_price: float | Decimal,
    exit_price: float | Decimal,
    quantity: int,
    segment: SegmentType = "OPTIONS",
    entry_side: OrderSide = "BUY",
    trade_date=None,
    broker_flat_fee: float | None = None,
    exchange: str = "NSE",
    broker: str | None = None,
    broker_plan: str | None = None,
    order_channel: str = "API",
) -> tuple[Decimal, Decimal, Decimal]:
    """Calculate total roundtrip transaction costs (entry leg + exit leg)."""
    exit_side: OrderSide = "SELL" if entry_side == "BUY" else "BUY"
    entry_breakdown = calculate_transaction_charges(
        price=entry_price,
        quantity=quantity,
        segment=segment,
        side=entry_side,
        trade_date=trade_date,
        broker_flat_fee=broker_flat_fee,
        exchange=exchange,
        broker=broker,
        broker_plan=broker_plan,
        order_channel=order_channel,
    )
    exit_breakdown = calculate_transaction_charges(
        price=exit_price,
        quantity=quantity,
        segment=segment,
        side=exit_side,
        trade_date=trade_date,
        broker_flat_fee=broker_flat_fee,
        exchange=exchange,
        broker=broker,
        broker_plan=broker_plan,
        order_channel=order_channel,
    )
    total_cost = entry_breakdown.total_charges + exit_breakdown.total_charges
    return entry_breakdown.total_charges, exit_breakdown.total_charges, total_cost


def calculate_net_expectancy(
    entry_price: float,
    target_price: float,
    stop_price: float,
    quantity: int = 1,
    segment: SegmentType = "OPTIONS",
    entry_side: OrderSide = "BUY",
    half_spread_pct: float | None = None,
    trade_date=None,
    exchange: str = "NSE",
    broker: str | None = None,
    broker_plan: str | None = None,
    order_channel: str = "API",
) -> dict[str, float]:
    """Calculate net profit, net loss, net Risk:Reward, and friction drag."""
    eff_half_spread = (
        float(half_spread_pct)
        if half_spread_pct is not None
        else (0.005 if str(segment).upper() == "OPTIONS" else 0.0005)
    )
    if entry_side == "BUY":
        gross_reward = (target_price - entry_price) * quantity
        gross_risk = (entry_price - stop_price) * quantity
    else:
        gross_reward = (entry_price - target_price) * quantity
        gross_risk = (stop_price - entry_price) * quantity

    slippage_entry = entry_price * quantity * eff_half_spread
    slippage_exit = target_price * quantity * eff_half_spread
    slippage_stop = stop_price * quantity * eff_half_spread

    _, _, fees_target = calculate_roundtrip_charges(
        entry_price,
        target_price,
        quantity,
        segment=segment,
        entry_side=entry_side,
        trade_date=trade_date,
        exchange=exchange,
        broker=broker,
        broker_plan=broker_plan,
        order_channel=order_channel,
    )
    _, _, fees_stop = calculate_roundtrip_charges(
        entry_price,
        stop_price,
        quantity,
        segment=segment,
        entry_side=entry_side,
        trade_date=trade_date,
        exchange=exchange,
        broker=broker,
        broker_plan=broker_plan,
        order_channel=order_channel,
    )

    net_reward = gross_reward - float(fees_target) - slippage_entry - slippage_exit
    net_risk = gross_risk + float(fees_stop) + slippage_entry + slippage_stop

    net_rr = (net_reward / net_risk) if net_risk > 0 else 0.0
    friction_drag_pct = (
        ((float(fees_target) + slippage_entry + slippage_exit) / gross_reward * 100.0)
        if gross_reward > 0
        else 0.0
    )

    return {
        "gross_reward": round(gross_reward, 2),
        "gross_risk": round(gross_risk, 2),
        "gross_rr": round(gross_reward / gross_risk, 2) if gross_risk > 0 else 0.0,
        "net_reward": round(net_reward, 2),
        "net_risk": round(net_risk, 2),
        "net_rr": round(net_rr, 2),
        "total_friction_target": round(float(fees_target) + slippage_entry + slippage_exit, 2),
        "total_friction_stop": round(float(fees_stop) + slippage_entry + slippage_stop, 2),
        "friction_drag_pct": round(friction_drag_pct, 2),
        # Note: net_rr >= 1.0 checks payoff viability only (true positive expectancy also requires win_rate > 1 / (1 + net_rr))
        "net_rr_viable": net_reward > 0 and net_rr >= 1.0,
        "is_positive_expectancy": net_reward > 0 and net_rr >= 1.0,
    }
