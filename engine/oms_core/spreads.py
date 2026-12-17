"""
engine/oms_core/spreads.py — Multi-leg spread parent envelope persistence and recovery reconciliation.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from engine.oms_core._facade import ol_facade

logger = logging.getLogger("chanakya.order_lifecycle")


def create_spread_order_record(
    spread_id: str,
    strategy_name: str,
    underlying: str,
    product: str,
    legs_snapshot: list[dict[str, Any]],
    *,
    mode: Optional[str] = None,
    account_id: Optional[str] = None,
) -> dict[str, Any]:
    """Durably persist a multi-leg spread parent envelope before dispatching child legs."""
    ol_facade()._init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    eff_mode = mode or ol_facade().get_trading_mode().mode.name
    eff_account = account_id or (
        "SIMULATED_PAPER_ACCOUNT" if eff_mode in ("OBSERVE", "SIMULATE") else None
    )
    payload_json = json.dumps(legs_snapshot or [])
    with ol_facade()._get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO multi_leg_spreads (
                spread_id, strategy_name, underlying, product, mode, account_id,
                status, net_fill_price, unwind_performed, legs_json, rejection_reason,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', 0.0, 0, ?, NULL, ?, ?)
            ON CONFLICT(spread_id) DO UPDATE SET updated_at = excluded.updated_at
            """,
            (
                spread_id,
                strategy_name,
                underlying,
                product,
                eff_mode,
                eff_account,
                payload_json,
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
    return {
        "spread_id": spread_id,
        "strategy_name": strategy_name,
        "underlying": underlying,
        "product": product,
        "mode": eff_mode,
        "account_id": eff_account,
        "status": "PENDING",
        "legs": legs_snapshot or [],
        "created_at": now_iso,
        "updated_at": now_iso,
    }


def link_child_order_to_spread(
    order_id: str,
    spread_id: str,
    leg_index: int,
    total_legs: int,
) -> bool:
    """Attach a persisted child order intent in orders_ledger to its parent spread_id."""
    if not order_id or not spread_id:
        return False
    ol_facade()._init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with ol_facade()._get_orders_db() as conn:
        cur = conn.execute(
            """
            UPDATE orders_ledger
            SET parent_order_id = ?, slice_index = ?, total_slices = ?, updated_at = ?
            WHERE order_id = ?
            """,
            (spread_id, int(leg_index) + 1, int(total_legs), now_iso, order_id),
        )
        conn.commit()
        return cur.rowcount > 0


def update_spread_order_status(
    spread_id: str,
    status: str,
    *,
    net_fill_price: Optional[float] = None,
    unwind_performed: Optional[bool] = None,
    legs_snapshot: Optional[list[dict[str, Any]]] = None,
    rejection_reason: Optional[str] = None,
) -> None:
    """Update persisted multi-leg spread status and optional leg snapshot transactionally."""
    ol_facade()._init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with ol_facade()._get_orders_db() as conn:
        conn.execute(
            """
            UPDATE multi_leg_spreads
            SET status = ?,
                net_fill_price = COALESCE(?, net_fill_price),
                unwind_performed = COALESCE(?, unwind_performed),
                legs_json = COALESCE(?, legs_json),
                rejection_reason = COALESCE(?, rejection_reason),
                updated_at = ?
            WHERE spread_id = ?
            """,
            (
                status,
                float(net_fill_price) if net_fill_price is not None else None,
                (1 if unwind_performed else 0) if unwind_performed is not None else None,
                json.dumps(legs_snapshot) if legs_snapshot is not None else None,
                rejection_reason,
                now_iso,
                spread_id,
            ),
        )
        conn.commit()


def _hydrate_spread_row(
    row: sqlite3.Row | dict[str, Any],
    *,
    children: Optional[list[Any]] = None,
) -> dict[str, Any]:
    d = dict(row)
    try:
        legs = json.loads(d.get("legs_json") or "[]")
    except (json.JSONDecodeError, TypeError, ValueError):
        legs = []
    eff_children = (
        children if children is not None else ol_facade().get_child_orders(str(d["spread_id"]))
    )
    return {
        "spread_id": d["spread_id"],
        "strategy_name": d["strategy_name"],
        "underlying": d["underlying"],
        "product": d["product"],
        "mode": d["mode"],
        "account_id": d.get("account_id"),
        "status": d["status"],
        "net_fill_price": round(float(d.get("net_fill_price") or 0.0), 2),
        "unwind_performed": bool(d.get("unwind_performed", 0)),
        "rejection_reason": d.get("rejection_reason") or "",
        "legs": legs,
        "child_orders": [c.to_dict() for c in eff_children],
        "created_at": d.get("created_at"),
        "updated_at": d.get("updated_at"),
    }


def get_spread_order(spread_id: str) -> Optional[dict[str, Any]]:
    """Retrieve a single multi-leg spread execution envelope with hydrated child intents."""
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM multi_leg_spreads WHERE spread_id = ? LIMIT 1",
            (spread_id,),
        ).fetchone()
    return _hydrate_spread_row(row) if row else None


