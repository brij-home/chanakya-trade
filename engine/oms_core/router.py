"""
engine/oms_core/router.py — Order modifications, milestone SL ratcheting, and limit chase routing.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from engine.oms_core._facade import ol_facade, ol_paper_broker
from engine.oms_core.contracts import OrderIntent

logger = logging.getLogger("chanakya.order_lifecycle")


def modify_order_intent(
    order_id: str,
    *,
    new_price: Optional[float] = None,
    new_trigger_price: Optional[float] = None,
    new_quantity: Optional[int] = None,
    actor: str = "SYSTEM",
    ref_dt: Optional[datetime] = None,
    skip_session_check: bool = False,
) -> OrderIntent:
    """
    Modifies an active in-flight or resting order intent and synchronizes with broker.
    Enforces mode boundaries (SIMULATE/PAPER vs EXECUTE/LIVE) and fail-closed safety semantics.
    """
    ol_facade()._init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE order_id = ? OR broker_order_id = ? LIMIT 1",
            (order_id, order_id),
        ).fetchone()

    if not row:
        raise ValueError(f"Order intent {order_id} not found in ledger.")

    d = dict(row)
    current_status = d.get("status")
    if current_status not in ("OPEN", "SUBMITTED_PAPER"):
        raise ValueError(
            f"Cannot modify order {order_id} with non-modifiable status '{current_status}'."
        )

    mod_px = float(new_price if new_price is not None else d.get("price", 0.0))
    mod_q = int(new_quantity if new_quantity is not None else d.get("quantity", 0))
    from engine.risk_limits import risk_limits, RiskLimitError

    try:
        risk_limits.check(
            symbol=d["symbol"], action=d["side"], quantity=mod_q, price=mod_px, allow_override=False
        )
    except RiskLimitError as rle:
        raise ValueError(f"Order modification violates risk limits: {rle}") from rle

    mode_str = d.get("mode", "SIMULATE")
    active_mode = ol_facade().get_trading_mode().mode.name
    if mode_str != active_mode:
        raise PermissionError(
            f"Cross-mode order modification prohibited (order mode={mode_str}, active={active_mode})."
        )
    correlation_id = ol_facade().new_correlation_id("order_modify")
    exch_upper = str(d.get("exchange") or "").upper().strip()
    mod_segment = d.get("segment") or (
        "FUT" if exch_upper in ("NFO", "BFO", "MCX", "CDS") else "EQ"
    )
    from engine.pretrade import _gate_cas_window_transition

    cas_mod_gate = _gate_cas_window_transition(
        symbol=d["symbol"],
        segment=mod_segment,
        order_type=d.get("order_type", "LIMIT"),
        ref_dt=ref_dt,
        is_modification=True,
    )
    if cas_mod_gate.blocked:
        raise ValueError(
            cas_mod_gate.reason or "Order modification blocked during SEBI Phase 2 CAS transition."
        )

    # In SIMULATE / PAPER mode
    if mode_str == "SIMULATE":
        updated_price = float(new_price) if new_price is not None else float(d["price"])
        updated_qty = int(new_quantity) if new_quantity is not None else int(d["quantity"])

        charges = {}
        try:
            charges = json.loads(d.get("charges_json") or "{}")
        except (json.JSONDecodeError, TypeError, ValueError) as exc_chg:
            logger.warning(
                f"[order_lifecycle] Corrupt charges_json for order {order_id}: {exc_chg}"
            )
            charges = {}
        if new_trigger_price is not None:
            charges["trigger_price"] = float(new_trigger_price)

        charges_str = json.dumps(charges)

        PaperBroker = ol_paper_broker()

        paper_broker = PaperBroker()
        broker_order_id = d.get("broker_order_id") or order_id
        try:
            paper_broker.modify_order(
                order_id=broker_order_id,
                price=new_price,
                qty=new_quantity,
                trigger_price=new_trigger_price,
            )
        except Exception as e_paper:
            logger.debug(f"[order_lifecycle] Paper broker modify note: {e_paper}")

        with ol_facade()._get_orders_db() as conn:
            conn.execute(
                """
                UPDATE orders_ledger
                SET price = ?, quantity = ?, charges_json = ?, updated_at = ?
                WHERE order_id = ?
                """,
                (updated_price, updated_qty, charges_str, now_iso, order_id),
            )
            conn.commit()

        ol_facade()._record_order_event(
            order_id,
            "ORDER_MODIFIED_PAPER",
            correlation_id=correlation_id,
            broker_name="paper",
            payload={
                "new_price": updated_price,
                "new_trigger_price": new_trigger_price,
                "new_quantity": updated_qty,
                "actor": actor,
            },
        )

        d["price"] = updated_price
        d["quantity"] = updated_qty
        d["charges_json"] = charges_str
        d["updated_at"] = now_iso
        return ol_facade()._row_to_intent(d)

    # In EXECUTE / LIVE mode
    elif mode_str == "EXECUTE":
        from engine.modes import assert_live_execution_allowed
        from engine.pretrade import validate_pretrade

        assert_live_execution_allowed()
        if not d.get("preview_hash"):
            raise ValueError(
                f"Order {order_id} missing server preview_hash; live execution requires a verified preview intent."
            )

        broker_order_id = d.get("broker_order_id")
        if not broker_order_id:
            raise ValueError(f"Live order {order_id} has no broker_order_id to modify.")

        from brokers.session import get_execution_broker, get_execution_broker_key

        live_broker = get_execution_broker()
        if live_broker is None:
            raise RuntimeError(
                "No authenticated broker session available for live order modification."
            )
        active_account_id = ol_facade()._resolve_broker_account_id(live_broker)
        order_account_id = d.get("account_id")
        if (
            active_account_id
            and order_account_id
            and str(order_account_id).strip() != str(active_account_id).strip()
        ):
            raise PermissionError(
                f"Account mismatch on live order modification ({order_account_id} != {active_account_id})."
            )

        mod_side = d.get("side", "BUY")
        pre_res = validate_pretrade(
            symbol=d["symbol"],
            side=mod_side,
            quantity=mod_q,
            order_type=d.get("order_type", "LIMIT"),
            price=mod_px,
            segment=mod_segment,
            exchange=d.get("exchange") or "NSE",
            ref_dt=ref_dt,
            skip_session_check=skip_session_check,
            is_modification=True,
        )
        if hasattr(pre_res, "is_eligible") and not pre_res.is_eligible:
            reasons = getattr(pre_res, "blocking_reasons", None) or getattr(
                pre_res, "reasons", pre_res
            )
            raise ValueError(f"Live modification blocked by pre-trade risk check: {reasons}")

        execution_provider = get_execution_broker_key() or live_broker.__class__.__name__.lower()
        res = live_broker.modify_order(
            order_id=broker_order_id,
            price=new_price,
            qty=new_quantity,
            trigger_price=new_trigger_price,
        )

        if getattr(res, "status", None) not in ("OPEN", "COMPLETE", "SUBMITTED"):
            msg = getattr(res, "message", "Unknown error")
            ol_facade()._record_order_event(
                order_id,
                "ORDER_MODIFY_REJECTED",
                correlation_id=correlation_id,
                broker_name=execution_provider,
                broker_order_id=broker_order_id,
                payload={"reason": msg},
            )
            raise RuntimeError(f"Live broker rejected order modification: {msg}")

        updated_price = float(new_price) if new_price is not None else float(d["price"])
        updated_qty = int(new_quantity) if new_quantity is not None else int(d["quantity"])
        charges = {}
        try:
            charges = json.loads(d.get("charges_json") or "{}")
        except (json.JSONDecodeError, TypeError, ValueError) as exc_chg:
            logger.warning(
                f"[order_lifecycle] Corrupt charges_json for order {order_id}: {exc_chg}"
            )
            charges = {}
        if new_trigger_price is not None:
            charges["trigger_price"] = float(new_trigger_price)
        charges_str = json.dumps(charges)

        with ol_facade()._get_orders_db() as conn:
            conn.execute(
                """
                UPDATE orders_ledger
                SET price = ?, quantity = ?, charges_json = ?, updated_at = ?
                WHERE order_id = ?
                """,
                (updated_price, updated_qty, charges_str, now_iso, order_id),
            )
            conn.commit()

        ol_facade()._record_order_event(
            order_id,
            "ORDER_MODIFIED_LIVE",
            correlation_id=correlation_id,
            broker_name=execution_provider,
            broker_order_id=broker_order_id,
            payload={
                "new_price": updated_price,
                "new_trigger_price": new_trigger_price,
                "new_quantity": updated_qty,
                "actor": actor,
            },
        )

        d["price"] = updated_price
        d["quantity"] = updated_qty
        d["charges_json"] = charges_str
        d["updated_at"] = now_iso
        return ol_facade()._row_to_intent(d)

    else:
        raise ValueError(f"Cannot modify order in OBSERVE or unsupported mode '{mode_str}'.")


def ratchet_stop_loss_on_milestone(
    symbol: str,
    new_stop_loss: float,
    milestone: str = "T1_ACHIEVED",
    *,
    actor: str = "AUTO_ALERT_ENGINE",
) -> list[OrderIntent]:
    """
    Ratchets resting stop loss orders to breakeven or trailing level upon milestone reach.
    Finds resting OPEN stop-loss orders for the given symbol and updates trigger price.
    """
    clean_sym = symbol.upper().replace("NSE:", "").replace("BSE:", "").replace("NFO:", "").strip()
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM orders_ledger
            WHERE (symbol = ? OR symbol = ?)
              AND status IN ('OPEN', 'SUBMITTED_PAPER')
              AND order_type IN ('SL', 'SL_LIMIT', 'SL_MARKET', 'SL-M')
            """,
            (symbol, clean_sym),
        ).fetchall()

    modified: list[ol_facade().OrderIntent] = []
    for r in rows:
        d = dict(r)
        current_price = float(d["price"])
        side = d["side"].upper()
        # For long position protection (side == 'SELL'), ratchet stops upward
        if side == "SELL" and new_stop_loss <= current_price:
            continue
        # For short position protection (side == 'BUY'), ratchet stops downward
        if side == "BUY" and new_stop_loss >= current_price:
            continue

        try:
            updated = ol_facade().modify_order_intent(
                order_id=d["order_id"],
                new_trigger_price=new_stop_loss,
                new_price=new_stop_loss,
                actor=f"{actor}:{milestone}",
            )
            modified.append(updated)
            logger.info(
                f"[order_lifecycle] Ratcheted SL for {clean_sym} ({d['order_id']}) to ₹{new_stop_loss:.2f} on {milestone}"
            )
        except Exception as e_mod:
            logger.warning(
                f"[order_lifecycle] Failed to ratchet SL for {clean_sym} ({d['order_id']}): {e_mod}"
            )

    return modified


