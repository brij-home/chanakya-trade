"""
engine/oms_core/reservations.py — Concurrent account risk capital commitment & atomic reservation.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import uuid
from datetime import datetime, time as dtime, timezone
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


def release_order_reservation_in_conn(conn: sqlite3.Connection, order_id: str, now_iso: str) -> int:
    """Mark any active risk reservation for `order_id` as RELEASED inside an open transaction."""
    cur = conn.execute(
        "UPDATE account_risk_reservations SET status = 'RELEASED', updated_at = ? "
        "WHERE order_id = ? AND status = 'ACTIVE'",
        (now_iso, order_id),
    )
    return int(cur.rowcount or 0)


def _ist_day_start_utc_iso() -> str:
    """Return UTC ISO timestamp for the start of the current IST trading date."""
    from config.constants import IST

    now_ist = datetime.now(IST)
    midnight_ist = datetime.combine(now_ist.date(), dtime.min, tzinfo=IST)
    return midnight_ist.astimezone(timezone.utc).isoformat()


def claim_order_submission_and_reserve(
    *,
    order_id: str,
    account_id: str,
    mode_name: str,
    now_iso: str,
    available_cash: Optional[float] = None,
    enforce_cash_cap: bool = False,
    allow_override: bool = False,
    strategy: Optional[str] = None,
    update_account_id: bool = False,
) -> dict[str, Any]:
    """Atomically validate risk/cash commitments, insert reservation, and claim CONFIRMED -> SUBMITTING.

    Executes inside a single SQLite `BEGIN IMMEDIATE` transaction in `orders.db` so
    concurrent submissions on the same account cannot pass pre-trade checks simultaneously
    (eliminates TOCTOU over-leverage and daily trade cap breaches).
    """
    from engine.risk_limits import RiskLimitError, risk_limits

    ol_facade()._init_orders_db()
    clean_acc = str(account_id or "").strip()
    if not clean_acc:
        raise ValueError("account_id is required for atomic submission reservation.")

    res_id = f"RES-{uuid.uuid4().hex[:16]}"
    day_start_iso = _ist_day_start_utc_iso()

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
                raise ValueError(f"Order {order_id} not found.")

            cur_status = str(row["status"] or "")
            cur_mode = str(row["mode"] or "")
            if cur_status != "CONFIRMED" or cur_mode != mode_name:
                conn.rollback()
                raise ValueError(
                    f"Order {order_id} state transition to SUBMITTING failed "
                    "(order is not CONFIRMED, mode mismatched, or already submitted)."
                )

            if mode_name == "EXECUTE":
                freeze_row = conn.execute(
                    "SELECT 1 FROM orders_ledger WHERE status IN ('UNKNOWN_FREEZE', 'PARTIAL_UNWIND_REQUIRED') AND account_id = ? LIMIT 1",
                    (clean_acc,),
                ).fetchone()
                if freeze_row is not None:
                    conn.rollback()
                    raise PermissionError(
                        f"Live order submission blocked: Account {clean_acc} has active UNKNOWN_FREEZE / PARTIAL_UNWIND_REQUIRED "
                        "orders requiring reconciliation."
                    )

            sym = str(row["symbol"] or "").upper().strip()
            side_u = str(row["side"] or "").upper().strip()
            qty_i = int(row["quantity"] or 0)
            px_f = float(row["price"] or 0.0)
            order_notional = max(0.0, px_f * qty_i)
            order_reserved_cash = order_notional if side_u == "BUY" else 0.0

            active_res_rows = conn.execute(
                """
                SELECT order_id, reserved_cash
                FROM account_risk_reservations
                WHERE account_id = ? AND status = 'ACTIVE'
                """,
                (clean_acc,),
            ).fetchall()
            reserved_cash_total = 0.0
            active_res_order_ids: set[str] = set()
            for rrow in active_res_rows:
                r_oid = str(rrow["order_id"] or "")
                if r_oid == order_id:
                    continue
                reserved_cash_total += float(rrow["reserved_cash"] or 0.0)
                if r_oid:
                    active_res_order_ids.add(r_oid)

            if (
                enforce_cash_cap
                and available_cash is not None
                and order_reserved_cash > 0.0
                and (reserved_cash_total + order_reserved_cash) > (float(available_cash) + 1e-6)
            ):
                conn.rollback()
                raise PermissionError(
                    f"Insufficient available cash after active reservations for {clean_acc}: "
                    f"reserved=₹{reserved_cash_total:,.2f} + order=₹{order_reserved_cash:,.2f} "
                    f"> available=₹{float(available_cash):,.2f}"
                )

            claimed_rows = conn.execute(
                """
                SELECT order_id
                FROM orders_ledger
                WHERE account_id = ? AND mode = ? AND parent_order_id IS NULL
                  AND order_id != ?
                  AND status IN (
                      'SUBMITTING', 'OPEN', 'PARTIALLY_FILLED', 'PARTIAL_UNWIND_REQUIRED',
                      'CARRIED_TO_CAS', 'CANCEL_PENDING', 'FILLED', 'FILLED_PAPER'
                  )
                  AND created_at >= ?
                """,
                (clean_acc, mode_name, order_id, day_start_iso),
            ).fetchall()
            claimed_order_ids = {str(r["order_id"]) for r in claimed_rows}
            in_flight_or_claimed = len(claimed_order_ids | active_res_order_ids)

            try:
                risk_limits.check(
                    symbol=sym,
                    action=side_u,
                    quantity=qty_i,
                    price=px_f,
                    allow_override=allow_override,
                    execution_mode=mode_name,
                    strategy=strategy,
                    extra_daily_trades=in_flight_or_claimed,
                    record_breach=False,
                )
            except RiskLimitError as rle:
                conn.rollback()
                raise PermissionError(f"Order execution violates risk limits: {rle}") from rle

            existing_res = conn.execute(
                "SELECT reservation_id FROM account_risk_reservations WHERE order_id = ? AND status = 'ACTIVE' LIMIT 1",
                (order_id,),
            ).fetchone()
            if existing_res is None:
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
                        sym,
                        side_u,
                        qty_i,
                        order_reserved_cash,
                        row["episode_id"],
                        order_id,
                        now_iso,
                        now_iso,
                    ),
                )
            else:
                res_id = str(existing_res["reservation_id"])

            if update_account_id:
                cur = conn.execute(
                    """
                    UPDATE orders_ledger
                    SET status = 'SUBMITTING',
                        account_id = COALESCE(NULLIF(NULLIF(account_id, ''), 'LIVE_ACCOUNT'), ?),
                        updated_at = ?
                    WHERE order_id = ? AND status = 'CONFIRMED' AND mode = ?
                    """,
                    (clean_acc, now_iso, order_id, mode_name),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE orders_ledger
                    SET status = 'SUBMITTING', updated_at = ?
                    WHERE order_id = ? AND status = 'CONFIRMED' AND mode = ?
                    """,
                    (now_iso, order_id, mode_name),
                )
            if cur.rowcount == 0:
                conn.rollback()
                raise ValueError(
                    f"Order {order_id} state transition to SUBMITTING failed "
                    "(order is not CONFIRMED, mode mismatched, or already submitted)."
                )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

    return {
        "reservation_id": res_id,
        "account_id": clean_acc,
        "order_id": order_id,
        "reserved_cash": order_reserved_cash,
        "reserved_quantity": qty_i,
    }
