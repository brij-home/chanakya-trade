"""
engine/oms_core/ledger.py — Monotonic order updates, audit events, parent rollup, CRUD, and cancellation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from engine.oms_core._facade import ol_facade
from engine.oms_core.contracts import OrderIntent

logger = logging.getLogger("chanakya.order_lifecycle")


_UNSET = object()


def _update_order_status_monotonic(
    order_id: str,
    target_status: str,
    *,
    now_iso: str,
    broker_order_id: Any = _UNSET,
    rejection_reason: Any = _UNSET,
    filled_quantity: Any = _UNSET,
    average_fill_price: Any = _UNSET,
    release_reservation: bool = False,
) -> tuple[bool, Optional[dict[str, Any]]]:
    """
    Monotonically update `orders_ledger` under BEGIN IMMEDIATE + optimistic CAS.
    Returns (updated, latest_row_dict). Refuses regressions when OrderSocket or
    recovery sync already progressed the order to a higher or terminal state.
    """
    tgt_status = str(target_status or "").upper().strip()
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM orders_ledger WHERE order_id = ? LIMIT 1",
                (order_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return False, None

            cur_status = str(row["status"] or "").upper().strip()
            if cur_status != tgt_status and not ol_facade().is_valid_order_transition(
                cur_status, tgt_status
            ):
                conn.rollback()
                return False, dict(row)

            clauses = ["status = ?", "updated_at = ?"]
            params: list[Any] = [tgt_status, now_iso]

            if broker_order_id is not _UNSET and broker_order_id is not None:
                clauses.append("broker_order_id = COALESCE(broker_order_id, ?)")
                params.append(broker_order_id)

            if rejection_reason is not _UNSET:
                clauses.append("rejection_reason = ?")
                params.append(rejection_reason)

            if filled_quantity is not _UNSET and filled_quantity is not None:
                clauses.append("filled_quantity = MAX(filled_quantity, ?)")
                params.append(int(filled_quantity))

            if average_fill_price is not _UNSET and average_fill_price is not None:
                clauses.append("average_fill_price = COALESCE(?, average_fill_price)")
                params.append(float(average_fill_price))

            sql = f"UPDATE orders_ledger SET {', '.join(clauses)} WHERE order_id = ? AND status = ?"
            params.extend([order_id, row["status"]])
            cur = conn.execute(sql, tuple(params))
            if cur.rowcount != 1:
                conn.rollback()
                refreshed = conn.execute(
                    "SELECT * FROM orders_ledger WHERE order_id = ? LIMIT 1",
                    (order_id,),
                ).fetchone()
                return False, dict(refreshed) if refreshed is not None else None

            if release_reservation:
                conn.execute(
                    "UPDATE account_risk_reservations SET status = 'RELEASED', updated_at = ? WHERE order_id = ? AND status = 'ACTIVE'",
                    (now_iso, order_id),
                )
            refreshed = conn.execute(
                "SELECT * FROM orders_ledger WHERE order_id = ? LIMIT 1",
                (order_id,),
            ).fetchone()
            conn.commit()
            return True, dict(refreshed) if refreshed is not None else None
        except Exception:
            conn.rollback()
            raise


def _record_order_event(
    order_id: str,
    event_type: str,
    *,
    correlation_id: Optional[str] = None,
    broker_name: Optional[str] = None,
    broker_order_id: Optional[str] = None,
    payload: Optional[dict[str, Any]] = None,
) -> None:
    """Append a tamper-evident lifecycle event without affecting order flow."""
    try:
        ol_facade()._init_orders_db()
        occurred_at = datetime.now(timezone.utc).isoformat()
        body = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"), default=str)
        with ol_facade()._get_orders_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT event_hash FROM order_events WHERE order_id = ? ORDER BY occurred_at DESC, rowid DESC LIMIT 1",
                (order_id,),
            ).fetchone()
            previous_hash = previous[0] if previous else None
            canonical = "|".join(
                [
                    order_id,
                    event_type,
                    occurred_at,
                    correlation_id or "",
                    broker_order_id or "",
                    body,
                    previous_hash or "",
                ]
            )
            event_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            conn.execute(
                """
                INSERT INTO order_events (
                    event_id, order_id, event_type, occurred_at, correlation_id,
                    broker_name, broker_order_id, payload_json, previous_hash, event_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uuid.uuid4().hex,
                    order_id,
                    event_type,
                    occurred_at,
                    correlation_id,
                    broker_name,
                    broker_order_id,
                    body,
                    previous_hash,
                    event_hash,
                ),
            )
            conn.commit()
    except Exception as e_suppressed:
        # Audit persistence must not turn an already-completed broker call into a retry.
        logger.debug(f"[engine.order_lifecycle] Non-fatal exception suppressed: {e_suppressed}")