def _smart_router_chase_enabled() -> bool:
    """Return True when MARKET orders should route through bounded marketable limit chase (default ON)."""
    raw = os.environ.get("SMART_ORDER_ROUTER_ENABLED", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _execute_via_marketable_limit_chase(
    *,
    broker_obj: Any,
    symbol: str,
    exchange: str,
    side: str,
    product: str,
    quantity: int,
    ltp: float,
    bid_price: float = 0.0,
    ask_price: float = 0.0,
    trigger_price: Optional[float] = None,
    tag: str = "",
    max_slippage_bps: Optional[float] = None,
    enable_multi_step: bool = False,
    is_emergency_exit: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """
    Route a naive MARKET request through ``execute_marketable_limit_chase`` so zero
    unbounded market orders hit exchange MPP. Routine entries cap slippage at 20 bps;
    emergency/recovery exits retain a 35 bps allowance.
    """
    eff_max_slip_bps = (
        float(max_slippage_bps)
        if max_slippage_bps is not None
        else (35.0 if is_emergency_exit else 20.0)
    )
    from brokers.base import OrderRequest
    from engine.smart_order_router import execute_marketable_limit_chase

    last_resp: dict[str, Any] = {"val": None}

    def _place_fn(limit_px: float, qty_chunk: int) -> Any:
        req = OrderRequest(
            symbol=symbol,
            exchange=exchange,
            transaction_type=side,
            order_type="LIMIT",
            product=product,
            quantity=int(qty_chunk),
            price=float(limit_px),
            trigger_price=trigger_price,
            tag=tag,
        )
        res = broker_obj.place_order(req)
        last_resp["val"] = res
        return res

    def _poll_fn(oid: str) -> Any:
        if not enable_multi_step or not hasattr(broker_obj, "get_order_status"):
            return last_resp["val"] or {}
        try:
            return broker_obj.get_order_status(oid)
        except Exception as exc_p:
            logger.debug(f"[order_lifecycle] Limit-chase poll note for {oid}: {exc_p}")
            return last_resp["val"] or {}

    def _cancel_fn(oid: str) -> bool:
        if not enable_multi_step or not hasattr(broker_obj, "cancel_order"):
            return False
        try:
            return bool(broker_obj.cancel_order(oid))
        except Exception as exc_c:
            logger.debug(f"[order_lifecycle] Limit-chase cancel note for {oid}: {exc_c}")
            return False

    chase_res = execute_marketable_limit_chase(
        symbol=symbol,
        side="BUY" if str(side).upper() == "BUY" else "SELL",
        quantity=int(quantity),
        ltp=float(ltp),
        bid_price=float(bid_price or 0.0),
        ask_price=float(ask_price or 0.0),
        max_slippage_bps=eff_max_slip_bps,
        max_steps=4 if enable_multi_step else 1,
        step_interval_ms=100.0 if enable_multi_step else 0.0,
        place_fn=_place_fn,
        poll_fn=_poll_fn if enable_multi_step else None,
        cancel_fn=_cancel_fn if enable_multi_step else None,
    )
    meta = {
        "routing_mode": "MARKETABLE_LIMIT_CHASE",
        "initial_limit_price": chase_res.initial_limit_price,
        "final_limit_price": chase_res.final_limit_price,
        "mpp_cap_price": chase_res.mpp_cap_price,
        "steps_used": chase_res.steps_used,
        "chase_status": chase_res.status,
        "order_ids": list(chase_res.order_ids),
    }
    if last_resp["val"] is not None and chase_res.steps_used <= 1:
        return last_resp["val"], meta
    if last_resp["val"] is not None and int(
        getattr(last_resp["val"], "filled_quantity", 0) or 0
    ) >= int(chase_res.filled_qty or 0):
        return last_resp["val"], meta
    from brokers.base import OrderResponse

    return (
        OrderResponse(
            order_id=chase_res.order_ids[-1] if chase_res.order_ids else "",
            status=(
                "COMPLETE"
                if chase_res.status == "FILLED"
                else ("PARTIALLY_FILLED" if int(chase_res.filled_qty or 0) > 0 else "REJECTED")
            ),
            message=chase_res.reason,
            filled_quantity=chase_res.filled_qty,
            average_price=chase_res.avg_fill_price,
        ),
        meta,
    )
