"""
engine/pretrade.py
──────────────────
P3-B: Pre-Trade Validation Engine.

Runs a comprehensive battery of checks BEFORE any order is submitted
to paper or live broker. All checks are deterministic and pure-Python.

Validation gates (in order):
  1. Kill switch check (SYSTEM → BROKER → ACCOUNT → USER → STRATEGY → SYMBOL)
  2. Market session check (is the market open for this segment?)
  3. Instrument validity (instrument exists, not expired, tradable)
  4. Tick size / lot size compliance
  5. Price band compliance (circuit limits for NSE/BSE)
  6. Buying power / margin sufficiency
  7. Holdings sufficiency (for SELL orders)
  8. Stale data gate (prices must be fresh within threshold)
  9. Portfolio risk gate (per-symbol concentration, daily loss cap)
  10. Anti-FOMO & No-Chase gate (prevents buying climax extensions or market runaway)

Returns a structured PreTradeValidationResult with:
  - is_eligible: bool
  - blocking_reasons: list[str]  (non-empty → blocked)
  - warnings: list[str]          (non-blocking advisories)
  - gate_results: dict[str, GateResult]
  - correlation_id: str
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import os
import re
import threading
from typing import Any, Optional

from config.constants import IST
from engine.kill_switch import get_kill_switch_registry
from engine.observability import new_correlation_id

logger = logging.getLogger(__name__)

_PRETRADE_TELEMETRY_LOCK = threading.Lock()
_PRETRADE_EXCEPTION_COUNTS: dict[str, int] = {}


def _record_pretrade_exception(gate: str) -> None:
    """Increment structured per-gate exception counter for degraded-gate observability."""
    with _PRETRADE_TELEMETRY_LOCK:
        _PRETRADE_EXCEPTION_COUNTS[gate] = _PRETRADE_EXCEPTION_COUNTS.get(gate, 0) + 1


def get_pretrade_exception_telemetry() -> dict[str, int]:
    """Return a copy of per-gate degraded exception counts recorded since boot."""
    with _PRETRADE_TELEMETRY_LOCK:
        return dict(_PRETRADE_EXCEPTION_COUNTS)


# ── Constants ─────────────────────────────────────────────────────────────────

# NSE price band defaults (circuit filter %)
NSE_DEFAULT_PRICE_BAND_PCT = 20.0  # ±20% from prev close

# Data freshness — reject orders if quote is older than this
MAX_QUOTE_AGE_SECONDS = 60.0

# Portfolio concentration limits
MAX_SINGLE_SYMBOL_CONCENTRATION_PCT = 20.0  # Max 20% of portfolio in one symbol
MAX_DAILY_LOSS_CAP_PCT = 3.0  # Max 3% daily drawdown triggers advisory

# Tick size defaults (paisa) for equities on NSE
DEFAULT_TICK_SIZE = 0.05  # ₹0.05

# Segment → standard lot sizes
SEGMENT_LOT_SIZES: dict[str, int] = {
    "EQ": 1,
    "FUT": 1,  # Varies by contract — actual lot from instrument master
    "OPT": 1,
    "CDS": 1000,  # Currency futures/options: 1000 units
    "MCX": 1,  # Commodity: varies by contract
}


# ── Result Types ──────────────────────────────────────────────────────────────


@dataclass
class GateResult:
    """Result for a single pre-trade validation gate."""

    gate: str
    passed: bool
    reason: Optional[str] = None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def blocked(self) -> bool:
        return not self.passed


@dataclass
class PreTradeValidationResult:
    """
    Complete pre-trade validation result.

    is_eligible=True only when ALL mandatory gates pass.
    Warnings are non-blocking advisories (e.g. high concentration).
    """

    correlation_id: str
    symbol: str
    side: str  # "BUY" or "SELL"
    quantity: int
    price: Optional[float]  # None for MARKET orders
    order_type: str  # "MARKET" / "LIMIT" / "SL" / "SL-M"
    segment: str  # "EQ" / "FUT" / "OPT" / "CDS" / "MCX"
    broker: Optional[str]
    account: Optional[str]
    user: Optional[str]
    strategy: Optional[str]

    is_eligible: bool
    blocking_reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    gate_results: dict[str, GateResult] = field(default_factory=dict)
    validated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "correlation_id": self.correlation_id,
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "price": self.price,
            "order_type": self.order_type,
            "segment": self.segment,
            "broker": self.broker,
            "is_eligible": self.is_eligible,
            "blocking_reasons": self.blocking_reasons,
            "warnings": self.warnings,
            "gate_results": {
                k: {
                    "gate": v.gate,
                    "passed": v.passed,
                    "reason": v.reason,
                    "details": v.details,
                }
                for k, v in self.gate_results.items()
            },
            "validated_at": self.validated_at,
        }


# ── Individual Gate Implementations ──────────────────────────────────────────


def _gate_kill_switch(
    broker: Optional[str],
    account: Optional[str],
    user: Optional[str],
    strategy: Optional[str],
    symbol: str,
) -> GateResult:
    """Gate 1: Check all active kill switches."""
    try:
        registry = get_kill_switch_registry()
        blocked, reasons = registry.is_blocked(
            broker=broker,
            account=account,
            user=user,
            strategy=strategy,
            symbol=symbol,
        )
        if blocked:
            return GateResult(
                gate="kill_switch",
                passed=False,
                reason="; ".join(reasons),
                details={"active_blocks": reasons},
            )
        return GateResult(gate="kill_switch", passed=True)
    except Exception as exc:
        # Kill switch gate failure is itself a blocker (fail-safe)
        return GateResult(
            gate="kill_switch",
            passed=False,
            reason=f"Kill switch check failed: {exc}",
        )


def _gate_market_session(
    segment: str,
    symbol: Optional[str] = None,
    ref_dt: Optional[datetime] = None,
) -> GateResult:
    """
    Gate 2: Verify the market is open for this segment using effective-dated rule_schedule.
    """
    try:
        from datetime import time as dtime
        from datetime import date as dt_date

        from config.constants import IST_ZONE as ist

        if ref_dt is not None:
            now_ist = (
                ref_dt.replace(tzinfo=ist) if ref_dt.tzinfo is None else ref_dt.astimezone(ist)
            )
        else:
            now_ist = datetime.now(tz=ist)
        weekday = now_ist.weekday()  # 0=Mon, 6=Sun
        now_time = now_ist.time()

        # Weekend check
        if weekday >= 5:  # Saturday or Sunday
            return GateResult(
                gate="market_session",
                passed=False,
                reason=f"Market closed: Weekend ({now_ist.strftime('%A')})",
                details={"weekday": weekday},
            )

        seg = {
            "EQUITY_DELIVERY": "EQ",
            "EQUITY_INTRADAY": "EQ",
            "EQUITY": "EQ",
            "OPTIONS": "OPT",
            "FUTURES": "FUT",
            "COMMODITY": "MCX",
            "CURRENCY": "CDS",
        }.get(segment.upper(), segment.upper())

        # Exchange holiday check (respect BSE/BFO for SENSEX/BANKEX)
        from market.calendar import is_trading_holiday, get_holiday_reason

        sym_u = (symbol or "").upper()
        is_bse_sym = sym_u.startswith(("BSE:", "BFO:")) or any(
            idx in sym_u for idx in ("SENSEX", "BANKEX")
        )
        exch = (
            "MCX" if seg == "MCX" else ("CDS" if seg == "CDS" else ("BSE" if is_bse_sym else "NSE"))
        )
        if is_trading_holiday(check_date=now_ist.date(), exchange=exch, ref_time=now_time):
            h_name = (
                get_holiday_reason(check_date=now_ist.date(), exchange=exch)
                or "Official Exchange Holiday"
            )
            return GateResult(
                gate="market_session",
                passed=False,
                reason=f"Market closed: {h_name} ({now_ist.date()})",
                details={"holiday": h_name, "date": str(now_ist.date()), "exchange": exch},
            )
        if seg in ("EQ", "FUT", "OPT"):
            open_t = dtime(9, 15)
            from market.rule_schedule import derivative_close

            if seg in ("FUT", "OPT"):
                expiring_index = False
                if now_ist.date() >= dt_date(2026, 12, 7):
                    expiry_class = _expiring_index_contract(symbol, now_ist.date())
                    if expiry_class is None:
                        return GateResult(
                            gate="market_session",
                            passed=False,
                            reason="Current derivative master data is required to verify the December 2026 session cutoff.",
                        )
                    expiring_index = expiry_class
                close_t = derivative_close(now_ist.date(), expiring_index=expiring_index)
            else:
                from market.rule_schedule import cash_continuous_close
                from market.instruments import is_derivative_eligible

                close_t = cash_continuous_close(
                    now_ist.date(), cas_eligible=bool(symbol and is_derivative_eligible(symbol))
                )
        elif seg == "MCX":
            from market.rule_schedule import mcx_close

            open_t = dtime(9, 0)
            close_t = mcx_close(now_ist.date())
        elif seg == "CDS":
            from market.rule_schedule import cds_close

            open_t = dtime(9, 0)
            close_t = cds_close(now_ist.date())
        else:
            # Unknown segment — pass with warning
            return GateResult(
                gate="market_session",
                passed=False,
                reason=f"Unknown segment '{segment}' — session check skipped",
            )

        if open_t <= now_time < close_t:
            return GateResult(
                gate="market_session",
                passed=True,
                details={"current_ist": now_ist.isoformat(), "segment": seg},
            )
        else:
            return GateResult(
                gate="market_session",
                passed=False,
                reason=f"Market closed for {seg}: {now_time.strftime('%H:%M')} IST is outside {open_t.strftime('%H:%M')}–{close_t.strftime('%H:%M')}",
                details={"current_ist": now_ist.isoformat()},
            )
    except Exception as exc:
        return GateResult(
            gate="market_session",
            passed=False,
            reason=f"Session check error: {exc}",
        )


def _gate_cas_window_transition(
    symbol: str,
    segment: str,
    order_type: str,
    ref_dt: Optional[datetime] = None,
    is_modification: bool = False,
    *,
    validity: str = "DAY",
    is_iceberg: bool = False,
    disclosed_qty: int = 0,
    is_cancellation: bool = False,
    routing_mode: Optional[str] = None,
) -> GateResult:
    """Enforce Dec 7, 2026 CAS operational parity + Feb 8, 2027 Phase 2 CAS transition controls."""
    try:
        from datetime import date as dt_date, time as dtime
        from config.constants import IST_ZONE
        from market.rule_schedule import (
            cas_phase,
            is_cas_order_transition_active,
            is_cas_window,
        )

        now_ist = ref_dt or datetime.now(IST_ZONE)
        if now_ist.tzinfo is None:
            now_ist = now_ist.replace(tzinfo=IST_ZONE)
        seg = (segment or "").upper().strip()
        sym_u = (symbol or "").upper().strip()
        if seg not in ("EQ", "EQUITY", "EQUITY_DELIVERY", "EQUITY_INTRADAY"):
            return GateResult(gate="cas_transition", passed=True)
        import re

        if sym_u.startswith(("NFO:", "BFO:", "MCX:", "CDS:")) or bool(
            re.search(r"(?:\d+(?:CE|PE)|-?FUT)$", sym_u)
        ):
            return GateResult(gate="cas_transition", passed=True)

        in_cas = is_cas_window(now_ist)
        phase = cas_phase(now_ist)
        ot = (order_type or "LIMIT").upper().strip()
        val_u = (validity or "DAY").upper().strip()
        route_u = (routing_mode or "").upper().strip()
        iceberg_req = bool(
            is_iceberg or int(disclosed_qty or 0) > 0 or route_u == "ICEBERG" or ot == "ICEBERG"
        )

        # Dec 7, 2026+ live Fyers/NSE CAS operational controls (15:30-15:40 IST)
        if now_ist.date() >= dt_date(2026, 12, 7) and in_cas:
            if ot in ("SL", "SL-M", "SLM", "SL_MARKET", "SL_LIMIT"):
                return GateResult(
                    gate="cas_transition",
                    passed=False,
                    reason=(
                        f"NSE CAS (15:30–15:40 IST) prohibits {ot} stop-loss orders for {symbol}."
                    ),
                    details={"cas_phase": phase, "order_type": ot, "rule": "DEC7_CAS_BLOCK_SL"},
                )
            if val_u == "IOC":
                return GateResult(
                    gate="cas_transition",
                    passed=False,
                    reason=f"NSE CAS (15:30–15:40 IST) prohibits IOC validity orders for {symbol}.",
                    details={"cas_phase": phase, "validity": val_u, "rule": "DEC7_CAS_BLOCK_IOC"},
                )
            if iceberg_req:
                return GateResult(
                    gate="cas_transition",
                    passed=False,
                    reason=f"NSE CAS (15:30–15:40 IST) prohibits Iceberg/disclosed orders for {symbol}.",
                    details={"cas_phase": phase, "rule": "DEC7_CAS_BLOCK_ICEBERG"},
                )
            if (
                (is_modification or is_cancellation)
                and dtime(15, 36) <= now_ist.time() < dtime(15, 40)
                and ot
                in (
                    "MARKET",
                    "MKT",
                    "SL-M",
                )
            ):
                op = "cancellation" if is_cancellation else "modification"
                return GateResult(
                    gate="cas_transition",
                    passed=False,
                    reason=(f"NSE CAS (15:36–15:40 IST) blocks {ot} order {op} for {symbol}."),
                    details={
                        "cas_phase": phase,
                        "is_modification": is_modification,
                        "is_cancellation": is_cancellation,
                        "rule": "DEC7_CAS_BLOCK_MARKET_MOD_CANCEL",
                    },
                )

        if not is_cas_order_transition_active(now_ist.date()):
            return GateResult(gate="cas_transition", passed=True)

        in_cas = is_cas_window(now_ist)
        phase = cas_phase(now_ist)
        if not in_cas and phase not in (
            "CAS_REF_PRICE_TRANSITION",
            "CAS_ORDER_ENTRY_ALL",
            "CAS_ORDER_ENTRY_LIMIT_ONLY",
            "CAS_MATCHING",
        ):
            return GateResult(gate="cas_transition", passed=True)

        action_label = "Order modification" if is_modification else "Order entry"
        if phase == "CAS_REF_PRICE_TRANSITION":
            return GateResult(
                gate="cas_transition",
                passed=False,
                reason=(
                    f"Phase 2 CAS (15:30–15:31 IST {phase}) freezes equity {action_label.lower()} "
                    f"for {symbol} during CTS-to-CAS reference price transition."
                ),
                details={"cas_phase": phase, "is_modification": is_modification},
            )
        if phase == "CAS_MATCHING":
            return GateResult(
                gate="cas_transition",
                passed=False,
                reason=(
                    f"Phase 2 CAS (15:40–15:45 IST {phase}) blocks equity {action_label.lower()} "
                    f"for {symbol} during closing auction matching."
                ),
                details={"cas_phase": phase, "is_modification": is_modification},
            )

        ot = (order_type or "LIMIT").upper().strip()
        if (phase == "CAS_ORDER_ENTRY_LIMIT_ONLY" or now_ist.time() >= dtime(15, 36)) and ot in (
            "MARKET",
            "SL-M",
        ):
            return GateResult(
                gate="cas_transition",
                passed=False,
                reason=(
                    f"Phase 2 CAS (15:36–15:40 IST) permits only LIMIT orders/{action_label.lower()} "
                    f"for {symbol}; {ot} orders are rejected."
                ),
                details={"cas_phase": phase, "is_modification": is_modification},
            )
        return GateResult(
            gate="cas_transition",
            passed=True,
            details={
                "cas_phase": phase,
                "is_modification": is_modification,
                "warning": (
                    f"{action_label} placed during SEBI Phase 2 CAS transition window "
                    f"({phase}, 15:30–15:40 IST)."
                ),
            },
        )
    except (ImportError, AttributeError, ValueError, TypeError, RuntimeError) as exc:
        _record_pretrade_exception("cas_transition")
        logger.warning(f"[pretrade] CAS transition check degraded for {symbol}: {exc}")
        return GateResult(
            gate="cas_transition",
            passed=False,
            reason=f"CAS transition check unavailable (fail-closed): {exc}",
        )


def _expiring_index_contract(symbol: Optional[str], session_date) -> Optional[bool]:
    """Return expiry-day index classification from a listed derivative master row."""
    if not symbol:
        return None
    try:
        from datetime import datetime as dt_datetime
        from config.constants import IST_ZONE
        from engine.option_resolver import is_index_symbol
        from market.symbol_master import get_symbol_info

        info = get_symbol_info(symbol, require_fresh=True)
        if not isinstance(info, dict) or not info.get("expiryDate"):
            return None
        expiry = dt_datetime.fromtimestamp(float(info["expiryDate"]), tz=IST_ZONE).date()
        underlying = str(info.get("underSym") or info.get("exSymbol") or "").strip()
        if not underlying:
            return None
        return expiry == session_date and is_index_symbol(underlying)
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        logger.warning(
            "[PreTrade] Could not resolve derivative session cutoff for %s: %s", symbol, exc
        )
        return None


def _gate_fno_ban_period(
    symbol: str,
    segment: str,
    side: str = "BUY",
    held_quantity: Optional[int] = None,
    quantity: int = 0,
    require_context: bool = False,
    pending_exit_quantity: int = 0,
    futeq_net_cr: Optional[float] = None,
    futeq_gross_cr: Optional[float] = None,
) -> GateResult:
    """
    Gate 2b: Verify security is not in the F&O Ban Period or NSE/BSE exclusion for fresh position initiation.

    SEBI/NCL Mandate:
      - Securities exceeding 95% MWPL enter the F&O Ban Period.
      - Excluded securities (e.g. IEX/IREDA eff. 2026-11-25) prohibit fresh derivative entries.
      - NSE/SURV/77682 index FutEq position limits prohibit breaching new index risk.
      - Position reduction / unwinding (held_quantity > 0 and selling <= held_quantity - pending_exits,
        or held_quantity < 0 and buying <= abs(held_quantity) - pending_exits) is permitted.
      - An unverified/stale ban snapshot (EMPTY_DEFAULT) fails closed when require_context=True.
    """
    seg = segment.upper()
    if seg not in ("OPT", "FUT", "FNO", "OPTIONS", "FUTURES"):
        return GateResult(gate="fno_ban_period", passed=True)

    try:
        from market.fno_ban import (
            evaluate_index_position_limit_status,
            evaluate_mwpl_risk_tier,
            get_fno_ban_status,
            is_in_fno_ban,
        )
        from market.instruments import is_derivative_eligible
        from config.constants import IST_ZONE

        session_dt = datetime.now(IST_ZONE).date()
        is_excluded = not is_derivative_eligible(symbol, as_of=session_dt)

        def _strict_reducing() -> bool:
            if held_quantity is None or held_quantity == 0:
                return False
            order_qty = abs(int(quantity or 0))
            reserved_exit = max(0, abs(int(pending_exit_quantity or 0)))
            if order_qty <= 0 or (order_qty + reserved_exit) > abs(int(held_quantity)):
                return False
            if held_quantity > 0 and side.upper() == "SELL":
                return True
            if held_quantity < 0 and side.upper() == "BUY":
                return True
            return False

        if is_excluded:
            if _strict_reducing():
                return GateResult(
                    gate="fno_ban_period",
                    passed=True,
                    reason=f"Closing/unwinding permitted for F&O-excluded symbol {symbol}",
                )
            return GateResult(
                gate="fno_ban_period",
                passed=False,
                reason=f"Derivative Exclusion Veto: {symbol} is excluded from active F&O contracts as of {session_dt.isoformat()}.",
                details={"symbol": symbol, "segment": seg, "excluded": True},
            )

        idx_limit = evaluate_index_position_limit_status(
            symbol,
            futeq_net_cr=futeq_net_cr,
            futeq_gross_cr=futeq_gross_cr,
            session_date=session_dt.isoformat(),
        )
        if idx_limit.get("status") == "BREACH":
            if _strict_reducing():
                return GateResult(
                    gate="fno_ban_period",
                    passed=True,
                    reason=f"Closing/unwinding permitted despite NSE/SURV/77682 index limit breach for {symbol}",
                    details=idx_limit,
                )
            return GateResult(
                gate="fno_ban_period",
                passed=False,
                reason=(
                    f"NSE/SURV/77682 Index Position Limit Breach for {symbol}: "
                    f"net={idx_limit.get('futeq_net_cr')}Cr/{idx_limit.get('intraday_net_cap_cr')}Cr, "
                    f"gross={idx_limit.get('futeq_gross_cr')}Cr/{idx_limit.get('gross_cap_cr')}Cr."
                ),
                details=idx_limit,
            )

        ban_status = get_fno_ban_status(symbol)
        if ban_status == "UNKNOWN" and require_context:
            if _strict_reducing():
                return GateResult(
                    gate="fno_ban_period",
                    passed=True,
                    reason=f"Closing/unwinding permitted for {symbol}",
                )
            return GateResult(
                gate="fno_ban_period",
                passed=False,
                reason=f"F&O Ban status for {symbol} is UNKNOWN (no verified session snapshot).",
                details={"symbol": symbol, "segment": seg, "ban_status": ban_status},
            )

        mwpl_tier = evaluate_mwpl_risk_tier(symbol)
        if not is_in_fno_ban(symbol) and ban_status != "BANNED":
            if mwpl_tier.get("tier") in ("IMMINENT_BAN_RISK", "ELEVATED_MWPL_WATCH"):
                return GateResult(
                    gate="fno_ban_period",
                    passed=True,
                    reason=(
                        f"Pre-Ban MWPL Watch ({mwpl_tier['tier']}: "
                        f"{mwpl_tier['mwpl_utilization_pct']:.1f}%, scale={mwpl_tier['lot_scale']})"
                    ),
                    details=mwpl_tier,
                )
            return GateResult(gate="fno_ban_period", passed=True)

        # Check if this order strictly reduces an existing same-contract position without flipping sign
        is_closing = _strict_reducing()

        if is_closing:
            return GateResult(
                gate="fno_ban_period",
                passed=True,
                reason=f"Position unwinding permitted in ban period for {symbol}",
                details={"held_quantity": held_quantity, "quantity": quantity, "side": side},
            )

        return GateResult(
            gate="fno_ban_period",
            passed=False,
            reason=f"F&O Ban Veto: Security {symbol} is in NSE Ban Period (MWPL > 95%). Fresh or reversing positions prohibited by exchange rules.",
            details={
                "symbol": symbol,
                "segment": seg,
                "held_quantity": held_quantity,
                "quantity": quantity,
            },
        )
    except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _record_pretrade_exception("fno_ban_period")
        logger.warning(f"[pretrade] Ban/MWPL check failed closed for {symbol}: {exc}")
        return GateResult(
            gate="fno_ban_period",
            passed=False,
            reason=f"F&O Ban verification failed closed: {exc}",
            details={"degraded_error": str(exc)},
        )


def _gate_lot_size(
    quantity: int,
    segment: str,
    lot_size: int = 1,
) -> GateResult:
    """Gate 4: Verify quantity is a multiple of the lot size."""
    effective_lot = lot_size if lot_size > 0 else SEGMENT_LOT_SIZES.get(segment.upper(), 1)
    if quantity <= 0:
        return GateResult(
            gate="lot_size",
            passed=False,
            reason=f"Quantity must be positive (got {quantity})",
        )
    if quantity % effective_lot != 0:
        return GateResult(
            gate="lot_size",
            passed=False,
            reason=f"Quantity {quantity} is not a multiple of lot size {effective_lot}",
            details={"required_lot_size": effective_lot, "quantity": quantity},
        )
    return GateResult(gate="lot_size", passed=True, details={"lot_size": effective_lot})


def _gate_tick_size(
    price: Optional[float],
    order_type: str,
    tick_size: float = DEFAULT_TICK_SIZE,
) -> GateResult:
    """Gate 4b: Verify limit price is aligned to tick size."""
    if order_type == "MARKET" or price is None:
        return GateResult(
            gate="tick_size", passed=True, reason="Market order — no price to validate"
        )
    from decimal import Decimal, InvalidOperation

    try:
        px_d = Decimal(str(price))
        tick_d = Decimal(str(tick_size))
        if tick_d <= 0:
            return GateResult(
                gate="tick_size", passed=False, reason=f"Invalid tick size ₹{tick_size}"
            )
        rem_d = px_d % tick_d
        if rem_d == 0 or abs(tick_d - rem_d) < Decimal("0.00001") or rem_d < Decimal("0.00001"):
            return GateResult(gate="tick_size", passed=True)
        remainder = float(rem_d)
    except (InvalidOperation, ValueError, TypeError):
        return GateResult(
            gate="tick_size",
            passed=False,
            reason=f"Invalid numeric price ₹{price} or tick size ₹{tick_size}",
        )
    return GateResult(
        gate="tick_size",
        passed=False,
        reason=f"Price ₹{price} is not aligned to tick size ₹{tick_size}",
        details={"price": price, "tick_size": tick_size, "remainder": remainder},
    )


def _gate_price_band(
    price: Optional[float],
    prev_close: Optional[float],
    order_type: str,
    band_pct: float = NSE_DEFAULT_PRICE_BAND_PCT,
    require_prev_close: bool = False,
    *,
    symbol: str = "",
    segment: str = "",
    ref_dt: Optional[datetime] = None,
    skip_session_check: bool = False,
    cas_reference_price: Optional[float] = None,
) -> GateResult:
    """Gate 5: Verify price is within circuit filter band (incl. ±3% post-15:30 CAS stock futures)."""
    if order_type == "MARKET" or price is None:
        return GateResult(
            gate="price_band",
            passed=True,
            reason="Market order or missing price — band check skipped",
        )

    effective_band_pct = float(band_pct)
    ref_anchor = (
        float(cas_reference_price)
        if cas_reference_price is not None and cas_reference_price > 0
        else prev_close
    )
    band_rule = "STANDARD_CIRCUIT_BAND"
    cas_fut_3pct = False
    try:
        from datetime import date as dt_date

        from config.constants import IST_ZONE
        from engine.smart_order_router import is_stock_future_symbol
        from market.rule_schedule import is_cas_full_window

        eff_ref = (
            ref_dt
            if ref_dt is not None
            else (None if skip_session_check else datetime.now(IST_ZONE))
        )
        if eff_ref is not None:
            if eff_ref.tzinfo is None:
                eff_ref = eff_ref.replace(tzinfo=IST_ZONE)
            else:
                eff_ref = eff_ref.astimezone(IST_ZONE)
            if (
                eff_ref.date() >= dt_date(2026, 12, 7)
                and is_cas_full_window(eff_ref)
                and is_stock_future_symbol(symbol, segment)
            ):
                effective_band_pct = min(effective_band_pct, 3.0)
                band_rule = "DEC7_CAS_POST_1530_FUTURES_3PCT_BAND"
                cas_fut_3pct = True
    except Exception as exc:
        logger.debug("[PreTrade] CAS futures 3%% band check fallback: %s", exc)

    if ref_anchor is None or ref_anchor <= 0:
        if require_prev_close or cas_fut_3pct:
            return GateResult(
                gate="price_band",
                passed=False,
                reason=(
                    "Missing reference/prev_close — post-15:30 CAS ±3% stock futures band cannot be verified"
                    if cas_fut_3pct
                    else "Missing prev_close — price band validation cannot be completed"
                ),
                details={"price": price, "rule": band_rule},
            )
        return GateResult(
            gate="price_band",
            passed=True,
            reason="Market order or missing prev_close — band check skipped",
        )
    lower = ref_anchor * (1 - effective_band_pct / 100)
    upper = ref_anchor * (1 + effective_band_pct / 100)
    if lower <= price <= upper:
        return GateResult(
            gate="price_band",
            passed=True,
            details={
                "lower": round(lower, 2),
                "upper": round(upper, 2),
                "band_pct": effective_band_pct,
                "rule": band_rule,
            },
        )
    return GateResult(
        gate="price_band",
        passed=False,
        reason=(
            f"Price ₹{price} outside ±{effective_band_pct}% "
            f"{'CAS post-15:30 stock futures ' if cas_fut_3pct else 'circuit '}band "
            f"[₹{lower:.2f}–₹{upper:.2f}] from reference ₹{ref_anchor}"
        ),
        details={
            "lower": round(lower, 2),
            "upper": round(upper, 2),
            "band_pct": effective_band_pct,
            "rule": band_rule,
        },
    )


def _gate_buying_power(
    side: str,
    quantity: int,
    price: Optional[float],
    ltp: Optional[float],
    available_cash: Optional[float],
    segment: str,
    symbol: str = "",
    held_quantity: Optional[int] = None,
    underlying_spot: Optional[float] = None,
    is_expiry_day: bool = False,
    is_calendar_spread: bool = False,
    require_context: bool = False,
) -> GateResult:
    """Gate 6: Verify buying power / margin sufficiency for BUY & derivative SELL orders."""
    seg = segment.upper()
    side_up = side.upper()
    effective_price = price if price is not None else (ltp or 0.0)

    import re

    is_option_contract = seg in ("OPT", "OPTIONS") or bool(
        re.search(r"\d+(CE|PE)$", symbol.upper())
    )
    is_futures_contract = seg in ("FUT", "FUTURES") or (
        seg in ("FNO", "FNO_INDEX", "FNO_STOCK") and not is_option_contract
    )

    # 1. Equity SELL check
    if (
        side_up == "SELL"
        and seg in ("EQ", "EQUITY", "EQUITY_DELIVERY", "EQUITY_INTRADAY")
        and not is_option_contract
    ):
        if held_quantity is not None:
            if held_quantity < quantity:
                return GateResult(
                    gate="buying_power",
                    passed=False,
                    reason=f"Insufficient holdings: sell quantity {quantity} exceeds held quantity {held_quantity}",
                    details={"held_quantity": held_quantity, "sell_quantity": quantity},
                )
            return GateResult(
                gate="buying_power",
                passed=True,
                reason=f"Equity sell covered by holdings ({held_quantity} >= {quantity})",
                details={"held_quantity": held_quantity, "sell_quantity": quantity},
            )
        if require_context:
            return GateResult(
                gate="buying_power",
                passed=False,
                reason="Missing holdings quantity — cannot verify equity sell coverage",
            )
        return GateResult(
            gate="buying_power",
            passed=True,
            reason="SELL order — buying power not checked",
        )

    # 2. Derivative SELL check (Short options / short futures)
    if side_up == "SELL" and (is_option_contract or is_futures_contract):
        if available_cash is None:
            if require_context:
                return GateResult(
                    gate="buying_power",
                    passed=False,
                    reason="Missing available_cash for short derivative margin requirement",
                )
            return GateResult(
                gate="buying_power",
                passed=True,
                reason="available_cash not provided — buying power check skipped",
            )

        if effective_price <= 0 and (underlying_spot is None or underlying_spot <= 0):
            return GateResult(
                gate="buying_power",
                passed=False,
                reason="Cannot determine derivative margin: price and LTP are both unavailable",
            )

        from engine.margin_engine import calculate_order_margin

        margin_seg = "OPTIONS" if is_option_contract else "FUTURES"
        spot = underlying_spot
        if is_option_contract and (spot is None or spot <= 0):
            return GateResult(
                gate="buying_power",
                passed=False,
                reason="Cannot compute short option margin: verified underlying_spot is unavailable (refusing strike/LTP fallback).",
                details={"symbol": symbol, "segment": margin_seg},
            )
        if spot is None or spot <= 0:
            spot = ltp or effective_price
            if spot is None or spot <= 0:
                return GateResult(
                    gate="buying_power",
                    passed=False,
                    reason="Cannot compute short futures margin: spot/LTP unavailable.",
                    details={"symbol": symbol, "segment": margin_seg},
                )
        margin_req = calculate_order_margin(
            symbol=symbol,
            price=effective_price,
            quantity=quantity,
            segment=margin_seg,
            side="SELL",
            underlying_spot=spot,
            is_expiry_day=is_expiry_day,
            is_calendar_spread=is_calendar_spread,
        )
        required_margin = margin_req.total_margin_required

        if available_cash >= required_margin:
            return GateResult(
                gate="buying_power",
                passed=True,
                details={
                    "required_margin": round(required_margin, 2),
                    "available_cash": round(available_cash, 2),
                    "span_margin": round(margin_req.span_margin, 2),
                    "exposure_margin": round(margin_req.exposure_margin, 2),
                    "is_short_option": margin_req.is_short_option,
                },
            )
        return GateResult(
            gate="buying_power",
            passed=False,
            reason=f"Insufficient margin for derivative short: need ₹{required_margin:,.2f}, have ₹{available_cash:,.2f}",
            details={
                "required_margin": round(required_margin, 2),
                "available_cash": round(available_cash, 2),
                "span_margin": round(margin_req.span_margin, 2),
                "exposure_margin": round(margin_req.exposure_margin, 2),
            },
        )

    # 3. Non-BUY catch-all
    if side_up != "BUY":
        return GateResult(
            gate="buying_power", passed=True, reason="SELL order — buying power not checked"
        )

    # 4. BUY check
    if available_cash is None:
        if require_context:
            return GateResult(
                gate="buying_power",
                passed=False,
                reason="available_cash is required but was not provided",
            )
        return GateResult(
            gate="buying_power",
            passed=True,
            reason="available_cash not provided — buying power check skipped",
        )

    effective_price = price if price is not None else (ltp or 0.0)
    if effective_price <= 0:
        return GateResult(
            gate="buying_power",
            passed=False,
            reason="Cannot determine order value: price and LTP are both unavailable",
        )

    # Apply margin multipliers
    if seg in ("EQ", "EQUITY", "EQUITY_DELIVERY"):
        margin_fraction = 1.0  # CNC: full value
    elif seg == "EQUITY_INTRADAY":
        margin_fraction = 0.20
    elif seg in ("FUT", "FUTURES", "OPT", "OPTIONS", "FNO", "FNO_INDEX", "FNO_STOCK"):
        margin_fraction = 1.0  # Bought options require full premium cash
    elif seg == "CDS":
        margin_fraction = 0.03
    elif seg == "MCX":
        margin_fraction = 0.05
    else:
        margin_fraction = 1.0

    required_margin = effective_price * quantity * margin_fraction
    if available_cash >= required_margin:
        return GateResult(
            gate="buying_power",
            passed=True,
            details={
                "required_margin": round(required_margin, 2),
                "available_cash": round(available_cash, 2),
            },
        )
    return GateResult(
        gate="buying_power",
        passed=False,
        reason=f"Insufficient margin: need ₹{required_margin:,.2f}, have ₹{available_cash:,.2f}",
        details={
            "required_margin": round(required_margin, 2),
            "available_cash": round(available_cash, 2),
            "margin_fraction": margin_fraction,
        },
    )


def _gate_data_freshness(
    quote_age_seconds: Optional[float],
) -> GateResult:
    """Gate 8: Verify the price data is fresh enough to trade on."""
    if quote_age_seconds is None:
        return GateResult(
            gate="data_freshness",
            passed=False,
            reason="Quote age unknown — cannot validate data freshness. Obtain a live quote first.",
        )
    if quote_age_seconds < 0:
        return GateResult(
            gate="data_freshness",
            passed=False,
            reason=f"Quote timestamp is in the future (age {quote_age_seconds:.1f}s) — rejecting clock-skewed/invalid quote.",
            details={"quote_age_seconds": round(quote_age_seconds, 1)},
        )
    if quote_age_seconds <= MAX_QUOTE_AGE_SECONDS:
        return GateResult(
            gate="data_freshness",
            passed=True,
            details={"quote_age_seconds": round(quote_age_seconds, 1)},
        )
    return GateResult(
        gate="data_freshness",
        passed=False,
        reason=f"Quote is stale: {quote_age_seconds:.0f}s old (max allowed: {MAX_QUOTE_AGE_SECONDS}s)",
        details={
            "quote_age_seconds": round(quote_age_seconds, 1),
            "max_allowed": MAX_QUOTE_AGE_SECONDS,
        },
    )


_CORRELATED_INDEX_BANK_CLUSTER = frozenset(
    {
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "SENSEX",
        "BANKEX",
        "HDFCBANK",
        "ICICIBANK",
        "SBIN",
        "AXISBANK",
        "KOTAKBANK",
    }
)


def _extract_underlying_root(symbol: str) -> str:
    clean = symbol.split(":")[-1].upper().replace("-INDEX", "").replace("-EQ", "").strip()
    for root in sorted(_CORRELATED_INDEX_BANK_CLUSTER, key=len, reverse=True):
        if clean == root or clean.startswith(root):
            return root
    return clean


def _gate_portfolio_risk(
    side: str,
    symbol: str,
    quantity: int,
    ltp: Optional[float],
    portfolio_value: Optional[float],
    daily_pnl: Optional[float],
    require_context: bool = False,
    is_live: bool = False,
    open_positions: Optional[list[dict[str, Any]]] = None,
    max_net_delta_nifty_eq: Optional[float] = None,
    max_abs_vega_inr: Optional[float] = None,
    max_correlated_cluster: int = 4,
    underlying_spot: Optional[float] = None,
) -> tuple[GateResult, list[str]]:
    """
    Gate 9: Portfolio risk, correlated factor cluster, and Greek cap gate.

    Returns (gate_result, warnings). Enforces daily loss cap, single-symbol
    concentration, and post-trade Portfolio Greek / index-bank cluster limits when
    open_positions context is provided.
    """
    warnings: list[str] = []
    details: dict[str, Any] = {}

    if side.upper() != "BUY":
        return GateResult(gate="portfolio_risk", passed=True), warnings

    if ltp and portfolio_value and portfolio_value > 0:
        order_value = ltp * quantity
        concentration_pct = order_value / portfolio_value * 100
        if concentration_pct > MAX_SINGLE_SYMBOL_CONCENTRATION_PCT:
            warnings.append(
                f"High concentration: this order would be {concentration_pct:.1f}% of portfolio "
                f"(limit: {MAX_SINGLE_SYMBOL_CONCENTRATION_PCT}%)"
            )

    if daily_pnl is not None and portfolio_value and portfolio_value > 0:
        daily_loss_pct = abs(daily_pnl) / portfolio_value * 100
        if daily_pnl < 0 and daily_loss_pct >= MAX_DAILY_LOSS_CAP_PCT:
            msg = (
                f"Daily loss cap reached: current daily loss is {daily_loss_pct:.1f}% of portfolio "
                f"(cap: {MAX_DAILY_LOSS_CAP_PCT}%)."
            )
            if is_live or require_context:
                return GateResult(gate="portfolio_risk", passed=False, reason=msg), warnings
            warnings.append(f"{msg} Consider pausing new positions.")

    if open_positions is not None:
        try:
            from engine.portfolio_greeks import calculate_portfolio_greeks

            cand_root = _extract_underlying_root(symbol)
            cluster_count = sum(
                1
                for p in open_positions
                if int(p.get("quantity") or p.get("shares") or 0) != 0
                and _extract_underlying_root(str(p.get("underlying") or p.get("symbol") or ""))
                in _CORRELATED_INDEX_BANK_CLUSTER
            )
            if cand_root in _CORRELATED_INDEX_BANK_CLUSTER:
                cluster_count += 1
            if cluster_count > max(1, int(max_correlated_cluster)):
                msg = (
                    f"Correlated Index/Bank factor cluster limit exceeded: "
                    f"{cluster_count} open/proposed positions (max={max_correlated_cluster})."
                )
                details["cluster_count"] = cluster_count
                if is_live or require_context:
                    return (
                        GateResult(
                            gate="portfolio_risk", passed=False, reason=msg, details=details
                        ),
                        warnings,
                    )
                warnings.append(msg)

            proposed_pos = {
                "symbol": symbol,
                "underlying": cand_root,
                "quantity": quantity,
                "ltp": float(ltp or 0.0),
            }
            spot_map = (
                {cand_root: float(underlying_spot)}
                if underlying_spot and underlying_spot > 0
                else None
            )
            snap = calculate_portfolio_greeks(
                list(open_positions) + [proposed_pos],
                spot_map=spot_map,
                nifty_spot=float(underlying_spot)
                if cand_root == "NIFTY" and underlying_spot
                else None,
            )
            details["portfolio_greeks"] = {
                "net_delta_nifty_eq": snap.net_delta_nifty_eq,
                "net_vega_inr": snap.net_vega_inr,
                "net_theta_daily_inr": snap.net_theta_daily_inr,
            }
            if max_net_delta_nifty_eq is not None and abs(snap.net_delta_nifty_eq) > float(
                max_net_delta_nifty_eq
            ):
                msg = (
                    f"Portfolio Net Delta limit exceeded: {snap.net_delta_nifty_eq:.1f} NIFTY-eq "
                    f"(cap ±{float(max_net_delta_nifty_eq):.1f})."
                )
                if is_live or require_context:
                    return (
                        GateResult(
                            gate="portfolio_risk", passed=False, reason=msg, details=details
                        ),
                        warnings,
                    )
                warnings.append(msg)
            if max_abs_vega_inr is not None and abs(snap.net_vega_inr) > float(max_abs_vega_inr):
                msg = (
                    f"Portfolio Net Vega shock limit exceeded: ₹{snap.net_vega_inr:,.0f}/pt "
                    f"(cap ±₹{float(max_abs_vega_inr):,.0f})."
                )
                if is_live or require_context:
                    return (
                        GateResult(
                            gate="portfolio_risk", passed=False, reason=msg, details=details
                        ),
                        warnings,
                    )
                warnings.append(msg)
        except (ImportError, ValueError, TypeError, KeyError, RuntimeError, OSError) as exc_pg:
            _record_pretrade_exception("portfolio_greek_cap")
            logger.warning(f"[pretrade] Portfolio Greek cap check degraded: {exc_pg}")
            if is_live or require_context:
                return (
                    GateResult(
                        gate="portfolio_risk",
                        passed=False,
                        reason=f"Portfolio Greek cap check failed closed: {exc_pg}",
                        details={"degraded_error": str(exc_pg)},
                    ),
                    warnings,
                )
            warnings.append(f"Portfolio Greek cap degraded: {exc_pg}")

    return GateResult(gate="portfolio_risk", passed=True, details=details), warnings


def _gate_no_chase(
    side: str,
    order_type: str,
    ltp: Optional[float],
    price: Optional[float] = None,
    no_chase_boundary: Optional[float] = None,
    trigger_price: Optional[float] = None,
    max_chase_pct: Optional[float] = None,
    segment: str = "EQ",
    depth_sweep_vwap: Optional[float] = None,
    is_fully_fillable: Optional[bool] = None,
    unfilled_qty: Optional[int] = None,
) -> GateResult:
    """
    Gate 10: Anti-FOMO & No-Chase Gate.

    Protects traders from chasing extended breakouts, buying at the peak of momentum thrusts,
    or executing aggressive market orders when price has run away past setup bounds.
    Now enriched with multi-lot L2/L3 depth-sweep VWAP simulation to prevent execution slippage FOMO.
    """
    effective_ltp = ltp if (ltp is not None and ltp > 0) else depth_sweep_vwap
    if effective_ltp is None or effective_ltp <= 0:
        return GateResult(
            gate="no_chase", passed=True, reason="LTP not provided — no-chase check skipped"
        )

    is_buy = side.upper() in ("BUY", "LONG")
    seg = segment.upper()
    is_derivative = seg in ("OPT", "OPTIONS", "FUT", "FUTURES")
    default_chase_pct = 8.0 if is_derivative else 1.25  # Max 1.25% for equity, 8% for options
    allowed_chase = (
        max_chase_pct if max_chase_pct is not None and max_chase_pct > 0 else default_chase_pct
    )

    # 1. Explicit No-Chase Boundary Validation on top-of-book LTP
    if no_chase_boundary is not None and no_chase_boundary > 0:
        if is_buy and ltp is not None and ltp > no_chase_boundary:
            return GateResult(
                gate="no_chase",
                passed=False,
                reason=(
                    f"FOMO Violation: Live price ₹{ltp:,.2f} exceeds no-chase boundary ₹{no_chase_boundary:,.2f}. "
                    f"Chasing extended moves destroys risk:reward asymmetry."
                ),
                details={"ltp": ltp, "no_chase_boundary": no_chase_boundary, "side": side},
            )
        elif not is_buy and ltp is not None and ltp < no_chase_boundary:
            return GateResult(
                gate="no_chase",
                passed=False,
                reason=(
                    f"FOMO Violation: Live price ₹{ltp:,.2f} has dropped below no-chase boundary ₹{no_chase_boundary:,.2f}. "
                    f"Downside extension exhausted."
                ),
                details={"ltp": ltp, "no_chase_boundary": no_chase_boundary, "side": side},
            )

    # 2. Multi-Lot Depth Sweep VWAP vs No-Chase Boundary Validation
    # Even if top-of-book LTP is compliant, sweeping through the book to fill the entire order
    # must not push the volume-weighted average fill price past the no-chase boundary.
    if (
        depth_sweep_vwap is not None
        and depth_sweep_vwap > 0
        and no_chase_boundary is not None
        and no_chase_boundary > 0
    ):
        if is_buy and depth_sweep_vwap > no_chase_boundary:
            slip_pct = ((depth_sweep_vwap / ltp) - 1.0) * 100.0 if (ltp and ltp > 0) else 0.0
            return GateResult(
                gate="no_chase",
                passed=False,
                reason=(
                    f"FOMO Depth Sweep Violation: Simulated fill VWAP ₹{depth_sweep_vwap:,.2f} sweeps past "
                    f"no-chase boundary ₹{no_chase_boundary:,.2f} (top-of-book LTP: ₹{ltp:,.2f}, slippage: +{slip_pct:.2f}%). "
                    f"Multi-lot market impact causes excessive slippage and destroys risk:reward asymmetry."
                ),
                details={
                    "ltp": ltp,
                    "depth_sweep_vwap": depth_sweep_vwap,
                    "no_chase_boundary": no_chase_boundary,
                    "slippage_pct": round(slip_pct, 2),
                    "is_fully_fillable": is_fully_fillable,
                    "unfilled_qty": unfilled_qty,
                    "side": side,
                },
            )
        elif not is_buy and depth_sweep_vwap < no_chase_boundary:
            slip_pct = ((ltp / depth_sweep_vwap) - 1.0) * 100.0 if (ltp and ltp > 0) else 0.0
            return GateResult(
                gate="no_chase",
                passed=False,
                reason=(
                    f"FOMO Depth Sweep Violation: Simulated fill VWAP ₹{depth_sweep_vwap:,.2f} sweeps below "
                    f"no-chase boundary ₹{no_chase_boundary:,.2f} (top-of-book LTP: ₹{ltp:,.2f}, slippage: -{slip_pct:.2f}%). "
                    f"Downside extension exhausted."
                ),
                details={
                    "ltp": ltp,
                    "depth_sweep_vwap": depth_sweep_vwap,
                    "no_chase_boundary": no_chase_boundary,
                    "slippage_pct": round(slip_pct, 2),
                    "is_fully_fillable": is_fully_fillable,
                    "unfilled_qty": unfilled_qty,
                    "side": side,
                },
            )

    # 3. Market Order Runaway / Climax Chase Validation (evaluates both LTP and Depth Sweep VWAP)
    # If executing a MARKET order, verify price has not run far above intended trigger/baseline
    ref_price = trigger_price if (trigger_price and trigger_price > 0) else price
    if order_type.upper() == "MARKET" and ref_price and ref_price > 0:
        check_price = depth_sweep_vwap if (depth_sweep_vwap and depth_sweep_vwap > 0) else ltp
        if check_price is not None:
            price_desc = "Simulated fill VWAP" if depth_sweep_vwap else "Live price"
            if is_buy and check_price > (ref_price * (1.0 + allowed_chase / 100.0)):
                chase_dist_pct = ((check_price / ref_price) - 1.0) * 100.0
                return GateResult(
                    gate="no_chase",
                    passed=False,
                    reason=(
                        f"FOMO Market Order Violation: {price_desc} ₹{check_price:,.2f} has run +{chase_dist_pct:.2f}% "
                        f"above baseline ₹{ref_price:,.2f} (max chase: {allowed_chase:.1f}%). Mandate Limit on Pullback."
                    ),
                    details={
                        "ltp": ltp,
                        "depth_sweep_vwap": depth_sweep_vwap,
                        "baseline_price": ref_price,
                        "chase_pct": round(chase_dist_pct, 2),
                        "max_allowed_pct": allowed_chase,
                    },
                )
            elif not is_buy and check_price < (ref_price * (1.0 - allowed_chase / 100.0)):
                chase_dist_pct = ((ref_price / check_price) - 1.0) * 100.0
                return GateResult(
                    gate="no_chase",
                    passed=False,
                    reason=(
                        f"FOMO Market Order Violation: {price_desc} ₹{check_price:,.2f} has dumped -{chase_dist_pct:.2f}% "
                        f"below baseline ₹{ref_price:,.2f} (max chase: {allowed_chase:.1f}%). Mandate Limit on Pullback."
                    ),
                    details={
                        "ltp": ltp,
                        "depth_sweep_vwap": depth_sweep_vwap,
                        "baseline_price": ref_price,
                        "chase_pct": round(chase_dist_pct, 2),
                        "max_allowed_pct": allowed_chase,
                    },
                )

    return GateResult(
        gate="no_chase",
        passed=True,
        details={
            "ltp": ltp,
            "depth_sweep_vwap": depth_sweep_vwap,
            "no_chase_boundary": no_chase_boundary,
        },
    )


def _gate_bid_ask_spread(
    symbol: str,
    order_type: str,
    side: str,
    ltp: Optional[float] = None,
    best_bid: Optional[float] = None,
    best_ask: Optional[float] = None,
    segment: str = "EQ",
    tick_size: float = 0.05,
    require_depth: bool = False,
) -> GateResult:
    """
    Gate 11: Real-Time Bid-Ask Spread Expansion & Microstructure Liquidity Gate.

    Protects traders from executing market orders into illiquid air pockets,
    during spread expansion shocks (e.g. market maker quote pullouts before high-impact events),
    or when wide bid-ask spread causes immediate double-digit slippage drag.
    """
    ord_type = (order_type or "MARKET").upper()
    seg = (segment or "EQ").upper()
    is_opt = seg in ("OPT", "OPTIONS") or bool(re.search(r"\d+(CE|PE)$", symbol.upper()))

    b = best_bid
    a = best_ask

    # Auto-resolve bid/ask from in-memory BisectDepthBook if not supplied
    if b is None or b <= 0 or a is None or a <= 0:
        try:
            from market.order_book import get_depth_book

            clean = symbol.split(":")[-1].upper() if ":" in symbol else symbol.upper()
            book = get_depth_book(symbol)
            if not (book and book.best_bid > 0 and book.best_ask > 0) and clean != symbol:
                book = get_depth_book(clean)
            if book and book.best_bid > 0 and book.best_ask > 0:
                b = book.best_bid
                a = book.best_ask
        except Exception as _e_depth:
            logger.debug(f"[pretrade] Depth book resolution skipped for spread gate: {_e_depth}")

    if b is None or b <= 0 or a is None or a <= 0:
        if require_depth and is_opt and ord_type in ("MARKET", "SL-M"):
            return GateResult(
                gate="bid_ask_spread",
                passed=False,
                reason=(
                    f"Microstructure Liquidity Gate: Inside bid-ask depth unavailable for live {ord_type} "
                    f"option order on {symbol}. Specify LIMIT price or await live L2 depth."
                ),
            )
        return GateResult(
            gate="bid_ask_spread",
            passed=True,
            reason="Inside spread unavailable — spread check skipped",
        )

    spread = round(a - b, 4)
    if spread < 0:
        # Crossed book anomaly (bid > ask)
        return GateResult(
            gate="bid_ask_spread",
            passed=False,
            reason=f"Data Anomaly: Crossed order book detected for {symbol} (Bid ₹{b:.2f} > Ask ₹{a:.2f}). Execution halted.",
            details={"best_bid": b, "best_ask": a, "spread": spread},
        )

    calc_ltp = ltp if (ltp and ltp > 0) else ((a + b) / 2.0)
    spread_pct = round((spread / calc_ltp * 100.0), 3) if calc_ltp > 0 else 0.0

    # Option Spread Checks:
    # On options, normal spread can be 1-3 ticks (e.g. ₹0.05 - ₹0.15).
    # Spread expansion shock occurs when spread > max(1.50, 0.04 * ltp) and spread > 6 ticks.
    if is_opt:
        max_allowed_spread_pts = max(1.50, 0.04 * calc_ltp)
        max_allowed_ticks = 6
        if ord_type in ("MARKET", "SL-M") and (
            spread > max_allowed_spread_pts and (spread / max(0.01, tick_size)) > max_allowed_ticks
        ):
            return GateResult(
                gate="bid_ask_spread",
                passed=False,
                reason=(
                    f"Microstructure Liquidity Gate: Option spread for {symbol} is blown out to ₹{spread:.2f} "
                    f"({spread_pct:.1f}% of LTP ₹{calc_ltp:.2f}, {int(spread / tick_size)} ticks). "
                    f"Market orders prohibited during spread expansion shock. Mandate LIMIT order."
                ),
                details={
                    "best_bid": b,
                    "best_ask": a,
                    "spread": spread,
                    "spread_pct": spread_pct,
                    "tick_size": tick_size,
                },
            )
    else:
        # Equity & Futures Spread Checks:
        # Normal spread in liquid large-cap/mid-cap is 0.02% - 0.10%.
        # Spread > 0.40% and spread > 5 ticks flags wide illiquidity.
        if ord_type in ("MARKET", "SL-M") and (
            spread_pct > 0.40 and (spread / max(0.01, tick_size)) > 5
        ):
            return GateResult(
                gate="bid_ask_spread",
                passed=False,
                reason=(
                    f"Microstructure Liquidity Gate: Spread for {symbol} is ₹{spread:.2f} "
                    f"({spread_pct:.2f}% of LTP ₹{calc_ltp:.2f}). Market orders prohibited during wide spread shock. Use LIMIT order."
                ),
                details={
                    "best_bid": b,
                    "best_ask": a,
                    "spread": spread,
                    "spread_pct": spread_pct,
                    "tick_size": tick_size,
                },
            )

    return GateResult(
        gate="bid_ask_spread",
        passed=True,
        details={"best_bid": b, "best_ask": a, "spread": spread, "spread_pct": spread_pct},
    )


def _gate_sebi_physical_settlement(
    symbol: str,
    segment: str,
    quantity: int,
    price: Optional[float] = None,
    ltp: Optional[float] = None,
    available_cash: Optional[float] = None,
    dte: Optional[int] = None,
    underlying_spot: Optional[float] = None,
    exchange: str = "NSE",
    side: str = "BUY",
    held_quantity: Optional[int] = None,
    ref_dt: Optional[datetime] = None,
) -> tuple[GateResult, list[str]]:
    """
    Gate 12: SEBI Compulsory Physical Settlement Risk Sentinel.

    Evaluates single-stock derivative contracts entering mandatory physical delivery
    expiry window (DTE <= 4 or E-4 trading-session window).
    Blocks non-unwinding ITM / near-ATM (<= 3% moneyness) stock options in T-4 window
    and enforces SEBI full delivery-value capital checks.
    """
    warnings: list[str] = []
    clean = symbol.split(":")[-1].upper() if ":" in symbol else symbol.upper()

    try:
        from engine.alert_expiry import is_date_in_e4_physical_expiry_window
        from engine.position_sizer import (
            check_sebi_physical_settlement_risk,
            extract_underlying_symbol,
            is_physical_delivery_fno,
        )
        from market.options import parse_option_symbol

        if not is_physical_delivery_fno(clean):
            return GateResult(gate="sebi_physical_settlement", passed=True), warnings

        # Auto-resolve DTE & E-4 trading-session window from contract expiry
        resolved_dte = dte
        in_e4_window = False
        cur_dt = (
            (ref_dt.astimezone(IST).date() if ref_dt.tzinfo else ref_dt.date())
            if ref_dt is not None
            else datetime.now(IST).date()
        )
        parsed = parse_option_symbol(clean)
        if parsed and parsed.get("expiry"):
            exp_dt = datetime.strptime(parsed["expiry"], "%Y-%m-%d").date()
            in_e4_window = is_date_in_e4_physical_expiry_window(exp_dt, cur_dt, exchange=exchange)
            if resolved_dte is None:
                resolved_dte = (exp_dt - cur_dt).days

        if (resolved_dte is not None and 0 <= resolved_dte <= 4) or in_e4_window:
            effective_dte = resolved_dte if (resolved_dte is not None and resolved_dte >= 0) else 0
            is_opt_contract = clean.endswith(("CE", "PE")) or segment.upper() in ("OPT", "OPTIONS")
            ref_px = underlying_spot if (underlying_spot and underlying_spot > 0) else None
            if ref_px is None and is_opt_contract:
                try:
                    from market.quotes import get_ltp

                    und_sym = extract_underlying_symbol(clean)
                    if und_sym:
                        ref_px = (
                            float(get_ltp(f"NSE:{und_sym}-EQ") or get_ltp(und_sym) or 0.0) or None
                        )
                except Exception:
                    ref_px = None
            if ref_px is None and not is_opt_contract:
                ref_px = price if (price and price > 0) else (ltp or 0.0)

            # Determine whether order strictly reduces existing exposure (unwinding exit)
            side_up = (side or "BUY").upper()
            is_unwinding = held_quantity is not None and (
                (held_quantity > 0 and side_up == "SELL" and quantity <= held_quantity)
                or (held_quantity < 0 and side_up == "BUY" and quantity <= abs(held_quantity))
            )

            # Enforce ITM / near-ATM physical delivery block for stock options in T-4 window
            if is_opt_contract and parsed and parsed.get("strike") and ref_px and ref_px > 0:
                strike_px = float(parsed["strike"])
                opt_t = str(
                    parsed.get("option_type") or ("CE" if clean.endswith("CE") else "PE")
                ).upper()
                is_itm = (opt_t == "CE" and ref_px >= strike_px) or (
                    opt_t == "PE" and ref_px <= strike_px
                )
                is_near_atm = (abs(ref_px - strike_px) / ref_px) <= 0.03
                if is_itm or is_near_atm:
                    if not is_unwinding:
                        return (
                            GateResult(
                                gate="sebi_physical_settlement",
                                passed=False,
                                reason=(
                                    f"SEBI Physical Settlement Block: ITM/near-ATM stock option {symbol} "
                                    f"inside T-4 expiry week (spot ₹{ref_px:,.2f}, strike ₹{strike_px:,.2f}, "
                                    f"DTE={effective_dte}). Close or roll to next expiry."
                                ),
                                details={
                                    "symbol": symbol,
                                    "dte": effective_dte,
                                    "spot": ref_px,
                                    "strike": strike_px,
                                    "is_itm": is_itm,
                                    "is_near_atm": is_near_atm,
                                },
                            ),
                            warnings,
                        )
                    warnings.append(
                        f"Unwinding ITM/near-ATM stock option {symbol} inside T-4 physical settlement window (DTE={effective_dte})."
                    )
                    return GateResult(gate="sebi_physical_settlement", passed=True), warnings

            risk_check = check_sebi_physical_settlement_risk(
                symbol=clean,
                dte=effective_dte,
                capital=available_cash,
                price=ref_px,
                quantity=quantity,
                in_e4_window=in_e4_window,
            )
            if risk_check.get("blocked"):
                if is_unwinding:
                    warnings.append(
                        f"Unwinding stock option {symbol} inside T-4 expiry week (DTE={effective_dte})."
                    )
                    return GateResult(gate="sebi_physical_settlement", passed=True), warnings
                return (
                    GateResult(
                        gate="sebi_physical_settlement",
                        passed=False,
                        reason=risk_check.get("warning")
                        or f"Blocked by SEBI physical delivery rule ({resolved_dte} DTE)",
                        details=risk_check,
                    ),
                    warnings,
                )
            elif risk_check.get("warning"):
                warnings.append(risk_check["warning"])

    except (ImportError, ValueError, TypeError, KeyError, OSError, RuntimeError) as _e_phys:
        _record_pretrade_exception("sebi_physical_settlement")
        logger.warning(f"[pretrade] Physical settlement check failed closed: {_e_phys}")
        return (
            GateResult(
                gate="sebi_physical_settlement",
                passed=False,
                reason=f"Physical settlement check failed closed: {_e_phys}",
                details={"error": str(_e_phys)},
            ),
            warnings,
        )

    return GateResult(gate="sebi_physical_settlement", passed=True), warnings


# ── Main Validation Entry Point ───────────────────────────────────────────────


def validate_pretrade(
    symbol: str,
    side: str,
    quantity: int,
    order_type: str = "MARKET",
    price: Optional[float] = None,
    segment: str = "EQ",
    broker: Optional[str] = None,
    account: Optional[str] = None,
    user: Optional[str] = None,
    strategy: Optional[str] = None,
    # Market data context
    ltp: Optional[float] = None,
    prev_close: Optional[float] = None,
    quote_age_seconds: Optional[float] = None,
    best_bid: Optional[float] = None,
    best_ask: Optional[float] = None,
    # Account context
    available_cash: Optional[float] = None,
    portfolio_value: Optional[float] = None,
    daily_pnl: Optional[float] = None,
    # Instrument context
    lot_size: int = 1,
    tick_size: float = DEFAULT_TICK_SIZE,
    price_band_pct: float = NSE_DEFAULT_PRICE_BAND_PCT,
    dte: Optional[int] = None,
    # Anti-FOMO & No-Chase context
    no_chase_boundary: Optional[float] = None,
    trigger_price: Optional[float] = None,
    max_chase_pct: Optional[float] = None,
    depth_sweep_vwap: Optional[float] = None,
    is_fully_fillable: Optional[bool] = None,
    unfilled_qty: Optional[int] = None,
    held_quantity: Optional[int] = None,
    underlying_spot: Optional[float] = None,
    is_expiry_day: bool = False,
    is_calendar_spread: bool = False,
    # Control
    skip_session_check: bool = False,  # Set True in tests / after-hours paper
    require_context: bool = False,
    correlation_id: Optional[str] = None,
    open_positions: Optional[list[dict[str, Any]]] = None,
    max_net_delta_nifty_eq: Optional[float] = None,
    max_abs_vega_inr: Optional[float] = None,
    max_correlated_cluster: int = 4,
    pending_exit_quantity: int = 0,
    exchange: str = "NSE",
    futeq_net_cr: Optional[float] = None,
    futeq_gross_cr: Optional[float] = None,
    ref_dt: Optional[datetime] = None,
    is_modification: bool = False,
    is_cancellation: bool = False,
    validity: str = "DAY",
    is_iceberg: bool = False,
    disclosed_qty: int = 0,
    routing_mode: Optional[str] = None,
    enforce_stage1_lot_cap: bool = False,
    cas_reference_price: Optional[float] = None,
) -> PreTradeValidationResult:
    """
    Run all pre-trade validation gates and return a structured result.

    Args:
        symbol: Instrument symbol (e.g. "RELIANCE", "NSE:NIFTY24SEP25000CE")
        side: "BUY" or "SELL"
        quantity: Number of shares/lots
        order_type: "MARKET" / "LIMIT" / "SL" / "SL-M"
        price: Limit price (required for LIMIT/SL orders)
        segment: "EQ" / "FUT" / "OPT" / "CDS" / "MCX"
        broker: Broker identifier (for kill switch check)
        account: Account ID (for kill switch check)
        user: User ID (for kill switch check)
        strategy: Strategy ID (for kill switch check)
        ltp: Last traded price (for margin calculation and portfolio risk)
        prev_close: Previous day's closing price (for price band check)
        quote_age_seconds: Age of the quote in seconds
        available_cash: Available cash/margin balance
        portfolio_value: Total portfolio value (for concentration check)
        daily_pnl: Today's realized + unrealized P&L (for daily loss cap)
        lot_size: Instrument lot size (default 1 for equities)
        tick_size: Instrument tick size (default ₹0.05)
        price_band_pct: Circuit filter band % (default ±20%)
        no_chase_boundary: Optional price boundary beyond which trades are blocked
        trigger_price: Original setup entry/trigger price for runaway market check
        max_chase_pct: Maximum allowed % runaway from trigger price
        depth_sweep_vwap: Simulated fill VWAP across L2/L3 depth book
        is_fully_fillable: True if book has sufficient depth to fill entire quantity
        unfilled_qty: Shortfall units if book depth is insufficient
        skip_session_check: Skip market hours validation (for paper/test)
        correlation_id: Optional pre-existing correlation ID

    Returns:
        PreTradeValidationResult with is_eligible, blocking_reasons, warnings
    """
    cid = correlation_id or new_correlation_id("pretrade")
    blocking: list[str] = []
    all_warnings: list[str] = []
    gate_results: dict[str, GateResult] = {}

    now_ref = (
        (ref_dt.replace(tzinfo=IST) if ref_dt.tzinfo is None else ref_dt.astimezone(IST))
        if ref_dt is not None
        else datetime.now(IST)
    )
    if not is_expiry_day:
        try:
            from market.options import parse_option_symbol

            parsed = parse_option_symbol(symbol)
            if parsed and parsed.get("expiry"):
                today_str = now_ref.strftime("%Y-%m-%d")
                if parsed["expiry"] == today_str:
                    is_expiry_day = True
        except Exception as _e_exp:
            logger.debug(f"[pretrade] Expiry day auto-resolution note: {_e_exp}")

    if dte is None:
        try:
            from market.options import parse_option_symbol

            parsed = parse_option_symbol(symbol)
            if parsed and parsed.get("expiry"):
                exp_dt = datetime.strptime(parsed["expiry"], "%Y-%m-%d").date()
                cur_dt = now_ref.date()
                dte = (exp_dt - cur_dt).days
        except Exception as _e_dte:
            logger.debug(f"[pretrade] DTE auto-resolution note: {_e_dte}")

    # Auto-resolve depth sweep if not explicitly provided and quantity > 0
    if depth_sweep_vwap is None and quantity > 0:
        try:
            from market.order_book import get_depth_book

            clean_sym = symbol.split(":")[-1].upper() if ":" in symbol else symbol.upper()
            book = get_depth_book(symbol)
            if not (book and (book.bids or book.asks)) and clean_sym != symbol:
                book = get_depth_book(clean_sym)
            if book and (book.bids or book.asks):
                sweep_sim = book.simulate_market_order(side, quantity)
                if sweep_sim.get("sweep_vwap"):
                    depth_sweep_vwap = sweep_sim["sweep_vwap"]
                    is_fully_fillable = sweep_sim.get("is_fully_fillable", True)
                    unfilled_qty = sweep_sim.get("unfilled_qty", 0)
        except Exception as e_book:
            logger.debug(
                f"[pretrade] BisectDepthBook auto-resolution skipped for {symbol}: {e_book}"
            )

    if is_fully_fillable is False and unfilled_qty and unfilled_qty > 0:
        all_warnings.append(
            f"Thin Book Warning: Requested quantity {quantity} exceeds visible depth by {unfilled_qty} units; high partial fill risk."
        )

    # Gate 1: Kill switch
    ks_gate = _gate_kill_switch(broker, account, user, strategy, symbol.upper())
    gate_results["kill_switch"] = ks_gate
    if ks_gate.blocked:
        blocking.append(ks_gate.reason or "Kill switch active")

    # Gate 1b: Local Laptop AC Power / Battery Watchdog Entry-Pause (protective exits permitted)
    try:
        from config.runtime_profile import is_new_entries_paused

        paused, pause_reason, pause_actor = is_new_entries_paused()
        held_qty_int = int(held_quantity or 0)
        is_closing_or_sl = (
            (side.upper() == "SELL" and held_qty_int >= quantity and quantity > 0)
            or (side.upper() == "BUY" and held_qty_int < 0)
            or str(order_type or "").upper().strip() in ("SL", "SL-M", "SL_LIMIT", "SL_MARKET")
        )
        if paused and not is_closing_or_sl:
            p_msg = pause_reason or f"New entries paused by {pause_actor or 'SUPERVISOR'}"
            p_gate = GateResult(
                gate="power_entry_pause",
                passed=False,
                reason=p_msg,
                details={"actor": pause_actor, "exits_allowed": True},
            )
            gate_results["power_entry_pause"] = p_gate
            blocking.append(p_msg)
        else:
            gate_results["power_entry_pause"] = GateResult(
                gate="power_entry_pause",
                passed=True,
                details={"paused": paused, "closing_or_sl_bypass": is_closing_or_sl},
            )
    except Exception as exc_pw:
        logger.debug("[pretrade] Power entry-pause check skipped: %s", exc_pw)

    # Gate 1b: Phase E Stage-1 minimum-lot & single-sleeve live rollout guard
    if enforce_stage1_lot_cap or os.environ.get("STAGE1_ENFORCE_IN_PRETRADE") == "1":
        try:
            from engine.stage1_live_guard import evaluate_stage1_order_limit

            s1_dec = evaluate_stage1_order_limit(
                symbol=symbol,
                quantity=quantity,
                lot_size=lot_size,
                segment=segment,
                side=side,
                held_quantity=held_quantity,
                order_type=order_type,
                strategy=strategy,
                account_id=account,
            )
            gate_results["stage1_live_guard"] = GateResult(
                gate="stage1_live_guard",
                passed=s1_dec.allowed,
                reason=None if s1_dec.allowed else s1_dec.reason,
                details={
                    "consecutive_clean_sessions": s1_dec.consecutive_clean_sessions,
                    "max_lots_ceiling": s1_dec.max_lots_ceiling,
                    "requested_lots": s1_dec.requested_lots,
                },
            )
            if not s1_dec.allowed:
                blocking.append(s1_dec.reason)
        except Exception as exc_s1:
            _record_pretrade_exception("stage1_live_guard")
            logger.warning("[pretrade] Stage-1 live guard check failed closed: %s", exc_s1)
            msg_s1 = f"Stage-1 live rollout check failed closed: {exc_s1}"
            gate_results["stage1_live_guard"] = GateResult(
                gate="stage1_live_guard",
                passed=False,
                reason=msg_s1,
            )
            blocking.append(msg_s1)

    # Gate 2: Market session
    if not skip_session_check:
        session_gate = _gate_market_session(segment, symbol=symbol, ref_dt=ref_dt)
        gate_results["market_session"] = session_gate
        if session_gate.blocked:
            blocking.append(session_gate.reason or "Market closed")
        cas_gate = _gate_cas_window_transition(
            symbol=symbol,
            segment=segment,
            order_type=order_type,
            ref_dt=ref_dt,
            is_modification=is_modification,
            validity=validity,
            is_iceberg=is_iceberg,
            disclosed_qty=disclosed_qty,
            is_cancellation=is_cancellation,
            routing_mode=routing_mode,
        )
        gate_results["cas_transition"] = cas_gate
        if cas_gate.details.get("warning"):
            all_warnings.append(str(cas_gate.details["warning"]))
        if cas_gate.blocked:
            blocking.append(cas_gate.reason or "Phase 2 CAS order restriction")
    else:
        gate_results["market_session"] = GateResult(
            gate="market_session", passed=True, reason="Session check skipped"
        )

    # Gate 2b: F&O Ban Period & Index Limit Gate
    fno_ban_gate = _gate_fno_ban_period(
        symbol=symbol,
        segment=segment,
        side=side,
        held_quantity=held_quantity,
        quantity=quantity,
        require_context=require_context,
        pending_exit_quantity=pending_exit_quantity,
        futeq_net_cr=futeq_net_cr,
        futeq_gross_cr=futeq_gross_cr,
    )
    gate_results["fno_ban_period"] = fno_ban_gate
    if fno_ban_gate.blocked:
        blocking.append(fno_ban_gate.reason or "Security is in F&O Ban Period")

    # Non-blocking NCL 15% Additional Exposure Margin advisory (NCL/CMPT/77998 eff. 2027-01-01)
    if str(segment or "").upper() in ("FNO", "FUTURES", "OPTIONS", "NFO", "BFO"):
        try:
            from market.ncl_exposure_margin import get_ncl_exposure_margin_advisory

            _ncl_adv = get_ncl_exposure_margin_advisory(symbol, as_of=now_ref.date())
            if _ncl_adv.get("status") == "ACTIVE_15PCT":
                all_warnings.append(
                    f"NCL +{float(_ncl_adv.get('additional_margin_pct') or 15.0):.0f}% Additional "
                    f"Exposure Margin applies to {_ncl_adv.get('symbol')} "
                    f"({_ncl_adv.get('circular_ref')}; higher of ASM or 15%, non-cumulative)."
                )
        except Exception as _exc_ncl:
            logger.debug(
                "[pretrade] NCL exposure margin advisory skipped for %s: %s", symbol, _exc_ncl
            )

    # Gate 3: Lot size
    lot_gate = _gate_lot_size(quantity, segment, lot_size)
    gate_results["lot_size"] = lot_gate
    if lot_gate.blocked:
        blocking.append(lot_gate.reason or "Lot size violation")

    # Gate 4: Tick size
    tick_gate = _gate_tick_size(price, order_type, tick_size)
    gate_results["tick_size"] = tick_gate
    if tick_gate.blocked:
        blocking.append(tick_gate.reason or "Tick size violation")

    # Gate 5: Price band (enforces ±3% stock futures band during Dec 7+ post-15:30 CAS window)
    band_gate = _gate_price_band(
        price,
        prev_close,
        order_type,
        price_band_pct,
        require_prev_close=require_context,
        symbol=symbol,
        segment=segment,
        ref_dt=ref_dt,
        skip_session_check=skip_session_check,
        cas_reference_price=cas_reference_price,
    )
    gate_results["price_band"] = band_gate
    if band_gate.blocked:
        blocking.append(band_gate.reason or "Price outside circuit band")

    # Gate 6: Buying power
    bp_gate = _gate_buying_power(
        side=side,
        quantity=quantity,
        price=price,
        ltp=ltp,
        available_cash=available_cash,
        segment=segment,
        symbol=symbol,
        held_quantity=held_quantity,
        underlying_spot=underlying_spot,
        is_expiry_day=is_expiry_day,
        is_calendar_spread=is_calendar_spread,
        require_context=require_context,
    )
    gate_results["buying_power"] = bp_gate
    if (bp_gate.details or {}).get("is_short_option") and is_expiry_day:
        all_warnings.append(
            "SEBI Expiry Day +2.0% Extreme Loss Margin (ELM) active on short option with zero calendar spread offset."
        )
    if bp_gate.blocked:
        blocking.append(bp_gate.reason or "Insufficient buying power")

    # Gate 8: Data freshness
    freshness_gate = _gate_data_freshness(quote_age_seconds)
    gate_results["data_freshness"] = freshness_gate
    if freshness_gate.blocked:
        blocking.append(freshness_gate.reason or "Stale data")

    # Gate 9: Portfolio risk
    risk_gate, risk_warnings = _gate_portfolio_risk(
        side,
        symbol,
        quantity,
        ltp,
        portfolio_value,
        daily_pnl,
        require_context=require_context,
        is_live=not skip_session_check,
        open_positions=open_positions,
        max_net_delta_nifty_eq=max_net_delta_nifty_eq,
        max_abs_vega_inr=max_abs_vega_inr,
        max_correlated_cluster=max_correlated_cluster,
        underlying_spot=underlying_spot,
    )
    gate_results["portfolio_risk"] = risk_gate
    if risk_gate.blocked:
        blocking.append(risk_gate.reason or "Portfolio risk violation")
    all_warnings.extend(risk_warnings)

    # Gate 10: Anti-FOMO & No-Chase
    no_chase_gate = _gate_no_chase(
        side=side,
        order_type=order_type,
        ltp=ltp,
        price=price,
        no_chase_boundary=no_chase_boundary,
        trigger_price=trigger_price,
        max_chase_pct=max_chase_pct,
        segment=segment,
        depth_sweep_vwap=depth_sweep_vwap,
        is_fully_fillable=is_fully_fillable,
        unfilled_qty=unfilled_qty,
    )
    gate_results["no_chase"] = no_chase_gate
    if no_chase_gate.blocked:
        blocking.append(no_chase_gate.reason or "No-chase violation")

    # Gate 11: Bid-Ask Spread Expansion & Microstructure Liquidity
    spread_gate = _gate_bid_ask_spread(
        symbol=symbol,
        order_type=order_type,
        side=side,
        ltp=ltp,
        best_bid=best_bid,
        best_ask=best_ask,
        segment=segment,
        tick_size=tick_size,
        require_depth=require_context,
    )
    gate_results["bid_ask_spread"] = spread_gate
    if spread_gate.blocked:
        blocking.append(spread_gate.reason or "Bid-ask spread violation")

    # Gate 12: SEBI Compulsory Physical Settlement Risk Sentinel
    phys_gate, phys_warnings = _gate_sebi_physical_settlement(
        symbol=symbol,
        segment=segment,
        quantity=quantity,
        price=price,
        ltp=ltp,
        available_cash=available_cash,
        dte=dte,
        underlying_spot=underlying_spot,
        exchange=exchange,
        side=side,
        held_quantity=held_quantity,
        ref_dt=ref_dt,
    )
    gate_results["sebi_physical_settlement"] = phys_gate
    all_warnings.extend(phys_warnings)
    if phys_gate.blocked:
        blocking.append(phys_gate.reason or "SEBI physical delivery margin violation")

    return PreTradeValidationResult(
        correlation_id=cid,
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        order_type=order_type,
        segment=segment,
        broker=broker,
        account=account,
        user=user,
        strategy=strategy,
        is_eligible=len(blocking) == 0,
        blocking_reasons=blocking,
        warnings=all_warnings,
        gate_results=gate_results,
    )


def validate_spread_pretrade(
    legs: list[Any],
    *,
    underlying_spot: float,
    available_cash: Optional[float] = None,
    is_expiry_day: Optional[bool] = None,
    is_calendar_spread: bool = False,
    buffer_pct: float = 0.05,
    min_leg_premium: float = 4.0,
    max_spread_pct: float = 0.12,
) -> GateResult:
    """
    Evaluate multi-leg F&O spread margin with defined-risk hedge relief, SEBI 2% Expiry ELM,
    and wing liquidity / L2 bid-ask spread-width protection.

    Accepts `OptionSpreadLeg` or any duck-typed leg object (`symbol`, `side`, `option_type`,
    `strike`, `quantity`, `price`/`premium`/`limit_price`, optional `expiry`).
    """
    from config.constants import IST_ZONE
    from engine.margin_engine import OptionSpreadLeg, calculate_spread_margin

    spot = float(underlying_spot or 0.0)
    if spot <= 0 or not legs:
        return GateResult(
            gate="spread_margin",
            passed=False,
            reason="Multi-leg spread pretrade requires non-empty legs and positive underlying_spot.",
        )

    norm_legs: list[OptionSpreadLeg] = []
    for lg in legs:
        if isinstance(lg, OptionSpreadLeg):
            norm_legs.append(lg)
            continue
        px = getattr(lg, "price", None)
        if px is None:
            px = getattr(lg, "limit_price", None)
        if px is None:
            px = getattr(lg, "premium", 0.0)
        px_f = float(px or 0.0)
        lsym = str(getattr(lg, "symbol", "") or "")
        if min_leg_premium > 0 and px_f < min_leg_premium:
            return GateResult(
                gate="spread_wing_liquidity",
                passed=False,
                reason=(
                    f"Illiquid Wing Guard: Spread leg {lsym} premium ₹{px_f:.2f} < "
                    f"minimum ₹{min_leg_premium:.2f}; rejected to prevent phantom wing fills."
                ),
                details={"symbol": lsym, "premium": px_f, "min_leg_premium": min_leg_premium},
            )
        b_raw = getattr(lg, "best_bid", None) or getattr(lg, "bid", None)
        a_raw = getattr(lg, "best_ask", None) or getattr(lg, "ask", None)
        if (b_raw is None or a_raw is None) and lsym:
            try:
                from market.order_book import get_depth_book

                bk = get_depth_book(lsym) or get_depth_book(lsym.split(":")[-1])
                if bk and bk.best_bid > 0 and bk.best_ask >= bk.best_bid:
                    b_raw, a_raw = bk.best_bid, bk.best_ask
            except Exception as exc_bk:
                logger.debug("[pretrade] Spread leg depth lookup skipped for %s: %s", lsym, exc_bk)
        if b_raw is not None and a_raw is not None:
            bf, af = float(b_raw or 0.0), float(a_raw or 0.0)
            if bf > 0 and af >= bf:
                mid_f = (bf + af) / 2.0
                spread_f = af - bf
                if spread_f > max(2.0, max_spread_pct * mid_f):
                    return GateResult(
                        gate="spread_wing_liquidity",
                        passed=False,
                        reason=(
                            f"Spread-Width Pretrade Guard: {lsym} L2 bid-ask spread ₹{spread_f:.2f} "
                            f"exceeds max(₹2.00, {max_spread_pct * 100:.0f}% of mid ₹{mid_f:.2f})."
                        ),
                        details={"symbol": lsym, "bid": bf, "ask": af, "spread": spread_f},
                    )
        norm_legs.append(
            OptionSpreadLeg(
                symbol=lsym,
                side=str(getattr(lg, "side", "BUY")).upper(),  # type: ignore[arg-type]
                option_type=str(getattr(lg, "option_type", "CE")).upper(),
                strike=float(getattr(lg, "strike", 0.0) or 0.0),
                quantity=int(getattr(lg, "quantity", 0) or 0),
                price=px_f,
                expiry=str(getattr(lg, "expiry", "") or ""),
            )
        )

    eff_exp = is_expiry_day
    if eff_exp is None:
        today_ist = datetime.now(IST_ZONE).date()
        eff_exp = False
        from market.rule_schedule import is_expiring_index_contract, monthly_expiry

        has_explicit_expiry = False
        for nl in norm_legs:
            if nl.expiry:
                has_explicit_expiry = True
                try:
                    if datetime.fromisoformat(nl.expiry[:10]).date() == today_ist:
                        eff_exp = True
                        break
                except ValueError as exc_dt:
                    logger.warning(
                        "[pretrade] Invalid spread leg expiry %r during ELM check: %s",
                        nl.expiry,
                        exc_dt,
                    )
        if not eff_exp and not has_explicit_expiry and norm_legs:
            first_sym = norm_legs[0].symbol.upper()
            exch_hint = (
                "BFO" if first_sym.startswith(("SENSEX", "BANKEX", "BFO:", "BSE:")) else "NSE"
            )
            eff_exp = bool(
                is_expiring_index_contract(first_sym, today_ist)
                or today_ist == monthly_expiry(today_ist.year, today_ist.month, exchange=exch_hint)
            )

    spread_req = calculate_spread_margin(
        norm_legs,
        underlying_spot=spot,
        is_expiry_day=bool(eff_exp),
        is_calendar_spread=bool(is_calendar_spread),
    )

    details: dict[str, Any] = {
        "underlying": spread_req.underlying,
        "underlying_spot": spread_req.underlying_spot,
        "unhedged_margin_inr": spread_req.unhedged_margin_inr,
        "hedged_margin_inr": spread_req.hedged_margin_inr,
        "hedge_margin_benefit_inr": spread_req.hedge_margin_benefit_inr,
        "expiry_additional_elm_inr": spread_req.expiry_additional_elm_inr,
        "net_premium_flow_inr": spread_req.net_premium_flow_inr,
        "max_defined_loss_inr": spread_req.max_defined_loss_inr,
        "capital_efficiency_ratio": spread_req.capital_efficiency_ratio,
        "is_defined_risk": spread_req.is_defined_risk,
        "is_expiry_day": spread_req.is_expiry_day,
        "is_calendar_spread_trap": spread_req.is_calendar_spread_trap,
        "warnings": list(spread_req.warnings),
    }

    if available_cash is not None:
        cash_val = float(available_cash)
        req_with_buf = round(spread_req.hedged_margin_inr * (1.0 + max(0.0, float(buffer_pct))), 2)
        details["available_cash_inr"] = round(cash_val, 2)
        details["required_with_buffer_inr"] = req_with_buf
        if cash_val < req_with_buf:
            reason = (
                f"SPREAD MARGIN SHORTFALL: Required ₹{req_with_buf:,.2f} (hedged ₹{spread_req.hedged_margin_inr:,.2f}"
                + (
                    f", incl. 2% Expiry ELM ₹{spread_req.expiry_additional_elm_inr:,.2f}"
                    if spread_req.expiry_additional_elm_inr > 0
                    else ""
                )
                + f") exceeds available cash ₹{cash_val:,.2f}."
            )
            return GateResult(gate="spread_margin", passed=False, reason=reason, details=details)

    return GateResult(gate="spread_margin", passed=True, details=details)
