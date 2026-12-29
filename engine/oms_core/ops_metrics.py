"""
engine/oms_core/ops_metrics.py — Daily MTM, risk breaches, reconciliation logs, and TCO telemetry.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from engine.oms_core._facade import ol_facade

logger = logging.getLogger("chanakya.order_lifecycle")


def record_daily_mtm_snapshot(
    *,
    session_date: str,
    account_id: str,
    realized_pnl: float,
    unrealized_pnl: float,
    scope_key: str = "ACCOUNT",
    tier_triggered: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Persist and monotonically update intraday MTM and high-water mark using ON CONFLICT."""
    ol_facade()._init_orders_db()
    total_mtm = float(realized_pnl) + float(unrealized_pnl)
    now_iso = datetime.now(timezone.utc).isoformat()
    meta_json = json.dumps(metadata or {}, sort_keys=True, default=str)
    with ol_facade()._get_orders_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO daily_mtm_snapshots (
                session_date, account_id, scope_key, realized_pnl, unrealized_pnl,
                total_mtm, high_water_mtm, drawdown_from_peak, tier_triggered,
                snapshot_at, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_date, account_id, scope_key) DO UPDATE SET
                realized_pnl = excluded.realized_pnl,
                unrealized_pnl = excluded.unrealized_pnl,
                total_mtm = excluded.total_mtm,
                high_water_mtm = MAX(daily_mtm_snapshots.high_water_mtm, excluded.total_mtm),
                drawdown_from_peak = MAX(
                    0.0,
                    MAX(daily_mtm_snapshots.high_water_mtm, excluded.total_mtm) - excluded.total_mtm
                ),
                tier_triggered = COALESCE(excluded.tier_triggered, daily_mtm_snapshots.tier_triggered),
                snapshot_at = excluded.snapshot_at,
                metadata_json = excluded.metadata_json
            """,
            (
                session_date,
                account_id,
                scope_key,
                float(realized_pnl),
                float(unrealized_pnl),
                total_mtm,
                max(0.0, total_mtm),
                0.0,
                tier_triggered,
                now_iso,
                meta_json,
            ),
        )
        row = conn.execute(
            "SELECT * FROM daily_mtm_snapshots WHERE session_date = ? AND account_id = ? AND scope_key = ?",
            (session_date, account_id, scope_key),
        ).fetchone()
        conn.commit()
    return dict(row) if row else {}


def record_risk_breach(
    *,
    tier: str,
    rule_code: str,
    scope_level: str,
    scope_key: str,
    action_taken: str,
    reason: str,
    severity: str = "CRITICAL",
    metric_value: Optional[float] = None,
    threshold_value: Optional[float] = None,
    session_date: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> str:
    """Append an immutable risk/circuit-breaker breach record to `risk_breaches`."""
    ol_facade()._init_orders_db()
    breach_id = f"BR-{uuid.uuid4().hex[:16].upper()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    s_date = session_date or now_iso[:10]
    meta_json = json.dumps(metadata or {}, sort_keys=True, default=str)
    with ol_facade()._get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO risk_breaches (
                breach_id, session_date, tier, rule_code, scope_level, scope_key,
                action_taken, severity, metric_value, threshold_value, reason,
                metadata_json, occurred_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                breach_id,
                s_date,
                str(tier),
                str(rule_code),
                str(scope_level),
                str(scope_key),
                str(action_taken),
                str(severity),
                float(metric_value) if metric_value is not None else None,
                float(threshold_value) if threshold_value is not None else None,
                str(reason),
                meta_json,
                now_iso,
            ),
        )
        conn.commit()
    return breach_id


def record_reconciliation_log(
    *,
    correlation_id: str,
    broker_name: str,
    broker_account_id: str,
    status: str,
    is_reconciled: bool,
    broker_cash: Optional[float],
    internal_cash: Optional[float],
    cash_diff: Optional[float],
    mismatches_count: int,
    broker_snapshot_at: str,
    payload: dict[str, Any],
) -> str:
    """Persist an auditable reconciliation run into `reconciliation_logs`."""
    ol_facade()._init_orders_db()
    rec_id = f"REC-{uuid.uuid4().hex[:16].upper()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    with ol_facade()._get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO reconciliation_logs (
                reconciliation_id, correlation_id, broker_name, broker_account_id,
                status, is_reconciled, broker_cash, internal_cash, cash_diff,
                mismatches_count, broker_snapshot_at, payload_json, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec_id,
                str(correlation_id),
                str(broker_name),
                str(broker_account_id),
                str(status),
                1 if is_reconciled else 0,
                float(broker_cash) if broker_cash is not None else None,
                float(internal_cash) if internal_cash is not None else None,
                float(cash_diff) if cash_diff is not None else None,
                int(mismatches_count),
                str(broker_snapshot_at),
                json.dumps(payload, sort_keys=True, default=str),
                now_iso,
            ),
        )
        conn.commit()
    return rec_id


def query_recent_daily_mtm_snapshots(limit: int = 20) -> list[dict[str, Any]]:
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        rows = conn.execute(
            "SELECT * FROM daily_mtm_snapshots ORDER BY snapshot_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(r) for r in rows]


def query_recent_risk_breaches(limit: int = 50) -> list[dict[str, Any]]:
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        rows = conn.execute(
            "SELECT * FROM risk_breaches ORDER BY occurred_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(r) for r in rows]


def query_recent_reconciliation_logs(limit: int = 20) -> list[dict[str, Any]]:
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        rows = conn.execute(
            "SELECT * FROM reconciliation_logs ORDER BY recorded_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(r) for r in rows]


def _infer_tco_sleeve_group(symbol: str, routing_mode: str, explicit: Optional[str]) -> str:
    if explicit and str(explicit).strip():
        return str(explicit).upper().strip()
    from config.constants import FNO_INDEX_ROOTS, GG4_INDEX_SLEEVES

    rm_u = str(routing_mode or "").upper()
    if any(tok in rm_u for tok in GG4_INDEX_SLEEVES):
        return "GG4_INDEX"
    if "L2_SHADOW" in rm_u:
        sym_u = str(symbol or "").upper()
        if any(root in sym_u for root in FNO_INDEX_ROOTS):
            return "GG4_INDEX"
        return "NON_GG4_STOCK"
    return "GG4_INDEX"


def record_execution_tco(
    *,
    order_id: str,
    symbol: str,
    segment: str,
    side: str,
    quantity: int,
    arrival_price: float,
    fill_price: float,
    account_id: str = "",
    exchange: str = "NSE",
    broker: str = "FYERS",
    broker_plan: str = "PRIME",
    routing_mode: str = "DIRECT_LIMIT",
    mode: str = "SHADOW",
    sleeve_group: Optional[str] = None,
    recorded_at: Optional[str] = None,
) -> dict[str, Any]:
    """
    Persist deterministic Execution Implementation Shortfall (IS) and Total Cost of Ownership (TCO).

    Computes signed slippage relative to `arrival_price` plus full statutory fees and
    brokerage via `engine.charges.calculate_transaction_charges`
    (FYERS Prime ₹10 API eff. 2026-12-24 / ₹15 web or prior).
    """
    import math

    qty = abs(int(quantity))
    arr_px = float(arrival_price)
    fil_px = float(fill_price)
    if (
        qty <= 0
        or not math.isfinite(arr_px)
        or not math.isfinite(fil_px)
        or arr_px <= 0
        or fil_px <= 0
    ):
        raise ValueError(
            "record_execution_tco requires finite positive quantity, arrival_price, and fill_price"
        )

    side_u = "BUY" if str(side).upper().strip() in ("BUY", "LONG") else "SELL"
    seg_raw = str(segment or "EQUITY_INTRADAY").upper().strip()
    seg_norm = {
        "EQ": "EQUITY_INTRADAY",
        "EQUITY": "EQUITY_INTRADAY",
        "OPT": "OPTIONS",
        "FUT": "FUTURES",
    }.get(seg_raw, seg_raw)

    from datetime import date as _date

    from config.constants import IST_ZONE
    from engine.charges import calculate_transaction_charges

    eff_trade_date = datetime.now(IST_ZONE).date()
    if recorded_at:
        try:
            eff_trade_date = _date.fromisoformat(str(recorded_at).strip()[:10])
        except ValueError:
            eff_trade_date = datetime.now(IST_ZONE).date()

    chg = calculate_transaction_charges(
        price=fil_px,
        quantity=qty,
        segment=seg_norm,  # type: ignore[arg-type]
        side=side_u,  # type: ignore[arg-type]
        exchange=exchange,
        broker=broker,
        broker_plan=broker_plan,
        trade_date=eff_trade_date,
    )
    brokerage_inr = float(chg.brokerage)
    total_charges_inr = float(chg.total_charges)
    statutory_inr = round(max(0.0, total_charges_inr - brokerage_inr), 2)

    if side_u == "BUY":
        slippage_inr = round((fil_px - arr_px) * qty, 2)
        slippage_bps = round(((fil_px - arr_px) / arr_px) * 10_000.0, 2)
    else:
        slippage_inr = round((arr_px - fil_px) * qty, 2)
        slippage_bps = round(((arr_px - fil_px) / arr_px) * 10_000.0, 2)

    notional = arr_px * qty
    total_tco_inr = round(slippage_inr + total_charges_inr, 2)
    total_tco_bps = round((total_tco_inr / max(0.01, notional)) * 10_000.0, 2)

    ol_facade()._init_orders_db()
    mode_u = str(mode or "SHADOW").upper().strip() or "SHADOW"
    rm_u = str(routing_mode or "DIRECT_LIMIT").upper().strip()
    sym_u = str(symbol).upper().strip()
    exch_u = str(exchange or "NSE").upper().strip()
    sg_u = _infer_tco_sleeve_group(sym_u, rm_u, sleeve_group)
    if mode_u == "REPLAY":
        # Offline replay scripts are idempotent: prevent duplicate TCO rows on re-runs.
        with ol_facade()._get_orders_db() as conn:
            conn.row_factory = sqlite3.Row
            existing = conn.execute(
                """
                SELECT * FROM execution_tco_logs
                WHERE order_id = ? AND UPPER(symbol) = ? AND UPPER(side) = ?
                  AND UPPER(COALESCE(mode, 'SHADOW')) = 'REPLAY'
                LIMIT 1
                """,
                (str(order_id), sym_u, side_u),
            ).fetchone()
            if existing is not None:
                d_ex = dict(existing)
                d_ex.setdefault(
                    "total_charges_inr",
                    round(
                        float(d_ex.get("brokerage_inr") or 0.0)
                        + float(d_ex.get("statutory_charges_inr") or 0.0),
                        2,
                    ),
                )
                d_ex["deduplicated"] = True
                return d_ex

    tco_id = f"TCO-{uuid.uuid4().hex[:16].upper()}"
    now_iso = recorded_at or datetime.now(timezone.utc).isoformat()
    with ol_facade()._get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO execution_tco_logs (
                tco_id, order_id, account_id, symbol, exchange, segment, side,
                quantity, arrival_price, fill_price, slippage_bps, slippage_inr,
                brokerage_inr, statutory_charges_inr, total_tco_inr, total_tco_bps,
                broker_plan, routing_mode, mode, sleeve_group, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tco_id,
                str(order_id),
                str(account_id or ""),
                sym_u,
                exch_u,
                seg_norm,
                side_u,
                qty,
                arr_px,
                fil_px,
                slippage_bps,
                slippage_inr,
                brokerage_inr,
                statutory_inr,
                total_tco_inr,
                total_tco_bps,
                str(chg.broker_plan),
                rm_u,
                mode_u,
                sg_u,
                now_iso,
            ),
        )
        conn.commit()
    return {
        "tco_id": tco_id,
        "order_id": str(order_id),
        "account_id": str(account_id or ""),
        "symbol": str(symbol).upper().strip(),
        "segment": seg_norm,
        "side": side_u,
        "quantity": qty,
        "arrival_price": arr_px,
        "fill_price": fil_px,
        "slippage_bps": slippage_bps,
        "slippage_inr": slippage_inr,
        "brokerage_inr": brokerage_inr,
        "statutory_charges_inr": statutory_inr,
        "total_charges_inr": total_charges_inr,
        "total_tco_inr": total_tco_inr,
        "total_tco_bps": total_tco_bps,
        "broker_plan": str(chg.broker_plan),
        "routing_mode": rm_u,
        "mode": mode_u,
        "sleeve_group": sg_u,
        "recorded_at": now_iso,
    }


def summarize_execution_tco(
    *,
    account_id: Optional[str] = None,
    symbol: Optional[str] = None,
    mode: Optional[str] = None,
    exclude_modes: tuple[str, ...] = ("REPLAY",),
    sleeve_groups: Optional[tuple[str, ...]] = None,
    exclude_sleeve_groups: tuple[str, ...] = ("LEGACY_NON_GG4",),
    limit: int = 100,
) -> dict[str, Any]:
    """Aggregate recorded execution slippage and Fyers Prime charge attribution (excluding offline REPLAY and legacy archived rows by default)."""
    ol_facade()._init_orders_db()
    clauses: list[str] = []
    params: list[Any] = []
    if account_id:
        clauses.append("account_id = ?")
        params.append(str(account_id).strip())
    if symbol:
        clauses.append("UPPER(symbol) = ?")
        params.append(str(symbol).upper().strip())
    if mode is not None:
        clauses.append("UPPER(COALESCE(mode, 'SHADOW')) = ?")
        params.append(str(mode).upper().strip())
    elif exclude_modes:
        excl = [str(m).upper().strip() for m in exclude_modes if str(m).strip()]
        if excl:
            placeholders = ", ".join("?" for _ in excl)
            clauses.append(f"UPPER(COALESCE(mode, 'SHADOW')) NOT IN ({placeholders})")
            params.extend(excl)
    if sleeve_groups:
        inc_sg = [str(s).upper().strip() for s in sleeve_groups if str(s).strip()]
        if inc_sg:
            placeholders = ", ".join("?" for _ in inc_sg)
            clauses.append(f"UPPER(COALESCE(sleeve_group, 'GG4_INDEX')) IN ({placeholders})")
            params.extend(inc_sg)
    elif exclude_sleeve_groups:
        excl_sg = [str(s).upper().strip() for s in exclude_sleeve_groups if str(s).strip()]
        if excl_sg:
            placeholders = ", ".join("?" for _ in excl_sg)
            clauses.append(f"UPPER(COALESCE(sleeve_group, 'GG4_INDEX')) NOT IN ({placeholders})")
            params.extend(excl_sg)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, int(limit)))
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT * FROM execution_tco_logs {where_sql} ORDER BY recorded_at DESC LIMIT ?",
            tuple(params),
        ).fetchall()
    records = [dict(r) for r in rows]
    n = len(records)
    if n == 0:
        return {
            "trade_count": 0,
            "total_notional_inr": 0.0,
            "total_slippage_inr": 0.0,
            "total_brokerage_inr": 0.0,
            "total_statutory_inr": 0.0,
            "total_tco_inr": 0.0,
            "avg_slippage_bps": 0.0,
            "avg_total_tco_bps": 0.0,
            "records": [],
        }
    total_notional = sum(float(r["arrival_price"]) * int(r["quantity"]) for r in records)
    total_slip = round(sum(float(r["slippage_inr"]) for r in records), 2)
    total_brok = round(sum(float(r["brokerage_inr"]) for r in records), 2)
    total_stat = round(sum(float(r["statutory_charges_inr"]) for r in records), 2)
    total_tco = round(sum(float(r["total_tco_inr"]) for r in records), 2)
    slip_vals = sorted(float(r["slippage_bps"]) for r in records)
    tco_vals = sorted(float(r["total_tco_bps"]) for r in records)
    clean_records = [
        r
        for r in records
        if not (
            str(r.get("segment") or "").upper() == "OPTIONS" and float(r["fill_price"] or 0.0) < 4.0
        )
    ]
    penny_leg_count = n - len(clean_records)
    extreme_bps_count = sum(1 for v in tco_vals if abs(v) > 500.0)
    mid = n // 2
    median_slip = slip_vals[mid] if n % 2 else (slip_vals[mid - 1] + slip_vals[mid]) / 2.0
    median_tco = tco_vals[mid] if n % 2 else (tco_vals[mid - 1] + tco_vals[mid]) / 2.0
    return {
        "trade_count": n,
        "total_notional_inr": round(total_notional, 2),
        "total_slippage_inr": total_slip,
        "total_brokerage_inr": total_brok,
        "total_statutory_inr": total_stat,
        "total_tco_inr": total_tco,
        "avg_slippage_bps": round(sum(slip_vals) / n, 2),
        "avg_total_tco_bps": round(sum(tco_vals) / n, 2),
        "median_slippage_bps": round(median_slip, 2),
        "median_total_tco_bps": round(median_tco, 2),
        "penny_leg_count": penny_leg_count,
        "extreme_bps_count": extreme_bps_count,
        "clean_trade_count": len(clean_records),
        "clean_avg_slippage_bps": (
            round(sum(float(r["slippage_bps"]) for r in clean_records) / len(clean_records), 2)
            if clean_records
            else None
        ),
        "clean_avg_total_tco_bps": (
            round(sum(float(r["total_tco_bps"]) for r in clean_records) / len(clean_records), 2)
            if clean_records
            else None
        ),
        "records": records,
    }


def get_execution_tco_breakdown(*, account_id: Optional[str] = None) -> dict[str, int]:
    """Return non-mutating row counts across GG4 live PAPER, REPLAY, and legacy/non-GG4 TCO logs."""
    ol_facade()._init_orders_db()
    params: list[Any] = []
    where_sql = ""
    if account_id and str(account_id).strip():
        where_sql = "WHERE account_id = ?"
        params.append(str(account_id).strip())
    counts = {
        "gg4_live_paper": 0,
        "gg4_replay": 0,
        "legacy_non_gg4": 0,
        "non_gg4_live_paper": 0,
        "total_rows": 0,
    }
    with ol_facade()._get_orders_db() as conn:
        rows = conn.execute(
            f"""
            SELECT
                UPPER(COALESCE(mode, 'SHADOW')) AS mode_u,
                UPPER(COALESCE(sleeve_group, 'GG4_INDEX')) AS sg_u,
                COUNT(*) AS cnt
            FROM execution_tco_logs
            {where_sql}
            GROUP BY mode_u, sg_u
            """,
            tuple(params),
        ).fetchall()
    for mode_u, sg_u, cnt in rows:
        n_rows = int(cnt or 0)
        counts["total_rows"] += n_rows
        if sg_u == "LEGACY_NON_GG4":
            counts["legacy_non_gg4"] += n_rows
        elif sg_u == "GG4_INDEX":
            if mode_u == "REPLAY":
                counts["gg4_replay"] += n_rows
            else:
                counts["gg4_live_paper"] += n_rows
        elif mode_u != "REPLAY":
            counts["non_gg4_live_paper"] += n_rows
    return counts


def _record_tco_nonfatal(
    *,
    order_id: str,
    account_id: str,
    symbol: str,
    exchange: str,
    segment: str,
    side: str,
    quantity: int,
    arrival_price: float,
    fill_price: float,
    broker: str,
    routing_mode: str,
) -> None:
    """Persist post-trade TCO non-fatally so telemetry logging never blocks execution."""
    try:
        brk_u = str(broker or "FYERS").upper().strip()
        if brk_u in ("PAPER", "MOCK"):
            brk_u = "FYERS"
        plan = os.environ.get("FYERS_PLAN", "PRIME").upper() if "FYERS" in brk_u else "STANDARD"
        ol_facade().record_execution_tco(
            order_id=order_id,
            account_id=account_id,
            symbol=symbol,
            exchange=exchange,
            segment=segment,
            side=side,
            quantity=quantity,
            arrival_price=arrival_price,
            fill_price=fill_price,
            broker=brk_u,
            broker_plan=plan,
            routing_mode=routing_mode,
        )
    except Exception as exc_tco:
        logger.debug(f"[order_lifecycle] Non-fatal TCO logging skipped for {order_id}: {exc_tco}")
