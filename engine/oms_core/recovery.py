"""
engine/oms_core/recovery.py — CAS carryover, stale inflight recovery, broker poll sync, and emergency flatten.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from engine.oms_core._facade import ol_facade, ol_paper_broker

logger = logging.getLogger("chanakya.order_lifecycle")


def mark_order_carried_to_cas(
    order_id: str,
    *,
    cas_phase: str = "CAS_ORDER_ENTRY_ALL",
    reason: str = "Carried over from CTS into Feb 2027 Phase 2 Closing Auction Session",
) -> dict[str, Any]:
    """Transition a resting OPEN / PARTIALLY_FILLED limit/iceberg order into CARRIED_TO_CAS."""
    ol_facade()._init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_oid = str(order_id or "").strip()
    if not clean_oid:
        return {"updated": False, "reason": "EMPTY_ORDER_ID"}
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE order_id = ?", (clean_oid,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return {"updated": False, "order_id": clean_oid, "reason": "ORDER_NOT_FOUND"}
        curr = str(row["status"] or "").upper().strip()
        if not ol_facade().is_valid_order_transition(curr, "CARRIED_TO_CAS"):
            conn.rollback()
            return {
                "updated": False,
                "order_id": clean_oid,
                "current_status": curr,
                "reason": "INVALID_TRANSITION",
            }
        cur = conn.execute(
            """
            UPDATE orders_ledger
            SET status = 'CARRIED_TO_CAS', last_sync_at = ?, updated_at = ?
            WHERE order_id = ? AND status IN ('OPEN', 'PARTIALLY_FILLED')
            """,
            (now_iso, now_iso, clean_oid),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return {
                "updated": False,
                "order_id": clean_oid,
                "current_status": curr,
                "reason": "CAS_RACE_CONFLICT",
            }
        conn.commit()
    ol_facade()._record_order_event(
        clean_oid,
        "CAS_CARRY_OVER",
        payload={
            "from_status": curr,
            "to_status": "CARRIED_TO_CAS",
            "cas_phase": cas_phase,
            "reason": reason,
        },
    )
    return {"updated": True, "order_id": clean_oid, "from_status": curr, "status": "CARRIED_TO_CAS"}


def reconcile_cas_carryover_orders(
    *,
    account_id: Optional[str] = None,
    expire_unfilled_after_close: bool = False,
) -> dict[str, Any]:
    """Inspect CARRIED_TO_CAS orders and optionally finalize unfilled auction expiries post-close."""
    ol_facade()._init_orders_db()
    clean_acct = account_id.strip() if isinstance(account_id, str) and account_id.strip() else None
    now_iso = datetime.now(timezone.utc).isoformat()
    expired_ids: list[str] = []
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        if clean_acct:
            rows = conn.execute(
                "SELECT order_id, symbol, account_id, filled_quantity, quantity FROM orders_ledger WHERE account_id = ? AND status = 'CARRIED_TO_CAS'",
                (clean_acct,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT order_id, symbol, account_id, filled_quantity, quantity FROM orders_ledger WHERE status = 'CARRIED_TO_CAS'"
            ).fetchall()
        pending_ids = [str(r["order_id"]) for r in rows]
        if expire_unfilled_after_close and pending_ids:
            conn.execute("BEGIN IMMEDIATE")
            for oid in pending_ids:
                cur = conn.execute(
                    "UPDATE orders_ledger SET status = 'EXPIRED', last_sync_at = ?, updated_at = ? WHERE order_id = ? AND status = 'CARRIED_TO_CAS'",
                    (now_iso, now_iso, oid),
                )
                if cur.rowcount == 1:
                    conn.execute(
                        "UPDATE account_risk_reservations SET status = 'RELEASED', updated_at = ? WHERE order_id = ? AND status = 'ACTIVE'",
                        (now_iso, oid),
                    )
                    expired_ids.append(oid)
            conn.commit()
    for oid in expired_ids:
        ol_facade()._record_order_event(
            oid, "CAS_POST_CLOSE_EXPIRED", payload={"status": "EXPIRED"}
        )
    return {
        "account_id": clean_acct,
        "carried_to_cas_count": len(pending_ids),
        "carried_order_ids": pending_ids,
        "expired_order_ids": expired_ids,
    }


def recover_stale_inflight_orders(account_id: Optional[str] = None) -> dict[str, Any]:
    """Reconcile broker orders and report remaining SUBMITTING / UNKNOWN_FREEZE intents."""
    try:
        sync_report = ol_facade().sync_execution_orders()
        sync_status = "SYNCED"
    except Exception as exc_sync:
        logger.debug(f"[order_lifecycle] Broker sync skipped in stale recovery: {exc_sync}")
        sync_report = {
            "ledger_orders_updated": 0,
            "unknown_broker_orders": 0,
            "reason": str(exc_sync),
        }
        sync_status = "SKIPPED_NO_BROKER"
    clean_acct = account_id.strip() if isinstance(account_id, str) and account_id.strip() else None
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        if clean_acct:
            rows = conn.execute(
                "SELECT order_id, status FROM orders_ledger WHERE account_id = ? AND status IN ('SUBMITTING', 'UNKNOWN_FREEZE')",
                (clean_acct,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT order_id, status FROM orders_ledger WHERE status IN ('SUBMITTING', 'UNKNOWN_FREEZE')"
            ).fetchall()
    remaining_submitting = [r["order_id"] for r in rows if r["status"] == "SUBMITTING"]
    remaining_frozen = [r["order_id"] for r in rows if r["status"] == "UNKNOWN_FREEZE"]
    return {
        "account_id": clean_acct,
        "sync_status": sync_status,
        "resolved_via_sync": int(sync_report.get("ledger_orders_updated", 0)),
        "remaining_submitting": remaining_submitting,
        "remaining_unknown_freeze": remaining_frozen,
        "unknown_broker_orders": int(sync_report.get("unknown_broker_orders", 0)),
    }


def sync_execution_orders() -> dict[str, Any]:
    """Poll the selected execution broker and reconcile known order states.

    It only updates rows that already carry a broker order ID.  Unknown broker
    orders are recorded as audit evidence rather than silently imported.
    """
    from brokers.session import get_execution_broker, get_execution_broker_key

    ol_facade()._init_orders_db()
    broker = get_execution_broker()
    provider = get_execution_broker_key() or broker.__class__.__name__.lower()
    broker_orders = broker.get_orders()
    by_id = {
        str(order.order_id): order for order in broker_orders if getattr(order, "order_id", None)
    }
    by_tag: dict[str, Any] = {}
    for order in broker_orders:
        raw_t = str(getattr(order, "tag", "") or "").strip()
        if raw_t and getattr(order, "order_id", None):
            by_tag[raw_t] = order
            norm_t = ol_facade()._normalize_fyers_tag(raw_t)
            if norm_t and norm_t not in by_tag:
                by_tag[norm_t] = order
    changed = 0
    unknown_broker_orders = 0
    status_map = ol_facade()._BROKER_ORDER_STATUS_MAP
    events_to_record: list[tuple[str, str, int]] = []
    now_sync_iso = datetime.now(timezone.utc).isoformat()
    replayed_broker_ids: list[str] = []

    # Step 1: Resolve missing broker_order_id tags and snapshot known EXECUTE orders, then release DB slot
    broker_acct = ol_facade()._resolve_broker_account_id(broker)
    with ol_facade()._get_orders_pool().transaction() as conn:
        conn.row_factory = sqlite3.Row
        if broker_acct:
            pending_tag_rows = conn.execute(
                """
                SELECT * FROM orders_ledger
                WHERE mode = 'EXECUTE'
                  AND broker_order_id IS NULL
                  AND status IN ('SUBMITTING', 'UNKNOWN_FREEZE')
                  AND (account_id IS NULL OR account_id = '' OR account_id = 'LIVE_ACCOUNT' OR account_id = ?)
                """,
                (broker_acct,),
            ).fetchall()
        else:
            pending_tag_rows = conn.execute(
                "SELECT * FROM orders_ledger WHERE mode = 'EXECUTE' AND broker_order_id IS NULL AND status IN ('SUBMITTING', 'UNKNOWN_FREEZE')"
            ).fetchall()
        for p_row in pending_tag_rows:
            p_oid = str(p_row["order_id"])
            matched_tag_order = by_tag.get(p_oid) or by_tag.get(
                ol_facade()._normalize_fyers_tag(p_oid)
            )
            if not matched_tag_order or not getattr(matched_tag_order, "order_id", None):
                continue
            b_oid_matched = str(matched_tag_order.order_id)
            cur_tag_up = conn.execute(
                "UPDATE orders_ledger SET broker_order_id = ?, updated_at = ? WHERE order_id = ? AND broker_order_id IS NULL",
                (b_oid_matched, now_sync_iso, p_oid),
            )
            if cur_tag_up.rowcount == 1:
                replayed_broker_ids.append(b_oid_matched)

        if broker_acct:
            known_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM orders_ledger
                    WHERE mode = 'EXECUTE'
                      AND broker_order_id IS NOT NULL
                      AND (account_id IS NULL OR account_id = '' OR account_id = 'LIVE_ACCOUNT' OR account_id = ?)
                    """,
                    (broker_acct,),
                ).fetchall()
            ]
        else:
            known_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM orders_ledger WHERE mode = 'EXECUTE' AND broker_order_id IS NOT NULL"
                ).fetchall()
            ]

    known_ids = {str(row["broker_order_id"]) for row in known_rows}
    parent_ids_to_sync: set[str] = set()
    pending_status_updates: list[tuple[dict[str, Any], Optional[str], int, float]] = []

    # Step 2: Execute external broker trade lookups & fill ingestion OUTSIDE any checked-out SQLite pool connection
    for row in known_rows:
        if row.get("parent_order_id"):
            parent_ids_to_sync.add(str(row["parent_order_id"]))
        broker_order = by_id.get(str(row["broker_order_id"]))
        if not broker_order:
            continue
        new_status = status_map.get(str(getattr(broker_order, "status", "")).upper())
        b_filled_qty = int(getattr(broker_order, "filled_quantity", 0) or 0)
        b_avg_price = float(getattr(broker_order, "average_price", 0.0) or 0.0)

        if new_status in ("FILLED", "PARTIALLY_FILLED") or b_filled_qty > 0:
            try:
                ol_facade().ingest_broker_executions(
                    order_id=str(row["order_id"]),
                    broker_order_id=str(row["broker_order_id"]),
                    live_broker=broker,
                    broker_res=broker_order,
                    order_details=row,
                )
            except Exception as e_sync_ingest:
                logger.error(
                    f"[order_lifecycle] sync execution ingestion failed for {row['order_id']}: {e_sync_ingest}"
                )

        pending_status_updates.append((row, new_status, b_filled_qty, b_avg_price))

    unreg_symbols: list[str] = []
    # Step 3: Commit monotonic CAS order status transitions & parent rollups in a brief BEGIN IMMEDIATE tx
    if pending_status_updates or parent_ids_to_sync:
        with ol_facade()._get_orders_db() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur_rows_by_id: dict[str, sqlite3.Row] = {}
                if pending_status_updates:
                    upd_oids = [str(r["order_id"]) for r, _, _, _ in pending_status_updates]
                    for chunk_start in range(0, len(upd_oids), 500):
                        chunk = upd_oids[chunk_start : chunk_start + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        for cr in conn.execute(
                            f"SELECT order_id, status, filled_quantity, symbol FROM orders_ledger WHERE order_id IN ({placeholders})",
                            chunk,
                        ).fetchall():
                            cur_rows_by_id[str(cr["order_id"])] = cr

                for row, new_status, b_filled_qty, b_avg_price in pending_status_updates:
                    cur_row = cur_rows_by_id.get(str(row["order_id"]))
                    if cur_row is None:
                        continue
                    cur_status = str(cur_row["status"] or "").upper()
                    cur_filled = int(cur_row["filled_quantity"] or 0)
                    effective_status = new_status or cur_status
                    if new_status and not ol_facade().is_valid_order_transition(
                        cur_status, effective_status
                    ):
                        continue
                    if (new_status and new_status != cur_status) or (b_filled_qty > cur_filled):
                        now_up_iso = datetime.now(timezone.utc).isoformat()
                        cur_sync_cas = conn.execute(
                            """
                            UPDATE orders_ledger
                            SET status = ?, filled_quantity = MAX(filled_quantity, ?), average_fill_price = COALESCE(?, average_fill_price), last_sync_at = ?, updated_at = ?
                            WHERE order_id = ? AND status = ?
                            """,
                            (
                                effective_status,
                                b_filled_qty,
                                b_avg_price if b_avg_price > 0 else None,
                                now_up_iso,
                                now_up_iso,
                                row["order_id"],
                                cur_row["status"],
                            ),
                        )
                        if cur_sync_cas.rowcount != 1:
                            continue
                        if effective_status in ("CANCELLED", "REJECTED", "EXPIRED"):
                            sym = str(cur_row["symbol"] or "")
                            if sym:
                                unreg_symbols.append(sym)

                        events_to_record.append(
                            (
                                str(row["order_id"]),
                                effective_status,
                                b_filled_qty,
                            )
                        )
                        changed += 1
                now_parent_iso = datetime.now(timezone.utc).isoformat()
                for pid in parent_ids_to_sync:
                    ol_facade()._reconcile_parent_order_in_conn(conn, pid, now_parent_iso)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    for sym in unreg_symbols:
        try:
            from market.fyers_tbt_manager import FyersTbtManager

            FyersTbtManager().unregister_in_flight(sym)
        except Exception as e_suppressed:
            logger.debug(f"[engine.order_lifecycle] Non-fatal exception suppressed: {e_suppressed}")
    unknown_broker_orders = len(set(by_id).difference(known_ids))
    for local_order_id, new_status, filled_quantity in events_to_record:
        ol_facade()._record_order_event(
            local_order_id,
            "BROKER_ORDER_SYNC",
            broker_name=provider,
            broker_order_id=next(
                (
                    str(row["broker_order_id"])
                    for row in known_rows
                    if str(row["order_id"]) == local_order_id
                ),
                None,
            ),
            payload={"status": new_status, "filled_quantity": filled_quantity},
        )
    for b_oid in replayed_broker_ids:
        ol_facade()._replay_early_fyers_trades(b_oid)
    try:
        ol_facade().replay_all_pending_early_broker_fills()
    except Exception as exc_early_drain:
        logger.debug("[order_lifecycle] Early fills drain note: %s", exc_early_drain)
    return {
        "provider": provider,
        "broker_orders_seen": len(by_id),
        "ledger_orders_updated": changed,
        "unknown_broker_orders": unknown_broker_orders,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }


def emergency_flatten_all_positions(
    actor: str = "LOCAL",
    reason: str = "MANUAL_EMERGENCY",
    segment: Optional[str] = None,
) -> dict[str, Any]:
    """
    1-Click Emergency "Flatten All" Command & Session Drawdown Circuit Breaker.

    Institutional Fail-Closed Execution Sequence:
      1. Order Annihilation:
         - Retrieves and cancels all open/pending resting orders on the broker and ledger
           to eliminate any pending order fills during position liquidation.
      2. Position Liquidation:
         - Live Mode (TRADING_MODE=EXECUTE and ALLOW_LIVE_TRADING=1):
           Invokes broker exit_all_positions(segment=segment) or dispatches market counter-orders.
         - Paper / Simulate Mode:
           Squares off all open positions via PaperBroker.square_off_intraday_positions() / market exits.
      3. 60-Minute Circuit Breaker Lock:
         - Sets active emergency cooldown lock preventing new trade entry for 60 minutes.
      4. Institutional Security Audit Ledger:
         - Records EMERGENCY_FLATTEN_ALL audit event with full provenance and correlation ID.
    """
    from brokers.session import get_execution_broker
    from engine.modes import get_trading_mode
    from engine.security_audit import record_audit_event

    mode = get_trading_mode().mode.name  # "OBSERVE", "SIMULATE", "EXECUTE"
    cancelled_orders: list[str] = []
    flattened_positions: list[dict[str, Any]] = []

    if mode == "OBSERVE":
        raise PermissionError("Emergency financial mutations are unavailable in OBSERVE mode")
    if mode == "EXECUTE":
        from engine.modes import assert_live_execution_allowed

        assert_live_execution_allowed()
    ol_facade().set_emergency_lockout(3600.0)
    broker = None
    positions_verified = True
    try:
        if mode == "SIMULATE":
            PaperBroker = ol_paper_broker()

            broker = PaperBroker()
        else:
            from brokers.session import get_execution_broker

            broker = get_execution_broker()
    except Exception as e_broker:
        logger.warning(
            f"[EmergencyFlatten] Execution broker unavailable or not logged in: {e_broker}"
        )
        positions_verified = False

    if mode == "EXECUTE" and not broker:
        lockout_until = ol_facade().set_emergency_lockout(3600.0)
        return {
            "status": "UNVERIFIED",
            "mode": mode,
            "cancelled_orders_count": 0,
            "cancelled_orders": [],
            "flattened_positions_count": 0,
            "flattened_positions": [],
            "positions_verified": False,
            "lockout_until": lockout_until,
            "message": "Emergency flatten failed: No authenticated execution broker session available. Positions unverified.",
        }

    # 1. Annihilate Open Resting Orders
    try:
        open_orders = broker.get_orders() if (broker and hasattr(broker, "get_orders")) else []
        for o in open_orders:
            from brokers.order_types import normalize_order_status

            status = getattr(o, "status", None) or (
                o.get("status") if isinstance(o, dict) else None
            )
            norm_st = normalize_order_status(status)
            oid = (
                getattr(o, "order_id", None)
                or (o.get("order_id") if isinstance(o, dict) else None)
                or getattr(o, "id", None)
            )
            if oid and norm_st in ("OPEN", "SUBMITTED", "PARTIALLY_FILLED"):
                try:
                    c_res = broker.cancel_order(str(oid))
                    if c_res is True:
                        cancelled_orders.append(str(oid))
                except Exception as e_cancel:
                    logger.warning(
                        f"[EmergencyFlatten] Failed to cancel broker order {oid}: {e_cancel}"
                    )
    except Exception as e_orders:
        logger.warning(f"[EmergencyFlatten] Failed to query broker orders: {e_orders}")
        positions_verified = False

    # 2. Liquidate Positions
    native_exit_requested = False
    if broker and hasattr(broker, "exit_all_positions"):
        try:
            res = broker.exit_all_positions(segment=segment)
            is_ok = isinstance(res, dict) and str(res.get("s") or "").lower() == "ok"
            native_exit_requested = is_ok
            flattened_positions.append(
                {
                    "method": "native_exit_all_positions",
                    "ok": is_ok,
                    "response": str(res),
                }
            )
        except Exception as e_exit_all:
            logger.warning(f"[EmergencyFlatten] native exit_all_positions failed: {e_exit_all}")

    # PaperBroker square-off (SIMULATE mode ONLY)
    if mode == "SIMULATE" and broker and hasattr(broker, "square_off_intraday_positions"):
        try:
            closed = broker.square_off_intraday_positions()
            for sym in closed:
                flattened_positions.append(
                    {"symbol": sym, "method": "square_off_intraday_positions", "simulated": True}
                )
        except Exception as e_sq:
            logger.warning(f"[EmergencyFlatten] square_off_intraday_positions failed: {e_sq}")

    # Check and close any remaining open net positions via market counter-orders
    try:
        pos_list = (
            broker.get_positions()
            if hasattr(broker, "get_positions") and not native_exit_requested
            else []
        )
        for p in pos_list:
            qty = (
                getattr(p, "quantity", None)
                if getattr(p, "quantity", None) is not None
                else (
                    getattr(p, "net_qty", None)
                    or (p.get("quantity") if isinstance(p, dict) else None)
                    or (p.get("net_qty") if isinstance(p, dict) else None)
                    or (p.get("qty") if isinstance(p, dict) else 0)
                )
            )
            sym = getattr(p, "symbol", None) or (p.get("symbol") if isinstance(p, dict) else None)
            if sym and qty and int(qty) != 0:
                side = "SELL" if int(qty) > 0 else "BUY"
                try:
                    from brokers.base import OrderRequest

                    exch = (
                        getattr(p, "exchange", "NSE")
                        if hasattr(p, "exchange")
                        else (p.get("exchange", "NSE") if isinstance(p, dict) else "NSE")
                    )
                    prod = (
                        getattr(p, "product", "MIS")
                        if hasattr(p, "product")
                        else (p.get("product", "MIS") if isinstance(p, dict) else "MIS")
                    )
                    req = OrderRequest(
                        symbol=sym,
                        exchange=exch,
                        transaction_type=side,
                        quantity=abs(int(qty)),
                        order_type="MARKET",
                        product=prod,
                    )
                    response = broker.place_order(req)
                    if getattr(response, "status", "") not in ("COMPLETE", "FILLED"):
                        logger.warning(
                            "[EmergencyFlatten] Close unconfirmed for %s: %s",
                            sym,
                            getattr(response, "status", None),
                        )
                        continue
                    flattened_positions.append(
                        {
                            "symbol": sym,
                            "side": side,
                            "quantity": abs(int(qty)),
                            "method": "market_counter_order",
                        }
                    )
                except Exception as e_close:
                    logger.warning(f"[EmergencyFlatten] Counter-order failed for {sym}: {e_close}")
    except Exception as e_pos:
        logger.warning(f"[EmergencyFlatten] Position liquidation iteration failed: {e_pos}")
        positions_verified = False

    # 3. Activate 60-Minute Circuit Breaker Lockout + Persistent Kill Switch
    lockout_until = ol_facade().set_emergency_lockout(3600.0)
    try:
        from engine.kill_switch import KillSwitchLevel, get_kill_switch_registry

        get_kill_switch_registry().activate(
            KillSwitchLevel.SYSTEM,
            "GLOBAL",
            f"Emergency flatten executed ({mode})",
            "emergency_flatten",
        )
    except Exception as exc_ks:
        logger.warning(f"[EmergencyFlatten] Persistent KillSwitch activation note: {exc_ks}")

    # 4. Security Audit Log
    record_audit_event(
        event_type="EMERGENCY_FLATTEN_ALL",
        mode=mode,
        actor=actor,
        details={
            "reason": reason,
            "cancelled_orders_count": len(cancelled_orders),
            "cancelled_orders": cancelled_orders,
            "flattened_positions_count": len(flattened_positions),
            "flattened_positions": flattened_positions,
            "lockout_until": lockout_until,
        },
    )

    msg = (
        f"Emergency reduction requested; reconcile broker positions: {len(cancelled_orders)} open orders cancelled, "
        f"{len(flattened_positions)} positions liquidated. 60-minute circuit breaker active."
    )
    return {
        "status": "PENDING_RECONCILIATION",
        "mode": mode,
        "cancelled_orders_count": len(cancelled_orders),
        "cancelled_orders": cancelled_orders,
        "flattened_positions_count": len(flattened_positions),
        "flattened_positions": flattened_positions,
        "positions_verified": positions_verified,
        "lockout_until": lockout_until,
        "message": msg,
    }


def escalate_unprotected_live_fill(
    *,
    order_id: str,
    symbol: str,
    exchange: str,
    exit_side: str,
    quantity: int,
    product: str,
    stop_loss: float,
    target: Optional[float] = None,
    live_broker: Any = None,
    pretrade_correlation_id: Optional[str] = None,
    execution_provider: str = "fyers",
    ref_ltp: Optional[float] = None,
    retry_delays: Sequence[float] = (0.5, 1.5, 3.0),
) -> dict[str, Any]:
    """Protection Escalation Worker for failed post-fill GTT placement (P0-2).

    Retries `place_gtt()` with bounded exponential backoff (up to 3 attempts within 10s).
    If GTT remains unconfirmed in EXECUTE mode, automatically dispatches a protective
    marketable-limit exit via smart_order_router and activates `KillSwitchLevel.SYMBOL`.
    """
    from brokers.base import GTTLeg, GTTRequest, OrderRequest
    from engine.kill_switch import KillSwitchLevel, get_kill_switch_registry
    from market.compliance import canonical_broker_order_tag

    ol_facade()._init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    qty_i = max(1, int(quantity or 0))
    sl_f = float(stop_loss or 0.0)
    sl_limit = round(sl_f * 0.995, 2) if exit_side == "SELL" else round(sl_f * 1.005, 2)
    leg1 = GTTLeg(price=sl_limit, trigger_price=sl_f, quantity=qty_i)
    leg2 = (
        GTTLeg(price=float(target), trigger_price=float(target), quantity=qty_i)
        if target is not None and float(target) > 0
        else None
    )
    trigger_type = "OCO" if leg2 is not None else "SINGLE"
    gtt_req = GTTRequest(
        symbol=symbol,
        exchange=exchange,
        transaction_type=exit_side,
        trigger_type=trigger_type,
        product=product,
        leg1=leg1,
        leg2=leg2,
    )

    last_error: str = ""
    attempts = 0
    if live_broker is not None and hasattr(live_broker, "place_gtt"):
        for delay in list(retry_delays)[:3]:
            attempts += 1
            try:
                gtt_res = live_broker.place_gtt(gtt_req)
                if getattr(gtt_res, "status", None) == "ACTIVE" and getattr(
                    gtt_res, "gtt_id", None
                ):
                    gtt_id = str(gtt_res.gtt_id)
                    with ol_facade()._get_orders_pool().transaction() as conn:
                        conn.execute(
                            """
                            UPDATE orders_ledger
                            SET gtt_order_id = ?, protection_status = 'ACTIVE',
                                protected_quantity = ?, updated_at = ?
                            WHERE order_id = ?
                            """,
                            (gtt_id, qty_i, datetime.now(timezone.utc).isoformat(), order_id),
                        )
                    ol_facade()._record_order_event(
                        order_id,
                        "GTT_ARMED",
                        correlation_id=pretrade_correlation_id,
                        broker_name=execution_provider,
                        broker_order_id=gtt_id,
                        payload={
                            "gtt_id": gtt_id,
                            "trigger_type": trigger_type,
                            "stop_loss": sl_f,
                            "target": target,
                            "escalation_retry_attempt": attempts,
                        },
                    )
                    return {
                        "status": "GTT_ARMED",
                        "order_id": order_id,
                        "gtt_order_id": gtt_id,
                        "attempts": attempts,
                        "kill_switch_activated": False,
                    }
                last_error = f"GTT status={getattr(gtt_res, 'status', None)!r}"
            except Exception as exc_gtt:
                last_error = f"{type(exc_gtt).__name__}: {exc_gtt}"
            if float(delay) > 0:
                time.sleep(min(float(delay), 3.5))
    else:
        last_error = "Live broker lacks place_gtt capability"

    # All GTT retries exhausted -> mark DEGRADED and escalate in EXECUTE mode
    with ol_facade()._get_orders_pool().transaction() as conn:
        conn.execute(
            "UPDATE orders_ledger SET protection_status = 'DEGRADED', updated_at = ? WHERE order_id = ?",
            (now_iso, order_id),
        )

    mode_info = ol_facade().get_trading_mode()
    if not mode_info.is_execute:
        return {
            "status": "DEGRADED",
            "order_id": order_id,
            "attempts": attempts,
            "error": last_error,
            "kill_switch_activated": False,
        }

    # Activate SYMBOL kill switch immediately to prevent new entries while unwinding
    clean_sym = str(symbol or "").upper().split(":", 1)[-1].strip()
    kill_reason = (
        f"Post-fill GTT protection failed after {attempts} attempts for {order_id} ({last_error})"
    )
    try:
        get_kill_switch_registry().activate(
            KillSwitchLevel.SYMBOL,
            clean_sym,
            kill_reason,
            "PROTECTION_ESCALATION_WORKER",
        )
        kill_switch_activated = True
    except Exception as exc_ks:
        logger.error(
            "[ProtectionEscalation] Failed activating SYMBOL kill switch for %s: %s",
            clean_sym,
            exc_ks,
        )
        kill_switch_activated = False

    exit_order_id: Optional[str] = None
    exit_status = "ESCALATION_FAILED"
    exit_error: Optional[str] = None
    px_ref = float(ref_ltp or 0.0)
    if px_ref <= 0:
        try:
            from market.quotes import get_quote

            inst = f"{exchange}:{clean_sym}"
            qmap = get_quote([inst]) or {}
            q_obj = qmap.get(inst) or qmap.get(clean_sym)
            px_ref = float(getattr(q_obj, "last_price", 0.0) or 0.0) if q_obj else 0.0
        except Exception as exc_q:
            logger.debug("[ProtectionEscalation] Quote lookup note for %s: %s", clean_sym, exc_q)

    exit_tag = canonical_broker_order_tag(f"{order_id}-PEX")
    try:
        if live_broker is None:
            raise RuntimeError("No authenticated live broker for protective exit.")
        if px_ref > 0 and ol_facade()._smart_router_chase_enabled():
            exit_res, _ = ol_facade()._execute_via_marketable_limit_chase(
                broker_obj=live_broker,
                symbol=symbol,
                exchange=exchange,
                side=exit_side,
                product=product,
                quantity=qty_i,
                ltp=px_ref,
                tag=exit_tag,
                enable_multi_step=callable(getattr(live_broker, "get_order_status", None)),
            )
        else:
            exit_req = OrderRequest(
                symbol=symbol,
                exchange=exchange,
                transaction_type=exit_side,
                order_type="MARKET",
                product=product,
                quantity=qty_i,
                price=px_ref if px_ref > 0 else sl_f,
                tag=exit_tag,
            )
            exit_res = live_broker.place_order(exit_req)
        exit_order_id = str(getattr(exit_res, "order_id", "") or "") or None
        exit_status = "EMERGENCY_EXIT_DISPATCHED"
    except Exception as exc_exit:
        exit_error = f"{type(exc_exit).__name__}: {exc_exit}"
        logger.error(
            "[ProtectionEscalation] Protective exit failed for %s (%s): %s",
            order_id,
            clean_sym,
            exit_error,
        )

    with ol_facade()._get_orders_pool().transaction() as conn:
        conn.execute(
            "UPDATE orders_ledger SET protection_status = ?, updated_at = ? WHERE order_id = ?",
            (exit_status, datetime.now(timezone.utc).isoformat(), order_id),
        )

    ol_facade()._record_order_event(
        order_id,
        "PROTECTION_ESCALATION_TRIGGERED",
        correlation_id=pretrade_correlation_id,
        broker_name=execution_provider,
        broker_order_id=exit_order_id,
        payload={
            "gtt_attempts": attempts,
            "gtt_error": last_error,
            "exit_status": exit_status,
            "exit_order_id": exit_order_id,
            "exit_error": exit_error,
            "kill_switch_activated": kill_switch_activated,
        },
    )
    ol_facade().record_audit_event(
        event_type="PROTECTION_ESCALATION_TRIGGERED",
        mode=mode_info.mode.name,
        details={
            "order_id": order_id,
            "symbol": clean_sym,
            "gtt_attempts": attempts,
            "gtt_error": last_error,
            "exit_status": exit_status,
            "exit_order_id": exit_order_id,
            "exit_error": exit_error,
            "kill_switch_activated": kill_switch_activated,
        },
    )
    return {
        "status": exit_status,
        "order_id": order_id,
        "attempts": attempts,
        "gtt_error": last_error,
        "exit_order_id": exit_order_id,
        "exit_error": exit_error,
        "kill_switch_activated": kill_switch_activated,
    }
