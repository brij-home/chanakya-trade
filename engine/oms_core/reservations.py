"""
engine/oms_core/reservations.py — Concurrent account risk capital commitment & atomic reservation.
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from engine.oms_core._facade import ol_facade

logger = logging.getLogger("chanakya.order_lifecycle")


def get_account_commitment_summary(
    account_id: str,
    symbol: str,
    *,
    lot_size: int = 1,
) -> dict[str, Any]:
    """Summarize reconciled position H and unresolved/reserved order exposure P for an account+symbol.

    Uses serialized SQLite state (`execution_fills` + `orders_ledger` + `account_risk_reservations`).
    Returns explicit counts (`H_units`, `P_buy_units`, `P_sell_units`, `H_lots`, `P_buy_lots`, `P_sell_lots`,
    `unknown_freeze_orders`, `status`) so concurrent/cross-plan sizing never double-commits capacity or oversells exits.
    """
    ol_facade()._init_orders_db()
    clean_acc = str(account_id or "").strip()
    clean_sym = str(symbol or "").upper().strip()
    eff_lot = max(1, int(lot_size or 1))

    with ol_facade()._get_orders_db() as conn:
        fill_row = conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN UPPER(side)='BUY' THEN quantity ELSE -quantity END), 0)
            FROM execution_fills
            WHERE account_id = ? AND UPPER(symbol) = ?
            """,
            (clean_acc, clean_sym),
        ).fetchone()
        h_units = int(fill_row[0] or 0) if fill_row else 0

        ord_rows = conn.execute(
            """
            SELECT order_id, side, quantity, COALESCE(filled_quantity, 0) AS filled_qty, status
            FROM orders_ledger
            WHERE account_id = ? AND UPPER(symbol) = ?
              AND status IN ('CONFIRMED', 'SUBMITTING', 'OPEN', 'PARTIALLY_FILLED', 'UNKNOWN_FREEZE', 'CARRIED_TO_CAS')
            """,
            (clean_acc, clean_sym),
        ).fetchall()

        res_rows = conn.execute(
            """
            SELECT reservation_id, side, reserved_quantity, reserved_cash, order_id
            FROM account_risk_reservations
            WHERE account_id = ? AND UPPER(symbol) = ? AND status = 'ACTIVE'
            """,
            (clean_acc, clean_sym),
        ).fetchall()

    p_buy_units = 0
    p_sell_units = 0
    unknown_freeze_count = 0
    tracked_order_ids = set()
    for row in ord_rows:
        tracked_order_ids.add(str(row[0]))
        side_u = str(row[1] or "").upper()
        rem = max(0, int(row[2] or 0) - int(row[3] or 0))
        if str(row[4] or "") == "UNKNOWN_FREEZE":
            unknown_freeze_count += 1
            rem = max(rem, int(row[2] or 0))
        if side_u == "BUY":
            p_buy_units += rem
        elif side_u == "SELL":
            p_sell_units += rem

    reserved_cash_total = 0.0
    for rrow in res_rows:
        reserved_cash_total += float(rrow[3] or 0.0)
        if rrow[4] and str(rrow[4]) in tracked_order_ids:
            continue  # Already counted via active orders_ledger row
        side_u = str(rrow[1] or "").upper()
        r_qty = max(0, int(rrow[2] or 0))
        if side_u == "BUY":
            p_buy_units += r_qty
        elif side_u == "SELL":
            p_sell_units += r_qty

    return {
        "account_id": clean_acc,
        "symbol": clean_sym,
        "status": "RECONCILIATION_REQUIRED" if unknown_freeze_count > 0 else "AVAILABLE",
        "H_units": h_units,
        "P_buy_units": p_buy_units,
        "P_sell_units": p_sell_units,
        "H_lots": abs(h_units) // eff_lot,
        "P_buy_lots": math.ceil(p_buy_units / eff_lot) if p_buy_units > 0 else 0,
        "P_sell_lots": math.ceil(p_sell_units / eff_lot) if p_sell_units > 0 else 0,
        "reserved_cash": round(reserved_cash_total, 2),
        "unknown_freeze_orders": unknown_freeze_count,
    }


