"""Read-only SQLite orders.db query and CSV export service (WAL-safe, mode=ro)."""

from __future__ import annotations

import csv
import io
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Optional

from engine.db_pool import open_sqlite_connection

logger = logging.getLogger("chanakya.web.orders_ledger")

MAX_PAGE_LIMIT = 500
MAX_EXPORT_ROWS = 5000

_EXPORT_COLUMNS = (
    "order_id",
    "created_at",
    "updated_at",
    "mode",
    "status",
    "symbol",
    "exchange",
    "segment",
    "side",
    "product",
    "order_type",
    "quantity",
    "filled_quantity",
    "price",
    "average_fill_price",
    "stop_loss",
    "target",
    "broker_order_id",
    "protection_status",
    "rejection_code",
    "rejection_reason",
    "parent_order_id",
    "account_id",
)

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _resolve_orders_db_path() -> Path:
    from storage.consolidated_topology import resolve_store_path

    return resolve_store_path("oms", "orders.db")


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    """Open SQLite strictly read-only (URI mode=ro + query_only=ON) so UI never contends with OMS writes."""
    conn = open_sqlite_connection(
        db_path.resolve(),
        timeout_sec=3.0,
        row_factory=sqlite3.Row,
        check_same_thread=False,
        read_only=True,
    )
    try:
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA busy_timeout = 2000;")
    except sqlite3.Error as exc:
        logger.debug("[orders_ledger] read-only pragma warning: %s", exc)
    return conn


def _sanitize_csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in _CSV_FORMULA_PREFIXES:
        return f"'{text}"
    return text


def _build_where_clause(
    *,
    status: Optional[str] = None,
    symbol: Optional[str] = None,
    mode: Optional[str] = None,
    search: Optional[str] = None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if status and status.strip().upper() != "ALL":
        statuses = [s.strip().upper() for s in status.split(",") if s.strip()]
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"UPPER(status) IN ({placeholders})")
            params.extend(statuses)

    if symbol and symbol.strip():
        clauses.append("UPPER(symbol) LIKE ?")
        params.append(f"%{symbol.strip().upper()}%")

    if mode and mode.strip().upper() != "ALL":
        clauses.append("UPPER(mode) = ?")
        params.append(mode.strip().upper())

    if search and search.strip():
        like = f"%{search.strip()}%"
        clauses.append(
            "("
            "order_id LIKE ? OR "
            "UPPER(symbol) LIKE UPPER(?) OR "
            "COALESCE(broker_order_id, '') LIKE ? OR "
            "COALESCE(rejection_reason, '') LIKE ? OR "
            "COALESCE(idempotency_key, '') LIKE ?"
            ")"
        )
        params.extend([like, like, like, like, like])

    if not clauses:
        return "", params
    return "WHERE " + " AND ".join(clauses), params


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _row_to_order_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw = dict(row)
    charges_raw = raw.get("charges_json")
    if isinstance(charges_raw, str) and charges_raw.strip():
        try:
            raw["charges"] = json.loads(charges_raw)
        except json.JSONDecodeError:
            raw["charges"] = None
    else:
        raw["charges"] = None
    return raw