def get_spread_orders(limit: int = 50) -> list[dict[str, Any]]:
    """List recent multi-leg spread execution envelopes with batched child-leg hydration (<=2 queries)."""
    ol_facade()._init_orders_db()
    lim = max(1, min(200, int(limit)))
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM multi_leg_spreads ORDER BY updated_at DESC LIMIT ?",
            (lim,),
        ).fetchall()
        if not rows:
            return []
        spread_ids = [str(r["spread_id"]) for r in rows if r["spread_id"]]
        children_by_parent: dict[str, list[Any]] = {}
        if spread_ids:
            placeholders = ",".join("?" for _ in spread_ids)
            child_rows = conn.execute(
                f"SELECT * FROM orders_ledger WHERE parent_order_id IN ({placeholders}) ORDER BY slice_index ASC",
                spread_ids,
            ).fetchall()
            row_to_intent = ol_facade()._row_to_intent
            for cr in child_rows:
                pid = str(cr["parent_order_id"] or "")
                if pid:
                    children_by_parent.setdefault(pid, []).append(row_to_intent(dict(cr)))
    return [
        _hydrate_spread_row(r, children=children_by_parent.get(str(r["spread_id"]), []))
        for r in rows
    ]


def reconcile_spread_orders() -> list[dict[str, Any]]:
    """Reconcile non-terminal multi-leg spreads from durable child leg rows after crash or recovery."""
    ol_facade()._init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    reconciled: list[dict[str, Any]] = []
    audit_events: list[tuple[str, str, dict[str, Any]]] = []
    with ol_facade()._get_orders_pool().transaction() as conn:
        conn.row_factory = sqlite3.Row
        pending_spreads = conn.execute(
            """
            SELECT * FROM multi_leg_spreads
            WHERE status IN ('PENDING', 'SUBMITTING_HEDGES', 'SUBMITTING_SHORTS', 'UNKNOWN_FREEZE', 'PARTIALLY_FILLED')
            """
        ).fetchall()
        if not pending_spreads:
            return []

        spread_ids = [str(sp["spread_id"]) for sp in pending_spreads if sp["spread_id"]]
        children_by_parent: dict[str, list[sqlite3.Row]] = {}
        if spread_ids:
            placeholders = ",".join("?" for _ in spread_ids)
            all_children = conn.execute(
                f"SELECT * FROM orders_ledger WHERE parent_order_id IN ({placeholders}) ORDER BY slice_index ASC",
                spread_ids,
            ).fetchall()
            for child in all_children:
                pid = str(child["parent_order_id"] or "")
                if pid:
                    children_by_parent.setdefault(pid, []).append(child)

        for sp in pending_spreads:
            spread_id = str(sp["spread_id"])
            try:
                planned_legs = json.loads(sp["legs_json"] or "[]")
            except (json.JSONDecodeError, TypeError, ValueError):
                planned_legs = []
            planned_count = len(planned_legs)

            children = children_by_parent.get(spread_id, [])
            if not children:
                continue

            primary_children = [
                c
                for c in children
                if planned_count == 0 or int(c["slice_index"] or 0) <= planned_count
            ]
            unwind_children = [
                c
                for c in children
                if planned_count > 0 and int(c["slice_index"] or 0) > planned_count
            ]
            statuses = [str(c["status"]) for c in children]
            prim_statuses = [str(c["status"]) for c in primary_children]

            net_val = 0.0
            for c in primary_children:
                f_qty = int(c["filled_quantity"] or 0)
                if f_qty <= 0 and str(c["status"]) in ("FILLED", "FILLED_PAPER"):
                    f_qty = int(c["quantity"] or 0)
                px = float(c["average_fill_price"] or c["price"] or 0.0)
                sign = 1.0 if str(c["side"]).upper() == "BUY" else -1.0
                net_val += sign * px * f_qty

            new_status = str(sp["status"])
            unwind_flag = int(sp["unwind_performed"] or 0)
            rej_msg = sp["rejection_reason"]

            if any(s in ("SUBMITTING", "UNKNOWN_FREEZE") for s in statuses):
                new_status = "UNKNOWN_FREEZE"
            elif (
                (planned_count == 0 or len(primary_children) >= planned_count)
                and primary_children
                and all(s in ("FILLED", "FILLED_PAPER") for s in prim_statuses)
            ):
                new_status = "FILLED"
            elif any(
                s in ("FILLED", "FILLED_PAPER") for s in [str(c["status"]) for c in unwind_children]
            ) and any(s in ("REJECTED", "CANCELLED") for s in prim_statuses):
                new_status = "LEGGING_FAILED_UNWOUND"
                unwind_flag = 1
                rej_msg = rej_msg or "Reconciled after partial leg rejection and hedge unwind."
            elif any(
                str(c["side"]).upper() == "BUY" and str(c["status"]) in ("FILLED", "FILLED_PAPER")
                for c in primary_children
            ) and (
                len(primary_children) < planned_count
                or any(s in ("REJECTED", "CANCELLED") for s in prim_statuses)
            ):
                new_status = "PARTIALLY_FILLED"
                rej_msg = (
                    rej_msg
                    or "Incomplete multi-leg fill detected after restart recovery; inspect hedge exposure."
                )
            elif prim_statuses and all(s in ("REJECTED", "CANCELLED") for s in prim_statuses):
                new_status = "REJECTED"

            if new_status != str(sp["status"]) or round(net_val, 2) != round(
                float(sp["net_fill_price"] or 0.0), 2
            ):
                conn.execute(
                    """
                    UPDATE multi_leg_spreads
                    SET status = ?, net_fill_price = ?, unwind_performed = ?, rejection_reason = ?, updated_at = ?
                    WHERE spread_id = ?
                    """,
                    (new_status, round(net_val, 2), unwind_flag, rej_msg, now_iso, spread_id),
                )
                audit_events.append(
                    (
                        str(sp["mode"]),
                        spread_id,
                        {
                            "spread_id": spread_id,
                            "previous_status": sp["status"],
                            "reconciled_status": new_status,
                            "net_fill_price": round(net_val, 2),
                        },
                    )
                )
                reconciled.append(
                    {
                        "spread_id": spread_id,
                        "previous_status": sp["status"],
                        "reconciled_status": new_status,
                        "net_fill_price": round(net_val, 2),
                    }
                )
    for mode_val, _, details in audit_events:
        ol_facade().record_audit_event(
            event_type="SPREAD_RECONCILED",
            mode=mode_val,
            actor="RECOVERY_WORKER",
            details=details,
        )
    return reconciled
