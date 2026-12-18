"""
engine/oms_core/exec_live.py — Live single/sliced broker dispatch and UNKNOWN_FREEZE handler.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from brokers.base import OrderRequest
from engine.oms_core._facade import ol_facade
from engine.oms_core.ledger import _UNSET
from market.compliance import canonical_broker_order_tag

logger = logging.getLogger("chanakya.order_lifecycle")


def _dispatch_live_single_order(
    order_id: str,
    d: dict[str, Any],
    mode_info: Any,
    now_iso: str,
    pretrade_correlation_id: str,
    live_broker: Any,
    execution_provider: str,
    slices: list[int],
    trigger_px: Optional[float],
    _live_exchange: str,
    _ltp: Optional[float],
    _q: Any,
    sl_val: float,
    tgt_val: float,
) -> Any:
    """Dispatch a single live order through execution_broker and apply fail-closed fill/GTT handling."""
    _ref_ltp = float(_ltp or d.get("price") or 0.0)
    if (
        str(d["order_type"]).upper() == "MARKET"
        and ol_facade()._smart_router_chase_enabled()
        and _ref_ltp > 0
    ):
        _has_status_poll = callable(getattr(live_broker, "get_order_status", None))
        _multi_chase = bool(
            _has_status_poll
            and (
                live_broker.__class__.__name__ == "FyersAPI"
                or getattr(live_broker, "_enable_multi_step_chase", False)
            )
        )
        broker_res, sor_meta = ol_facade()._execute_via_marketable_limit_chase(
            broker_obj=live_broker,
            symbol=d["symbol"],
            exchange=_live_exchange,
            side=d["side"],
            product=d["product"],
            quantity=int(d["quantity"]),
            ltp=_ref_ltp,
            bid_price=float(getattr(_q, "bid", 0.0) or 0.0) if "_q" in locals() and _q else 0.0,
            ask_price=float(getattr(_q, "ask", 0.0) or 0.0) if "_q" in locals() and _q else 0.0,
            trigger_price=trigger_px,
            tag=canonical_broker_order_tag(order_id),
            enable_multi_step=_multi_chase,
        )
        d["routing_mode"] = sor_meta["routing_mode"]
        d["mpp_cap_price"] = sor_meta["mpp_cap_price"]
    else:
        broker_req = OrderRequest(
            symbol=d["symbol"],
            exchange=_live_exchange,
            transaction_type=d["side"],
            order_type=d["order_type"],
            product=d["product"],
            quantity=d["quantity"],
            price=d["price"],
            trigger_price=trigger_px,
            tag=canonical_broker_order_tag(order_id),
        )

        broker_res = live_broker.place_order(broker_req)

    from brokers.order_types import normalize_order_status

    norm_status = normalize_order_status(broker_res.status)
    if norm_status in ("COMPLETE", "OPEN", "SUBMITTED"):
        target_status = "OPEN" if norm_status in ("OPEN", "SUBMITTED") else "FILLED"
        updated, latest_row = ol_facade()._update_order_status_monotonic(
            order_id,
            target_status,
            now_iso=now_iso,
            broker_order_id=broker_res.order_id,
            release_reservation=(
                target_status in ("FILLED", "FILLED_PAPER", "REJECTED", "CANCELLED", "EXPIRED")
            ),
        )
        if updated or latest_row is None:
            d["status"] = target_status
            d["broker_order_id"] = (latest_row or {}).get("broker_order_id") or broker_res.order_id
        else:
            d["status"] = latest_row.get("status", target_status)
            d["broker_order_id"] = latest_row.get("broker_order_id") or broker_res.order_id
            if latest_row.get("filled_quantity") is not None:
                d["filled_quantity"] = latest_row["filled_quantity"]
            if latest_row.get("average_fill_price") is not None:
                d["average_fill_price"] = latest_row["average_fill_price"]

        # Ingest authentic fills on OPEN, SUBMITTED, FILLED, or PARTIALLY_FILLED
        if d["status"] in ("FILLED", "PARTIALLY_FILLED", "OPEN", "SUBMITTED"):
            try:
                recorded = ol_facade().ingest_broker_executions(
                    order_id=order_id,
                    broker_order_id=str(d["broker_order_id"]),
                    live_broker=live_broker,
                    broker_res=broker_res,
                    order_details=d,
                )
                if not recorded:
                    d["ledger_status"] = (
                        "RECORDED" if d["status"] in ("OPEN", "SUBMITTED") else "PENDING_FACTS"
                    )
                else:
                    d["ledger_status"] = "RECORDED"
            except Exception as e_fill_record:
                logger.error(
                    f"[order_lifecycle] Execution fill ingestion failed for {order_id}: {e_fill_record}"
                )
                d["ledger_status"] = "INGESTION_FAILED"
                d["ledger_error"] = str(e_fill_record)
                with ol_facade()._get_orders_db() as conn:
                    conn.execute(
                        "UPDATE orders_ledger SET ledger_status = ?, ledger_error = ?, updated_at = ? WHERE order_id = ?",
                        ("INGESTION_FAILED", str(e_fill_record), now_iso, order_id),
                    )
                    conn.commit()
                ol_facade()._record_order_event(
                    order_id,
                    "LEDGER_INGESTION_FAILED",
                    correlation_id=pretrade_correlation_id,
                    broker_name=execution_provider,
                    broker_order_id=d["broker_order_id"],
                    payload={"error": str(e_fill_record)},
                )

        if d["status"] == "OPEN":
            try:
                from market.fyers_tbt_manager import FyersTbtManager

                FyersTbtManager().register_in_flight(d["symbol"])
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.order_lifecycle] Non-fatal exception suppressed: {e_suppressed}"
                )

        ol_facade()._record_order_event(
            order_id,
            "BROKER_RESPONSE",
            correlation_id=pretrade_correlation_id,
            broker_name=execution_provider,
            broker_order_id=d["broker_order_id"],
            payload={
                "status": d["status"],
                "filled_quantity": getattr(broker_res, "filled_quantity", 0),
            },
        )

        # Server-side native GTT OCO bracket auto-arming on live fill
        if d["status"] == "FILLED" and d.get("auto_gtt_oco") and d.get("stop_loss"):
            from brokers.base import GTTLeg, GTTRequest

            exit_side = "SELL" if d["side"] == "BUY" else "BUY"
            sl_val = float(d["stop_loss"])
            sl_limit = round(sl_val * 0.995, 2) if exit_side == "SELL" else round(sl_val * 1.005, 2)
            leg1 = GTTLeg(price=sl_limit, trigger_price=sl_val, quantity=d["quantity"])
            leg2 = None
            trigger_type = "SINGLE"
            if d.get("target"):
                tgt_val = float(d["target"])
                leg2 = GTTLeg(price=tgt_val, trigger_price=tgt_val, quantity=d["quantity"])
                trigger_type = "OCO"
            gtt_req = GTTRequest(
                symbol=d["symbol"],
                exchange=_live_exchange,
                transaction_type=exit_side,
                trigger_type=trigger_type,
                product=d["product"],
                leg1=leg1,
                leg2=leg2,
            )
            gtt_armed = False
            gtt_error = ""
            if hasattr(live_broker, "place_gtt"):
                try:
                    gtt_res = live_broker.place_gtt(gtt_req)
                    if getattr(gtt_res, "status", None) == "ACTIVE" and getattr(
                        gtt_res, "gtt_id", None
                    ):
                        d["gtt_order_id"] = gtt_res.gtt_id
                        d["protection_status"] = "ACTIVE"
                        with ol_facade()._get_orders_db() as conn_gtt:
                            conn_gtt.execute(
                                "UPDATE orders_ledger SET gtt_order_id = ?, protection_status = 'ACTIVE', protected_quantity = ? WHERE order_id = ?",
                                (
                                    d["gtt_order_id"],
                                    int(d.get("filled_quantity") or d["quantity"]),
                                    order_id,
                                ),
                            )
                            conn_gtt.commit()
                        ol_facade()._record_order_event(
                            order_id,
                            "GTT_ARMED",
                            correlation_id=pretrade_correlation_id,
                            broker_name=execution_provider,
                            broker_order_id=gtt_res.gtt_id,
                            payload={
                                "gtt_id": gtt_res.gtt_id,
                                "trigger_type": trigger_type,
                                "stop_loss": sl_val,
                                "target": d.get("target"),
                            },
                        )
                        gtt_armed = True
                    else:
                        gtt_error = f"GTT status={getattr(gtt_res, 'status', None)!r}"
                except Exception as e_gtt:
                    gtt_error = f"{type(e_gtt).__name__}: {e_gtt}"
                    logger.warning(f"[order_lifecycle] Live GTT auto-arming failed: {e_gtt}")
            else:
                gtt_error = "Live broker lacks place_gtt capability"

            if not gtt_armed:
                logger.warning(
                    "[order_lifecycle] Triggering P0-2 protection escalation for %s (%s)",
                    order_id,
                    gtt_error,
                )
                esc_res = ol_facade().escalate_unprotected_live_fill(
                    order_id=order_id,
                    symbol=d["symbol"],
                    exchange=_live_exchange,
                    exit_side=exit_side,
                    quantity=int(d.get("filled_quantity") or d["quantity"]),
                    product=d["product"],
                    stop_loss=sl_val,
                    target=d.get("target"),
                    live_broker=live_broker,
                    pretrade_correlation_id=pretrade_correlation_id,
                    execution_provider=execution_provider,
                    ref_ltp=_ref_ltp,
                )
                d["protection_status"] = esc_res.get("status")
                if esc_res.get("gtt_order_id"):
                    d["gtt_order_id"] = esc_res["gtt_order_id"]

    elif (
        broker_res.status == "REJECTED" and int(getattr(broker_res, "filled_quantity", 0) or 0) <= 0
    ):
        rej_reason = broker_res.message or "Rejected by live broker"
        updated, latest_row = ol_facade()._update_order_status_monotonic(
            order_id,
            "REJECTED",
            now_iso=now_iso,
            rejection_reason=rej_reason,
            release_reservation=True,
        )
        if not updated and latest_row is not None and latest_row.get("status") != "REJECTED":
            d.update(latest_row)
            logger.info(
                f"[order_lifecycle] Ignored regressive REJECTED REST ack for {order_id}; "
                f"authoritative status is already {d['status']}."
            )
        else:
            d["status"] = "REJECTED"
            d["rejection_reason"] = rej_reason

        try:
            from market.fyers_tbt_manager import FyersTbtManager

            FyersTbtManager().unregister_in_flight(d["symbol"])
        except Exception as e_suppressed:
            logger.debug(f"[engine.order_lifecycle] Non-fatal exception suppressed: {e_suppressed}")

        ol_facade()._record_order_event(
            order_id,
            "BROKER_REJECTED",
            correlation_id=pretrade_correlation_id,
            broker_name=execution_provider,
            payload={"reason": d["rejection_reason"]},
        )

    else:
        # Ambiguous state -> freeze, but preserve authentic broker order ID if present
        ambig_broker_id = str(getattr(broker_res, "order_id", None) or "") or None
        ambig_reason = (
            f"Ambiguous broker response status: {broker_res.status}. "
            "Order frozen for manual reconciliation."
        )
        updated, latest_row = ol_facade()._update_order_status_monotonic(
            order_id,
            "UNKNOWN_FREEZE",
            now_iso=now_iso,
            broker_order_id=ambig_broker_id if ambig_broker_id else _UNSET,
            rejection_reason=ambig_reason,
        )
        if not updated and latest_row is not None and latest_row.get("status") != "UNKNOWN_FREEZE":
            d.update(latest_row)
            logger.info(
                f"[order_lifecycle] Skipped ambiguous UNKNOWN_FREEZE overwrite for {order_id}; "
                f"OrderSocket already updated status to {d['status']}."
            )
            return ol_facade()._row_to_intent(d)
        d["status"] = "UNKNOWN_FREEZE"
        d["broker_order_id"] = (latest_row or {}).get("broker_order_id") or ambig_broker_id
        d["rejection_reason"] = ambig_reason

        ol_facade().record_audit_event(
            event_type="ORDER_UNKNOWN_FREEZE",
            mode=mode_info.mode.name,
            details={
                "order_id": order_id,
                "correlation_id": pretrade_correlation_id,
                "broker_response_status": broker_res.status,
            },
        )
        ol_facade()._record_order_event(
            order_id,
            "UNKNOWN_FREEZE",
            correlation_id=pretrade_correlation_id,
            broker_name=execution_provider,
            payload={"reason": d["rejection_reason"]},
        )
    return ol_facade()._row_to_intent(d)


def _dispatch_live_sliced_order(
    order_id: str,
    d: dict[str, Any],
    mode_info: Any,
    now_iso: str,
    pretrade_correlation_id: str,
    live_broker: Any,
    execution_provider: str,
    slices: list[int],
    trigger_px: Optional[float],
    _live_exchange: str,
    _account: Optional[str],
    charges_dict: dict[str, Any],
) -> Any:
    """Dispatch freeze-limit sliced child tranches with durable per-tranche tracking."""
    tranche_order_ids = []
    all_complete = True
    any_rejected = False
    rej_msg = ""
    total_filled_qty = 0
    total_cost = 0.0

    # Pre-persist all child tranches in orders_ledger before dispatching to broker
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
                    _live_exchange,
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
                    str(_account)
                    if isinstance(_account, str)
                    else str(d.get("account_id") or "LIVE_ACCOUNT"),
                ),
            )
        conn.commit()

    from brokers.order_types import normalize_order_status
    from engine.oms_core.reservations import release_order_reservation_in_conn

    def _cancel_remaining_and_open_children(failed_idx: int, reason_msg: str) -> None:
        """Cancel unsubmitted CONFIRMED tranches and best-effort cancel OPEN prior tranches."""
        remaining_ids = [f"{order_id}-C{j + 1}" for j in range(failed_idx + 1, len(slices))]
        if remaining_ids:
            with ol_facade()._get_orders_pool().transaction() as conn_rem:
                for rem_oid in remaining_ids:
                    conn_rem.execute(
                        """
                        UPDATE orders_ledger
                        SET status = 'CANCELLED', rejection_reason = ?, updated_at = ?
                        WHERE order_id = ? AND status = 'CONFIRMED'
                        """,
                        (reason_msg, now_iso, rem_oid),
                    )
                    release_order_reservation_in_conn(conn_rem, rem_oid, now_iso)
        for open_c_oid, open_b_oid in submitted_open_children:
            if hasattr(live_broker, "cancel_order"):
                try:
                    live_broker.cancel_order(open_b_oid)
                except Exception as exc_c:
                    logger.warning(
                        "[order_lifecycle] Failed cancelling open child tranche %s (%s): %s",
                        open_c_oid,
                        open_b_oid,
                        exc_c,
                    )
            ol_facade()._update_order_status_monotonic(
                open_c_oid,
                "CANCEL_PENDING",
                now_iso=now_iso,
                rejection_reason=reason_msg,
            )

    submitted_open_children: list[tuple[str, str]] = []
    for idx, s_qty in enumerate(slices):
        c_order_id = f"{order_id}-C{idx + 1}"
        with ol_facade()._get_orders_db() as conn:
            conn.execute(
                "UPDATE orders_ledger SET status = 'SUBMITTING', updated_at = ? WHERE order_id = ?",
                (now_iso, c_order_id),
            )
            conn.commit()

        from market.compliance import canonical_broker_order_tag

        broker_req = OrderRequest(
            symbol=d["symbol"],
            exchange=_live_exchange,
            transaction_type=d["side"],
            order_type=d["order_type"],
            product=d["product"],
            quantity=s_qty,
            price=d["price"],
            trigger_price=trigger_px,
            tag=canonical_broker_order_tag(c_order_id),
        )
        try:
            b_res = live_broker.place_order(broker_req)
            norm_status = normalize_order_status(b_res.status)
            if norm_status in ("COMPLETE", "OPEN", "SUBMITTED"):
                c_status = "OPEN" if norm_status in ("OPEN", "SUBMITTED") else "FILLED"
                c_broker_id = str(b_res.order_id)
                c_filled = int(
                    getattr(
                        b_res,
                        "filled_quantity",
                        s_qty if norm_status == "COMPLETE" else 0,
                    )
                    or 0
                )
                c_avg_px = float(getattr(b_res, "average_price", d["price"]) or d["price"])
                tranche_order_ids.append(c_broker_id)
                total_filled_qty += c_filled
                total_cost += c_filled * c_avg_px
                if norm_status != "COMPLETE":
                    all_complete = False
                    submitted_open_children.append((c_order_id, c_broker_id))

                ol_facade()._update_order_status_monotonic(
                    c_order_id,
                    c_status,
                    now_iso=now_iso,
                    broker_order_id=c_broker_id,
                    filled_quantity=c_filled,
                    average_fill_price=c_avg_px if c_avg_px > 0 else None,
                )

                ol_facade()._record_order_event(
                    c_order_id,
                    "CHILD_ORDER_SUBMITTED",
                    correlation_id=pretrade_correlation_id,
                    broker_name=execution_provider,
                    broker_order_id=c_broker_id,
                    payload={"status": c_status, "filled_quantity": c_filled},
                )
            elif norm_status == "REJECTED":
                any_rejected = True
                rej_msg = b_res.message or "Tranche rejected by live broker"
                ol_facade()._update_order_status_monotonic(
                    c_order_id,
                    "REJECTED",
                    now_iso=now_iso,
                    rejection_reason=rej_msg,
                    release_reservation=True,
                )
                ol_facade()._record_order_event(
                    c_order_id,
                    "CHILD_ORDER_REJECTED",
                    correlation_id=pretrade_correlation_id,
                    broker_name=execution_provider,
                    payload={"reason": rej_msg},
                )
                _cancel_remaining_and_open_children(
                    idx, f"Sibling tranche {idx + 1} rejected: {rej_msg}"
                )
                break
            else:
                tranche_order_ids.append(str(b_res.order_id))
                all_complete = False
        except Exception as tranche_exc:
            c_reason = (
                f"Live child order broker call raised {type(tranche_exc).__name__}: {tranche_exc}. "
                "Child slice status ambiguous; frozen for manual reconciliation."
            )
            ol_facade()._update_order_status_monotonic(
                c_order_id,
                "UNKNOWN_FREEZE",
                now_iso=now_iso,
                broker_order_id=None,
                rejection_reason=c_reason,
            )
            ol_facade()._record_order_event(
                c_order_id,
                "UNKNOWN_FREEZE",
                correlation_id=pretrade_correlation_id,
                payload={"reason": c_reason},
            )
            _cancel_remaining_and_open_children(
                idx, f"Sibling tranche {idx + 1} froze: {type(tranche_exc).__name__}"
            )

            d["status"] = "UNKNOWN_FREEZE"
            d["broker_order_id"] = (
                f"SLICED:{','.join(str(tid) for tid in tranche_order_ids)}"
                if tranche_order_ids
                else None
            )
            d["rejection_reason"] = (
                f"Tranche {idx + 1} raised {type(tranche_exc).__name__}: {tranche_exc}. "
                "Order status ambiguous; frozen for manual reconciliation."
            )
            d["filled_quantity"] = total_filled_qty
            d["average_fill_price"] = (
                (total_cost / total_filled_qty) if total_filled_qty > 0 else None
            )
            ol_facade()._update_order_status_monotonic(
                order_id,
                d["status"],
                now_iso=now_iso,
                broker_order_id=d["broker_order_id"],
                rejection_reason=d["rejection_reason"],
                filled_quantity=d["filled_quantity"],
                average_fill_price=d["average_fill_price"],
            )
            ol_facade().record_audit_event(
                event_type="ORDER_UNKNOWN_FREEZE",
                mode=mode_info.mode.name,
                details={
                    "order_id": order_id,
                    "correlation_id": pretrade_correlation_id,
                    "exception": str(tranche_exc),
                },
            )
            return ol_facade()._row_to_intent(d)

    d["filled_quantity"] = total_filled_qty
    d["average_fill_price"] = (total_cost / total_filled_qty) if total_filled_qty > 0 else None

    if any_rejected and not tranche_order_ids:
        d["status"] = "REJECTED"
        d["rejection_reason"] = rej_msg
    elif any_rejected:
        d["status"] = "PARTIAL_UNWIND_REQUIRED"
        d["rejection_reason"] = (
            f"Partial unwind required: {len(tranche_order_ids)} tranches submitted before rejection: {rej_msg}"
        )
        d["broker_order_id"] = f"SLICED:{','.join(str(tid) for tid in tranche_order_ids)}"
    else:
        d["status"] = "FILLED" if all_complete else "OPEN"
        d["broker_order_id"] = f"SLICED:{','.join(str(tid) for tid in tranche_order_ids)}"

    ol_facade()._update_order_status_monotonic(
        order_id,
        d["status"],
        now_iso=now_iso,
        broker_order_id=d["broker_order_id"],
        rejection_reason=d.get("rejection_reason"),
        filled_quantity=d["filled_quantity"],
        average_fill_price=d["average_fill_price"],
        release_reservation=(
            d["status"] in ("FILLED", "FILLED_PAPER", "REJECTED", "CANCELLED", "EXPIRED")
        ),
    )
    if d["status"] == "PARTIAL_UNWIND_REQUIRED":
        with ol_facade()._get_orders_pool().transaction() as conn_pu:
            conn_pu.execute(
                "UPDATE orders_ledger SET protection_status = 'PARTIAL_UNWIND_REQUIRED', updated_at = ? WHERE order_id = ?",
                (now_iso, order_id),
            )
        ol_facade().record_audit_event(
            event_type="ORDER_PARTIAL_UNWIND_REQUIRED",
            mode=mode_info.mode.name,
            details={
                "order_id": order_id,
                "correlation_id": pretrade_correlation_id,
                "filled_quantity": total_filled_qty,
                "rejection_reason": d.get("rejection_reason"),
            },
        )

    ol_facade()._record_order_event(
        order_id,
        "BROKER_RESPONSE_SLICED",
        correlation_id=pretrade_correlation_id,
        broker_name=execution_provider,
        broker_order_id=d["broker_order_id"],
        payload={
            "status": d["status"],
            "tranche_count": len(slices),
            "filled_quantity": total_filled_qty,
        },
    )
    return ol_facade()._row_to_intent(d)


def _handle_live_broker_exception(
    live_exc: Exception,
    order_id: str,
    d: dict[str, Any],
    mode_info: Any,
    now_iso: str,
    pretrade_correlation_id: str,
) -> Any:
    """Fail closed to UNKNOWN_FREEZE on ambiguous or timed-out live broker call."""
    freeze_reason = (
        f"Live broker call raised {type(live_exc).__name__}: {live_exc}. "
        "Order status ambiguous; frozen for manual reconciliation."
    )
    updated, latest_row = ol_facade()._update_order_status_monotonic(
        order_id,
        "UNKNOWN_FREEZE",
        now_iso=now_iso,
        broker_order_id=None,
        rejection_reason=freeze_reason,
    )
    if not updated and latest_row is not None and latest_row.get("status") != "UNKNOWN_FREEZE":
        d.update(latest_row)
        logger.info(
            f"[order_lifecycle] Live REST raised {type(live_exc).__name__} for {order_id}, "
            f"but ledger already holds authoritative state {d['status']}."
        )
        return ol_facade()._row_to_intent(d)

    d["status"] = "UNKNOWN_FREEZE"
    d["broker_order_id"] = None
    d["rejection_reason"] = freeze_reason

    ol_facade().record_audit_event(
        event_type="ORDER_UNKNOWN_FREEZE",
        mode=mode_info.mode.name,
        details={
            "order_id": order_id,
            "correlation_id": pretrade_correlation_id,
            "exception": str(live_exc),
        },
    )
    ol_facade()._record_order_event(
        order_id,
        "UNKNOWN_FREEZE",
        correlation_id=pretrade_correlation_id,
        payload={"reason": d["rejection_reason"]},
    )
    raise RuntimeError(
        f"Live order {order_id} frozen in UNKNOWN_FREEZE state due to broker exception: {live_exc}"
    ) from live_exc


def _execute_live_order(
    order_id: str,
    d: dict[str, Any],
    mode_info: Any,
    now_iso: str,
    pretrade_correlation_id: str,
    _live_exchange: str,
    _account: Optional[str],
    _ltp: Optional[float],
    _q: Any,
    execution_lot: int,
    sl_val: float,
    tgt_val: float,
) -> Any:
    """Submit live order to broker after CONFIRMED -> SUBMITTING lock transition."""
    try:
        from brokers.session import get_execution_broker, get_execution_broker_key

        live_broker = get_execution_broker()
        if live_broker is None:
            raise RuntimeError("No authenticated broker session available for live execution.")

        from engine.smart_order_router import slice_quantity_by_freeze_limit

        slices = slice_quantity_by_freeze_limit(
            d["symbol"] if ":" in str(d["symbol"]) else f"{d['exchange']}:{d['symbol']}",
            d["quantity"],
            execution_lot,
            segment=d.get("segment"),
        )
        if not slices:
            slices = [d["quantity"]]

        execution_provider = get_execution_broker_key() or live_broker.__class__.__name__.lower()

        charges_dict = (
            json.loads(d.get("charges_json") or "{}")
            if isinstance(d.get("charges_json"), str)
            else (d.get("charges") or {})
        )
        trigger_px = charges_dict.get("trigger_price")

        if len(slices) <= 1:
            return _dispatch_live_single_order(
                order_id,
                d,
                mode_info,
                now_iso,
                pretrade_correlation_id,
                live_broker,
                execution_provider,
                slices,
                trigger_px,
                _live_exchange,
                _ltp,
                _q,
                sl_val,
                tgt_val,
            )
        return _dispatch_live_sliced_order(
            order_id,
            d,
            mode_info,
            now_iso,
            pretrade_correlation_id,
            live_broker,
            execution_provider,
            slices,
            trigger_px,
            _live_exchange,
            _account,
            charges_dict,
        )
    except Exception as live_exc:
        return _handle_live_broker_exception(
            live_exc,
            order_id,
            d,
            mode_info,
            now_iso,
            pretrade_correlation_id,
        )
