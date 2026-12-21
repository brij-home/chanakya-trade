"""
engine/oms_core/ledger_snapshot.py — Account-scoped weighted-average inventory and cash reconciliation snapshot.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from engine.oms_core._facade import ol_facade

logger = logging.getLogger("chanakya.order_lifecycle")


def get_internal_ledger_snapshot(account_id: str) -> Optional[dict[str, Any]]:
    """Return calculated internal ledger snapshot from persisted fills and cash baseline.

    Uses weighted-average inventory accounting across partial closes, increases, full closes,
    crossing through zero, and reopening. Keyed by (broker, exchange, symbol, product).
    If cash baseline is missing or unsupported segment detected, fails honestly.
    """
    if not account_id or not account_id.strip():
        return None

    clean_account = account_id.strip()
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        baseline = conn.execute(
            """
            SELECT opening_cash, established_at, established_by
            FROM ledger_cash_baselines
            WHERE account_id = ?
            """,
            (clean_account,),
        ).fetchone()
        if not baseline:
            logger.warning(
                "[engine.order_lifecycle] Internal reconciliation unavailable for %s: "
                "no cash baseline established",
                clean_account,
            )
            return None

        opening_cash = float(baseline["opening_cash"])
        fills = conn.execute(
            """
            SELECT fill_id, broker_name, exchange, segment, product, symbol, side,
                   quantity, fill_price, fill_time, charges, sequence_num
            FROM execution_fills
            WHERE account_id = ?
            ORDER BY sequence_num ASC, fill_time ASC
            """,
            (clean_account,),
        ).fetchall()

        if not fills:
            return {
                "status": "AVAILABLE",
                "account_id": clean_account,
                "opening_cash": opening_cash,
                "cash_balance": opening_cash,
                "cash": opening_cash,
                "total_realized_pnl": 0.0,
                "total_charges": 0.0,
                "positions": [],
                "total_fills_count": 0,
                "data_quality_status": "AVAILABLE",
                "is_complete": False,
                "incompleteness_reason": "Baseline established but zero broker fills have been imported into internal ledger",
                "as_of": datetime.now(timezone.utc).isoformat(),
            }

        # Check unsupported segments (e.g. Futures MTM without daily mark ledger)
        unsupported_segments = {
            "FUT",
            "FUTURES",
            "NFO_FUT",
            "NFO_FUTURES",
            "BFO_FUT",
            "CDS_FUT",
            "MCX_FUT",
            "COMMODITY_FUT",
        }
        for f in fills:
            seg = str(f["segment"] or "").upper().strip()
            if seg in unsupported_segments:
                logger.error(
                    f"[engine.order_lifecycle] Unsupported segment {seg} for {f['symbol']}: "
                    f"Futures MTM/margin accounting cannot be modeled as cash-settled equity/options ledger"
                )
                return {
                    "status": "UNAVAILABLE",
                    "account_id": clean_account,
                    "rejection_reason": f"Unsupported segment {seg}: Futures MTM/margin accounting is not supported in cash-settled ledger",
                    "as_of": datetime.now(timezone.utc).isoformat(),
                }

        # Position tracking keyed by (broker_name, exchange, symbol, product)
        positions: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        cash_balance = opening_cash

        for f in fills:
            b_name = str(f["broker_name"] or "UNKNOWN").upper().strip()
            ex = str(f["exchange"] or "NSE").upper().strip()
            sym = str(f["symbol"]).upper().strip()
            prod = str(f["product"] or "MIS").upper().strip()
            seg = str(f["segment"] or "EQUITY").upper().strip()
            key = (b_name, ex, sym, prod)

            qty = int(f["quantity"])
            price = float(f["fill_price"])
            charges = float(f["charges"] or 0.0)
            side = str(f["side"]).upper().strip()

            if key not in positions:
                positions[key] = {
                    "broker_name": b_name,
                    "exchange": ex,
                    "symbol": sym,
                    "product": prod,
                    "segment": seg,
                    "quantity": 0,
                    "average_cost_basis": 0.0,
                    "realized_pnl": 0.0,
                    "total_charges": 0.0,
                }

            pos = positions[key]
            pos["total_charges"] += charges

            if side == "BUY":
                cash_balance -= price * qty + charges
                cur_qty = pos["quantity"]
                if cur_qty >= 0:
                    # Increasing LONG or opening new LONG
                    new_qty = cur_qty + qty
                    pos["average_cost_basis"] = (
                        cur_qty * pos["average_cost_basis"] + qty * price
                    ) / new_qty
                    pos["quantity"] = new_qty
                else:
                    # Covering existing SHORT
                    cur_short = abs(cur_qty)
                    if qty <= cur_short:
                        # Partial or exact full cover: average cost basis is unchanged
                        closed_qty = qty
                        pnl = closed_qty * (pos["average_cost_basis"] - price)
                        pos["realized_pnl"] += pnl
                        pos["quantity"] += qty
                        if pos["quantity"] == 0:
                            pos["average_cost_basis"] = 0.0
                    else:
                        # Crossed through zero from SHORT to LONG
                        closed_qty = cur_short
                        pnl = closed_qty * (pos["average_cost_basis"] - price)
                        pos["realized_pnl"] += pnl
                        rem_long = qty - cur_short
                        pos["quantity"] = rem_long
                        pos["average_cost_basis"] = price

            elif side == "SELL":
                cash_balance += price * qty - charges
                cur_qty = pos["quantity"]
                if cur_qty <= 0:
                    # Increasing SHORT or opening new SHORT
                    cur_short = abs(cur_qty)
                    new_short = cur_short + qty
                    pos["average_cost_basis"] = (
                        cur_short * pos["average_cost_basis"] + qty * price
                    ) / new_short
                    pos["quantity"] = -new_short
                else:
                    # Closing existing LONG
                    cur_long = cur_qty
                    if qty <= cur_long:
                        # Partial or exact full close: average cost basis is unchanged
                        closed_qty = qty
                        pnl = closed_qty * (price - pos["average_cost_basis"])
                        pos["realized_pnl"] += pnl
                        pos["quantity"] -= qty
                        if pos["quantity"] == 0:
                            pos["average_cost_basis"] = 0.0
                    else:
                        # Crossed through zero from LONG to SHORT
                        closed_qty = cur_long
                        pnl = closed_qty * (price - pos["average_cost_basis"])
                        pos["realized_pnl"] += pnl
                        rem_short = qty - cur_long
                        pos["quantity"] = -rem_short
                        pos["average_cost_basis"] = price
            else:
                logger.error(
                    "[engine.order_lifecycle] Invalid fill side %r for %s (account=%s)",
                    side,
                    sym,
                    clean_account,
                )
                return {
                    "status": "UNAVAILABLE",
                    "account_id": clean_account,
                    "rejection_reason": f"Invalid fill side {side!r} for {sym}; expected BUY or SELL.",
                    "as_of": datetime.now(timezone.utc).isoformat(),
                }

        open_positions = []
        total_realized_pnl = sum(p["realized_pnl"] for p in positions.values())
        total_charges = sum(p["total_charges"] for p in positions.values())

        for p in positions.values():
            if p["quantity"] != 0:
                open_positions.append(
                    {
                        "broker_name": p["broker_name"],
                        "exchange": p["exchange"],
                        "symbol": p["symbol"],
                        "product": p["product"],
                        "segment": p["segment"],
                        "quantity": p["quantity"],
                        "side": "LONG" if p["quantity"] > 0 else "SHORT",
                        "average_cost_basis": round(p["average_cost_basis"], 2),
                        "average_price": round(p["average_cost_basis"], 2),
                        "realized_pnl": round(p["realized_pnl"], 2),
                    }
                )

        # Data quality status: check if any order for this account suffered ingestion failure
        data_qual = "AVAILABLE"
        failed_row = conn.execute(
            "SELECT 1 FROM orders_ledger WHERE account_id = ? AND ledger_status = 'INGESTION_FAILED' LIMIT 1",
            (clean_account,),
        ).fetchone()
        if failed_row:
            data_qual = "DEGRADED"

        return {
            "status": "AVAILABLE",
            "account_id": clean_account,
            "opening_cash": opening_cash,
            "cash_balance": round(cash_balance, 2),
            "cash": round(cash_balance, 2),
            "total_realized_pnl": round(total_realized_pnl, 2),
            "total_charges": round(total_charges, 2),
            "positions": open_positions,
            "total_fills_count": len(fills),
            "data_quality_status": data_qual,
            "is_complete": True,
            "as_of": datetime.now(timezone.utc).isoformat(),
        }