def get_order_intent(order_id: str) -> Optional[OrderIntent]:
    """Retrieve an order intent by its order_id from the ledger."""
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE order_id = ? OR broker_order_id = ? LIMIT 1",
            (order_id, order_id),
        ).fetchone()
        if not row:
            return None
        return ol_facade()._row_to_intent(dict(row))


def get_child_orders(parent_order_id: str) -> list[OrderIntent]:
    """Retrieve all child tranche order intents for a given parent_order_id, sorted by slice_index."""
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM orders_ledger WHERE parent_order_id = ? ORDER BY slice_index ASC",
            (parent_order_id,),
        ).fetchall()
        return [ol_facade()._row_to_intent(dict(r)) for r in rows]


def _reconcile_parent_order_in_conn(
    conn: sqlite3.Connection, parent_order_id: str, now_iso: str
) -> None:
    """Rolls up child order statuses and fills to the parent order in a single transaction."""
    children = conn.execute(
        "SELECT * FROM orders_ledger WHERE parent_order_id = ? ORDER BY slice_index ASC",
        (parent_order_id,),
    ).fetchall()
    if not children:
        return

    statuses = [c["status"] for c in children]
    if any(s == "PARTIAL_UNWIND_REQUIRED" for s in statuses):
        new_parent_status = "PARTIAL_UNWIND_REQUIRED"
    elif any(s in ("SUBMITTING", "UNKNOWN_FREEZE") for s in statuses):
        new_parent_status = "UNKNOWN_FREEZE"
    elif any(s in ("OPEN", "PARTIALLY_FILLED") for s in statuses):
        new_parent_status = "OPEN"
    elif all(s in ("FILLED", "FILLED_PAPER") for s in statuses):
        new_parent_status = "FILLED" if "FILLED" in statuses else "FILLED_PAPER"
    elif all(s == "REJECTED" for s in statuses):
        new_parent_status = "REJECTED"
    elif any(s in ("FILLED", "FILLED_PAPER") for s in statuses):
        new_parent_status = "PARTIALLY_FILLED"
    else:
        new_parent_status = "OPEN"

    total_qty = sum(int(c["filled_quantity"] or 0) for c in children)
    total_cost = sum(
        int(c["filled_quantity"] or 0) * float(c["average_fill_price"] or c["price"] or 0.0)
        for c in children
        if (c["filled_quantity"] or 0) > 0
    )
    avg_px = (total_cost / total_qty) if total_qty > 0 else None

    child_broker_ids = [c["broker_order_id"] for c in children if c["broker_order_id"]]
    prefix = (
        "PAPER-EXEC-SLICED-"
        if any(str(b).startswith("PAPER-") for b in child_broker_ids)
        else "SLICED:"
    )
    broker_order_id_str = (
        f"{prefix}{','.join(str(b) for b in child_broker_ids)}" if child_broker_ids else None
    )

    conn.execute(
        """
        UPDATE orders_ledger
        SET status = ?, filled_quantity = ?, average_fill_price = ?,
            broker_order_id = COALESCE(?, broker_order_id),
            last_sync_at = ?, updated_at = ?
        WHERE order_id = ?
        """,
        (
            new_parent_status,
            total_qty,
            avg_px,
            broker_order_id_str,
            now_iso,
            now_iso,
            parent_order_id,
        ),
    )


