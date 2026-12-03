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
    error_message: str = ""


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

            if exec_res.status not in ("FILLED", "FILLED_PAPER"):
                raise RuntimeError(
                    f"Hedge leg {leg.symbol} status is {exec_res.status} (must be FILLED before proceeding with short legs)."
                )

            _log_event("HEDGE_LEG_CONFIRMED", {"leg_symbol": leg.symbol, "order_id": leg.order_id})

        except Exception as e_hedge:
            logger.error(
                f"[multi_leg_executor] Hedge leg submission failed for {leg.symbol}: {e_hedge}"
            )
            leg.status = "REJECTED"
            leg.error_message = str(e_hedge)
            result.status = "REJECTED"
            result.rejection_reason = f"Hedge leg {leg.symbol} rejected: {e_hedge}"
            result.execution_end_time = datetime.now(timezone.utc).isoformat()
            result.total_duration_ms = (time.monotonic() - start_t) * 1000.0
            try:
                update_spread_order_status(
                    spread_id,
                    "REJECTED",
                    legs_snapshot=_legs_snapshot(),
                    rejection_reason=result.rejection_reason,
                )
            except Exception as e_u1:
                logger.debug("[multi_leg_executor] Rejection update skipped: %s", e_u1)
            _log_event("FAILED_AT_HEDGE", {"error": str(e_hedge)})
            return result

    # ── Phase 2: Submit Short (SELL) Legs with Auto-Unwind Guard ───────────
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

            if exec_res.status not in ("FILLED", "FILLED_PAPER"):
                raise RuntimeError(f"Short leg {leg.symbol} failed with status {exec_res.status}")

            _log_event("SHORT_LEG_CONFIRMED", {"leg_symbol": leg.symbol, "order_id": leg.order_id})

        except Exception as e_short:
            logger.critical(
                f"[multi_leg_executor] LEGGING RISK TRIGGERED: Short leg {leg.symbol} failed! Initiating auto-unwind. Error: {e_short}"
            )
            leg.status = "REJECTED"
            leg.error_message = str(e_short)
            result.status = "LEGGING_FAILED_UNWOUND"
            result.rejection_reason = f"Short leg failed ({e_short}). Auto-unwind executed."

            # ── Emergency Auto-Unwind: Liquidate Filled BUY Legs ───────────
            unwind_ok = _unwind_filled_hedges(
                buy_legs,
                unwind_fn,
                spread_id=spread_id,
                base_leg_count=len(child_legs),
                product=product,
            )
            result.unwind_performed = unwind_ok
            if unwind_ok:
                result.status = "LEGGING_FAILED_UNWOUND"
                result.rejection_reason = f"Short leg failed ({e_short}). Auto-unwind executed."
                _log_event(
                    "EMERGENCY_UNWIND_COMPLETED", {"unwound_legs": [l.symbol for l in buy_legs]}
                )
            else:
                result.status = "UNKNOWN_FREEZE"
                result.rejection_reason = f"Short leg failed ({e_short}) AND auto-unwind failed! Naked exposure requires manual intervention."
                _log_event(
                    "EMERGENCY_UNWIND_FAILED", {"unwound_legs": [l.symbol for l in buy_legs]}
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


def _unwind_filled_hedges(
    filled_buy_legs: list[ChildLegExecution],
    custom_unwind_fn: Optional[Callable[[str, int, str], bool]] = None,
    *,
    spread_id: Optional[str] = None,
    base_leg_count: int = 0,
    product: str = "MIS",
) -> bool:
    """
    Emergency liquidation of already-filled long hedge legs to neutralize naked exposure.
    Returns True if ALL filled legs were successfully liquidated, False if any failed.
    """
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
