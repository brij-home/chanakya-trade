"""
engine/multi_leg_executor.py
────────────────────────────
Institutional Multi-Leg Atomic Spread Execution Engine & Legging Risk Shield (G1).

Coordinates multi-leg derivative spreads (Bull Call Spread, Bear Put Spread,
Bull Put Spread, Bear Call Spread, Iron Condor) across Indian broker APIs.

P0 Invariants & Guarantees:
  1. Execution Sequencing (Hedge-First):
     - BUY legs (the protective hedges) MUST be executed and confirmed FIRST.
     - This unlocks exchange/broker margin relief before short legs are placed,
       preventing margin shortfall rejections.
  2. Legging Risk Shield & Auto-Unwind Watchdog:
     - If a subsequent short leg fails, rejects, or times out (default 1200ms),
       the watchdog immediately liquidates the filled long leg(s) via an emergency
       market order or neutralizes naked delta exposure.
     - Never leaves an account in an inadvertent unhedged directional posture.
  3. Fail-Closed State Machine:
     - Spread statuses: PENDING -> SUBMITTING_HEDGES -> SUBMITTING_SHORTS -> FILLED
       or LEGGING_FAILED_UNWOUND / UNKNOWN_FREEZE.
  4. End-to-End Audit Trail:
     - Every leg transition is immutably logged to the security audit ledger.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Optional

from engine.defined_risk_spreads import DefinedRiskSpread
from engine.order_lifecycle import (
    OrderIntent,
    OrderStatus,
    confirm_order_intent,
    create_spread_order_record,
    execute_order_intent,
    link_child_order_to_spread,
    preview_order_intent,
    update_spread_order_status,
)
from engine.security_audit import record_audit_event

logger = logging.getLogger("engine.multi_leg_executor")

SpreadExecutionStatus = Literal[
    "PENDING",
    "SUBMITTING_HEDGES",
    "SUBMITTING_SHORTS",
    "FILLED",
    "LEGGING_FAILED_UNWOUND",
    "REJECTED",
    "UNKNOWN_FREEZE",
]


@dataclass
class ChildLegExecution:
    leg_index: int
    symbol: str
    option_type: str
    strike: float
    side: Literal["BUY", "SELL"]
    quantity: int
    limit_price: float
    order_id: Optional[str] = None
    broker_order_id: Optional[str] = None
    status: OrderStatus = "DRAFT"
    fill_price: float = 0.0
    filled_quantity: int = 0
    error_message: str = ""
    short_closed: bool = False


@dataclass
class SpreadExecutionResult:
    spread_id: str
    strategy_name: str
    underlying: str
    status: SpreadExecutionStatus
    legs: list[ChildLegExecution]
    net_fill_price: float = 0.0  # Realized net debit (+) or credit (-)
    execution_start_time: str = ""
    execution_end_time: str = ""
    total_duration_ms: float = 0.0
    unwind_performed: bool = False
    rejection_reason: str = ""
    audit_events: list[dict[str, Any]] = field(default_factory=list)
    spread_margin: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "spread_id": self.spread_id,
            "strategy_name": self.strategy_name,
            "underlying": self.underlying,
            "status": self.status,
            "net_fill_price": round(self.net_fill_price, 2),
            "execution_start_time": self.execution_start_time,
            "execution_end_time": self.execution_end_time,
            "total_duration_ms": round(self.total_duration_ms, 2),
            "unwind_performed": self.unwind_performed,
            "rejection_reason": self.rejection_reason,
            "spread_margin": self.spread_margin,
            "legs": [
                {
                    "leg_index": l.leg_index,
                    "symbol": l.symbol,
                    "option_type": l.option_type,
                    "strike": l.strike,
                    "side": l.side,
                    "quantity": l.quantity,
                    "status": l.status,
                    "fill_price": round(l.fill_price, 2),
                    "order_id": l.order_id,
                    "broker_order_id": l.broker_order_id,
                    "error_message": l.error_message,
                }
                for l in self.legs
            ],
            "audit_events": self.audit_events,
        }


def execute_defined_risk_spread(
    spread: DefinedRiskSpread,
    product: str = "MIS",
    max_legging_timeout_ms: float = 1500.0,
    executor_fn: Optional[Callable[[str], OrderIntent]] = None,
    unwind_fn: Optional[Callable[[str, int, str], bool]] = None,
    cancel_fn: Optional[Callable[[ChildLegExecution], str]] = None,
    poll_fn: Optional[Callable[[ChildLegExecution], str]] = None,
    alert_fn: Optional[Callable[[str, dict[str, Any]], None]] = None,
    disarm_fn: Optional[Callable[[str], None]] = None,
) -> SpreadExecutionResult:
    """
    Atomically execute a defined-risk options spread with hedge-first sequencing
    and automated legging-risk unwinding.

    Args:
        spread: DefinedRiskSpread object with constituent legs.
        product: 'MIS' (intraday) or 'NRML' (positional).
        max_legging_timeout_ms: Milliseconds to wait before declaring legging failure.
        executor_fn: Optional test mock for execute_order_intent.
        unwind_fn: Optional test mock for emergency liquidation.
    """
    exec_intent = executor_fn or execute_order_intent
    spread_id = f"spread-{uuid.uuid4().hex[:12]}"
    start_t = time.monotonic()
    start_iso = datetime.now(timezone.utc).isoformat()

    # Fail-closed live multi-leg safety boundary when using real broker execution path
    if executor_fn is None:
        from engine.modes import assert_live_execution_allowed, get_trading_mode

        if get_trading_mode().is_execute:
            assert_live_execution_allowed()
            if os.environ.get("LIVE_MULTI_LEG_QUALIFIED") != "1":
                raise PermissionError(
                    "Live multi-leg spread placement requires explicit owner-controlled LIVE_MULTI_LEG_QUALIFIED=1 "
                    "alongside LIVE_EXECUTION_QUALIFIED=1. Use PAPER/SIMULATE mode or reviewed single-leg OMS."
                )

    child_legs: list[ChildLegExecution] = []
    for idx, leg in enumerate(spread.legs):
        child_legs.append(
            ChildLegExecution(
                leg_index=idx,
                symbol=leg.symbol,
                option_type=leg.option_type,
                strike=leg.strike,
                side=leg.side,
                quantity=leg.quantity,
                limit_price=leg.premium,
            )
        )

    result = SpreadExecutionResult(
        spread_id=spread_id,
        strategy_name=spread.strategy_name,
        underlying=spread.underlying,
        status="PENDING",
        legs=child_legs,
        execution_start_time=start_iso,
    )

    def _log_event(action: str, details: dict[str, Any]):
        evt = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "details": details,
        }
        result.audit_events.append(evt)
        record_audit_event(
            event_type=f"SPREAD_{action}",
            actor="MULTI_LEG_EXECUTOR",
            details=details,
        )

    _log_event(
        "INITIATED",
        {"spread_id": spread_id, "strategy": spread.strategy_name, "legs_count": len(child_legs)},
    )

    # Evaluate defined-risk multi-leg margin & SEBI 2% Expiry ELM before placing hedges
    if float(getattr(spread, "spot_price", 0.0) or 0.0) > 0 and child_legs:
        try:
            from engine.pretrade import validate_spread_pretrade

            avail_cash: Optional[float] = None
            if executor_fn is None:
                try:
                    from brokers.session import get_execution_broker

                    brk = get_execution_broker()
                    if brk and hasattr(brk, "get_funds") and not getattr(brk, "_is_mock", False):
                        funds = brk.get_funds()
                        raw_c = (
                            funds.get("available_cash", funds.get("net"))
                            if isinstance(funds, dict)
                            else getattr(funds, "available_cash", None)
                        )
                        if raw_c is not None and float(raw_c) >= 0:
                            avail_cash = float(raw_c)
                except Exception as exc_f:
                    logger.debug(
                        "[multi_leg_executor] Funds check skipped before spread: %s", exc_f
                    )

            spread_gate = validate_spread_pretrade(
                child_legs,
                underlying_spot=float(spread.spot_price),
                available_cash=avail_cash,
            )
            result.spread_margin = spread_gate.details
            _log_event("MARGIN_EVALUATED", spread_gate.details or {})
            if not spread_gate.passed:
                result.status = "REJECTED"
                result.rejection_reason = spread_gate.reason or "Spread margin solvency failed"
                result.execution_end_time = datetime.now(timezone.utc).isoformat()
                result.total_duration_ms = (time.monotonic() - start_t) * 1000.0
                return result
        except Exception as exc_mg:
            logger.error("[multi_leg_executor] Spread margin evaluation failed closed: %s", exc_mg)
            result.status = "REJECTED"
            result.rejection_reason = f"Spread margin validation error (fail-closed): {exc_mg}"
            result.execution_end_time = datetime.now(timezone.utc).isoformat()
            result.total_duration_ms = (time.monotonic() - start_t) * 1000.0
            return result

    def _legs_snapshot() -> list[dict[str, Any]]:
        return [
            {
                "leg_index": lg.leg_index,
                "symbol": lg.symbol,
                "option_type": lg.option_type,
                "strike": lg.strike,
                "side": lg.side,
                "quantity": lg.quantity,
                "limit_price": lg.limit_price,
                "order_id": lg.order_id,
                "broker_order_id": lg.broker_order_id,
                "status": lg.status,
                "fill_price": round(float(lg.fill_price or 0.0), 2),
                "error_message": lg.error_message,
            }
            for lg in child_legs
        ]

    try:
        create_spread_order_record(
            spread_id=spread_id,
            strategy_name=spread.strategy_name,
            underlying=spread.underlying,
            product=product,
            legs_snapshot=_legs_snapshot(),
        )
    except Exception as e_persist:
        logger.debug("[multi_leg_executor] Spread envelope persistence skipped: %s", e_persist)

    # Partition into BUY legs (hedges) and SELL legs (short strikes)
    buy_legs = [l for l in child_legs if l.side == "BUY"]
    sell_legs = [l for l in child_legs if l.side == "SELL"]

    # ── Phase 1: Submit and Confirm All BUY (Hedge) Legs First ─────────────
    result.status = "SUBMITTING_HEDGES"
    try:
        update_spread_order_status(spread_id, "SUBMITTING_HEDGES", legs_snapshot=_legs_snapshot())
    except Exception as e_st1:
        logger.debug("[multi_leg_executor] Status update skipped: %s", e_st1)

    for leg in buy_legs:
        try:
            # 1. Create order intent preview
            eff_price = float(leg.limit_price or 0.0)
            if eff_price <= 0:
                from market.quotes import get_ltp

                eff_price = float(get_ltp(leg.symbol) or 0.0)
                if eff_price <= 0:
                    raise ValueError(
                        f"Cannot preview market leg for {leg.symbol}: quote unavailable"
                    )

            intent = preview_order_intent(
                symbol=leg.symbol,
                side="BUY",
                quantity=leg.quantity,
                price=eff_price,
                order_type="LIMIT" if leg.limit_price > 0 else "MARKET",
                product=product,
            )
            leg.order_id = intent.order_id
            try:
                link_child_order_to_spread(
                    intent.order_id, spread_id, leg.leg_index, len(child_legs)
                )
            except Exception as e_lnk:
                logger.debug(
                    "[multi_leg_executor] Child link skipped for %s: %s", intent.order_id, e_lnk
                )

            # 2. Confirm preview hash
            confirm_order_intent(intent.order_id, intent.preview_hash)

            # 3. Execute
            exec_res = exec_intent(intent.order_id)
            leg.status = exec_res.status
            leg.broker_order_id = exec_res.broker_order_id
            leg.fill_price = (
                getattr(exec_res, "fill_price", None) or exec_res.price or leg.limit_price
            )
            leg.filled_quantity = (
                int(getattr(exec_res, "filled_quantity", 0) or leg.quantity)
                if exec_res.status in ("FILLED", "FILLED_PAPER")
                else int(getattr(exec_res, "filled_quantity", 0) or 0)
            )

            if exec_res.status in ("OPEN", "SUBMITTED", "PARTIALLY_FILLED"):
                # Attempt clean cancellation of resting hedge before aborting Phase 1.
                if cancel_fn is not None or _is_oms_order_present(leg.order_id):
                    term = _cancel_open_leg(leg, cancel_fn=cancel_fn, poll_fn=poll_fn)
                    if term == "UNKNOWN_FREEZE":
                        leg.status = "UNKNOWN_FREEZE"
                        raise RuntimeError(
                            f"Hedge leg {leg.symbol} remained OPEN/UNKNOWN after cancel attempt."
                        )
                    if term not in ("FILLED", "FILLED_PAPER"):
                        raise RuntimeError(
                            f"Hedge leg {leg.symbol} status is {exec_res.status} (must be FILLED before proceeding with short legs)."
                        )
                else:
                    raise RuntimeError(
                        f"Hedge leg {leg.symbol} status is {exec_res.status} (must be FILLED before proceeding with short legs)."
                    )
            elif exec_res.status not in ("FILLED", "FILLED_PAPER"):
                raise RuntimeError(
                    f"Hedge leg {leg.symbol} status is {exec_res.status} (must be FILLED before proceeding with short legs)."
                )

            _log_event("HEDGE_LEG_CONFIRMED", {"leg_symbol": leg.symbol, "order_id": leg.order_id})

        except Exception as e_hedge:
            logger.error(
                f"[multi_leg_executor] Hedge leg submission failed for {leg.symbol}: {e_hedge}"
            )
            if leg.status in ("DRAFT", "SUBMITTING"):
                leg.status = "REJECTED"
            leg.error_message = str(e_hedge)
            prior_filled_buys = [
                bl for bl in buy_legs if bl.status in ("FILLED", "FILLED_PAPER") and bl.order_id
            ]
            if leg.status == "UNKNOWN_FREEZE":
                result.status = "UNKNOWN_FREEZE"
            elif prior_filled_buys:
                # Multi-BUY hedge structure (e.g. Iron Condor): liquidate earlier filled BUY legs safely.
                unwound_prior = _unwind_filled_hedges(
                    prior_filled_buys,
                    unwind_fn,
                    spread_id=spread_id,
                    base_leg_count=len(child_legs),
                    product=product,
                )
                result.unwind_performed = unwound_prior
                result.status = "REJECTED" if unwound_prior else "UNKNOWN_FREEZE"
            else:
                result.status = "REJECTED"
            result.rejection_reason = f"Hedge leg {leg.symbol} rejected: {e_hedge}"
            result.execution_end_time = datetime.now(timezone.utc).isoformat()
            result.total_duration_ms = (time.monotonic() - start_t) * 1000.0
            try:
                update_spread_order_status(
                    spread_id,
                    result.status,
                    unwind_performed=result.unwind_performed,
                    legs_snapshot=_legs_snapshot(),
                    rejection_reason=result.rejection_reason,
                )
            except Exception as e_u1:
                logger.debug("[multi_leg_executor] Rejection update skipped: %s", e_u1)
            _log_event("FAILED_AT_HEDGE", {"error": str(e_hedge), "status": result.status})
            return result

    # ── Phase 2: Submit Short (SELL) Legs with Short-First Unwind Shield ──
    result.status = "SUBMITTING_SHORTS"
    try:
        update_spread_order_status(spread_id, "SUBMITTING_SHORTS", legs_snapshot=_legs_snapshot())
    except Exception as e_st2:
        logger.debug("[multi_leg_executor] Status update skipped: %s", e_st2)

    for leg in sell_legs:
        try:
            # Check elapsed time against legging timeout
            elapsed_ms = (time.monotonic() - start_t) * 1000.0
            if elapsed_ms > max_legging_timeout_ms:
                raise TimeoutError(
                    f"Legging timeout exceeded ({elapsed_ms:.1f}ms > {max_legging_timeout_ms}ms)"
                )

            eff_sell_price = float(leg.limit_price or 0.0)
            if eff_sell_price <= 0:
                from market.quotes import get_ltp

                eff_sell_price = float(get_ltp(leg.symbol) or 0.0)
                if eff_sell_price <= 0:
                    raise ValueError(
                        f"Cannot preview market short leg for {leg.symbol}: quote unavailable"
                    )

            intent = preview_order_intent(
                symbol=leg.symbol,
                side="SELL",
                quantity=leg.quantity,
                price=eff_sell_price,
                order_type="LIMIT" if leg.limit_price > 0 else "MARKET",
                product=product,
            )
            leg.order_id = intent.order_id
            try:
                link_child_order_to_spread(
                    intent.order_id, spread_id, leg.leg_index, len(child_legs)
                )
            except Exception as e_lnk2:
                logger.debug(
                    "[multi_leg_executor] Child link skipped for %s: %s", intent.order_id, e_lnk2
                )

            confirm_order_intent(intent.order_id, intent.preview_hash)

            exec_res = exec_intent(intent.order_id)
            leg.status = exec_res.status
            leg.broker_order_id = exec_res.broker_order_id
            leg.fill_price = (
                getattr(exec_res, "fill_price", None) or exec_res.price or leg.limit_price
            )
            leg.filled_quantity = (
                int(getattr(exec_res, "filled_quantity", 0) or leg.quantity)
                if exec_res.status in ("FILLED", "FILLED_PAPER")
                else int(getattr(exec_res, "filled_quantity", 0) or 0)
            )

            if exec_res.status not in ("FILLED", "FILLED_PAPER"):
                raise RuntimeError(f"Short leg {leg.symbol} failed with status {exec_res.status}")

            _log_event("SHORT_LEG_CONFIRMED", {"leg_symbol": leg.symbol, "order_id": leg.order_id})

        except Exception as e_short:
            logger.critical(
                f"[multi_leg_executor] LEGGING RISK TRIGGERED: Short leg {leg.symbol} failed! "
                f"Initiating cancel-open -> close-short -> unwind-hedge sequence. Error: {e_short}"
            )
            if leg.status in ("DRAFT", "SUBMITTING"):
                leg.status = "REJECTED"
            leg.error_message = str(e_short)

            # Step 1: Cancel all resting OPEN legs and wait for terminal confirmation
            for sl in sell_legs:
                if sl.status in ("OPEN", "SUBMITTED", "PARTIALLY_FILLED"):
                    _cancel_open_leg(sl, cancel_fn=cancel_fn, poll_fn=poll_fn)

            # Step 2: Close any filled / partially-filled SHORT legs FIRST (never drop hedges first)
            shorts_closed_ok = _close_filled_short_legs(
                sell_legs,
                unwind_fn,
                spread_id=spread_id,
                base_leg_count=len(child_legs),
                product=product,
            )

            net_short_qty, blocking_shorts = _assess_short_exposure(sell_legs)
            if not shorts_closed_ok or net_short_qty != 0 or blocking_shorts:
                # INVARIANT: NEVER unwind BUY hedges while ANY short leg is OPEN, FILLED, or UNKNOWN_FREEZE
                result.status = "UNKNOWN_FREEZE"
                result.unwind_performed = False
                result.rejection_reason = (
                    f"Short leg failed ({e_short}). Active/unconfirmed short exposure remains "
                    f"(net_short_qty={net_short_qty}, blocked={blocking_shorts}); "
                    "protective BUY hedges preserved INTACT and strategy disarmed."
                )
                _log_event(
                    "EMERGENCY_SHORT_RETAINED_HEDGES",
                    {
                        "net_short_qty": net_short_qty,
                        "blocking_shorts": blocking_shorts,
                        "preserved_hedges": [l.symbol for l in buy_legs],
                    },
                )
                _trigger_critical_disarm(
                    spread_id=spread_id,
                    strategy_name=spread.strategy_name,
                    reason=result.rejection_reason,
                    alert_fn=alert_fn,
                    disarm_fn=disarm_fn,
                )
            else:
                # Step 3: Net short exposure confirmed 0 -> safe to liquidate BUY hedges
                unwind_ok = _unwind_filled_hedges(
                    buy_legs,
                    unwind_fn,
                    short_legs=sell_legs,
                    spread_id=spread_id,
                    base_leg_count=len(child_legs) + len(sell_legs),
                    product=product,
                )
                result.unwind_performed = unwind_ok
                if unwind_ok:
                    result.status = "LEGGING_FAILED_UNWOUND"
                    result.rejection_reason = f"Short leg failed ({e_short}). Auto-unwind executed."
                    _log_event(
                        "EMERGENCY_UNWIND_COMPLETED",
                        {"unwound_legs": [l.symbol for l in buy_legs]},
                    )
                else:
                    result.status = "UNKNOWN_FREEZE"
                    result.rejection_reason = (
                        f"Short leg failed ({e_short}) AND auto-unwind failed! "
                        "Naked exposure requires manual intervention."
                    )
                    _log_event(
                        "EMERGENCY_UNWIND_FAILED",
                        {"unwound_legs": [l.symbol for l in buy_legs]},
                    )

            try:
                update_spread_order_status(
                    spread_id,
                    result.status,
                    unwind_performed=result.unwind_performed,
                    legs_snapshot=_legs_snapshot(),
                    rejection_reason=result.rejection_reason,
                )
            except Exception as e_u2:
                logger.debug("[multi_leg_executor] Unwind update skipped: %s", e_u2)

            result.execution_end_time = datetime.now(timezone.utc).isoformat()
            result.total_duration_ms = (time.monotonic() - start_t) * 1000.0
            return result

    # ── Phase 3: All Legs Filled Successfully ──────────────────────────────
    result.status = "FILLED"
    result.execution_end_time = datetime.now(timezone.utc).isoformat()
    result.total_duration_ms = (time.monotonic() - start_t) * 1000.0

    # Calculate realized net debit or credit
    net_val = 0.0
    for leg in child_legs:
        sign = 1.0 if leg.side == "BUY" else -1.0
        net_val += sign * leg.fill_price * leg.quantity
    result.net_fill_price = net_val

    try:
        update_spread_order_status(
            spread_id,
            "FILLED",
            net_fill_price=net_val,
            unwind_performed=False,
            legs_snapshot=_legs_snapshot(),
        )
    except Exception as e_u3:
        logger.debug("[multi_leg_executor] Completion update skipped: %s", e_u3)

    _log_event(
        "SPREAD_COMPLETED",
        {"status": "FILLED", "net_cashflow": net_val, "duration_ms": result.total_duration_ms},
    )
    return result


def _is_oms_order_present(order_id: Optional[str]) -> bool:
    if not order_id:
        return False
    try:
        from engine.order_lifecycle import _get_orders_db

        with _get_orders_db() as conn:
            row = conn.execute(
                "SELECT 1 FROM orders_ledger WHERE order_id = ? LIMIT 1", (order_id,)
            ).fetchone()
            return row is not None
    except Exception:
        return False


def _cancel_open_leg(
    leg: ChildLegExecution,
    *,
    cancel_fn: Optional[Callable[[ChildLegExecution], str]] = None,
    poll_fn: Optional[Callable[[ChildLegExecution], str]] = None,
    max_polls: int = 3,
) -> str:
    """Cancel a resting OPEN leg and resolve terminal state conservatively."""
    if cancel_fn is not None:
        try:
            st = str(cancel_fn(leg) or "").upper()
            if st in ("CANCELLED", "CANCELED"):
                leg.status = "CANCELLED"
                return "CANCELLED"
            if st in ("FILLED", "FILLED_PAPER"):
                leg.status = st  # type: ignore[assignment]
                leg.filled_quantity = leg.filled_quantity or leg.quantity
                return st
            if st == "REJECTED":
                leg.status = "REJECTED"
                return "REJECTED"
        except Exception as exc_c:
            logger.critical(
                "[multi_leg_executor] Custom cancel failed for %s: %s", leg.symbol, exc_c
            )
            leg.status = "UNKNOWN_FREEZE"
            return "UNKNOWN_FREEZE"

    # Broker/OMS cancellation attempt
    try:
        from brokers.session import get_execution_broker

        brk = get_execution_broker()
        if brk is not None and leg.broker_order_id:
            brk.cancel_order(str(leg.broker_order_id))
            for _ in range(max_polls):
                st_str = str(poll_fn(leg)).upper() if poll_fn else ""
                if not st_str and hasattr(brk, "get_orders"):
                    for bo in brk.get_orders() or []:
                        if str(getattr(bo, "order_id", "")) == str(leg.broker_order_id):
                            st_str = str(getattr(bo, "status", "")).upper()
                            break
                if st_str in ("CANCELLED", "CANCELED"):
                    leg.status = "CANCELLED"
                    return "CANCELLED"
                if st_str in ("COMPLETE", "FILLED"):
                    leg.status = "FILLED"
                    leg.filled_quantity = leg.filled_quantity or leg.quantity
                    return "FILLED"
                if st_str == "REJECTED":
                    leg.status = "REJECTED"
                    return "REJECTED"
                time.sleep(0.05)
    except Exception as exc_brk:
        logger.critical(
            "[multi_leg_executor] Broker cancel/poll failed for %s (%s): %s",
            leg.symbol,
            leg.broker_order_id,
            exc_brk,
        )

    leg.status = "UNKNOWN_FREEZE"
    return "UNKNOWN_FREEZE"


def _assess_short_exposure(sell_legs: list[ChildLegExecution]) -> tuple[int, list[str]]:
    """Return (net_unclosed_short_qty, list_of_blocking_leg_descriptions)."""
    net_short = 0
    blocking: list[str] = []
    for sl in sell_legs:
        if sl.short_closed:
            continue
        if sl.status in ("FILLED", "FILLED_PAPER"):
            q = int(sl.filled_quantity or sl.quantity or 0)
            net_short += q
            blocking.append(f"{sl.symbol}:{sl.status}({q})")
        elif sl.status in ("OPEN", "SUBMITTED", "PARTIALLY_FILLED", "UNKNOWN_FREEZE"):
            q = int(sl.filled_quantity or sl.quantity or 0)
            net_short += q
            blocking.append(f"{sl.symbol}:{sl.status}")
        elif int(sl.filled_quantity or 0) > 0:
            # Cancelled/rejected after partial fill still carries live short exposure!
            q = int(sl.filled_quantity)
            net_short += q
            blocking.append(f"{sl.symbol}:{sl.status}_PARTIAL_EXPOSED({q})")
    return net_short, blocking


def _close_filled_short_legs(
    sell_legs: list[ChildLegExecution],
    custom_unwind_fn: Optional[Callable[[str, int, str], bool]] = None,
    *,
    spread_id: Optional[str] = None,
    base_leg_count: int = 0,
    product: str = "MIS",
) -> bool:
    """Close already-filled SHORT legs FIRST (BUY to cover) before touching BUY hedges."""
    all_closed = True
    for s_idx, leg in enumerate(sell_legs):
        if leg.short_closed or (
            leg.status not in ("FILLED", "FILLED_PAPER", "PARTIALLY_FILLED")
            and int(leg.filled_quantity or 0) <= 0
        ):
            continue
        cover_qty = int(leg.filled_quantity or leg.quantity or 0)
        if cover_qty <= 0:
            continue
        try:
            if custom_unwind_fn:
                ok = custom_unwind_fn(leg.symbol, cover_qty, "BUY")
                if ok is False:
                    raise RuntimeError("Custom short cover returned False")
            else:
                ref_px = float(leg.fill_price or leg.limit_price or 0.0)
                if ref_px <= 0.0:
                    from market.quotes import get_quote

                    q = get_quote([leg.symbol]).get(leg.symbol)
                    ref_px = float(getattr(q, "last_price", 0.0) or 0.0)
                    if ref_px <= 0.0:
                        raise RuntimeError(f"Cannot cover short {leg.symbol}: quote unavailable")

                cover_intent = preview_order_intent(
                    symbol=leg.symbol,
                    side="BUY",
                    quantity=cover_qty,
                    price=round(ref_px, 2),
                    order_type="LIMIT",
                    product=product,
                )
                if spread_id:
                    try:
                        link_child_order_to_spread(
                            cover_intent.order_id,
                            spread_id,
                            base_leg_count + s_idx,
                            base_leg_count + len(sell_legs),
                        )
                    except Exception as e_clnk:
                        logger.debug("[multi_leg_executor] Short cover link skipped: %s", e_clnk)
                confirm_order_intent(cover_intent.order_id, cover_intent.preview_hash)
                c_exec = execute_order_intent(cover_intent.order_id)
                if c_exec.status not in ("FILLED", "FILLED_PAPER"):
                    raise RuntimeError(
                        f"Short cover execution unconfirmed (status: {c_exec.status})"
                    )
            leg.short_closed = True
            logger.info(
                "[multi_leg_executor] Closed filled short leg %s (%d qty).", leg.symbol, cover_qty
            )
        except Exception as exc_cov:
            logger.critical(
                "[multi_leg_executor] CRITICAL: Failed to close short leg %s: %s. Preserving BUY hedges!",
                leg.symbol,
                exc_cov,
            )
            leg.status = "UNKNOWN_FREEZE"
            all_closed = False
    return all_closed


def _trigger_critical_disarm(
    *,
    spread_id: str,
    strategy_name: str,
    reason: str,
    alert_fn: Optional[Callable[[str, dict[str, Any]], None]] = None,
    disarm_fn: Optional[Callable[[str], None]] = None,
) -> None:
    """Trigger immediate kill-switch disarm and critical alert on unclosed short exposure."""
    if alert_fn:
        try:
            alert_fn("MULTI_LEG_UNKNOWN_SHORT_EXPOSURE", {"spread_id": spread_id, "reason": reason})
        except Exception as exc_al:
            logger.error("[multi_leg_executor] alert_fn failed: %s", exc_al)
    if disarm_fn:
        try:
            disarm_fn(strategy_name)
        except Exception as exc_ds:
            logger.error("[multi_leg_executor] disarm_fn failed: %s", exc_ds)
    try:
        from engine.kill_switch import KillSwitchLevel, get_kill_switch_registry

        get_kill_switch_registry().activate(
            level=KillSwitchLevel.STRATEGY,
            key=strategy_name,
            reason=f"Spread {spread_id}: {reason}",
            actor="MULTI_LEG_EXECUTOR",
        )
    except Exception as exc_ks:
        logger.debug("[multi_leg_executor] Kill switch activate note: %s", exc_ks)


def _unwind_filled_hedges(
    filled_buy_legs: list[ChildLegExecution],
    custom_unwind_fn: Optional[Callable[[str, int, str], bool]] = None,
    *,
    short_legs: Optional[list[ChildLegExecution]] = None,
    spread_id: Optional[str] = None,
    base_leg_count: int = 0,
    product: str = "MIS",
) -> bool:
    """
    Emergency liquidation of already-filled long hedge legs ONLY AFTER short exposure is 0.
    Returns True if ALL filled legs were successfully liquidated, False if refused or failed.
    """
    if short_legs:
        net_short_qty, blocking = _assess_short_exposure(short_legs)
        if net_short_qty != 0 or blocking:
            logger.critical(
                "[multi_leg_executor] REFUSED to unwind BUY hedges while active/unconfirmed short legs exist: %s",
                blocking,
            )
            return False

    all_ok = True
    for u_idx, leg in enumerate(filled_buy_legs):
        if leg.status in ("FILLED", "FILLED_PAPER") and leg.order_id:
            try:
                if custom_unwind_fn:
                    res = custom_unwind_fn(leg.symbol, leg.quantity, "SELL")
                    if res is False:
                        raise RuntimeError("Custom unwind function returned False")
                else:
                    ref_px = float(leg.fill_price or leg.limit_price or 0.0)
                    if ref_px <= 0.0:
                        from market.quotes import get_quote

                        q = get_quote([leg.symbol]).get(leg.symbol)
                        ref_px = float(getattr(q, "last_price", 0.0) or 0.0)
                        if ref_px <= 0.0:
                            raise RuntimeError(f"Cannot unwind {leg.symbol}: quote unavailable")

                    unwind_intent = preview_order_intent(
                        symbol=leg.symbol,
                        side="SELL",
                        quantity=leg.quantity,
                        price=round(ref_px, 2),
                        order_type="MARKET",
                        product=product,
                    )
                    if spread_id:
                        try:
                            link_child_order_to_spread(
                                unwind_intent.order_id,
                                spread_id,
                                base_leg_count + u_idx,
                                base_leg_count + len(filled_buy_legs),
                            )
                        except Exception as e_ulnk:
                            logger.debug(
                                "[multi_leg_executor] Unwind child link skipped for %s: %s",
                                unwind_intent.order_id,
                                e_ulnk,
                            )
                    confirm_order_intent(unwind_intent.order_id, unwind_intent.preview_hash)
                    u_exec = execute_order_intent(unwind_intent.order_id)
                    if u_exec.status not in ("FILLED", "FILLED_PAPER"):
                        raise RuntimeError(
                            f"Unwind execution unconfirmed (status: {u_exec.status})"
                        )

                logger.info(
                    f"[multi_leg_executor] Successfully unwound long hedge leg {leg.symbol}."
                )
            except Exception as e_unwind:
                logger.critical(
                    f"[multi_leg_executor] CRITICAL: Failed to unwind long hedge leg {leg.symbol}: {e_unwind}. Manual intervention required!"
                )
                all_ok = False
    return all_ok