def reserve_account_risk_allocation(
    *,
    account_id: str,
    symbol: str,
    side: str,
    quantity: int,
    reserved_cash: float = 0.0,
    lot_size: int = 1,
    physical_expiry_cap_lots: Optional[int] = None,
    episode_id: Optional[str] = None,
    order_id: Optional[str] = None,
) -> dict[str, Any]:
    """Atomically reserve entry or exit capacity in SQLite under BEGIN IMMEDIATE lock."""
    ol_facade()._init_orders_db()
    clean_acc = str(account_id or "").strip()
    clean_sym = str(symbol or "").upper().strip()
    side_u = str(side or "").upper().strip()
    qty_i = int(quantity or 0)
    eff_lot = max(1, int(lot_size or 1))
    if not clean_acc or not clean_sym or qty_i <= 0 or side_u not in ("BUY", "SELL"):
        raise ValueError("Invalid reservation parameters")

    now_iso = datetime.now(timezone.utc).isoformat()
    res_id = f"RES-{uuid.uuid4().hex[:16]}"
    with ol_facade()._get_orders_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        fill_row = conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN UPPER(side)='BUY' THEN quantity ELSE -quantity END), 0)
            FROM execution_fills
            WHERE account_id = ? AND UPPER(symbol) = ?
            """,
            (clean_acc, clean_sym),
        ).fetchone()
        h_units = int(fill_row[0] or 0) if fill_row else 0

        ord_rows = conn.execute(
            """
            SELECT order_id, side, quantity, COALESCE(filled_quantity, 0), status
            FROM orders_ledger
            WHERE account_id = ? AND UPPER(symbol) = ?
              AND status IN ('CONFIRMED', 'SUBMITTING', 'OPEN', 'PARTIALLY_FILLED', 'UNKNOWN_FREEZE', 'CARRIED_TO_CAS')
            """,
            (clean_acc, clean_sym),
        ).fetchall()
        res_rows = conn.execute(
            """
            SELECT side, reserved_quantity, order_id
            FROM account_risk_reservations
            WHERE account_id = ? AND UPPER(symbol) = ? AND status = 'ACTIVE'
            """,
            (clean_acc, clean_sym),
        ).fetchall()

        p_buy = 0
        p_sell = 0
        tracked = set()
        has_freeze = False
        for row in ord_rows:
            tracked.add(str(row[0]))
            if str(row[4] or "") == "UNKNOWN_FREEZE":
                has_freeze = True
            rem = max(0, int(row[2] or 0) - int(row[3] or 0))
            if str(row[4] or "") == "UNKNOWN_FREEZE":
                rem = max(rem, int(row[2] or 0))
            if str(row[1] or "").upper() == "BUY":
                p_buy += rem
            elif str(row[1] or "").upper() == "SELL":
                p_sell += rem
        for rrow in res_rows:
            if rrow[2] and str(rrow[2]) in tracked:
                continue
            if str(rrow[0] or "").upper() == "BUY":
                p_buy += max(0, int(rrow[1] or 0))
            elif str(rrow[0] or "").upper() == "SELL":
                p_sell += max(0, int(rrow[1] or 0))

        if has_freeze:
            conn.rollback()
            raise PermissionError(
                f"Account {clean_acc} has active UNKNOWN_FREEZE exposure on {clean_sym}; new reservation blocked."
            )

        if physical_expiry_cap_lots is not None:
            cand_lots = math.ceil(qty_i / eff_lot)
            h_lots = abs(h_units) // eff_lot
            p_entry = p_buy if side_u == "BUY" else p_sell
            p_lots = math.ceil(p_entry / eff_lot) if p_entry > 0 else 0
            if (h_lots + p_lots + cand_lots) > int(physical_expiry_cap_lots):
                conn.rollback()
                raise ValueError(
                    f"Physical expiry cap exceeded for {clean_sym}: H={h_lots} + P={p_lots} + cand={cand_lots} > cap={physical_expiry_cap_lots}"
                )

        conn.execute(
            """
            INSERT INTO account_risk_reservations (
                reservation_id, account_id, symbol, side, reserved_quantity, reserved_cash,
                status, episode_id, order_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?)
            """,
            (
                res_id,
                clean_acc,
                clean_sym,
                side_u,
                qty_i,
                float(reserved_cash or 0.0),
                episode_id,
                order_id,
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
    return {
        "reservation_id": res_id,
        "account_id": clean_acc,
        "symbol": clean_sym,
        "quantity": qty_i,
    }