def query_orders_ledger(
    *,
    status: Optional[str] = None,
    symbol: Optional[str] = None,
    mode: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Return paginated read-only orders from orders.db."""
    eff_limit = max(1, min(int(limit or 100), MAX_PAGE_LIMIT))
    eff_offset = max(0, int(offset or 0))
    target = Path(db_path) if db_path is not None else _resolve_orders_db_path()

    if not target.exists():
        return {
            "status": "UNAVAILABLE",
            "db_exists": False,
            "reason": "orders.db has not been initialized yet",
            "orders": [],
            "total": 0,
            "limit": eff_limit,
            "offset": eff_offset,
            "truncated": False,
        }

    where_sql, params = _build_where_clause(
        status=status,
        symbol=symbol,
        mode=mode,
        search=search,
    )

    try:
        conn = _open_readonly_sqlite(target)
        try:
            if not _table_exists(conn, "orders_ledger"):
                return {
                    "status": "UNAVAILABLE",
                    "db_exists": True,
                    "reason": "orders_ledger table not found",
                    "orders": [],
                    "total": 0,
                    "limit": eff_limit,
                    "offset": eff_offset,
                    "truncated": False,
                }

            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM orders_ledger {where_sql}",
                    params,
                ).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT * FROM orders_ledger
                {where_sql}
                ORDER BY updated_at DESC, created_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, eff_limit, eff_offset],
            ).fetchall()
            orders = [_row_to_order_dict(r) for r in rows]
            return {
                "status": "OK",
                "db_exists": True,
                "orders": orders,
                "total": total,
                "limit": eff_limit,
                "offset": eff_offset,
                "truncated": (eff_offset + len(orders)) < total,
            }
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("[orders_ledger] read-only query failed: %s", exc)
        return {
            "status": "UNAVAILABLE",
            "db_exists": True,
            "reason": f"SQLite read-only query error: {exc}",
            "orders": [],
            "total": 0,
            "limit": eff_limit,
            "offset": eff_offset,
            "truncated": False,
        }


def export_orders_ledger_csv(
    *,
    status: Optional[str] = None,
    symbol: Optional[str] = None,
    mode: Optional[str] = None,
    search: Optional[str] = None,
    max_rows: int = MAX_EXPORT_ROWS,
    db_path: Optional[Path] = None,
) -> tuple[str, int, bool]:
    """Export filtered orders.db rows to CSV (capped at MAX_EXPORT_ROWS, formula-safe)."""
    cap = max(1, min(int(max_rows or MAX_EXPORT_ROWS), MAX_EXPORT_ROWS))
    target = Path(db_path) if db_path is not None else _resolve_orders_db_path()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(_EXPORT_COLUMNS)

    if not target.exists():
        return buf.getvalue(), 0, False

    where_sql, params = _build_where_clause(
        status=status,
        symbol=symbol,
        mode=mode,
        search=search,
    )

    try:
        conn = _open_readonly_sqlite(target)
        try:
            if not _table_exists(conn, "orders_ledger"):
                return buf.getvalue(), 0, False

            available_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(orders_ledger)").fetchall()
            }
            select_exprs = [
                col if col in available_cols else f"NULL AS {col}" for col in _EXPORT_COLUMNS
            ]
            rows = conn.execute(
                f"""
                SELECT {", ".join(select_exprs)} FROM orders_ledger
                {where_sql}
                ORDER BY updated_at DESC, created_at DESC
                LIMIT ?
                """,
                [*params, cap + 1],
            ).fetchall()
            truncated = len(rows) > cap
            export_rows = rows[:cap]
            for r in export_rows:
                writer.writerow([_sanitize_csv_cell(r[col]) for col in _EXPORT_COLUMNS])
            return buf.getvalue(), len(export_rows), truncated
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("[orders_ledger] CSV export failed: %s", exc)
        return buf.getvalue(), 0, False


def get_orders_ledger_summary(*, db_path: Optional[Path] = None) -> dict[str, Any]:
    """Lightweight read-only status counts for Top Status Strip & Execution Drawer badges."""
    target = Path(db_path) if db_path is not None else _resolve_orders_db_path()
    empty_counts = {
        "total": 0,
        "open": 0,
        "pending": 0,
        "filled": 0,
        "rejected": 0,
        "cancelled": 0,
        "unknown_freeze": 0,
        "partial_unwind": 0,
        "active_spreads": 0,
    }
    if not target.exists():
        return {"status": "UNAVAILABLE", "db_exists": False, **empty_counts}

    try:
        conn = _open_readonly_sqlite(target)
        try:
            if not _table_exists(conn, "orders_ledger"):
                return {"status": "UNAVAILABLE", "db_exists": True, **empty_counts}

            counts = dict(empty_counts)
            for row in conn.execute(
                "SELECT UPPER(status) AS st, COUNT(*) AS cnt FROM orders_ledger GROUP BY UPPER(status)"
            ).fetchall():
                st = str(row["st"] or "")
                cnt = int(row["cnt"] or 0)
                counts["total"] += cnt
                if st in ("OPEN", "PARTIALLY_FILLED", "CARRIED_TO_CAS"):
                    counts["open"] += cnt
                elif st in ("PREVIEW", "CONFIRMED", "SUBMITTING"):
                    counts["pending"] += cnt
                elif st in ("FILLED", "FILLED_PAPER", "FILLED_LIVE", "COMPLETE"):
                    counts["filled"] += cnt
                elif st == "REJECTED":
                    counts["rejected"] += cnt
                elif st in ("CANCELLED", "CANCELED"):
                    counts["cancelled"] += cnt
                elif st == "UNKNOWN_FREEZE":
                    counts["unknown_freeze"] += cnt
                elif st == "PARTIAL_UNWIND_REQUIRED":
                    counts["partial_unwind"] += cnt

            if _table_exists(conn, "spread_orders"):
                spread_row = conn.execute(
                    "SELECT COUNT(*) FROM spread_orders WHERE UPPER(status) NOT IN ('CLOSED', 'CANCELLED', 'REJECTED', 'FAILED')"
                ).fetchone()
                counts["active_spreads"] = int(spread_row[0] or 0) if spread_row else 0

            return {"status": "OK", "db_exists": True, **counts}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("[orders_ledger] summary read failed: %s", exc)
        return {"status": "UNAVAILABLE", "db_exists": True, "reason": str(exc), **empty_counts}