def cancel_order_intent(order_id: str) -> dict[str, Any]:
    """Request cancellation only for an order owned by the persisted OMS.

    Broker acknowledgement means the request was accepted, not that the order
    is canceled. The durable state stays CANCEL_PENDING until a subsequent
    broker snapshot confirms cancellation.
    """
    from brokers.session import get_execution_broker
    from engine.modes import assert_live_execution_allowed

    mode = ol_facade().get_trading_mode().mode.name
    if mode == "OBSERVE":
        raise PermissionError("Order cancellation is unavailable in OBSERVE mode.")
    if mode == "EXECUTE":
        assert_live_execution_allowed()
        raise PermissionError(
            "Live OMS cancellation is disabled until orders are bound to a verified broker account. "
            "Use the broker's order screen, then reconcile before retrying."
        )

    ol_facade()._init_orders_db()
    now = datetime.now(timezone.utc).isoformat()
    with ol_facade()._get_orders_pool().transaction() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM orders_ledger WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            raise ValueError("Only orders persisted by the central OMS can be canceled here.")
        order = dict(row)
        if order["mode"] != mode:
            raise PermissionError("Cross-mode cancellation is prohibited.")
        if order["status"] not in ("OPEN", "PARTIALLY_FILLED", "CANCEL_PENDING"):
            raise ValueError(f"Order cannot be canceled from state {order['status']}.")
        if order["status"] == "CANCEL_PENDING":
            raise ValueError(
                "Cancellation is already pending; reconcile the broker order before retrying."
            )
        broker_order_id = order.get("broker_order_id")
        if not broker_order_id:
            raise ValueError("Order has no broker order ID; reconcile its submission state first.")
        cursor = conn.execute(
            "UPDATE orders_ledger SET status='CANCEL_PENDING', updated_at=? "
            "WHERE order_id=? AND status IN ('OPEN','PARTIALLY_FILLED')",
            (now, order["order_id"]),
        )
        if cursor.rowcount != 1:
            raise ValueError(
                "Concurrent order-state change; reload and reconcile before canceling."
            )

    if mode == "SIMULATE":
        from engine.paper import PaperBroker

        broker = PaperBroker()
        provider = "paper"
    else:
        assert_live_execution_allowed()
        broker = get_execution_broker()
        provider = broker.__class__.__name__.lower()

    acknowledged = False
    try:
        acknowledged = bool(broker.cancel_order(str(broker_order_id)))
    except Exception as exc:
        logger.error(
            "[order_lifecycle] Cancellation outcome ambiguous for OMS order %s / broker order %s: %s",
            order["order_id"],
            broker_order_id,
            exc,
            exc_info=True,
        )

    confirmed_cancel = False
    try:
        clean_b_id = str(broker_order_id).replace("PAPER-OPEN-", "").replace("PAPER-EXEC-", "")
        for broker_order in broker.get_orders():
            b_oid = str(getattr(broker_order, "order_id", ""))
            if b_oid in (str(broker_order_id), clean_b_id):
                confirmed_cancel = str(getattr(broker_order, "status", "")).upper() in (
                    "CANCELLED",
                    "CANCELED",
                )
                break
    except Exception as exc:
        logger.warning(
            "[order_lifecycle] Could not confirm cancellation for %s: %s",
            order["order_id"],
            exc,
            exc_info=True,
        )

    final_status = "CANCELLED" if confirmed_cancel else "CANCEL_PENDING"
    now_cancel_iso = datetime.now(timezone.utc).isoformat()
    with ol_facade()._get_orders_pool().transaction() as conn:
        cur_c = conn.execute(
            "UPDATE orders_ledger SET status=?, updated_at=? WHERE order_id=? AND status='CANCEL_PENDING'",
            (final_status, now_cancel_iso, order["order_id"]),
        )
        if confirmed_cancel and cur_c.rowcount == 1:
            conn.execute(
                "UPDATE account_risk_reservations SET status = 'RELEASED', updated_at = ? WHERE order_id = ? AND status = 'ACTIVE'",
                (now_cancel_iso, order["order_id"]),
            )
    ol_facade()._record_order_event(
        order["order_id"],
        "CANCEL_CONFIRMED" if confirmed_cancel else "CANCEL_REQUESTED",
        broker_name=provider,
        broker_order_id=str(broker_order_id),
        payload={"acknowledged": acknowledged, "status": final_status},
    )
    return {
        "order_id": order["order_id"],
        "broker_order_id": str(broker_order_id),
        "mode": mode,
        "status": final_status,
        "cancel_acknowledged": acknowledged,
        "cancel_confirmed": confirmed_cancel,
    }
