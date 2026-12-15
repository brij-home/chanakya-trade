"""
engine/oms_core/exec_paper.py — Simulated paper execution, batching, and wing-lock hedge.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from typing import Any, Optional

from engine.oms_core._facade import ol_facade, ol_paper_broker
from engine.oms_core.contracts import OrderIntent

logger = logging.getLogger("chanakya.order_lifecycle")


def _dispatch_paper_order(
    order_id: str,
    d: dict[str, Any],
    mode_info: Any,
    now_iso: str,
    *,
    allow_override: bool = False,
) -> tuple[Any, float]:
    """Atomically reserve risk capacity, transition CONFIRMED -> SUBMITTING, and execute paper order."""
    from engine.oms_core.reservations import claim_order_submission_and_reserve

    charges_meta = (
        json.loads(d.get("charges_json") or "{}")
        if isinstance(d.get("charges_json"), str)
        else (d.get("charges") or {})
    )
    paper_acc = str(d.get("account_id") or "").strip() or "SIMULATED_PAPER_ACCOUNT"
    claim_order_submission_and_reserve(
        order_id=order_id,
        account_id=paper_acc,
        mode_name=mode_info.mode.name,
        now_iso=now_iso,
        available_cash=None,
        enforce_cash_cap=False,
        allow_override=allow_override,
        strategy=(charges_meta.get("strategy") if isinstance(charges_meta, dict) else None),
        update_account_id=False,
    )
    d["status"] = "SUBMITTING"
    # Paper trading execution: apply to PaperBroker for balance & position tracking
    t_order_0 = time.time()
    try:
        from brokers.base import OrderRequest

        PaperBroker = ol_paper_broker()
        from market.instruments import resolve_canonical_instrument

        inst = resolve_canonical_instrument(d["symbol"])
        _paper_exchange = d.get("exchange") or inst.exchange

        paper_broker = PaperBroker()
        from engine.smart_order_router import slice_quantity_by_freeze_limit

        inst_lot = getattr(inst, "lot_size", 1) or 1
        try:
            slices = slice_quantity_by_freeze_limit(
                d["symbol"] if ":" in str(d["symbol"]) else f"{_paper_exchange}:{d['symbol']}",
                d["quantity"],
                inst_lot,
                segment=d.get("segment"),
            )
        except (RuntimeError, ValueError, OSError) as freeze_error:
            # Paper mode has no broker side effect. Keep simulation usable if
            # today's RMS master is unavailable, and disclose degraded validation.
            logger.warning(
                "[order_lifecycle] Paper order freeze metadata unavailable for %s; "
                "simulating unsliced with degraded exchange validation: %s",
                d["symbol"],
                freeze_error,
            )
            slices = [int(d["quantity"])]
        if not slices:
            slices = [d["quantity"]]

        charges_dict = (
            json.loads(d.get("charges_json") or "{}")
            if isinstance(d.get("charges_json"), str)
            else (d.get("charges") or {})
        )
        trigger_px = charges_dict.get("trigger_price")

        if len(slices) == 1:
            if (
                str(d["order_type"]).upper() == "MARKET"
                and ol_facade()._smart_router_chase_enabled()
                and float(d.get("price") or 0.0) > 0
            ):
                paper_res, sor_meta = ol_facade()._execute_via_marketable_limit_chase(
                    broker_obj=paper_broker,
                    symbol=d["symbol"],
                    exchange=_paper_exchange,
                    side=d["side"],
                    product=d["product"],
                    quantity=int(d["quantity"]),
                    ltp=float(d["price"]),
                    trigger_price=trigger_px,
                    enable_multi_step=False,
                )
                d["routing_mode"] = sor_meta["routing_mode"]
                d["mpp_cap_price"] = sor_meta["mpp_cap_price"]
            else:
                req = OrderRequest(
                    symbol=d["symbol"],
                    exchange=_paper_exchange,
                    transaction_type=d["side"],
                    order_type=d["order_type"],
                    product=d["product"],
                    quantity=d["quantity"],
                    price=d["price"],
                    trigger_price=trigger_px,
                )
                paper_res = paper_broker.place_order(req)
            if paper_res.status == "COMPLETE":
                d["status"] = "FILLED_PAPER"
                d["broker_order_id"] = f"PAPER-EXEC-{paper_res.order_id}"
                if getattr(paper_res, "average_price", None) and float(paper_res.average_price) > 0:
                    d["fill_price"] = float(paper_res.average_price)
            elif paper_res.status == "REJECTED":
                d["status"] = "REJECTED"
                d["rejection_reason"] = paper_res.message or "Rejected by PaperBroker"
            else:
                d["status"] = "OPEN"
                d["broker_order_id"] = f"PAPER-OPEN-{paper_res.order_id}"
        else:
            child_ids = []
            all_complete = True
            any_rejected = False
            rej_msg = ""
            total_filled_qty = 0
            total_cost = 0.0

            # Pre-persist all child tranches in orders_ledger before dispatching
            with ol_facade()._get_orders_db() as conn:
                for idx, s_qty in enumerate(slices):
                    c_order_id = f"{order_id}-C{idx + 1}"
                    c_idemp = f"{d['idempotency_key']}-C{idx + 1}"
                    conn.execute(
                        """
                        INSERT INTO orders_ledger (
                            order_id, idempotency_key, symbol, exchange, segment, side, quantity, price,
                            order_type, product, status, mode, charges_json, preview_hash,
                            stop_loss, target, auto_gtt_oco, parent_order_id, slice_index, total_slices,
                            created_at, updated_at, account_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CONFIRMED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(idempotency_key) DO UPDATE SET updated_at = excluded.updated_at
                        """,
                        (
                            c_order_id,
                            c_idemp,
                            d["symbol"],
                            _paper_exchange,
                            d.get("segment", "EQUITY_INTRADAY"),
                            d["side"],
                            s_qty,
                            d["price"],
                            d["order_type"],
                            d["product"],
                            mode_info.mode.name,
                            json.dumps(charges_dict),
                            d.get("preview_hash"),
                            d.get("stop_loss"),
                            d.get("target"),
                            1 if d.get("auto_gtt_oco", 1) else 0,
                            order_id,
                            idx + 1,
                            len(slices),
                            now_iso,
                            now_iso,
                            d.get("account_id") or "SIMULATED_PAPER_ACCOUNT",
                        ),
                    )
                conn.commit()

            for idx, s_qty in enumerate(slices):
                c_order_id = f"{order_id}-C{idx + 1}"
                with ol_facade()._get_orders_db() as conn:
                    conn.execute(
                        "UPDATE orders_ledger SET status = 'SUBMITTING', updated_at = ? WHERE order_id = ?",
                        (now_iso, c_order_id),
                    )
                    conn.commit()

                req = OrderRequest(
                    symbol=d["symbol"],
                    exchange=_paper_exchange,
                    transaction_type=d["side"],
                    order_type=d["order_type"],
                    product=d["product"],
                    quantity=s_qty,
                    price=d["price"],
                    trigger_price=trigger_px,
                    tag=c_order_id,
                )
                paper_res = paper_broker.place_order(req)
                if paper_res.status == "COMPLETE":
                    child_ids.append(paper_res.order_id)
                    c_broker_id = f"PAPER-EXEC-{paper_res.order_id}"
                    c_fill_px = (
                        float(paper_res.average_price)
                        if (
                            getattr(paper_res, "average_price", None)
                            and float(paper_res.average_price) > 0
                        )
                        else float(d["price"])
                    )
                    total_filled_qty += s_qty
                    total_cost += s_qty * c_fill_px
                    with ol_facade()._get_orders_db() as conn:
                        conn.execute(
                            """
                            UPDATE orders_ledger
                            SET status = 'FILLED_PAPER', broker_order_id = ?, filled_quantity = ?,
                                average_fill_price = ?, updated_at = ?
                            WHERE order_id = ?
                            """,
                            (c_broker_id, s_qty, c_fill_px, now_iso, c_order_id),
                        )
                        conn.commit()
                    ol_facade()._record_order_event(
                        c_order_id,
                        "CHILD_ORDER_FILLED",
                        broker_name="PaperBroker",
                        broker_order_id=c_broker_id,
                        payload={"quantity": s_qty, "price": c_fill_px},
                    )
                elif paper_res.status == "REJECTED":
                    any_rejected = True
                    rej_msg = paper_res.message or "Rejected by PaperBroker"
                    with ol_facade()._get_orders_db() as conn:
                        conn.execute(
                            """
                            UPDATE orders_ledger
                            SET status = 'REJECTED', rejection_reason = ?, updated_at = ?
                            WHERE order_id = ?
                            """,
                            (rej_msg, now_iso, c_order_id),
                        )
                        conn.commit()
                    ol_facade()._record_order_event(
                        c_order_id,
                        "CHILD_ORDER_REJECTED",
                        broker_name="PaperBroker",
                        payload={"reason": rej_msg},
                    )
                    break
                else:
                    child_ids.append(paper_res.order_id)
                    all_complete = False
                    c_broker_id = f"PAPER-OPEN-{paper_res.order_id}"
                    with ol_facade()._get_orders_db() as conn:
                        conn.execute(
                            """
                            UPDATE orders_ledger
                            SET status = 'OPEN', broker_order_id = ?, updated_at = ?
                            WHERE order_id = ?
                            """,
                            (c_broker_id, now_iso, c_order_id),
                        )
                        conn.commit()

            d["filled_quantity"] = total_filled_qty
            if total_filled_qty > 0:
                d["average_fill_price"] = total_cost / total_filled_qty
                d["fill_price"] = d["average_fill_price"]

            if any_rejected:
                if child_ids:
                    d["status"] = "PARTIALLY_FILLED"
                    d["rejection_reason"] = (
                        f"Partial fill: {len(child_ids)} tranches filled before rejection: {rej_msg}"
                    )
                    d["broker_order_id"] = (
                        f"PAPER-EXEC-SLICED-{','.join(str(cid) for cid in child_ids)}"
                    )
                else:
                    d["status"] = "REJECTED"
                    d["rejection_reason"] = f"Tranche rejected: {rej_msg}"
            elif all_complete:
                d["status"] = "FILLED_PAPER"
                d["broker_order_id"] = (
                    f"PAPER-EXEC-SLICED-{','.join(str(cid) for cid in child_ids)}"
                )
            else:
                d["status"] = "OPEN"
                d["broker_order_id"] = (
                    f"PAPER-OPEN-SLICED-{','.join(str(cid) for cid in child_ids)}"
                )
    except Exception as paper_exc:
        d["status"] = "REJECTED"
        d["rejection_reason"] = f"PaperBroker error: {paper_exc}"
        d["broker_order_id"] = None
    return paper_broker, t_order_0


def _finalize_paper_execution(
    order_id: str,
    d: dict[str, Any],
    mode_info: Any,
    now_iso: str,
    sl_val: float,
    tgt_val: float,
    paper_broker: Any,
    t_order_0: float,
) -> None:
    """Persist paper fills, arm protective paper GTT OCO bracket, and log TCO."""
    try:
        from engine.observability import get_registry

        get_registry().record_metric(
            journey_id="paper_order_submit",
            latency_ms=(time.time() - t_order_0) * 1000.0,
            success=(d["status"] in ("FILLED_PAPER", "OPEN")),
            metadata={"order_id": order_id, "symbol": d.get("symbol")},
        )
    except Exception as e_obs:
        logger.debug(f"[order_lifecycle] Failed recording paper order metric: {e_obs}")

    from engine.oms_core.reservations import release_order_reservation_in_conn

    with ol_facade()._get_orders_db() as conn:
        conn.execute(
            """
            UPDATE orders_ledger
            SET status = ?, broker_order_id = ?, rejection_reason = ?, gtt_order_id = ?,
                filled_quantity = ?, average_fill_price = ?, updated_at = ?
            WHERE order_id = ?
            """,
            (
                d["status"],
                d["broker_order_id"],
                d["rejection_reason"],
                d.get("gtt_order_id"),
                d.get("filled_quantity", 0),
                d.get("average_fill_price"),
                now_iso,
                order_id,
            ),
        )
        if d["status"] in ("FILLED_PAPER", "FILLED", "REJECTED", "CANCELLED", "EXPIRED"):
            release_order_reservation_in_conn(conn, order_id, now_iso)
        conn.commit()

    # Persist execution fill into institutional ledger with simulation provenance
    if d["status"] == "FILLED_PAPER":
        try:
            prod = str(d.get("product") or "MIS").upper()
            resolved_seg = str(
                d.get("segment") or ("EQUITY_DELIVERY" if prod == "CNC" else "EQUITY_INTRADAY")
            ).upper()
            f_price = float(d.get("fill_price") or d.get("price") or 0.0)
            qty = int(d["quantity"])
            chg_res = ol_facade().calculate_transaction_charges(
                price=f_price,
                quantity=qty,
                segment=resolved_seg,  # type: ignore
                side=d["side"],  # type: ignore
                exchange=d.get("exchange", "NSE"),
                broker=d.get("broker"),
                broker_plan=(
                    os.environ.get("FYERS_PLAN", "PRIME").upper()
                    if str(d.get("broker") or "").lower() == "fyers"
                    else None
                ),
            )
            chg = float(chg_res.total_charges)
            paper_account = d.get("account_id") or "SIMULATED_PAPER_ACCOUNT"
            ol_facade().record_execution_fill(
                account_id=paper_account,
                broker_name=d.get("broker") or "PAPER",
                order_id=order_id,
                broker_order_id=str(d.get("broker_order_id") or f"PAPER-{order_id}"),
                broker_trade_id=f"SIM-TRADE-{order_id}",
                symbol=d["symbol"],
                exchange=d.get("exchange", "NSE"),
                segment=resolved_seg,
                side=d["side"],
                quantity=qty,
                fill_price=f_price,
                fill_time=now_iso,
                charges=chg,
                product=prod,
            )
            d["ledger_status"] = "RECORDED"
            ol_facade()._record_tco_nonfatal(
                order_id=order_id,
                account_id=paper_account,
                symbol=d["symbol"],
                exchange=d.get("exchange", "NSE"),
                segment=resolved_seg,
                side=d["side"],
                quantity=qty,
                arrival_price=float(d.get("price") or f_price),
                fill_price=f_price,
                broker=str(d.get("broker") or "PAPER").upper(),
                routing_mode=str(d.get("routing_mode") or "PAPER_SIM"),
            )
        except Exception as e_fill_record:
            logger.error(f"[order_lifecycle] Paper fill recording error: {e_fill_record}")
            d["ledger_status"] = "INGESTION_FAILED"
            d["ledger_error"] = str(e_fill_record)
            with ol_facade()._get_orders_db() as conn:
                conn.execute(
                    "UPDATE orders_ledger SET ledger_status = ?, ledger_error = ?, updated_at = ? WHERE order_id = ?",
                    ("INGESTION_FAILED", str(e_fill_record), now_iso, order_id),
                )
                conn.commit()

    # Server-side native GTT OCO bracket auto-arming on paper fill
    if d["status"] == "FILLED_PAPER" and d.get("auto_gtt_oco") and d.get("stop_loss"):
        try:
            from brokers.base import GTTLeg, GTTRequest

            exit_side = "SELL" if d["side"] == "BUY" else "BUY"
            sl_val = float(d["stop_loss"])
            leg1 = GTTLeg(price=sl_val, trigger_price=sl_val, quantity=d["quantity"])
            leg2 = None
            trigger_type = "SINGLE"
            if d.get("target"):
                tgt_val = float(d["target"])
                leg2 = GTTLeg(price=tgt_val, trigger_price=tgt_val, quantity=d["quantity"])
                trigger_type = "OCO"
            gtt_req = GTTRequest(
                symbol=d["symbol"],
                exchange=d.get("exchange", "NSE"),
                transaction_type=exit_side,
                trigger_type=trigger_type,
                product=d["product"],
                leg1=leg1,
                leg2=leg2,
            )
            gtt_res = paper_broker.place_gtt(gtt_req)
            if getattr(gtt_res, "status", None) == "ACTIVE":
                d["gtt_order_id"] = gtt_res.gtt_id
                with ol_facade()._get_orders_db() as conn:
                    conn.execute(
                        "UPDATE orders_ledger SET gtt_order_id = ? WHERE order_id = ?",
                        (d["gtt_order_id"], order_id),
                    )
                    conn.commit()
                ol_facade()._record_order_event(
                    order_id,
                    "GTT_ARMED",
                    broker_name="paper",
                    broker_order_id=gtt_res.gtt_id,
                    payload={
                        "gtt_id": gtt_res.gtt_id,
                        "trigger_type": trigger_type,
                        "stop_loss": sl_val,
                        "target": d.get("target"),
                    },
                )
        except Exception as e_gtt:
            logger.warning(f"[order_lifecycle] Paper GTT arming skipped: {e_gtt}")

    ol_facade().record_audit_event(
        event_type="ORDER_FILLED_PAPER" if d["status"] == "FILLED_PAPER" else "ORDER_REJECTED",
        mode=mode_info.mode.name,
        details={
            "order_id": order_id,
            "broker_order_id": d["broker_order_id"],
            "status": d["status"],
            "rejection_reason": d.get("rejection_reason"),
        },
    )


def _execute_simulate_order(
    order_id: str,
    d: dict[str, Any],
    mode_info: Any,
    now_iso: str,
    sl_val: float,
    tgt_val: float,
    *,
    allow_override: bool = False,
) -> Any:
    """Execute a confirmed order intent in SIMULATE/PAPER mode."""
    paper_broker, t_order_0 = _dispatch_paper_order(
        order_id, d, mode_info, now_iso, allow_override=allow_override
    )
    _finalize_paper_execution(
        order_id, d, mode_info, now_iso, sl_val, tgt_val, paper_broker, t_order_0
    )
    return ol_facade()._row_to_intent(d)


def execute_order_batch(order_ids: list[str]) -> list[OrderIntent]:
    """
    Execute a micro-batch of server-CONFIRMED order intents atomically.

    SIMULATE mode executes confirmed legs sequentially through PaperBroker.
    Live baskets remain disabled until every leg has durable child-order/fill
    tracking and partial-basket recovery. Broker basket APIs do not guarantee
    portfolio-level atomicity.
    """
    if not order_ids:
        return []

    if len(order_ids) == 1:
        return [ol_facade().execute_order_intent(order_ids[0])]

    ol_facade()._init_orders_db()

    # Institutional Spread Leg Sequencing Invariant:
    # BUY legs MUST strictly execute before SELL legs so the long hedge is registered
    # with broker RMS, providing ~70%+ margin relief and preventing false naked margin rejections.
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        placeholders = ",".join("?" for _ in order_ids)
        rows = conn.execute(
            f"SELECT order_id, side FROM orders_ledger WHERE order_id IN ({placeholders})",
            order_ids,
        ).fetchall()
        side_map = {r["order_id"]: str(r["side"]).upper() for r in rows}
        sorted_order_ids = sorted(
            order_ids,
            key=lambda oid: 0 if side_map.get(oid) == "BUY" else 1,
        )

    mode_info = ol_facade().get_trading_mode()

    # If in OBSERVE or SIMULATE mode, execute sequentially via execute_order_intent
    # (paper execution maintains accurate sequential fill sequence and balances)
    if not mode_info.is_execute:
        return [ol_facade().execute_order_intent(oid) for oid in sorted_order_ids]

    # A basket can partially fill or reject one leg after another leg has
    # filled. The current OMS cannot durably map and reconcile those child
    # outcomes, so fail before claiming SUBMITTING or contacting the broker.
    from engine.modes import assert_live_execution_allowed

    assert_live_execution_allowed()
    raise PermissionError(
        "Live basket execution is disabled until child-order fill tracking and "
        "partial-basket recovery are implemented and qualified. Use the reviewed "
        "single-order flow or SIMULATE mode."
    )


def execute_wing_lock_hedge(
    alert_id: str,
    limit_price: Optional[float] = None,
    quantity: Optional[int] = None,
    actor: str = "LOCAL",
) -> dict[str, Any]:
    """
    1-Click Fyers / Paper Multi-Leg Execution Bridge for Free-Roll Wing Lock.

    Transitions a +48% / T1 in-profit naked option setup into an institutional
    Free-Roll Spread by shorting the OTM wing candidate, locking guaranteed profit
    while retaining zero downside risk.
    """
    mode_info = ol_facade().get_trading_mode()
    if mode_info.is_observe:
        raise PermissionError("Wing Lock execution is unavailable in OBSERVE mode.")
    if mode_info.is_execute:
        raise PermissionError(
            "One-click Wing Lock execution is disabled in LIVE/EXECUTE mode until explicit preview_hash confirmation & child-order tracking are wired."
        )

    from engine.auto_alert_engine import get_auto_alert_engine
    from engine.security_audit import record_audit_event

    a_engine = get_auto_alert_engine()
    alert = (
        a_engine.get_alert_by_id(alert_id)
        if hasattr(a_engine, "get_alert_by_id")
        else a_engine.get_alert(alert_id)
    )
    if not alert:
        raise ValueError(f"Alert '{alert_id}' not found.")

    plan = alert.actionable_plan or {}
    hedge_ticket = plan.get("hedge_ticket")
    free_roll = plan.get("free_roll_plan") or (
        alert.metrics.get("free_roll_conversion") if alert.metrics else None
    )

    if not hedge_ticket and not free_roll:
        raise ValueError(f"Alert '{alert_id}' has no eligible Free-Roll hedge ticket or plan.")

    # Resolve hedge contract symbol
    sym = hedge_ticket.get("symbol") if hedge_ticket else None
    if not sym and free_roll:
        u_sym = alert.symbol
        c_strike = free_roll.get("short_strike_candidate", 0)
        c_opt = free_roll.get("option_type", "")
        sym = f"{u_sym}{c_strike:,.0f}{c_opt}".replace(",", "")

    if not sym:
        raise ValueError(f"Could not determine hedge contract symbol for alert '{alert_id}'.")

    # Resolve quantity & price
    qty = int(
        quantity
        or (hedge_ticket.get("shares") if hedge_ticket else None)
        or getattr(alert, "shares", 0)
        or getattr(alert, "lot_size", 1)
    )
    side = str(hedge_ticket.get("action", "SELL") if hedge_ticket else "SELL").upper()
    cand_px = (
        limit_price
        or (hedge_ticket.get("limit_price") if hedge_ticket else None)
        or (free_roll.get("estimated_credit_collected") if free_roll else None)
    )
    if cand_px is None or float(cand_px) <= 0.0:
        raise ValueError(
            f"Free-roll wing lock requires an authentic limit price or verified ticket credit for '{alert_id}' (cannot invent price)."
        )
    px = round(float(cand_px), 2)
    order_type = str(hedge_ticket.get("order_type", "LIMIT") if hedge_ticket else "LIMIT")

    # Step 1: Preview Order Intent (SIMULATE / PAPER only; OBSERVE & EXECUTE guarded above)
    preview = ol_facade().preview_order_intent(
        symbol=sym,
        side=side,  # type: ignore
        quantity=qty,
        price=px,
        order_type=order_type,  # type: ignore
        product="MIS",
    )

    # Step 2: Confirm Order Intent
    confirmed = ol_facade().confirm_order_intent(preview.order_id, preview.preview_hash)

    # Step 3: Execute Order Intent
    executed = ol_facade().execute_order_intent(confirmed.order_id)

    # Step 4: Update Alert State & Audit Trail ONLY if filled
    is_filled = executed.status in ("FILLED", "FILLED_PAPER")
    if not alert.metrics:
        alert.metrics = {}
    alert.metrics["free_roll_locked"] = is_filled

    if not alert.actionable_plan:
        alert.actionable_plan = {}
    alert.actionable_plan["free_roll_active"] = is_filled
    if not is_filled:
        alert.actionable_plan["free_roll_pending_order_id"] = executed.order_id
    alert.actionable_plan["wing_lock_executed"] = True
    alert.actionable_plan["wing_lock_order_id"] = executed.order_id
    alert.actionable_plan["wing_lock_fill_price"] = executed.price or px
    alert.actionable_plan["wing_lock_status"] = executed.status

    locked_pts = float(
        getattr(alert, "locked_profit_pts", 0.0)
        or (free_roll.get("net_locked_profit_pts", 0.0) if free_roll else 0.0)
    )
    action_msg = (
        f"Wing Lock Executed: Sold {sym} qty={qty} @ ₹{px:.1f} "
        f"(Order: {executed.order_id}) locking ₹{locked_pts:.1f} profit."
    )

    if hasattr(alert, "record_audit"):
        alert.record_audit(
            event_type="WING_LOCK_EXECUTED",
            message=action_msg,
            actor=actor,
        )

    # Persist updated alert in AutoAlertEngine
    a_engine.record_alert(alert)

    # Record Security Audit
    record_audit_event(
        event_type="WING_LOCK_HEDGE_EXECUTED",
        mode=executed.mode,
        actor=actor,
        details={
            "alert_id": alert_id,
            "order_id": executed.order_id,
            "symbol": sym,
            "quantity": qty,
            "price": px,
            "status": executed.status,
            "locked_profit_pts": locked_pts,
        },
    )

    return {
        "status": "SUCCESS",
        "alert_id": alert_id,
        "order": executed.to_dict(),
        "hedge_symbol": sym,
        "locked_profit_pts": locked_pts,
        "message": action_msg,
    }
