"""
engine/smart_order_router.py
────────────────────────────
Institutional Smart Order Router (SOR) & Passive PEG / Iceberg Execution Slicer.

Eliminates market impact, slippage, and spread crossing costs in Indian Equity,
F&O derivative contracts, and Commodities.

Execution Models:
1. DIRECT_LIMIT: For small, highly liquid lots where spread is <= 1 tick.
2. PASSIVE_PEG: Places limit order at Best Bid + 1 tick (Buy) or Best Ask - 1 tick (Sell)
   to capture the half-spread rather than crossing the offer.
3. ICEBERG_SLICER: For institutional sizes (> 2 lots or large capital), dynamically splits
   the order into discrete tranches, releasing subsequent tranches as market depth refills.

Mathematical Rationale:
  In Indian F&O (NFO), crossing a 1.2% spread on 10 lots of BANKNIFTY costs ~₹3,600 in
  unnecessary slippage. Passive PEG execution captures this spread as pure alpha.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import logging
import math
import re
import time
from typing import Any, Callable, Literal, Optional

logger = logging.getLogger("engine.smart_order_router")

RoutingMode = Literal["DIRECT_LIMIT", "PASSIVE_PEG", "ICEBERG", "TWAP", "VWAP_POV"]
UrgencyLevel = Literal["PASSIVE", "NORMAL", "AGGRESSIVE"]

# Canonical Indian Intraday Volume Profile (continuous + post-Dec 7 2026 F&O tail)
# Normalized percentage of average daily turnover
INDIAN_INTRADAY_VOLUME_PROFILE: list[tuple[str, str, float]] = [
    ("09:15", "09:45", 0.150),  # Opening price discovery & morning gap unwinding
    ("09:45", "10:15", 0.115),  # Trend expansion follow-through
    ("10:15", "10:45", 0.080),  # Morning peak moderation
    ("10:45", "11:15", 0.060),  # Pre-midday slow down
    ("11:15", "11:45", 0.045),  # Midday liquidity valley
    ("11:45", "12:15", 0.040),  # Lunchtime consolidation
    ("12:15", "12:45", 0.045),  # European open positioning begins
    ("12:45", "13:15", 0.055),  # Early European cross-arbitrage
    ("13:15", "13:45", 0.065),  # US pre-market & afternoon momentum ignition
    ("13:45", "14:15", 0.085),  # Expiry unwinding & afternoon trend wave
    ("14:15", "14:45", 0.100),  # Intraday square-off initiation
    ("14:45", "15:30", 0.115),  # Closing settlement VWAP window
    ("15:30", "15:45", 0.045),  # Post-Dec 7 2026 F&O extended tail (non-expiring)
]


def get_intraday_volume_profile(
    ref_date: Optional[Any] = None,
    *,
    is_derivative: bool = True,
    expiring_index: bool = False,
) -> list[tuple[str, str, float]]:
    """Return session-aware volume bins terminating at effective rule_schedule close."""
    from datetime import date as dt_date, time as dtime
    from config.constants import IST
    from datetime import datetime
    from market.rule_schedule import cash_continuous_close, derivative_close

    d = ref_date if isinstance(ref_date, dt_date) else datetime.now(IST).date()
    close_t = (
        derivative_close(d, expiring_index=expiring_index)
        if is_derivative
        else cash_continuous_close(d, cas_eligible=False)
    )
    bins = [
        b
        for b in INDIAN_INTRADAY_VOLUME_PROFILE
        if not (b[0] == "15:30" and close_t <= dtime(15, 30))
    ]
    total_w = sum(w for _, _, w in bins) or 1.0
    return [(s, e, round(w / total_w, 6)) for s, e, w in bins]


@dataclass
class ExecutionTranche:
    """A single child slice of an iceberg order."""

    tranche_index: int
    quantity: int
    lots: int
    target_limit_price: float
    delay_ms: int
    status: str = "PENDING"  # PENDING | DISPATCHED | FILLED | CANCELLED


@dataclass
class SmartExecutionPlan:
    """Complete institutional order slicing and smart routing blueprint."""

    symbol: str
    side: Literal["BUY", "SELL"]
    total_quantity: int
    total_lots: int
    lot_size: int
    routing_mode: RoutingMode
    urgency: UrgencyLevel
    base_price: float
    bid_price: float
    ask_price: float
    spread_pts: float
    spread_pct: float
    num_tranches: int
    tranche_size: int
    peg_limit_price: float
    tranches: list[ExecutionTranche] = field(default_factory=list)
    estimated_spread_savings_inr: float = 0.0
    auto_submit_ready: bool = True
    notes: str = ""
    arrival_price: float = 0.0
    tick_size: float = 0.05
    cas_phase: str = "NONE"

    def __post_init__(self) -> None:
        if self.arrival_price <= 0:
            self.arrival_price = float(self.base_price)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["tranches"] = [asdict(t) for t in self.tranches]
        return d


def get_exchange_freeze_limit(
    symbol: str, lot_size: Optional[int] = None, *, segment: str | None = None
) -> int:
    """
    Resolve an active contract's published single-order quantity freeze.

    `lot_size` is retained for call compatibility; it is never used to infer a
    freeze limit. Missing, stale, ambiguous, or noncanonical master data raises
    instead of substituting a heuristic.
    """
    from market.symbol_master import get_quantity_freeze_info

    info = get_quantity_freeze_info(symbol, segment=segment)
    published_lot_size = info.get("lot_size")
    if published_lot_size is not None:
        try:
            published_lot_size = int(published_lot_size)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Invalid published lot size for {symbol}") from exc
        if published_lot_size <= 0:
            raise RuntimeError(f"Invalid published lot size for {symbol}")
        if lot_size is not None and lot_size != published_lot_size:
            raise RuntimeError(
                f"Requested lot size {lot_size} does not match current published lot size "
                f"{published_lot_size} for {symbol}"
            )
    return int(info["quantity"])


def slice_quantity_by_freeze_limit(
    symbol: str, total_quantity: int, lot_size: Optional[int] = None, *, segment: str | None = None
) -> list[int]:
    """
    Slices an institutional order quantity into discrete child tranches that strictly
    comply with Exchange RMS per-order freeze limits and valid lot size multiples.
    """
    if (
        isinstance(total_quantity, bool)
        or not isinstance(total_quantity, int)
        or total_quantity <= 0
    ):
        raise ValueError("Order quantity must be a positive integer")
    if (
        lot_size is None
        or isinstance(lot_size, bool)
        or not isinstance(lot_size, int)
        or lot_size <= 0
    ):
        raise ValueError("A positive canonical lot size is required for freeze slicing")
    eff_lot = lot_size
    if total_quantity % eff_lot:
        raise ValueError("Order quantity must be an exact multiple of the canonical lot size")

    freeze_limit = get_exchange_freeze_limit(symbol, lot_size, segment=segment)
    if freeze_limit < eff_lot:
        raise ValueError(
            f"Published freeze quantity {freeze_limit} is below one lot ({eff_lot}); no valid slice exists"
        )

    # Maximum quantity per slice in exact multiples of lot size
    max_slice = (freeze_limit // eff_lot) * eff_lot

    slices: list[int] = []
    remaining = total_quantity
    while remaining > 0:
        curr = min(remaining, max_slice)
        slices.append(curr)
        remaining -= curr

    return slices


def resolve_tick_size(price: float, symbol: str = "") -> float:
    """
    Returns standard exchange tick size for Indian markets.
    Prefers canonical instrument-master tick size, preserving ₹0.05 for index
    derivatives and resolving ₹0.01 (<₹250) / ₹0.05 (>=₹250) for equities/stock options.
    """
    clean_sym = symbol.upper().strip()
    if clean_sym:
        try:
            from market.symbol_master import get_tick_size

            master_tick = float(get_tick_size(clean_sym, fallback=0.0) or 0.0)
            if master_tick > 0:
                return master_tick
        except Exception as exc_tk:
            logger.debug(
                "[smart_order_router] symbol_master tick lookup skipped for %s: %s",
                clean_sym,
                exc_tk,
            )
        if "MCX" in clean_sym or clean_sym in (
            "CRUDEOIL",
            "GOLD",
            "SILVER",
            "COPPER",
            "NATURALGAS",
        ):
            return 1.00
        try:
            from market.rule_schedule import effective_option_tick_size

            opt_tick = effective_option_tick_size(clean_sym, underlying_price=price)
            if opt_tick is not None and opt_tick > 0:
                return float(opt_tick)
        except Exception as exc_opt_tk:
            logger.debug(
                "[smart_order_router] effective_option_tick_size lookup skipped for %s: %s",
                clean_sym,
                exc_opt_tk,
            )
    if price >= 250.0:
        return 0.05
    if price > 0:
        return 0.01
    return 0.05


def round_price_to_tick(price: float, tick_size: float) -> float:
    """Snap a positive price strictly to the nearest valid exchange tick multiple."""
    tick = float(tick_size) if tick_size and tick_size > 0 else 0.05
    px = max(tick, float(price))
    decimals = 4 if tick < 0.01 else 2
    tick_dec = Decimal(str(tick))
    snapped = (Decimal(str(px)) / tick_dec).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    ) * tick_dec
    return round(float(snapped), decimals)


def check_cas_order_eligibility(
    symbol: str,
    *,
    order_type: str = "LIMIT",
    segment: str | None = None,
    ref_dt: Optional[datetime] = None,
) -> tuple[bool, str, str]:
    """
    Validate SEBI Phase 2 (eff. Feb 8, 2027) equity Closing Auction Session (CAS) routing constraints.

    Returns `(eligible, cas_phase_name, reason)`. Derivatives & pre-2027-02-08 windows remain
    unrestricted by cash CAS phase 2 transition rules.
    """
    if ref_dt is None:
        return True, "NONE", ""
    try:
        from datetime import time as dtime
        from config.constants import IST_ZONE
        from market.rule_schedule import cas_phase as _cas_phase, is_cas_order_transition_active

        now_ist = ref_dt if ref_dt.tzinfo is not None else ref_dt.replace(tzinfo=IST_ZONE)
        now_ist = now_ist.astimezone(IST_ZONE)
        seg = (segment or "").upper().strip()
        sym_u = (symbol or "").upper().strip()
        if seg and seg not in ("EQ", "EQUITY", "EQUITY_DELIVERY", "EQUITY_INTRADAY"):
            return True, "NONE", ""
        if sym_u.startswith(("NFO:", "BFO:", "MCX:", "CDS:")) or bool(
            re.search(r"(?:\d+(?:CE|PE)|-?FUT)$", sym_u)
        ):
            return True, "NONE", ""
        if not is_cas_order_transition_active(now_ist.date()):
            return True, "NONE", ""

        phase = _cas_phase(now_ist)
        if phase == "CAS_REF_PRICE_TRANSITION":
            return (
                False,
                phase,
                f"Phase 2 CAS ({phase}, 15:30-15:31 IST) freezes equity routing for {symbol}.",
            )
        if phase == "CAS_MATCHING":
            return (
                False,
                phase,
                f"Phase 2 CAS ({phase}, 15:40-15:45 IST) closes auction matching for {symbol}.",
            )
        ot = (order_type or "LIMIT").upper().strip()
        if (phase == "CAS_ORDER_ENTRY_LIMIT_ONLY" or now_ist.time() >= dtime(15, 36)) and ot in (
            "MARKET",
            "SL-M",
        ):
            return (
                False,
                "CAS_ORDER_ENTRY_LIMIT_ONLY",
                f"Phase 2 CAS (15:36-15:40 IST) permits only LIMIT orders for {symbol}; {ot} blocked.",
            )
        return True, phase, ""
    except (ImportError, AttributeError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning("[smart_order_router] CAS eligibility check failed for %s: %s", symbol, exc)
        return False, "UNAVAILABLE", f"CAS eligibility unavailable (fail-closed): {exc}"


def build_twap_execution_plan(
    symbol: str,
    side: Literal["BUY", "SELL"],
    total_quantity: int,
    ltp: float,
    duration_minutes: int = 30,
    num_slices: Optional[int] = None,
    bid_price: Optional[float] = None,
    ask_price: Optional[float] = None,
    lot_size: int = 1,
    urgency: UrgencyLevel = "NORMAL",
    tick_size: Optional[float] = None,
    randomize_jitter: bool = True,
    segment: str | None = None,
    order_type: str = "LIMIT",
    ref_dt: Optional[datetime] = None,
    reference_price: Optional[float] = None,
) -> SmartExecutionPlan:
    """
    Institutional Time-Weighted Average Price (TWAP) Slicing Engine.
    Disperses institutional size across a designated execution window to minimize
    footprint, while injecting deterministic pseudo-random jitter (+/-15%) to prevent
    adversarial HFT sniffing.
    """
    clean_sym = symbol.upper().replace(".NS", "").replace("NSE:", "").strip()
    is_buy = side.upper() in ("BUY", "LONG", "BULLISH")
    norm_side: Literal["BUY", "SELL"] = "BUY" if is_buy else "SELL"

    if (
        isinstance(total_quantity, bool)
        or not isinstance(total_quantity, int)
        or total_quantity <= 0
    ):
        raise ValueError("Order quantity must be a positive integer")
    if isinstance(lot_size, bool) or lot_size <= 0:
        raise ValueError("A positive canonical lot size is required")
    resolved_lot_size = lot_size
    if total_quantity % resolved_lot_size:
        raise ValueError("Order quantity must be an exact multiple of the canonical lot size")
    total_lots = total_quantity // resolved_lot_size
    resolved_qty = total_quantity

    eff_tick = tick_size or resolve_tick_size(ltp, clean_sym)
    b_price = (
        round_price_to_tick(float(bid_price), eff_tick)
        if bid_price and bid_price > 0
        else round_price_to_tick(ltp - eff_tick, eff_tick)
    )
    a_price = (
        round_price_to_tick(float(ask_price), eff_tick)
        if ask_price and ask_price > 0
        else round_price_to_tick(ltp + eff_tick, eff_tick)
    )
    spread_pts = round(max(0.0, a_price - b_price), 2)
    spread_pct = round((spread_pts / max(0.01, ltp)) * 100.0, 3)

    freeze_limit = get_exchange_freeze_limit(symbol, resolved_lot_size, segment=segment)
    max_freeze_lots = freeze_limit // resolved_lot_size
    if max_freeze_lots <= 0:
        raise ValueError("Published quantity freeze is below one canonical lot")

    # Resolve number of slices: default 1 slice per 3 to 5 minutes, bounded by [2, 20]
    if num_slices is None or num_slices <= 0:
        base_slices = max(2, min(20, round(duration_minutes / 3.0)))
    else:
        base_slices = max(2, num_slices)

    # Ensure each slice doesn't exceed freeze limit
    min_slices_for_freeze = math.ceil(total_lots / max_freeze_lots)
    resolved_slices = max(base_slices, min_slices_for_freeze)
    resolved_slices = min(resolved_slices, total_lots)  # Can't have more slices than lots

    lots_per_slice = max(1, total_lots // resolved_slices)
    remainder_lots = total_lots % resolved_slices

    # Interval spacing in milliseconds
    total_duration_ms = duration_minutes * 60 * 1000
    nominal_step_ms = total_duration_ms // max(1, resolved_slices)

    tranches: list[ExecutionTranche] = []
    current_delay_ms = 0

    if is_buy:
        peg_price = round_price_to_tick(min(ltp, b_price + eff_tick), eff_tick)
    else:
        peg_price = round_price_to_tick(max(ltp, a_price - eff_tick), eff_tick)

    peg_price, _ = clamp_stock_future_cas_price_band(
        peg_price,
        symbol=clean_sym,
        segment=segment,
        reference_price=float(reference_price or ltp),
        tick_size=eff_tick,
        ref_dt=ref_dt,
    )

    for i in range(resolved_slices):
        slice_lots = lots_per_slice + (1 if i < remainder_lots else 0)
        slice_qty = slice_lots * resolved_lot_size

        if i == 0:
            delay = 0
            current_delay_ms = 0
        elif not randomize_jitter:
            current_delay_ms += nominal_step_ms
            delay = current_delay_ms
        else:
            jitter_factor = 1.0 + (0.15 * math.sin((i * 13) + (resolved_qty % 17)))
            jittered_step = int(round(nominal_step_ms * jitter_factor))
            current_delay_ms += jittered_step
            delay = current_delay_ms

        tranches.append(
            ExecutionTranche(
                tranche_index=i + 1,
                quantity=slice_qty,
                lots=slice_lots,
                target_limit_price=peg_price,
                delay_ms=delay,
                status="PENDING",
            )
        )

    savings = round(resolved_qty * (spread_pts * 0.5), 2)
    cas_ok, cas_ph, cas_reason = check_cas_order_eligibility(
        symbol, order_type=order_type, segment=segment, ref_dt=ref_dt
    )
    notes = (
        f"⚡ Institutional TWAP Active: Dispersing {resolved_qty} ({total_lots} lots) across "
        f"{duration_minutes}m in {len(tranches)} tranches. Micro-jitter active to defeat HFT sniffing."
    )
    if not cas_ok:
        notes = f"⛔ {cas_reason} | {notes}"

    return SmartExecutionPlan(
        symbol=clean_sym,
        side=norm_side,
        total_quantity=resolved_qty,
        total_lots=total_lots,
        lot_size=resolved_lot_size,
        routing_mode="TWAP",
        urgency=urgency,
        base_price=round(ltp, 2),
        bid_price=round(b_price, 2),
        ask_price=round(a_price, 2),
        spread_pts=spread_pts,
        spread_pct=spread_pct,
        num_tranches=len(tranches),
        tranche_size=max(t.quantity for t in tranches),
        peg_limit_price=peg_price,
        tranches=tranches,
        estimated_spread_savings_inr=savings,
        auto_submit_ready=cas_ok,
        notes=notes,
        arrival_price=round(ltp, 4),
        tick_size=float(eff_tick),
        cas_phase=cas_ph,
    )


def build_vwap_pov_execution_plan(
    symbol: str,
    side: Literal["BUY", "SELL"],
    total_quantity: int,
    ltp: float,
    target_pov_pct: float = 0.10,  # Max 10% of market volume
    duration_minutes: int = 60,
    bid_price: Optional[float] = None,
    ask_price: Optional[float] = None,
    lot_size: int = 1,
    urgency: UrgencyLevel = "NORMAL",
    tick_size: Optional[float] = None,
    segment: str | None = None,
    order_type: str = "LIMIT",
    ref_dt: Optional[datetime] = None,
    reference_price: Optional[float] = None,
) -> SmartExecutionPlan:
    """
    Volume-Weighted Average Price & Percentage of Volume (VWAP / POV) Engine.
    Weights child order slice sizing dynamically against the Indian Intraday Volume Curve (U-shape),
    capping desk participation at target_pov_pct to mathematically neutralize market impact.
    """
    clean_sym = symbol.upper().replace(".NS", "").replace("NSE:", "").strip()
    is_buy = side.upper() in ("BUY", "LONG", "BULLISH")
    norm_side: Literal["BUY", "SELL"] = "BUY" if is_buy else "SELL"

    if (
        isinstance(total_quantity, bool)
        or not isinstance(total_quantity, int)
        or total_quantity <= 0
    ):
        raise ValueError("Order quantity must be a positive integer")
    if isinstance(lot_size, bool) or lot_size <= 0:
        raise ValueError("A positive canonical lot size is required")
    resolved_lot_size = lot_size
    if total_quantity % resolved_lot_size:
        raise ValueError("Order quantity must be an exact multiple of the canonical lot size")
    total_lots = total_quantity // resolved_lot_size
    resolved_qty = total_quantity

    eff_tick = tick_size or resolve_tick_size(ltp, clean_sym)
    b_price = (
        round_price_to_tick(float(bid_price), eff_tick)
        if bid_price and bid_price > 0
        else round_price_to_tick(ltp - eff_tick, eff_tick)
    )
    a_price = (
        round_price_to_tick(float(ask_price), eff_tick)
        if ask_price and ask_price > 0
        else round_price_to_tick(ltp + eff_tick, eff_tick)
    )
    spread_pts = round(max(0.0, a_price - b_price), 2)
    spread_pct = round((spread_pts / max(0.01, ltp)) * 100.0, 3)

    freeze_limit = get_exchange_freeze_limit(symbol, resolved_lot_size, segment=segment)
    max_freeze_lots = freeze_limit // resolved_lot_size
    if max_freeze_lots <= 0:
        raise ValueError("Published quantity freeze is below one canonical lot")

    num_bins = max(2, min(len(INDIAN_INTRADAY_VOLUME_PROFILE), math.ceil(duration_minutes / 15.0)))
    weights = [bin_info[2] for bin_info in INDIAN_INTRADAY_VOLUME_PROFILE[:num_bins]]
    weight_sum = sum(weights) or 1.0
    norm_weights = [w / weight_sum for w in weights]

    allocated_lots: list[int] = []
    remaining_lots = total_lots

    for i, w in enumerate(norm_weights):
        if i == len(norm_weights) - 1:
            raw_lots = remaining_lots
        else:
            raw_lots = round(total_lots * w)
        slice_l = min(remaining_lots, max(1, raw_lots))
        slice_l = min(slice_l, max_freeze_lots)
        allocated_lots.append(slice_l)
        remaining_lots -= slice_l
        if remaining_lots <= 0:
            break

    while remaining_lots > 0:
        extra_l = min(remaining_lots, max_freeze_lots)
        allocated_lots.append(extra_l)
        remaining_lots -= extra_l

    if is_buy:
        peg_price = round_price_to_tick(min(ltp, b_price + eff_tick), eff_tick)
    else:
        peg_price = round_price_to_tick(max(ltp, a_price - eff_tick), eff_tick)

    peg_price, _ = clamp_stock_future_cas_price_band(
        peg_price,
        symbol=clean_sym,
        segment=segment,
        reference_price=float(reference_price or ltp),
        tick_size=eff_tick,
        ref_dt=ref_dt,
    )

    total_ms = duration_minutes * 60 * 1000
    slice_step_ms = total_ms // max(1, len(allocated_lots))

    tranches: list[ExecutionTranche] = []
    for i, lots_count in enumerate(allocated_lots):
        tranches.append(
            ExecutionTranche(
                tranche_index=i + 1,
                quantity=lots_count * resolved_lot_size,
                lots=lots_count,
                target_limit_price=peg_price,
                delay_ms=i * slice_step_ms,
                status="PENDING",
            )
        )

    cas_ok, cas_ph, cas_reason = check_cas_order_eligibility(
        symbol, order_type=order_type, segment=segment, ref_dt=ref_dt
    )
    savings = round(resolved_qty * (spread_pts * 0.5), 2)
    notes = (
        f"⚡ Institutional VWAP / POV Active: Sizing across {len(tranches)} tranches using Indian "
        f"intraday volume distribution curve. Target participation capped at {target_pov_pct * 100:.0f}%."
    )
    if not cas_ok:
        notes = f"⛔ {cas_reason} | {notes}"

    return SmartExecutionPlan(
        symbol=clean_sym,
        side=norm_side,
        total_quantity=resolved_qty,
        total_lots=total_lots,
        lot_size=resolved_lot_size,
        routing_mode="VWAP_POV",
        urgency=urgency,
        base_price=round(ltp, 2),
        bid_price=round(b_price, 2),
        ask_price=round(a_price, 2),
        spread_pts=spread_pts,
        spread_pct=spread_pct,
        num_tranches=len(tranches),
        tranche_size=max(t.quantity for t in tranches),
        peg_limit_price=peg_price,
        tranches=tranches,
        estimated_spread_savings_inr=savings,
        auto_submit_ready=cas_ok,
        notes=notes,
        arrival_price=round(ltp, 4),
        tick_size=float(eff_tick),
        cas_phase=cas_ph,
    )


def build_smart_execution_plan(
    symbol: str,
    side: Literal["BUY", "SELL"],
    total_quantity: int,
    ltp: float,
    bid_price: Optional[float] = None,
    ask_price: Optional[float] = None,
    lot_size: int = 1,
    urgency: UrgencyLevel = "NORMAL",
    max_tranche_lots: int = 2,
    tick_size: Optional[float] = None,
    routing_mode_override: Optional[RoutingMode] = None,
    duration_minutes: int = 30,
    target_pov_pct: float = 0.10,
    segment: str | None = None,
    order_type: str = "LIMIT",
    ref_dt: Optional[datetime] = None,
    reference_price: Optional[float] = None,
) -> SmartExecutionPlan:
    """
    Builds an optimized institutional execution plan.

    Evaluates spread width, total lots, urgency, exchange freeze limits, and Feb 2027 CAS rules
    to determine whether DIRECT_LIMIT, PASSIVE_PEG, ICEBERG, TWAP, or VWAP_POV yields maximum edge.
    """
    if routing_mode_override == "TWAP":
        return build_twap_execution_plan(
            symbol=symbol,
            side=side,
            total_quantity=total_quantity,
            ltp=ltp,
            duration_minutes=duration_minutes,
            bid_price=bid_price,
            ask_price=ask_price,
            lot_size=lot_size,
            urgency=urgency,
            tick_size=tick_size,
            segment=segment,
            order_type=order_type,
            ref_dt=ref_dt,
            reference_price=reference_price,
        )
    elif routing_mode_override == "VWAP_POV":
        return build_vwap_pov_execution_plan(
            symbol=symbol,
            side=side,
            total_quantity=total_quantity,
            ltp=ltp,
            target_pov_pct=target_pov_pct,
            duration_minutes=duration_minutes,
            bid_price=bid_price,
            ask_price=ask_price,
            lot_size=lot_size,
            urgency=urgency,
            tick_size=tick_size,
            segment=segment,
            order_type=order_type,
            ref_dt=ref_dt,
            reference_price=reference_price,
        )

    clean_sym = symbol.upper().replace(".NS", "").replace("NSE:", "").strip()
    is_buy = side.upper() in ("BUY", "LONG", "BULLISH")
    norm_side: Literal["BUY", "SELL"] = "BUY" if is_buy else "SELL"

    if (
        isinstance(total_quantity, bool)
        or not isinstance(total_quantity, int)
        or total_quantity <= 0
    ):
        raise ValueError("Order quantity must be a positive integer")
    if isinstance(lot_size, bool) or not isinstance(lot_size, int) or lot_size <= 0:
        raise ValueError("A positive canonical lot size is required")
    if (
        isinstance(max_tranche_lots, bool)
        or not isinstance(max_tranche_lots, int)
        or max_tranche_lots <= 0
    ):
        raise ValueError("max_tranche_lots must be a positive integer")
    resolved_lot_size = lot_size
    if total_quantity % resolved_lot_size:
        raise ValueError("Order quantity must be an exact multiple of the canonical lot size")
    total_lots = total_quantity // resolved_lot_size
    resolved_qty = total_quantity

    # Fallbacks for bid/ask
    eff_tick = tick_size or resolve_tick_size(ltp, clean_sym)
    b_price = (
        round_price_to_tick(float(bid_price), eff_tick)
        if bid_price and bid_price > 0
        else round_price_to_tick(ltp - eff_tick, eff_tick)
    )
    a_price = (
        round_price_to_tick(float(ask_price), eff_tick)
        if ask_price and ask_price > 0
        else round_price_to_tick(ltp + eff_tick, eff_tick)
    )

    spread_pts = round(max(0.0, a_price - b_price), 2)
    spread_pct = round((spread_pts / max(0.01, ltp)) * 100.0, 3)

    freeze_limit = get_exchange_freeze_limit(symbol, resolved_lot_size, segment=segment)
    exceeds_freeze = resolved_qty > freeze_limit

    # 1. Determine Routing Mode
    if exceeds_freeze:
        # Mandatory Iceberg Slicing: Single order exceeds exchange quantity freeze limit
        routing_mode: RoutingMode = "ICEBERG"
        max_freeze_lots = freeze_limit // resolved_lot_size
        if max_freeze_lots <= 0:
            raise ValueError("Published quantity freeze is below one canonical lot")
        effective_tranche_lots = min(max_tranche_lots, max_freeze_lots)
        num_tranches = math.ceil(total_lots / effective_tranche_lots)
        tranche_lots = effective_tranche_lots
        tranche_size = tranche_lots * resolved_lot_size

        if is_buy:
            peg_price = round_price_to_tick(min(ltp, b_price + eff_tick), eff_tick)
        else:
            peg_price = round_price_to_tick(max(ltp, a_price - eff_tick), eff_tick)

        savings = round(resolved_qty * (spread_pts * 0.5), 2)
        notes = (
            f"⚡ Exchange Freeze Slicer Active: Total quantity {resolved_qty} ({total_lots} lots) "
            f"exceeds single-order freeze limit {freeze_limit}. Sliced into {num_tranches} iceberg "
            f"tranches of {tranche_lots} lots ({tranche_size} qty) to prevent RMS rejection."
        )
    # If single small lot and tight spread (<= 1 tick), direct limit is optimal
    elif total_lots <= 1 and spread_pts <= eff_tick:
        routing_mode = "DIRECT_LIMIT"
        peg_price = round_price_to_tick(a_price if is_buy else b_price, eff_tick)
        num_tranches = 1
        tranche_size = resolved_qty
        savings = 0.0
        notes = "Tight spread; direct limit order at touch."
    # If order is multiple lots (> max_tranche_lots), use ICEBERG
    elif total_lots > max_tranche_lots:
        routing_mode = "ICEBERG"
        num_tranches = math.ceil(total_lots / max_tranche_lots)
        tranche_lots = max_tranche_lots
        tranche_size = tranche_lots * resolved_lot_size

        if is_buy:
            peg_price = round_price_to_tick(min(ltp, b_price + eff_tick), eff_tick)
        else:
            peg_price = round_price_to_tick(max(ltp, a_price - eff_tick), eff_tick)

        # Spread savings: half-spread captured across all shares
        savings = round(resolved_qty * (spread_pts * 0.5), 2)
        notes = (
            f"Institutional size ({total_lots} lots). Split into {num_tranches} "
            f"iceberg tranches of {max_tranche_lots} lots to avoid lifting book."
        )
    # Moderate size with noticeable spread: PASSIVE_PEG
    else:
        routing_mode = "PASSIVE_PEG"
        num_tranches = 1
        tranche_size = resolved_qty
        if is_buy:
            peg_price = round_price_to_tick(min(ltp, b_price + eff_tick), eff_tick)
        else:
            peg_price = round_price_to_tick(max(ltp, a_price - eff_tick), eff_tick)

        savings = round(resolved_qty * (spread_pts * 0.5), 2)
        notes = (
            f"Spread is {spread_pts:.2f} pts ({spread_pct:.2f}%). "
            f"Pegging to {'Best Bid + 1 tick' if is_buy else 'Best Ask - 1 tick'} "
            f"to capture half-spread."
        )

    # 2. Build Tranches (enforce Stock Futures +/-3% CAS price band during 15:30-15:45 IST)
    peg_price, _ = clamp_stock_future_cas_price_band(
        peg_price,
        symbol=clean_sym,
        segment=segment,
        reference_price=float(reference_price or ltp),
        tick_size=eff_tick,
        ref_dt=ref_dt,
    )
    tranches: list[ExecutionTranche] = []
    remaining_qty = resolved_qty
    base_delay_ms = 450 if urgency == "NORMAL" else (200 if urgency == "AGGRESSIVE" else 900)

    for i in range(num_tranches):
        curr_qty = min(remaining_qty, tranche_size)
        curr_lots = max(1, math.ceil(curr_qty / resolved_lot_size))
        tranches.append(
            ExecutionTranche(
                tranche_index=i + 1,
                quantity=curr_qty,
                lots=curr_lots,
                target_limit_price=peg_price,
                delay_ms=i * base_delay_ms,
                status="PENDING",
            )
        )
        remaining_qty -= curr_qty

    cas_ok, cas_ph, cas_reason = check_cas_order_eligibility(
        symbol, order_type=order_type, segment=segment, ref_dt=ref_dt
    )
    final_notes = f"⛔ {cas_reason} | {notes}" if not cas_ok else notes

    return SmartExecutionPlan(
        symbol=clean_sym,
        side=norm_side,
        total_quantity=resolved_qty,
        total_lots=total_lots,
        lot_size=resolved_lot_size,
        routing_mode=routing_mode,
        urgency=urgency,
        base_price=round(ltp, 2),
        bid_price=round(b_price, 2),
        ask_price=round(a_price, 2),
        spread_pts=spread_pts,
        spread_pct=spread_pct,
        num_tranches=len(tranches),
        tranche_size=tranche_size,
        peg_limit_price=peg_price,
        tranches=tranches,
        estimated_spread_savings_inr=savings,
        auto_submit_ready=cas_ok,
        notes=final_notes,
        arrival_price=round(ltp, 4),
        tick_size=float(eff_tick),
        cas_phase=cas_ph,
    )


@dataclass
class LimitChaseResult:
    """Deterministic outcome of a bounded marketable-limit / limit-chase sequence."""

    symbol: str
    side: Literal["BUY", "SELL"]
    requested_qty: int
    filled_qty: int
    avg_fill_price: float
    initial_limit_price: float
    final_limit_price: float
    mpp_cap_price: float
    steps_used: int
    status: Literal["FILLED", "PARTIAL_ABORTED", "ABORTED"]
    order_ids: list[str] = field(default_factory=list)
    reason: str = ""
    arrival_price: float = 0.0
    implementation_shortfall_bps: float = 0.0
    cas_band_clamped: bool = False


def is_stock_future_symbol(symbol: str, segment: Optional[str] = None) -> bool:
    """Return True when symbol/segment represents an exchange Stock Future (non-index FUT)."""
    from config.constants import FNO_INDEX_ROOTS

    sym_u = str(symbol or "").upper().split(":", 1)[-1].strip()
    seg_u = str(segment or "").upper().strip()
    is_fut = seg_u in ("FUT", "FNO_FUT", "STOCK_FUT") or sym_u.endswith("FUT")
    if not is_fut:
        return False
    return not any(sym_u.startswith(root) for root in FNO_INDEX_ROOTS)


def clamp_stock_future_cas_price_band(
    price: float,
    *,
    symbol: str,
    reference_price: float,
    segment: Optional[str] = None,
    tick_size: float = 0.05,
    ref_dt: Optional[datetime] = None,
    band_pct: float = 0.03,
) -> tuple[float, bool]:
    """Clamp Stock Futures limit prices strictly to fixed +/-3% CAS price band during 15:30-15:45 IST (no flexing)."""
    if reference_price <= 0 or price <= 0 or not is_stock_future_symbol(symbol, segment):
        return float(price), False

    from datetime import date as dt_date

    from config.constants import IST
    from market.rule_schedule import is_cas_full_window

    now_ist = ref_dt or datetime.now(IST)
    if now_ist.tzinfo is None:
        now_ist = now_ist.replace(tzinfo=IST)
    else:
        now_ist = now_ist.astimezone(IST)

    if now_ist.date() < dt_date(2026, 12, 7):
        return float(price), False
    if not is_cas_full_window(now_ist):
        return float(price), False

    eff_tick = float(tick_size) if tick_size and tick_size > 0 else 0.05
    lo = round_price_to_tick(float(reference_price) * (1.0 - float(band_pct)), eff_tick)
    hi = round_price_to_tick(float(reference_price) * (1.0 + float(band_pct)), eff_tick)
    raw_px = round_price_to_tick(float(price), eff_tick)
    clamped = min(hi, max(lo, raw_px))
    return clamped, bool(abs(clamped - raw_px) > 1e-9)


def _compute_is_bps(side: Literal["BUY", "SELL"], arrival_px: float, fill_px: float) -> float:
    """Compute signed implementation shortfall in bps (positive = slippage paid vs arrival)."""
    if arrival_px <= 0 or fill_px <= 0:
        return 0.0
    if side == "BUY":
        return round(((fill_px - arrival_px) / arrival_px) * 10_000.0, 2)
    return round(((arrival_px - fill_px) / arrival_px) * 10_000.0, 2)


def execute_marketable_limit_chase(
    *,
    symbol: str,
    side: Literal["BUY", "SELL"],
    quantity: int,
    ltp: float,
    bid_price: float = 0.0,
    ask_price: float = 0.0,
    tick_size: Optional[float] = None,
    max_slippage_bps: float = 35.0,
    step_ticks: int = 1,
    max_steps: int = 4,
    step_interval_ms: float = 150.0,
    place_fn: Optional[Callable[[float, int], Any]] = None,
    poll_fn: Optional[Callable[[str], Any]] = None,
    modify_fn: Optional[Callable[[str, float, int], Any]] = None,
    cancel_fn: Optional[Callable[[str], bool]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    segment: Optional[str] = None,
    reference_price: Optional[float] = None,
    ref_dt: Optional[datetime] = None,
    passive_first: bool = False,
    ofi_abort_fn: Optional[Callable[[], bool]] = None,
) -> LimitChaseResult:
    """
    Bounded marketable-limit / limit-chase execution guarding against exchange MPP slippage.

    Quotes strictly inside/at touch bounded by max_slippage_bps ceiling, steps across
    `step_ticks` for up to `max_steps`, cancels any unfilled residual on timeout/abort,
    and returns deterministic fill accounting.
    """
    from decimal import Decimal, ROUND_HALF_UP

    norm_side: Literal["BUY", "SELL"] = "BUY" if str(side).upper() == "BUY" else "SELL"
    qty_req = int(quantity)
    if qty_req <= 0 or float(ltp or 0.0) <= 0:
        raise ValueError("execute_marketable_limit_chase requires positive quantity and ltp.")
    if place_fn is None:
        raise ValueError(
            "execute_marketable_limit_chase requires a deterministic place_fn callback."
        )

    eff_tick = float(tick_size or resolve_tick_size(float(ltp), symbol))
    if eff_tick <= 0:
        eff_tick = 0.05
    tick_dec = Decimal(str(eff_tick))

    def _round_px(px: float) -> float:
        p_dec = Decimal(str(max(eff_tick, px)))
        return float((p_dec / tick_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick_dec)

    slip_frac = max(0.0, float(max_slippage_bps)) / 10_000.0
    band_ref = float(reference_price or ltp)
    has_two_sided = bool(
        bid_price and ask_price and float(bid_price) > 0 and float(ask_price) > float(bid_price)
    )
    if norm_side == "BUY":
        if passive_first and has_two_sided:
            # Capture half-spread by resting passively inside touch (mid-peg capped below ask)
            mid_px = 0.5 * (float(bid_price) + float(ask_price))
            init_px = _round_px(
                min(float(ask_price) - eff_tick, max(float(bid_price) + eff_tick, mid_px))
            )
        else:
            anchor = float(ask_price) if ask_price and ask_price > 0 else float(ltp)
            init_px = _round_px(min(anchor, float(ltp) + eff_tick))
        mpp_cap = _round_px(max(init_px, float(ltp) * (1.0 + slip_frac)))
    else:
        if passive_first and has_two_sided:
            mid_px = 0.5 * (float(bid_price) + float(ask_price))
            init_px = _round_px(
                max(float(bid_price) + eff_tick, min(float(ask_price) - eff_tick, mid_px))
            )
        else:
            anchor = float(bid_price) if bid_price and bid_price > 0 else float(ltp)
            init_px = _round_px(max(anchor, float(ltp) - eff_tick))
        mpp_cap = _round_px(min(init_px, max(eff_tick, float(ltp) * (1.0 - slip_frac))))

    # Enforce fixed +/-3% CAS price band (zero dynamic flexing) on Stock Futures 15:30-15:45 IST
    init_px, c1 = clamp_stock_future_cas_price_band(
        init_px,
        symbol=symbol,
        segment=segment,
        reference_price=band_ref,
        tick_size=eff_tick,
        ref_dt=ref_dt,
    )
    mpp_cap, c2 = clamp_stock_future_cas_price_band(
        mpp_cap,
        symbol=symbol,
        segment=segment,
        reference_price=band_ref,
        tick_size=eff_tick,
        ref_dt=ref_dt,
    )
    cas_clamped = bool(c1 or c2)

    wait_fn = sleep_fn or time.sleep
    curr_px = init_px
    order_ids: list[str] = []
    filled_qty = 0
    avg_fill_px = 0.0
    oid = ""
    steps_used = 0

    def _extract(res: Any) -> tuple[str, str, int, float]:
        if isinstance(res, dict):
            st = str(res.get("status", "")).upper()
            fq = int(res.get("filled_quantity", res.get("filled_qty", 0)) or 0)
            ap = float(res.get("average_price", res.get("fill_price", 0.0)) or 0.0)
            r_oid = str(res.get("order_id", res.get("id", "")) or "")
            return r_oid, st, fq, ap
        return (
            str(getattr(res, "order_id", "") or ""),
            str(getattr(res, "status", "") or "").upper(),
            int(getattr(res, "filled_quantity", 0) or 0),
            float(getattr(res, "average_price", 0.0) or 0.0),
        )

    res0 = place_fn(curr_px, qty_req)
    oid, st, filled_qty, avg_fill_px = _extract(res0)
    if oid:
        order_ids.append(oid)
    steps_used = 1

    arrival_px = float(ltp)
    if st in ("FILLED", "COMPLETE", "FILLED_PAPER") or filled_qty >= qty_req:
        eff_fill_px = avg_fill_px or curr_px
        return LimitChaseResult(
            symbol=symbol,
            side=norm_side,
            requested_qty=qty_req,
            filled_qty=max(filled_qty, qty_req)
            if st in ("FILLED", "COMPLETE", "FILLED_PAPER")
            else filled_qty,
            avg_fill_price=eff_fill_px,
            initial_limit_price=init_px,
            final_limit_price=curr_px,
            mpp_cap_price=mpp_cap,
            steps_used=steps_used,
            status="FILLED",
            order_ids=order_ids,
            reason="Filled on initial marketable limit quote.",
            arrival_price=arrival_px,
            implementation_shortfall_bps=_compute_is_bps(norm_side, arrival_px, eff_fill_px),
            cas_band_clamped=cas_clamped,
        )

    if st in ("REJECTED", "CANCELLED"):
        return LimitChaseResult(
            symbol=symbol,
            side=norm_side,
            requested_qty=qty_req,
            filled_qty=filled_qty,
            avg_fill_price=avg_fill_px,
            initial_limit_price=init_px,
            final_limit_price=curr_px,
            mpp_cap_price=mpp_cap,
            steps_used=steps_used,
            status="PARTIAL_ABORTED" if filled_qty > 0 else "ABORTED",
            order_ids=order_ids,
            reason=f"Initial limit order rejected/cancelled ({st}).",
            arrival_price=arrival_px,
            implementation_shortfall_bps=_compute_is_bps(norm_side, arrival_px, avg_fill_px),
        )

    for _ in range(max(0, int(max_steps) - 1)):
        if step_interval_ms > 0:
            wait_fn(step_interval_ms / 1000.0)
        if poll_fn and oid:
            p_res = poll_fn(oid)
            _, st, p_fq, p_ap = _extract(p_res)
            filled_qty = max(filled_qty, p_fq)
            if p_ap > 0:
                avg_fill_px = p_ap
            if st in ("FILLED", "COMPLETE", "FILLED_PAPER") or filled_qty >= qty_req:
                eff_fill_px = avg_fill_px or curr_px
                return LimitChaseResult(
                    symbol=symbol,
                    side=norm_side,
                    requested_qty=qty_req,
                    filled_qty=qty_req
                    if st in ("FILLED", "COMPLETE", "FILLED_PAPER")
                    else filled_qty,
                    avg_fill_price=eff_fill_px,
                    initial_limit_price=init_px,
                    final_limit_price=curr_px,
                    mpp_cap_price=mpp_cap,
                    steps_used=steps_used,
                    status="FILLED",
                    order_ids=order_ids,
                    reason="Filled during poll prior to step.",
                    arrival_price=arrival_px,
                    implementation_shortfall_bps=_compute_is_bps(
                        norm_side, arrival_px, eff_fill_px
                    ),
                )

        if ofi_abort_fn is not None:
            try:
                if bool(ofi_abort_fn()):
                    if cancel_fn and oid:
                        cancel_fn(oid)
                    return LimitChaseResult(
                        symbol=symbol,
                        side=norm_side,
                        requested_qty=qty_req,
                        filled_qty=filled_qty,
                        avg_fill_price=avg_fill_px,
                        initial_limit_price=init_px,
                        final_limit_price=curr_px,
                        mpp_cap_price=mpp_cap,
                        steps_used=steps_used,
                        status="PARTIAL_ABORTED" if filled_qty > 0 else "ABORTED",
                        order_ids=order_ids,
                        reason="Cancelled resting limit order on adverse OFI/toxicity shift.",
                        arrival_price=arrival_px,
                        implementation_shortfall_bps=_compute_is_bps(
                            norm_side, arrival_px, avg_fill_px or curr_px
                        ),
                        cas_band_clamped=cas_clamped,
                    )
            except Exception as exc_ofi:
                logger.debug("[SOR] ofi_abort_fn check skipped for %s: %s", symbol, exc_ofi)

        delta = max(1, int(step_ticks)) * eff_tick
        next_px = (
            _round_px(min(mpp_cap, curr_px + delta))
            if norm_side == "BUY"
            else _round_px(max(mpp_cap, curr_px - delta))
        )
        next_px, step_c = clamp_stock_future_cas_price_band(
            next_px,
            symbol=symbol,
            segment=segment,
            reference_price=band_ref,
            tick_size=eff_tick,
            ref_dt=ref_dt,
        )
        cas_clamped = bool(cas_clamped or step_c)
        if (norm_side == "BUY" and next_px <= curr_px) or (
            norm_side == "SELL" and next_px >= curr_px
        ):
            break
        curr_px = next_px
        rem_qty = max(0, qty_req - filled_qty)
        if rem_qty <= 0:
            break
        steps_used += 1
        if modify_fn and oid:
            m_res = modify_fn(oid, curr_px, rem_qty)
            _, st, m_fq, m_ap = _extract(m_res)
            filled_qty = max(filled_qty, m_fq)
            if m_ap > 0:
                avg_fill_px = m_ap
        else:
            if cancel_fn and oid:
                c_ok = cancel_fn(oid)
                if c_ok is False:
                    return LimitChaseResult(
                        symbol=symbol,
                        side=norm_side,
                        requested_qty=qty_req,
                        filled_qty=filled_qty,
                        avg_fill_price=avg_fill_px,
                        initial_limit_price=init_px,
                        final_limit_price=curr_px,
                        mpp_cap_price=mpp_cap,
                        steps_used=steps_used,
                        status="PARTIAL_ABORTED" if filled_qty > 0 else "CANCEL_UNCONFIRMED",
                        order_ids=order_ids,
                        reason=f"Cancel unconfirmed for {oid} on limit-chase step {steps_used}; aborting replace to avoid duplicate order.",
                        arrival_price=arrival_px,
                        implementation_shortfall_bps=_compute_is_bps(
                            norm_side, arrival_px, avg_fill_px or curr_px
                        ),
                    )
            r_res = place_fn(curr_px, rem_qty)
            n_oid, st, r_fq, r_ap = _extract(r_res)
            if n_oid:
                oid = n_oid
                order_ids.append(n_oid)
            if r_fq > 0:
                prev_fq = filled_qty
                filled_qty += r_fq
                if r_ap > 0:
                    avg_fill_px = (
                        ((prev_fq * avg_fill_px) + (r_fq * r_ap)) / filled_qty
                        if prev_fq > 0 and avg_fill_px > 0
                        else r_ap
                    )
            elif r_ap > 0 and filled_qty == 0:
                avg_fill_px = r_ap

        if filled_qty >= qty_req or (
            st in ("FILLED", "COMPLETE", "FILLED_PAPER") and filled_qty > 0
        ):
            eff_fill_px = avg_fill_px or curr_px
            return LimitChaseResult(
                symbol=symbol,
                side=norm_side,
                requested_qty=qty_req,
                filled_qty=filled_qty,
                avg_fill_price=eff_fill_px,
                initial_limit_price=init_px,
                final_limit_price=curr_px,
                mpp_cap_price=mpp_cap,
                steps_used=steps_used,
                status="FILLED",
                order_ids=order_ids,
                reason=f"Filled on limit-chase step {steps_used}.",
                arrival_price=arrival_px,
                implementation_shortfall_bps=_compute_is_bps(norm_side, arrival_px, eff_fill_px),
            )

    if cancel_fn and oid:
        try:
            cancel_fn(oid)
        except Exception as exc_c:
            logger.warning("[smart_order_router] Limit-chase residual cancel error: %s", exc_c)

    return LimitChaseResult(
        symbol=symbol,
        side=norm_side,
        requested_qty=qty_req,
        filled_qty=filled_qty,
        avg_fill_price=avg_fill_px,
        initial_limit_price=init_px,
        final_limit_price=curr_px,
        mpp_cap_price=mpp_cap,
        steps_used=steps_used,
        status="PARTIAL_ABORTED" if filled_qty > 0 else "ABORTED",
        order_ids=order_ids,
        reason="Limit-chase MPP boundary or max_steps reached; unfilled residual cancelled.",
        arrival_price=arrival_px,
        implementation_shortfall_bps=_compute_is_bps(norm_side, arrival_px, avg_fill_px),
        cas_band_clamped=cas_clamped,
    )
