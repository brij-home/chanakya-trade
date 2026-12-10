"""
engine/order_lifecycle.py
─────────────────────────
Typed Order Lifecycle State Machine & Idempotency Protection.

Transitions:
  DRAFT → PREVIEW → CONFIRMED → SUBMITTING → OPEN / FILLED / PARTIAL / REJECTED / UNKNOWN_FREEZE

Guarantees:
  1. Idempotency Key Validation: Prevents duplicate order placement across network retries.
  2. Fail-Closed Unknown State: If a broker response is ambiguous (timeout, 504), freezes order
     state as UNKNOWN_FREEZE to block re-triggering until reconciliation confirms status.
  3. Pre-Trade Risk & Statutory Cost Verification: Computes STT, GST, and SEBI charges before confirmation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import math
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Literal, Optional

from config.paths import app_data_path
from engine.charges import calculate_transaction_charges
from engine.db_pool import SQLiteConnectionPool
from engine.modes import get_trading_mode
from engine.observability import new_correlation_id
from engine.security_audit import record_audit_event

logger = logging.getLogger("chanakya.order_lifecycle")

_ORDERS_POOL: Optional[SQLiteConnectionPool] = None
_ORDERS_POOL_LOCK = threading.Lock()

# ── Zero-Latency In-Memory Broker Funds Cache ──────────────────────────────
_FUNDS_CACHE: dict[str, tuple[float, Any]] = {}
_FUNDS_CACHE_LOCK = threading.Lock()
_FUNDS_CACHE_TTL = 5.0  # 5-second TTL window


def _resolve_broker_account_id(broker: Any) -> Optional[str]:
    """Resolve authenticated account/client identifier from broker adapter or profile."""
    if broker is None:
        return None
    acc = (
        getattr(broker, "account_id", None)
        or getattr(broker, "client_id", None)
        or getattr(broker, "user_id", None)
    )
    if not acc and hasattr(broker, "get_profile"):
        try:
            prof = broker.get_profile()
            acc = getattr(prof, "client_id", None) or getattr(prof, "account_id", None)
        except Exception:
            acc = None
    return str(acc).strip() if acc else None


def get_cached_broker_funds(broker: Any, max_age: float = 5.0) -> Any:
    """
    Sub-millisecond in-memory cache for broker available funds.
    Eliminates the 150-350ms synchronous HTTP round-trip on the hot order execution path.
    """
    account_key = str(
        getattr(broker, "account_id", None)
        or getattr(broker, "client_id", None)
        or getattr(broker, "name", "default")
    )
    now = time.monotonic()
    with _FUNDS_CACHE_LOCK:
        if account_key in _FUNDS_CACHE:
            ts, val = _FUNDS_CACHE[account_key]
            if (now - ts) <= max_age:
                return val

    # Fetch fresh funds from broker adapter
    funds = broker.get_funds()
    with _FUNDS_CACHE_LOCK:
        _FUNDS_CACHE[account_key] = (time.monotonic(), funds)
    return funds


def invalidate_funds_cache(account_key: Optional[str] = None) -> None:
    """Invalidate funds cache on order submission, fill, or cancellation."""
    with _FUNDS_CACHE_LOCK:
        if account_key:
            _FUNDS_CACHE.pop(account_key, None)
        else:
            _FUNDS_CACHE.clear()


def _get_db_path() -> Path:
    p = app_data_path("orders.db")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _get_orders_pool() -> SQLiteConnectionPool:
    global _ORDERS_POOL
    current_path = str(_get_db_path())
    if _ORDERS_POOL is None or _ORDERS_POOL._closed or _ORDERS_POOL.db_path != current_path:
        with _ORDERS_POOL_LOCK:
            if _ORDERS_POOL is None or _ORDERS_POOL._closed or _ORDERS_POOL.db_path != current_path:
                if _ORDERS_POOL and not _ORDERS_POOL._closed:
                    try:
                        _ORDERS_POOL.close()
                    except Exception as e_pool:
                        logger.debug(f"[order_lifecycle] Error closing old orders pool: {e_pool}")
                _ORDERS_POOL = SQLiteConnectionPool(current_path, max_conns=5)
    return _ORDERS_POOL


@contextmanager
def _get_orders_db() -> Generator[sqlite3.Connection, None, None]:
    with _get_orders_pool().acquire() as conn:
        yield conn


def close_orders_db() -> None:
    """Close all pooled connections for orders and clear schema-init cache."""
    global _ORDERS_POOL
    with _ORDERS_POOL_LOCK:
        if _ORDERS_POOL is not None:
            _ORDERS_POOL.close()
            _ORDERS_POOL = None
    with _ORDERS_SCHEMA_LOCK:
        _INITIALIZED_ORDER_DB_PATHS.clear()


_ORDERS_SCHEMA_LOCK = threading.Lock()
_INITIALIZED_ORDER_DB_PATHS: set[str] = set()
ORDER_SCHEMA_VERSION = 3


OrderStatus = Literal[
    "DRAFT",
    "PREVIEW",
    "PREVIEWED",
    "CONFIRMED",
    "USER_CONFIRMED",
    "SUBMITTING",
    "SUBMITTED_PAPER",
    "OPEN",
    "PARTIALLY_FILLED",
    "CARRIED_TO_CAS",
    "CANCEL_PENDING",
    "FILLED",
    "FILLED_PAPER",
    "CANCELLED",
    "REJECTED",
    "EXPIRED",
    "UNKNOWN_FREEZE",
]

TERMINAL_ORDER_STATES: frozenset[str] = frozenset(
    {"FILLED", "FILLED_PAPER", "CANCELLED", "REJECTED", "EXPIRED"}
)

_ORDER_TRANSITION_RANK: dict[str, int] = {
    "DRAFT": 0,
    "PREVIEW": 1,
    "PREVIEWED": 1,
    "CONFIRMED": 2,
    "USER_CONFIRMED": 2,
    "SUBMITTING": 3,
    "SUBMITTED_PAPER": 3,
    "UNKNOWN_FREEZE": 4,
    "OPEN": 5,
    "PARTIALLY_FILLED": 6,
    "CARRIED_TO_CAS": 7,
    "CANCEL_PENDING": 8,
    "FILLED": 10,
    "FILLED_PAPER": 10,
    "CANCELLED": 10,
    "REJECTED": 10,
    "EXPIRED": 10,
}


def is_valid_order_transition(current_status: Any, target_status: Any) -> bool:
    """Enforce monotonic OMS state transitions; terminal states can never regress."""
    curr = str(current_status or "").upper().strip()
    tgt = str(target_status or "").upper().strip()
    if not tgt:
        return False
    if not curr:
        return True
    if curr in TERMINAL_ORDER_STATES:
        # Terminal states cannot transition to any non-identical state (no regression)
        return curr == tgt
    if curr == "CARRIED_TO_CAS" and tgt == "PARTIALLY_FILLED":
        # Feb 2027 Phase 2 CAS carried-over order may receive partial auction fill
        return True
    curr_rank = _ORDER_TRANSITION_RANK.get(curr, -1)
    tgt_rank = _ORDER_TRANSITION_RANK.get(tgt, -1)
    if curr_rank < 0 or tgt_rank < 0:
        return True
    return tgt_rank >= curr_rank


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
    with _get_orders_db() as conn:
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
            if cur_status != tgt_status and not is_valid_order_transition(cur_status, tgt_status):
                conn.rollback()
                return False, dict(row)

            clauses = ["status = ?", "updated_at = ?"]
            params: list[Any] = [tgt_status, now_iso]

            if broker_order_id is not _UNSET:
                if broker_order_id is None:
                    clauses.append("broker_order_id = NULL")
                else:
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


OrderSide = Literal["BUY", "SELL"]
OrderType = Literal["MARKET", "LIMIT", "SL_LIMIT", "SL_MARKET"]
ProductType = Literal["CNC", "MIS", "NRML"]


def _generate_order_id(is_paper: bool = True) -> str:
    """Generate explicit mode-prefixed order ID. Never use fake broker names."""
    prefix = "PAPER" if is_paper else "LIVE"
    return f"{prefix}-{uuid.uuid4().hex[:16].upper()}"


@dataclass
class OrderIntent:
    order_id: str
    idempotency_key: str
    symbol: str
    side: OrderSide
    quantity: int
    price: float
    order_type: OrderType = "LIMIT"
    product: ProductType = "MIS"
    exchange: str = "NSE"
    segment: str = "EQUITY_INTRADAY"
    status: OrderStatus = "DRAFT"
    mode: str = "SIMULATE"
    preview_hash: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    broker_order_id: Optional[str] = None
    charges: dict[str, Any] = field(default_factory=dict)
    rejection_reason: Optional[str] = None
    stop_loss: Optional[float] = None
    target: Optional[float] = None
    auto_gtt_oco: bool = True
    gtt_order_id: Optional[str] = None
    filled_quantity: int = 0
    average_fill_price: Optional[float] = None
    last_sync_at: Optional[str] = None
    parent_order_id: Optional[str] = None
    slice_index: Optional[int] = None
    total_slices: Optional[int] = None
    episode_id: Optional[str] = None
    decision_version: int = 1
    rejection_code: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _migrate_orders_v1(conn: sqlite3.Connection) -> None:
    """Baseline operational ledger tables, indexes, and column upgrades."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders_ledger (
            order_id TEXT PRIMARY KEY,
            idempotency_key TEXT NOT NULL UNIQUE,
            symbol TEXT NOT NULL,
            exchange TEXT NOT NULL DEFAULT 'NSE',
            segment TEXT NOT NULL DEFAULT 'EQUITY_INTRADAY',
            side TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price REAL NOT NULL,
            order_type TEXT NOT NULL,
            product TEXT NOT NULL,
            status TEXT NOT NULL,
            mode TEXT NOT NULL,
            broker_order_id TEXT,
            charges_json TEXT,
            rejection_reason TEXT,
            preview_hash TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(orders_ledger)").fetchall()}
    if "exchange" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN exchange TEXT NOT NULL DEFAULT 'NSE'")
    if "segment" not in existing_cols:
        conn.execute(
            "ALTER TABLE orders_ledger ADD COLUMN segment TEXT NOT NULL DEFAULT 'EQUITY_INTRADAY'"
        )
    if "preview_hash" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN preview_hash TEXT")
    if "stop_loss" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN stop_loss REAL")
    if "target" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN target REAL")
    if "auto_gtt_oco" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN auto_gtt_oco INTEGER NOT NULL DEFAULT 1")
    if "gtt_order_id" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN gtt_order_id TEXT")
    if "ledger_status" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN ledger_status TEXT")
    if "ledger_error" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN ledger_error TEXT")
    if "account_id" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN account_id TEXT")
    if "filled_quantity" not in existing_cols:
        conn.execute(
            "ALTER TABLE orders_ledger ADD COLUMN filled_quantity INTEGER NOT NULL DEFAULT 0"
        )
    if "average_fill_price" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN average_fill_price REAL")
    if "last_sync_at" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN last_sync_at TEXT")
    if "parent_order_id" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN parent_order_id TEXT")
    if "slice_index" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN slice_index INTEGER")
    if "total_slices" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN total_slices INTEGER")
    if "protection_status" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN protection_status TEXT")
    if "protected_quantity" not in existing_cols:
        conn.execute(
            "ALTER TABLE orders_ledger ADD COLUMN protected_quantity INTEGER NOT NULL DEFAULT 0"
        )
    if "episode_id" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN episode_id TEXT")
    if "decision_version" not in existing_cols:
        conn.execute(
            "ALTER TABLE orders_ledger ADD COLUMN decision_version INTEGER NOT NULL DEFAULT 1"
        )
    if "rejection_code" not in existing_cols:
        conn.execute("ALTER TABLE orders_ledger ADD COLUMN rejection_code TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_risk_reservations (
            reservation_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            reserved_quantity INTEGER NOT NULL,
            reserved_cash REAL NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            episode_id TEXT,
            order_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_risk_res_acc_sym ON account_risk_reservations(account_id, symbol, status)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_idemp ON orders_ledger(idempotency_key)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders_ledger(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_parent ON orders_ledger(parent_order_id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS multi_leg_spreads (
            spread_id TEXT PRIMARY KEY,
            strategy_name TEXT NOT NULL,
            underlying TEXT NOT NULL,
            product TEXT NOT NULL,
            mode TEXT NOT NULL,
            account_id TEXT,
            status TEXT NOT NULL,
            net_fill_price REAL NOT NULL DEFAULT 0.0,
            unwind_performed INTEGER NOT NULL DEFAULT 0,
            legs_json TEXT NOT NULL,
            rejection_reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_spreads_status ON multi_leg_spreads(status, updated_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_account_status ON orders_ledger(account_id, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_broker_id ON orders_ledger(broker_order_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_events (
            event_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            correlation_id TEXT,
            broker_name TEXT,
            broker_order_id TEXT,
            payload_json TEXT NOT NULL,
            previous_hash TEXT,
            event_hash TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_order_events_order ON order_events(order_id, occurred_at)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger_cash_baselines (
            account_id TEXT PRIMARY KEY,
            opening_cash REAL NOT NULL,
            established_at TEXT NOT NULL,
            established_by TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS execution_fills (
            fill_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            broker_name TEXT NOT NULL,
            order_id TEXT NOT NULL,
            broker_order_id TEXT NOT NULL,
            broker_trade_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            exchange TEXT NOT NULL,
            segment TEXT NOT NULL,
            product TEXT NOT NULL DEFAULT 'MIS',
            side TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            fill_price REAL NOT NULL,
            fill_time TEXT NOT NULL,
            charges REAL NOT NULL DEFAULT 0.0,
            sequence_num INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE(account_id, broker_name, broker_trade_id)
        )
        """
    )
    existing_fill_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(execution_fills)").fetchall()
    }
    if "product" not in existing_fill_cols:
        conn.execute("ALTER TABLE execution_fills ADD COLUMN product TEXT NOT NULL DEFAULT 'MIS'")
    if "updated_at" not in existing_fill_cols:
        conn.execute("ALTER TABLE execution_fills ADD COLUMN updated_at TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_fills_account ON execution_fills(account_id)")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_fills_account_broker_trade ON execution_fills(account_id, broker_name, broker_trade_id)"
    )


def _migrate_orders_v2(conn: sqlite3.Connection) -> None:
    """Normalized Phase 1B B12 tables for MTM high-water tracking, risk breaches, and reconciliation."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS daily_mtm_snapshots (
            session_date TEXT NOT NULL,
            account_id TEXT NOT NULL,
            scope_key TEXT NOT NULL DEFAULT 'ACCOUNT',
            realized_pnl REAL NOT NULL DEFAULT 0.0,
            unrealized_pnl REAL NOT NULL DEFAULT 0.0,
            total_mtm REAL NOT NULL DEFAULT 0.0,
            high_water_mtm REAL NOT NULL DEFAULT 0.0,
            drawdown_from_peak REAL NOT NULL DEFAULT 0.0,
            tier_triggered TEXT,
            snapshot_at TEXT NOT NULL,
            metadata_json TEXT,
            PRIMARY KEY (session_date, account_id, scope_key)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS risk_breaches (
            breach_id TEXT PRIMARY KEY,
            session_date TEXT NOT NULL,
            tier TEXT NOT NULL,
            rule_code TEXT NOT NULL,
            scope_level TEXT NOT NULL,
            scope_key TEXT NOT NULL,
            action_taken TEXT NOT NULL,
            severity TEXT NOT NULL DEFAULT 'CRITICAL',
            metric_value REAL,
            threshold_value REAL,
            reason TEXT NOT NULL,
            metadata_json TEXT,
            occurred_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_risk_breaches_date ON risk_breaches(session_date, occurred_at)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reconciliation_logs (
            reconciliation_id TEXT PRIMARY KEY,
            correlation_id TEXT NOT NULL,
            broker_name TEXT NOT NULL,
            broker_account_id TEXT NOT NULL,
            status TEXT NOT NULL,
            is_reconciled INTEGER NOT NULL,
            broker_cash REAL,
            internal_cash REAL,
            cash_diff REAL,
            mismatches_count INTEGER NOT NULL DEFAULT 0,
            broker_snapshot_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_recon_logs_account ON reconciliation_logs(broker_account_id, recorded_at)"
    )


def _ensure_tco_mode_column(conn: sqlite3.Connection) -> None:
    """Idempotently ensure `execution_tco_logs.mode` and `sleeve_group` exist on legacy SQLite DBs."""
    cols = {
        str(r[1]).lower() for r in conn.execute("PRAGMA table_info(execution_tco_logs)").fetchall()
    }
    if cols and "mode" not in cols:
        conn.execute(
            "ALTER TABLE execution_tco_logs ADD COLUMN mode TEXT NOT NULL DEFAULT 'SHADOW'"
        )
    if cols and "sleeve_group" not in cols:
        conn.execute(
            "ALTER TABLE execution_tco_logs ADD COLUMN sleeve_group TEXT NOT NULL DEFAULT 'GG4_INDEX'"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tco_mode_acct_time ON execution_tco_logs(mode, account_id, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tco_sleeve_group_mode ON execution_tco_logs(sleeve_group, mode, account_id, recorded_at)"
    )


def _migrate_orders_v3(conn: sqlite3.Connection) -> None:
    """Phase 4 Execution TCO / Implementation Shortfall attribution ledger."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS execution_tco_logs (
            tco_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            account_id TEXT NOT NULL DEFAULT '',
            symbol TEXT NOT NULL,
            exchange TEXT NOT NULL DEFAULT 'NSE',
            segment TEXT NOT NULL,
            side TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            arrival_price REAL NOT NULL,
            fill_price REAL NOT NULL,
            slippage_bps REAL NOT NULL,
            slippage_inr REAL NOT NULL,
            brokerage_inr REAL NOT NULL,
            statutory_charges_inr REAL NOT NULL,
            total_tco_inr REAL NOT NULL,
            total_tco_bps REAL NOT NULL,
            broker_plan TEXT NOT NULL DEFAULT 'PRIME',
            routing_mode TEXT NOT NULL DEFAULT 'DIRECT_LIMIT',
            mode TEXT NOT NULL DEFAULT 'SHADOW',
            sleeve_group TEXT NOT NULL DEFAULT 'GG4_INDEX',
            recorded_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tco_symbol_time ON execution_tco_logs(symbol, recorded_at)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tco_order ON execution_tco_logs(order_id)")
    _ensure_tco_mode_column(conn)


def _init_orders_db():
    """Ensure the orders SQLite database matches ORDER_SCHEMA_VERSION once per DB path (no hot-path DDL)."""
    from engine.db_pool import apply_sqlite_migrations

    db_file = _get_db_path()
    current_path = str(db_file)
    if current_path in _INITIALIZED_ORDER_DB_PATHS and db_file.exists():
        return
    with _ORDERS_SCHEMA_LOCK:
        if current_path in _INITIALIZED_ORDER_DB_PATHS and db_file.exists():
            return
        with _get_orders_db() as conn:
            apply_sqlite_migrations(
                conn,
                {
                    1: _migrate_orders_v1,
                    2: _migrate_orders_v2,
                    3: _migrate_orders_v3,
                },
            )
            _ensure_tco_mode_column(conn)
            _INITIALIZED_ORDER_DB_PATHS.add(current_path)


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
    _init_orders_db()
    total_mtm = float(realized_pnl) + float(unrealized_pnl)
    now_iso = datetime.now(timezone.utc).isoformat()
    meta_json = json.dumps(metadata or {}, sort_keys=True, default=str)
    with _get_orders_db() as conn:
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
    _init_orders_db()
    breach_id = f"BR-{uuid.uuid4().hex[:16].upper()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    s_date = session_date or now_iso[:10]
    meta_json = json.dumps(metadata or {}, sort_keys=True, default=str)
    with _get_orders_db() as conn:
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
    _init_orders_db()
    rec_id = f"REC-{uuid.uuid4().hex[:16].upper()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_orders_db() as conn:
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
    _init_orders_db()
    with _get_orders_db() as conn:
        rows = conn.execute(
            "SELECT * FROM daily_mtm_snapshots ORDER BY snapshot_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(r) for r in rows]


def query_recent_risk_breaches(limit: int = 50) -> list[dict[str, Any]]:
    _init_orders_db()
    with _get_orders_db() as conn:
        rows = conn.execute(
            "SELECT * FROM risk_breaches ORDER BY occurred_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(r) for r in rows]


def query_recent_reconciliation_logs(limit: int = 20) -> list[dict[str, Any]]:
    _init_orders_db()
    with _get_orders_db() as conn:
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
    brokerage via `engine.charges.calculate_charges` (defaulting to Fyers Prime ₹15).
    """
    qty = abs(int(quantity))
    arr_px = float(arrival_price)
    fil_px = float(fill_price)
    if qty <= 0 or arr_px <= 0 or fil_px <= 0:
        raise ValueError(
            "record_execution_tco requires positive quantity, arrival_price, and fill_price"
        )

    side_u = "BUY" if str(side).upper().strip() in ("BUY", "LONG") else "SELL"
    seg_raw = str(segment or "EQUITY_INTRADAY").upper().strip()
    seg_norm = {
        "EQ": "EQUITY_INTRADAY",
        "EQUITY": "EQUITY_INTRADAY",
        "OPT": "OPTIONS",
        "FUT": "FUTURES",
    }.get(seg_raw, seg_raw)

    from config.constants import IST_ZONE
    from engine.charges import calculate_transaction_charges

    chg = calculate_transaction_charges(
        price=fil_px,
        quantity=qty,
        segment=seg_norm,  # type: ignore[arg-type]
        side=side_u,  # type: ignore[arg-type]
        exchange=exchange,
        broker=broker,
        broker_plan=broker_plan,
        trade_date=datetime.now(IST_ZONE).date(),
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

    _init_orders_db()
    tco_id = f"TCO-{uuid.uuid4().hex[:16].upper()}"
    now_iso = recorded_at or datetime.now(timezone.utc).isoformat()
    mode_u = str(mode or "SHADOW").upper().strip() or "SHADOW"
    rm_u = str(routing_mode or "DIRECT_LIMIT").upper().strip()
    sg_u = _infer_tco_sleeve_group(str(symbol), rm_u, sleeve_group)
    with _get_orders_db() as conn:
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
                str(symbol).upper().strip(),
                str(exchange or "NSE").upper().strip(),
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
    _init_orders_db()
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
    with _get_orders_db() as conn:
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
    return {
        "trade_count": n,
        "total_notional_inr": round(total_notional, 2),
        "total_slippage_inr": total_slip,
        "total_brokerage_inr": total_brok,
        "total_statutory_inr": total_stat,
        "total_tco_inr": total_tco,
        "avg_slippage_bps": round(sum(float(r["slippage_bps"]) for r in records) / n, 2),
        "avg_total_tco_bps": round(sum(float(r["total_tco_bps"]) for r in records) / n, 2),
        "records": records,
    }


def get_execution_tco_breakdown(*, account_id: Optional[str] = None) -> dict[str, int]:
    """Return non-mutating row counts across GG4 live PAPER, REPLAY, and legacy/non-GG4 TCO logs."""
    _init_orders_db()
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
    with _get_orders_db() as conn:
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
        _init_orders_db()
        occurred_at = datetime.now(timezone.utc).isoformat()
        body = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"), default=str)
        with _get_orders_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT event_hash FROM order_events WHERE order_id = ? ORDER BY occurred_at DESC LIMIT 1",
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


def _resolve_order_instrument(symbol: str, product: ProductType):
    """Resolve the only exchange and segment allowed for an order intent."""
    from market.instrument_master import get_verified_contract, is_derivative_query
    from market.instruments import resolve_canonical_instrument

    if is_derivative_query(symbol):
        contract = get_verified_contract(symbol)
        if not contract:
            raise ValueError(
                "Derivative orders require a current provider-verified instrument master record. "
                "Static lot/tick assumptions are not allowed."
            )
        segment = (
            "OPTIONS"
            if str(contract["provider_symbol"]).upper().endswith(("CE", "PE"))
            else "FUTURES"
        )
        return None, str(contract["exchange"]), segment

    inst = resolve_canonical_instrument(symbol)
    if inst.segment == "EQUITY":
        segment = "EQUITY_DELIVERY" if product == "CNC" else "EQUITY_INTRADAY"
    elif inst.segment == "COMMODITY":
        segment = "COMMODITY"
    elif inst.segment == "CURRENCY":
        segment = "CURRENCY"
    elif inst.segment == "FNO" or inst.instrument_type in ("OPTION", "FUTURE"):
        segment = "OPTIONS" if inst.instrument_type == "OPTION" else "FUTURES"
    else:
        segment = inst.segment
    return inst, inst.exchange, segment


def _validate_preview_inputs(
    symbol: str,
    side: str,
    quantity: int,
    price: float,
    order_type: str,
    product: str,
) -> None:
    """Defend the lifecycle boundary for callers that bypass the HTTP schema."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    if side not in ("BUY", "SELL"):
        raise ValueError(f"Unsupported side: {side!r}")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValueError("quantity must be a positive integer")
    if (
        isinstance(price, bool)
        or not isinstance(price, (int, float))
        or not math.isfinite(price)
        or price <= 0
    ):
        raise ValueError("price must be a finite positive number")
    if order_type not in ("MARKET", "LIMIT", "SL_LIMIT", "SL_MARKET"):
        raise ValueError(f"Unsupported order_type: {order_type!r}")
    if product not in ("CNC", "MIS", "NRML"):
        raise ValueError(f"Unsupported product: {product!r}")


def _compute_order_preview_hash(
    *,
    exchange: str,
    symbol: str,
    segment: str,
    side: str,
    quantity: int,
    price: float,
    order_type: str,
    product: str,
    mode: str,
    account_id: str,
    trigger_price: Optional[float] = None,
    stop_loss: Optional[float] = None,
    target: Optional[float] = None,
    no_chase_boundary: Optional[float] = None,
    episode_id: Optional[str] = None,
    decision_version: int = 1,
    auto_gtt_oco: bool = True,
) -> str:
    """Single canonical preview-hash builder shared across preview and execution."""
    canonical_str = (
        f"{exchange}:{symbol.upper()}:{segment}:{side}:"
        f"{quantity}:{float(price):.4f}:{order_type}:{product}:{mode}:{account_id}"
        + (f":trig_{float(trigger_price):.4f}" if trigger_price is not None else "")
        + (f":sl_{float(stop_loss):.4f}" if stop_loss is not None else "")
        + (f":tgt_{float(target):.4f}" if target is not None else "")
        + (
            f":nc_{float(no_chase_boundary):.4f}"
            if no_chase_boundary is not None and float(no_chase_boundary) > 0
            else ""
        )
        + (f":ep_{episode_id}" if episode_id else "")
        + (f":dv_{int(decision_version)}" if episode_id or int(decision_version or 1) != 1 else "")
        + f":gtt_{int(bool(auto_gtt_oco))}"
    )
    return hashlib.sha256(canonical_str.encode()).hexdigest()


def _intent_from_ledger_row(row: sqlite3.Row | dict[str, Any], expected_hash: str) -> OrderIntent:
    """Return a typed intent while refusing legacy or mismatched idempotency records."""
    d = dict(row)
    if not d.get("preview_hash"):
        raise ValueError(
            f"Order {d['order_id']} has no immutable preview hash and cannot be reused."
        )
    if d["preview_hash"] != expected_hash:
        raise ValueError(
            f"Idempotency key '{d['idempotency_key']}' matches an existing order with mismatched parameters."
        )
    return OrderIntent(
        order_id=d["order_id"],
        idempotency_key=d["idempotency_key"],
        symbol=d["symbol"],
        exchange=d["exchange"],
        segment=d["segment"],
        side=d["side"],  # type: ignore[arg-type]
        quantity=d["quantity"],
        price=d["price"],
        order_type=d["order_type"],  # type: ignore[arg-type]
        product=d["product"],  # type: ignore[arg-type]
        status=d["status"],  # type: ignore[arg-type]
        mode=d["mode"],
        broker_order_id=d["broker_order_id"],
        charges=json.loads(d["charges_json"] or "{}"),
        rejection_reason=d["rejection_reason"],
        preview_hash=d["preview_hash"],
        stop_loss=d.get("stop_loss"),
        target=d.get("target"),
        auto_gtt_oco=bool(d.get("auto_gtt_oco", 1)),
        gtt_order_id=d.get("gtt_order_id"),
        created_at=d["created_at"],
        updated_at=d["updated_at"],
        filled_quantity=int(d.get("filled_quantity", 0) or 0),
        average_fill_price=float(d["average_fill_price"]) if d.get("average_fill_price") else None,
        last_sync_at=d.get("last_sync_at"),
        parent_order_id=d.get("parent_order_id"),
        slice_index=d.get("slice_index"),
        total_slices=d.get("total_slices"),
        episode_id=d.get("episode_id"),
        decision_version=int(d.get("decision_version") or 1),
        rejection_code=d.get("rejection_code"),
    )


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
    _init_orders_db()
    clean_acc = str(account_id or "").strip()
    clean_sym = str(symbol or "").upper().strip()
    eff_lot = max(1, int(lot_size or 1))

    with _get_orders_db() as conn:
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
    _init_orders_db()
    clean_acc = str(account_id or "").strip()
    clean_sym = str(symbol or "").upper().strip()
    side_u = str(side or "").upper().strip()
    qty_i = int(quantity or 0)
    eff_lot = max(1, int(lot_size or 1))
    if not clean_acc or not clean_sym or qty_i <= 0 or side_u not in ("BUY", "SELL"):
        raise ValueError("Invalid reservation parameters")

    now_iso = datetime.now(timezone.utc).isoformat()
    res_id = f"RES-{uuid.uuid4().hex[:16]}"
    with _get_orders_db() as conn:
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


def preview_order_intent(
    symbol: str,
    side: OrderSide,
    quantity: int,
    price: float,
    order_type: OrderType = "LIMIT",
    product: ProductType = "MIS",
    idempotency_key: Optional[str] = None,
    *,
    exchange: Optional[str] = None,
    segment: Optional[str] = None,
    no_chase_boundary: Optional[float] = None,
    stop_loss: Optional[float] = None,
    target: Optional[float] = None,
    trigger_price: Optional[float] = None,
    auto_gtt_oco: bool = True,
    allow_override: bool = False,
    double_confirmed: bool = False,
    episode_id: Optional[str] = None,
    decision_version: int = 1,
    account_id: Optional[str] = None,
) -> OrderIntent:
    """
    Generate an order preview with statutory Indian charges, concurrency-safe idempotency check,
    authoritative multi-asset instrument resolution, and explicit PAPER-/LIVE- order ID prefix.

    Exchange and segment are resolved authoritatively from symbol metadata.
    Explicit direct-call values must match that resolution; conflicting values
    are rejected rather than silently rewritten.
    """
    _init_orders_db()
    _validate_preview_inputs(symbol, side, quantity, price, order_type, product)
    from engine.risk_limits import risk_limits, RiskLimitError

    try:
        risk_limits.check(
            symbol=symbol,
            action=side,
            quantity=quantity,
            price=price,
            allow_override=(allow_override or double_confirmed),
        )
    except RiskLimitError as rle:
        raise ValueError(f"Order intent violates risk limits: {rle}") from rle
    if trigger_price is not None:
        if (
            isinstance(trigger_price, bool)
            or not isinstance(trigger_price, (int, float))
            or not math.isfinite(trigger_price)
            or trigger_price <= 0
        ):
            raise ValueError("trigger_price must be a finite positive number")
        trigger_price = float(trigger_price)
    elif order_type in ("SL_LIMIT", "SL_MARKET"):
        trigger_price = float(price)

    if stop_loss is not None:
        if (
            isinstance(stop_loss, bool)
            or not isinstance(stop_loss, (int, float))
            or not math.isfinite(stop_loss)
            or stop_loss <= 0
        ):
            raise ValueError("stop_loss must be a finite positive number")
        stop_loss = float(stop_loss)
        if side == "BUY" and stop_loss >= price:
            raise ValueError(
                f"Stop loss (₹{stop_loss:.2f}) must be strictly below order price (₹{price:.2f}) for BUY orders."
            )
        elif side == "SELL" and stop_loss <= price:
            raise ValueError(
                f"Stop loss (₹{stop_loss:.2f}) must be strictly above order price (₹{price:.2f}) for SELL orders."
            )

    if target is not None:
        if (
            isinstance(target, bool)
            or not isinstance(target, (int, float))
            or not math.isfinite(target)
            or target <= 0
        ):
            raise ValueError("target must be a finite positive number")
        target = float(target)
        if side == "BUY" and target <= price:
            raise ValueError(
                f"Target (₹{target:.2f}) must be strictly above order price (₹{price:.2f}) for BUY orders."
            )
        elif side == "SELL" and target >= price:
            raise ValueError(
                f"Target (₹{target:.2f}) must be strictly below order price (₹{price:.2f}) for SELL orders."
            )
    _, resolved_exchange, resolved_segment = _resolve_order_instrument(symbol, product)

    if exchange is not None and exchange.upper() != resolved_exchange:
        raise ValueError(
            f"exchange override {exchange!r} conflicts with canonical exchange {resolved_exchange!r}"
        )
    if segment is not None and segment.upper() != resolved_segment:
        raise ValueError(
            f"segment override {segment!r} conflicts with canonical segment {resolved_segment!r}"
        )

    mode_info = get_trading_mode()
    mode_name = mode_info.mode.name
    is_paper = not mode_info.is_execute

    if mode_info.is_execute and not idempotency_key:
        raise ValueError("idempotency_key is required for live order preview")

    # For non-live orders without client key, generate random UUID to allow distinct intentional orders
    idemp = idempotency_key or f"IDEMP-{uuid.uuid4().hex}"

    _resolved_acc = account_id or (
        "SIMULATED_PAPER_ACCOUNT"
        if is_paper
        else (os.environ.get("BROKER_ACCOUNT_ID") or "LIVE_ACCOUNT")
    )

    # Canonical request string that cryptographically binds ALL structural parameters, active mode,
    # signal episode boundaries, account, and protections (EXEC-17)
    computed_preview_hash = _compute_order_preview_hash(
        exchange=resolved_exchange,
        symbol=symbol.upper(),
        segment=resolved_segment,
        side=side,
        quantity=quantity,
        price=price,
        order_type=order_type,
        product=product,
        mode=mode_name,
        account_id=_resolved_acc,
        trigger_price=trigger_price,
        stop_loss=stop_loss,
        target=target,
        no_chase_boundary=no_chase_boundary,
        episode_id=episode_id,
        decision_version=decision_version,
        auto_gtt_oco=auto_gtt_oco,
    )

    from brokers.session import get_execution_broker_key

    exec_key = get_execution_broker_key() or "fyers"
    is_zero_brokerage = exec_key.lower() == "flattrade"
    active_plan = (
        os.environ.get("FYERS_PLAN", "PRIME").upper() if exec_key.lower() == "fyers" else None
    )

    charges = calculate_transaction_charges(
        price=price,
        quantity=quantity,
        segment=resolved_segment,  # type: ignore
        side=side,  # type: ignore
        broker_flat_fee=0.0 if is_zero_brokerage else None,
        brokerage_rate=0.0 if is_zero_brokerage else None,
        exchange=resolved_exchange,
        broker=exec_key,
        broker_plan=active_plan,
    )
    charges_dict = charges.to_dict()
    charges_dict["execution_broker"] = exec_key
    charges_dict["is_zero_brokerage"] = is_zero_brokerage
    if is_zero_brokerage:
        charges_dict["brokerage_savings"] = 20.0
    if trigger_price is not None:
        charges_dict["trigger_price"] = float(trigger_price)
    if no_chase_boundary is not None and no_chase_boundary > 0:
        charges_dict["no_chase_boundary"] = float(no_chase_boundary)

    try:
        from market.order_book import get_depth_book

        clean_sym = (
            symbol.replace("NSE:", "")
            .replace("BSE:", "")
            .replace("NFO:", "")
            .replace("MCX:", "")
            .strip()
            .upper()
        )
        book = get_depth_book(clean_sym)
        if (side.upper() == "BUY" and book.best_ask > 0) or (
            side.upper() == "SELL" and book.best_bid > 0
        ):
            sweep_res = book.simulate_sweep(side=side, quantity=quantity)
            charges_dict["slippage_model"] = sweep_res
            slip_bps = float(sweep_res.get("slippage_bps", 0.0) or 0.0)
            if slip_bps >= 50.0:
                charges_dict["slippage_warning"] = (
                    f"High Slippage Hazard: Sweeping order book incurs {slip_bps:.0f} bps "
                    f"({slip_bps / 100:.2f}%) adverse price impact. Recommend LIMIT order."
                )
            if not sweep_res.get("is_fully_fillable", True):
                charges_dict["liquidity_warning"] = (
                    f"Thin Book Liquidity Warning: Requested {quantity} units exceeds visible depth "
                    f"(shortfall: {sweep_res.get('unfilled_qty')} units). High partial fill risk."
                )
            imbalance = book.get_imbalance()
            if side.upper() == "BUY" and imbalance < -0.65:
                charges_dict["orderbook_imbalance_warning"] = (
                    f"Institutional Ask Wall Warning: Order book is heavily supply-skewed "
                    f"(imbalance: {imbalance:.2f}). Aggressive buyers risk getting trapped into absorption."
                )
            elif side.upper() == "SELL" and imbalance > 0.65:
                charges_dict["orderbook_imbalance_warning"] = (
                    f"Institutional Bid Wall Warning: Order book is heavily demand-skewed "
                    f"(imbalance: {imbalance:.2f}). Aggressive sellers risk getting trapped into absorption."
                )

        if no_chase_boundary is not None and no_chase_boundary > 0:
            charges_dict["no_chase_boundary"] = float(no_chase_boundary)
            sweep_vwap = sweep_res.get("sweep_vwap") if sweep_res else None
            if sweep_vwap:
                charges_dict["depth_sweep_vwap"] = float(sweep_vwap)

            if side.upper() == "BUY":
                if sweep_vwap and sweep_vwap > no_chase_boundary:
                    charges_dict["no_chase_violation"] = (
                        f"FOMO Depth Sweep Violation: Simulated fill VWAP ₹{sweep_vwap:,.2f} sweeps past "
                        f"no-chase boundary ₹{no_chase_boundary:,.2f} (best ask was ₹{book.best_ask:,.2f}, "
                        f"slippage: {charges_dict.get('orderbook_slippage_pct', 0.0):.2f}%)."
                    )
                elif book.best_ask > 0 and book.best_ask > no_chase_boundary:
                    charges_dict["no_chase_violation"] = (
                        f"FOMO Violation: Best ask ₹{book.best_ask:,.2f} already exceeds "
                        f"no-chase boundary ₹{no_chase_boundary:,.2f}."
                    )
            elif side.upper() == "SELL":
                if sweep_vwap and sweep_vwap < no_chase_boundary:
                    charges_dict["no_chase_violation"] = (
                        f"FOMO Depth Sweep Violation: Simulated fill VWAP ₹{sweep_vwap:,.2f} sweeps below "
                        f"no-chase boundary ₹{no_chase_boundary:,.2f} (best bid was ₹{book.best_bid:,.2f}, "
                        f"slippage: {charges_dict.get('orderbook_slippage_pct', 0.0):.2f}%)."
                    )
                elif book.best_bid > 0 and book.best_bid < no_chase_boundary:
                    charges_dict["no_chase_violation"] = (
                        f"FOMO Violation: Best bid ₹{book.best_bid:,.2f} already below "
                        f"no-chase boundary ₹{no_chase_boundary:,.2f}."
                    )
    except Exception as e_sweep:
        logger.debug(f"[order_lifecycle] Depth sweep modeling skipped for {symbol}: {e_sweep}")

    # Exchange Order Quantity Freeze Limit Check
    try:
        from engine.smart_order_router import get_exchange_freeze_limit

        qualified_symbol = symbol if ":" in str(symbol) else f"{resolved_exchange}:{symbol}"
        freeze_limit = get_exchange_freeze_limit(qualified_symbol, segment=resolved_segment)
        if quantity > freeze_limit:
            num_tranches = math.ceil(quantity / freeze_limit)
            charges_dict["freeze_limit"] = freeze_limit
            charges_dict["freeze_warning"] = (
                f"Exchange Freeze Slicer: Quantity {quantity} exceeds single-order limit ({freeze_limit}). "
                f"Will be automatically executed across {num_tranches} child tranches."
            )
            charges_dict["sliced_execution_required"] = True
            charges_dict["suggested_tranches"] = num_tranches
    except Exception as e_fz:
        logger.debug(f"[order_lifecycle] Freeze limit check skipped for {symbol}: {e_fz}")

    intent = OrderIntent(
        order_id=_generate_order_id(is_paper=is_paper),
        symbol=symbol.upper(),
        exchange=resolved_exchange,
        segment=resolved_segment,
        side=side,
        quantity=quantity,
        price=price,
        order_type=order_type,
        product=product,
        idempotency_key=idemp,
        status="PREVIEW",
        mode=mode_name,
        preview_hash=computed_preview_hash,
        charges=charges_dict,
        stop_loss=stop_loss,
        target=target,
        auto_gtt_oco=auto_gtt_oco,
        episode_id=episode_id,
        decision_version=int(decision_version or 1),
    )

    # Concurrency-safe atomic insert: INSERT ... ON CONFLICT(idempotency_key) DO NOTHING
    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            INSERT INTO orders_ledger (
                order_id, idempotency_key, symbol, exchange, segment, side, quantity, price,
                order_type, product, status, mode, broker_order_id, charges_json,
                rejection_reason, preview_hash, stop_loss, target, auto_gtt_oco, gtt_order_id,
                created_at, updated_at, account_id, episode_id, decision_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(idempotency_key) DO NOTHING
            """,
            (
                intent.order_id,
                intent.idempotency_key,
                intent.symbol,
                intent.exchange,
                intent.segment,
                intent.side,
                intent.quantity,
                intent.price,
                intent.order_type,
                intent.product,
                intent.status,
                intent.mode,
                intent.broker_order_id,
                json.dumps(intent.charges),
                intent.rejection_reason,
                intent.preview_hash,
                intent.stop_loss,
                intent.target,
                1 if intent.auto_gtt_oco else 0,
                intent.gtt_order_id,
                now_iso,
                now_iso,
                _resolved_acc,
                episode_id,
                int(decision_version or 1),
            ),
        )
        conn.commit()
        if cursor.rowcount == 0:
            conn.row_factory = sqlite3.Row
            existing = conn.execute(
                "SELECT * FROM orders_ledger WHERE idempotency_key = ?", (idemp,)
            ).fetchone()
            if not existing:
                raise RuntimeError("Idempotency conflict could not be resolved; retry the preview.")
            existing_data = dict(existing)
            if existing_data["mode"] != mode_name:
                raise PermissionError(
                    f"Idempotency key '{idemp}' was created under mode {existing_data['mode']}, "
                    f"but active mode is {mode_name}. Cross-mode order intent reuse is prohibited."
                )
            return _intent_from_ledger_row(existing_data, computed_preview_hash)

        # Authoritatively re-read the row (either just inserted or previously existing)
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE idempotency_key = ?", (idemp,)
        ).fetchone()
        if not row:
            raise RuntimeError(
                f"Failed to persist or fetch order intent for idempotency key '{idemp}'."
            )
        d = dict(row)

    if d["mode"] != mode_name:
        raise PermissionError(
            f"Idempotency key '{idemp}' was created under mode {d['mode']}, but active mode is {mode_name}. "
            "Cross-mode order intent reuse is strictly prohibited."
        )
    saved_intent = _intent_from_ledger_row(d, computed_preview_hash)

    record_audit_event(
        event_type="ORDER_PREVIEW_GENERATED",
        mode=saved_intent.mode,
        actor="SYSTEM",
        details={
            "order_id": saved_intent.order_id,
            "symbol": saved_intent.symbol,
            "exchange": saved_intent.exchange,
            "segment": saved_intent.segment,
            "side": saved_intent.side,
            "qty": saved_intent.quantity,
            "preview_hash": saved_intent.preview_hash,
        },
    )
    _record_order_event(
        saved_intent.order_id,
        "PREVIEW_GENERATED",
        payload={
            "status": saved_intent.status,
            "mode": saved_intent.mode,
            "preview_hash": saved_intent.preview_hash,
        },
    )

    return saved_intent


def confirm_order_intent(order_id: str, preview_hash: str) -> OrderIntent:
    """
    Transition a PREVIEW order to CONFIRMED state with mode and preview hash validation.
    """
    _init_orders_db()
    mode_info = get_trading_mode()
    now_iso = datetime.now(timezone.utc).isoformat()

    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM orders_ledger WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            raise ValueError(f"Order {order_id} not found.")
        d = dict(row)

        if not preview_hash or d.get("preview_hash") != preview_hash:
            raise ValueError("Order preview hash does not match the server-generated intent.")

        if d["mode"] != mode_info.mode.name:
            raise PermissionError(
                f"Order {order_id} was generated in {d['mode']} mode but confirmation was attempted in "
                f"{mode_info.mode.name} mode. Cross-mode confirmation is strictly prohibited."
            )

        if d["status"] == "CONFIRMED":
            return _row_to_intent(d)

        if d["status"] != "PREVIEW":
            raise ValueError(
                f"Order {order_id} cannot be confirmed because current status is '{d['status']}'."
            )

        # 60-Second Preview TTL Staleness Guard (EXEC-18: Fail-closed on missing/unparseable created_at)
        created_at_val = d.get("created_at")
        if not created_at_val or not isinstance(created_at_val, str):
            raise ValueError(
                f"Order preview {order_id} has missing or invalid created_at timestamp. Failing closed."
            )
        try:
            if created_at_val.endswith("Z"):
                created_dt = datetime.fromisoformat(created_at_val.replace("Z", "+00:00"))
            elif "+" in created_at_val or ("-" in created_at_val[10:]):
                created_dt = datetime.fromisoformat(created_at_val)
            else:
                created_dt = datetime.fromisoformat(created_at_val).replace(tzinfo=timezone.utc)
            age_sec = (datetime.now(timezone.utc) - created_dt).total_seconds()
            if age_sec > 60.0:
                raise TimeoutError(
                    f"Order preview {order_id} has expired (age: {age_sec:.1f}s > 60.0s TTL). "
                    "Re-generate order preview to prevent stale price slippage."
                )
        except TimeoutError:
            raise
        except Exception as exc:
            raise ValueError(
                f"Order preview {order_id} has unparseable created_at timestamp '{created_at_val}': {exc}. Failing closed."
            )

        cursor = conn.execute(
            """
            UPDATE orders_ledger
            SET status = 'CONFIRMED', updated_at = ?
            WHERE order_id = ? AND status = 'PREVIEW' AND mode = ?
            """,
            (now_iso, order_id, mode_info.mode.name),
        )
        conn.commit()
        if cursor.rowcount == 0:
            raise ValueError(f"Concurrent state conflict confirming order {order_id}.")

        updated_row = conn.execute(
            "SELECT * FROM orders_ledger WHERE order_id = ?", (order_id,)
        ).fetchone()
        confirmed = _row_to_intent(dict(updated_row))
    _record_order_event(order_id, "CONFIRMED", payload={"status": confirmed.status})
    return confirmed


def submit_simulated_order_intent(
    *,
    symbol: str,
    side: OrderSide,
    quantity: int,
    price: float,
    order_type: OrderType = "LIMIT",
    product: ProductType = "MIS",
    trigger_price: Optional[float] = None,
    stop_loss: Optional[float] = None,
    target: Optional[float] = None,
    auto_gtt_oco: bool = False,
) -> OrderIntent:
    """Create, confirm, and execute one order only through the simulated OMS.

    Legacy CLI surfaces use this adapter instead of calling a configured broker
    directly. It deliberately has no live mode path and requires an explicit
    positive reference price even for MARKET orders so the ledger never records
    an unpriced intention as an execution decision.
    """
    mode_info = get_trading_mode()
    if mode_info.mode.name != "SIMULATE":
        raise PermissionError(
            "This entry point only supports SIMULATE mode. Use the authenticated order ticket "
            "for any live order; direct CLI broker placement is disabled."
        )
    if (
        not isinstance(price, (int, float))
        or isinstance(price, bool)
        or not math.isfinite(price)
        or price <= 0
    ):
        raise ValueError("A finite positive reference price is required for a simulated order.")

    preview = preview_order_intent(
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=float(price),
        order_type=order_type,
        product=product,
        trigger_price=trigger_price,
        stop_loss=stop_loss,
        target=target,
        auto_gtt_oco=auto_gtt_oco,
    )
    confirmed = confirm_order_intent(preview.order_id, preview.preview_hash or "")
    return execute_order_intent(confirmed.order_id)


def cancel_order_intent(order_id: str) -> dict[str, Any]:
    """Request cancellation only for an order owned by the persisted OMS.

    Broker acknowledgement means the request was accepted, not that the order
    is canceled. The durable state stays CANCEL_PENDING until a subsequent
    broker snapshot confirms cancellation.
    """
    from brokers.session import get_execution_broker
    from engine.modes import assert_live_execution_allowed

    mode = get_trading_mode().mode.name
    if mode == "OBSERVE":
        raise PermissionError("Order cancellation is unavailable in OBSERVE mode.")
    if mode == "EXECUTE":
        assert_live_execution_allowed()
        raise PermissionError(
            "Live OMS cancellation is disabled until orders are bound to a verified broker account. "
            "Use the broker's order screen, then reconcile before retrying."
        )

    _init_orders_db()
    now = datetime.now(timezone.utc).isoformat()
    with _get_orders_pool().transaction() as conn:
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
    with _get_orders_pool().transaction() as conn:
        conn.execute(
            "UPDATE orders_ledger SET status=?, updated_at=? WHERE order_id=? AND status='CANCEL_PENDING'",
            (final_status, datetime.now(timezone.utc).isoformat(), order["order_id"]),
        )
    _record_order_event(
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


def _row_to_intent(d: dict) -> OrderIntent:
    return OrderIntent(
        order_id=d["order_id"],
        idempotency_key=d["idempotency_key"],
        symbol=d["symbol"],
        exchange=d.get("exchange", "NSE"),
        segment=d.get("segment", "EQUITY_INTRADAY"),
        side=d["side"],  # type: ignore
        quantity=d["quantity"],
        price=d["price"],
        order_type=d["order_type"],  # type: ignore
        product=d["product"],  # type: ignore
        status=d["status"],  # type: ignore
        mode=d["mode"],
        broker_order_id=d.get("broker_order_id"),
        charges=json.loads(d.get("charges_json") or "{}"),
        rejection_reason=d.get("rejection_reason"),
        preview_hash=d.get("preview_hash"),
        stop_loss=d.get("stop_loss"),
        target=d.get("target"),
        auto_gtt_oco=bool(d.get("auto_gtt_oco", 1)),
        gtt_order_id=d.get("gtt_order_id"),
        created_at=d.get("created_at"),
        updated_at=d.get("updated_at"),
        filled_quantity=int(d.get("filled_quantity", 0) or 0),
        average_fill_price=float(d["average_fill_price"]) if d.get("average_fill_price") else None,
        last_sync_at=d.get("last_sync_at"),
        parent_order_id=d.get("parent_order_id"),
        slice_index=d.get("slice_index"),
        total_slices=d.get("total_slices"),
    )


def get_order_intent(order_id: str) -> Optional[OrderIntent]:
    """Retrieve an order intent by its order_id from the ledger."""
    _init_orders_db()
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE order_id = ? OR broker_order_id = ? LIMIT 1",
            (order_id, order_id),
        ).fetchone()
        if not row:
            return None
        return _row_to_intent(dict(row))


def get_child_orders(parent_order_id: str) -> list[OrderIntent]:
    """Retrieve all child tranche order intents for a given parent_order_id, sorted by slice_index."""
    _init_orders_db()
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM orders_ledger WHERE parent_order_id = ? ORDER BY slice_index ASC",
            (parent_order_id,),
        ).fetchall()
        return [_row_to_intent(dict(r)) for r in rows]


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
    if any(s in ("SUBMITTING", "UNKNOWN_FREEZE") for s in statuses):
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


_emergency_lockout_until: Optional[float] = None


def is_emergency_lockout_active() -> tuple[bool, float]:
    """Check if emergency circuit breaker lockout is currently active."""
    global _emergency_lockout_until
    if _emergency_lockout_until is None:
        return False, 0.0
    now = time.time()
    if now < _emergency_lockout_until:
        return True, _emergency_lockout_until - now
    _emergency_lockout_until = None
    return False, 0.0


def set_emergency_lockout(duration_seconds: float = 3600.0) -> float:
    """Set emergency cooling-off lockout period (default 60 minutes)."""
    global _emergency_lockout_until
    _emergency_lockout_until = time.time() + duration_seconds
    return _emergency_lockout_until


def clear_emergency_lockout() -> None:
    """Clear emergency cooling-off lockout."""
    global _emergency_lockout_until
    _emergency_lockout_until = None


def execute_order_intent(order_id: str, *, allow_override: bool = False) -> OrderIntent:
    """
    Transition a server-CONFIRMED order into execution.

    P0 Safety & Guardrail Contracts:
      1. Cross-Mode Protection: Refuses execution if current global runtime mode does not
         match the exact mode in which the preview was generated. Prevents paper previews
         from executing live capital upon mode switch.
      2. Anti-Replay & State Guard: Only permits orders in CONFIRMED state.
         Re-execution of terminal (FILLED, REJECTED, UNKNOWN_FREEZE) or in-flight orders raises ValueError.
      3. Single Atomic Transition: Performs an atomic DB status lock (CONFIRMED -> SUBMITTING)
         bound to active mode to guarantee exactly-once execution even under concurrent dispatches.
      4. Preview Hash Integrity: Cryptographically verifies stored preview_hash against canonical
         recomputed parameters before initiating any broker submission.
      6. Fail-Closed Live OMS: Live execution requires ALLOW_LIVE_TRADING=1, fresh quote context,
         passing pretrade risk gates, and never fabricates mock orders or IDs on timeout.
    """
    _init_orders_db()
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute("SELECT * FROM orders_ledger WHERE order_id = ?", (order_id,))
        row = cursor.fetchone()
        if not row:
            raise ValueError(f"Order {order_id} not found.")

        d = dict(row)

    from engine.observability import reset_correlation_context, set_correlation_context

    _corr_tokens = set_correlation_context(
        correlation_id=d.get("correlation_id") or order_id,
        symbol=d.get("symbol"),
    )
    try:
        return _execute_order_intent_body(order_id, d=d, allow_override=allow_override)
    finally:
        reset_correlation_context(_corr_tokens)


def _execute_order_intent_body(
    order_id: str, *, d: dict[str, Any], allow_override: bool = False
) -> OrderIntent:

    from engine.risk_limits import risk_limits, RiskLimitError

    try:
        risk_limits.check(
            symbol=d["symbol"],
            action=d["side"],
            quantity=int(d["quantity"]),
            price=float(d["price"]),
            allow_override=allow_override,
            execution_mode=d.get("mode"),
        )
    except RiskLimitError as rle:
        raise PermissionError(f"Order execution violates risk limits: {rle}") from rle

    # ── Emergency Circuit Breaker Lockout Check ────────────────────────────
    is_locked, remaining_sec = is_emergency_lockout_active()
    if is_locked:
        raise PermissionError(
            f"Emergency circuit breaker lockout active ({remaining_sec:.0f}s remaining). "
            f"New order execution blocked to preserve capital."
        )

    mode_info = get_trading_mode()
    now_iso = datetime.now(timezone.utc).isoformat()

    # ── P0 Invariant 1: Cross-Mode Protection ──────────────────────────────
    if d["mode"] != mode_info.mode.name:
        raise PermissionError(
            f"Order {order_id} was generated in {d['mode']} mode but execution was attempted in "
            f"{mode_info.mode.name} mode. Cross-mode order execution is strictly prohibited."
        )

    # ── P0 Invariant 2: State Guard & Anti-Replay ──────────────────────────
    if d["status"] != "CONFIRMED":
        if d["status"] == "PREVIEW":
            target = "live execution" if mode_info.is_execute else "execution"
            raise ValueError(
                f"Order {order_id} must be CONFIRMED before {target}. Direct execution from PREVIEW is prohibited."
            )
        raise ValueError(
            f"Order {order_id} cannot be executed because its current status is '{d['status']}'. "
            "Re-execution of terminal or already active/submitted orders is strictly prohibited."
        )

    # ── P0 Invariant 3: Preview Hash Integrity Verification ────────────────
    charges_d = (
        json.loads(d.get("charges_json") or "{}")
        if isinstance(d.get("charges_json"), str)
        else (d.get("charges") or {})
    )
    trig_val = charges_d.get("trigger_price")
    sl_val = d.get("stop_loss")
    tgt_val = d.get("target")
    gtt_val = d.get("auto_gtt_oco")
    nc_val = charges_d.get("no_chase_boundary")
    row_acc = d.get("account_id") or (
        "SIMULATED_PAPER_ACCOUNT"
        if d.get("mode") != "EXECUTE"
        else (os.environ.get("BROKER_ACCOUNT_ID") or "LIVE_ACCOUNT")
    )
    expected_hash = _compute_order_preview_hash(
        exchange=d.get("exchange", "NSE"),
        symbol=d["symbol"],
        segment=d.get("segment", "EQUITY_INTRADAY"),
        side=d["side"],
        quantity=int(d["quantity"]),
        price=float(d["price"]),
        order_type=d["order_type"],
        product=d["product"],
        mode=d["mode"],
        account_id=str(row_acc),
        trigger_price=float(trig_val) if trig_val is not None else None,
        stop_loss=float(sl_val) if sl_val is not None else None,
        target=float(tgt_val) if tgt_val is not None else None,
        no_chase_boundary=float(nc_val) if nc_val is not None else None,
        episode_id=d.get("episode_id"),
        decision_version=int(d.get("decision_version") or 1),
        auto_gtt_oco=bool(gtt_val),
    )
    if d.get("preview_hash") and d["preview_hash"] != expected_hash:
        raise ValueError(
            f"Order {order_id} preview hash verification failed (intent parameters were tampered with or corrupted)."
        )

    # ── P0 Invariant 4: Single Atomic Transition (CONFIRMED -> SUBMITTING) ──
    _, canonical_exchange, canonical_segment = _resolve_order_instrument(d["symbol"], d["product"])
    if d.get("exchange") != canonical_exchange or d.get("segment") != canonical_segment:
        raise ValueError(
            f"Order {order_id} instrument metadata does not match the authoritative instrument master."
        )

    # Check the live qualification gate before claiming SUBMITTING. A blocked
    # deployment must leave the user-confirmed order recoverable as CONFIRMED.
    if mode_info.is_execute:
        from config.constants import IST_ZONE
        from brokers.session import get_execution_broker_key
        from engine.modes import assert_live_execution_allowed
        from market.deployment_qualification import (
            get_broker_venue_qualification_matrix,
            is_broker_route_qualified,
        )

        assert_live_execution_allowed()

        # Check effective-dated broker/venue/order-type qualification before SUBMITTING.
        broker_key = str(get_execution_broker_key() or "").strip().upper()
        matrix = get_broker_venue_qualification_matrix(as_of=datetime.now(IST_ZONE).date())
        if broker_key in (matrix.get("brokers") or {}):
            is_gtt_route = bool(d.get("stop_loss") and bool(d.get("auto_gtt_oco", 1)))
            qual_res = is_broker_route_qualified(
                broker=broker_key,
                exchange=canonical_exchange,
                segment=canonical_segment,
                order_type=str(d.get("order_type") or "LIMIT"),
                is_gtt=is_gtt_route,
                as_of=datetime.now(IST_ZONE).date(),
            )
            if not qual_res.get("qualified", False):
                raise PermissionError(
                    f"Broker/venue route blocked ({qual_res.get('reason')}): "
                    f"{broker_key} {canonical_exchange}:{canonical_segment} {d.get('order_type')}. "
                    "The order remains CONFIRMED and was not sent to the broker."
                )

        # Freeze-limit tranche submits require durable parent/child order IDs,
        # per-child fill reconciliation, and crash-safe partial-fill recovery.
        # The current OMS only has a paper implementation of those semantics.
        from engine.smart_order_router import slice_quantity_by_freeze_limit
        from market.instruments import resolve_canonical_instrument

        canonical_instrument = resolve_canonical_instrument(d["symbol"])
        from market.instrument_master import get_verified_contract

        verified_contract = get_verified_contract(d["symbol"])
        lot_size = (
            int(verified_contract["lot_size"])
            if verified_contract
            else int(getattr(canonical_instrument, "lot_size", 1) or 1)
        )
        tranche_quantities = slice_quantity_by_freeze_limit(
            d["symbol"] if ":" in str(d["symbol"]) else f"{d['exchange']}:{d['symbol']}",
            int(d["quantity"]),
            lot_size,
            segment=d.get("segment"),
        )
        if len(tranche_quantities or []) > 1 and os.environ.get("LIVE_EXECUTION_QUALIFIED") != "1":
            raise PermissionError(
                "Live freeze-limit sliced orders are disabled until child-order IDs, "
                "partial fills, and restart recovery are durably tracked. The order "
                "remains CONFIRMED and was not sent to the broker."
            )

        if d.get("stop_loss") and bool(d.get("auto_gtt_oco", 1)):
            raise PermissionError(
                "Live automatic protective GTT orders are disabled until protective "
                "order activation, rejection, cancellation, and fill events are "
                "durably monitored. The order remains CONFIRMED and was not sent "
                "to the broker."
            )

    if mode_info.is_observe:
        d["status"] = "REJECTED"
        d["rejection_reason"] = "Mutation blocked: System is operating in OBSERVE mode."
        with _get_orders_db() as conn:
            conn.execute(
                "UPDATE orders_ledger SET status = ?, rejection_reason = ?, updated_at = ? WHERE order_id = ? AND status = 'CONFIRMED'",
                (d["status"], d["rejection_reason"], now_iso, order_id),
            )
            conn.commit()
        record_audit_event(
            "ORDER_REJECTED_OBSERVE_MODE", mode="OBSERVE", details={"order_id": order_id}
        )
    elif mode_info.is_simulate:
        # Atomic transition CONFIRMED -> SUBMITTING immediately before paper submission
        with _get_orders_db() as conn:
            cursor = conn.execute(
                """
                UPDATE orders_ledger
                SET status = 'SUBMITTING', updated_at = ?
                WHERE order_id = ? AND status = 'CONFIRMED' AND mode = ?
                """,
                (now_iso, order_id, mode_info.mode.name),
            )
            conn.commit()
            if cursor.rowcount == 0:
                raise ValueError(
                    f"Order {order_id} state transition to SUBMITTING failed (order is not CONFIRMED, mode mismatched, or already submitted)."
                )
        d["status"] = "SUBMITTING"
        # Paper trading execution: apply to PaperBroker for balance & position tracking
        t_order_0 = time.time()
        try:
            from brokers.base import OrderRequest
            from engine.paper import PaperBroker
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
                    and _smart_router_chase_enabled()
                    and float(d.get("price") or 0.0) > 0
                ):
                    paper_res, sor_meta = _execute_via_marketable_limit_chase(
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
                    if (
                        getattr(paper_res, "average_price", None)
                        and float(paper_res.average_price) > 0
                    ):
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
                with _get_orders_db() as conn:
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
                    with _get_orders_db() as conn:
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
                        with _get_orders_db() as conn:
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
                        _record_order_event(
                            c_order_id,
                            "CHILD_ORDER_FILLED",
                            broker_name="PaperBroker",
                            broker_order_id=c_broker_id,
                            payload={"quantity": s_qty, "price": c_fill_px},
                        )
                    elif paper_res.status == "REJECTED":
                        any_rejected = True
                        rej_msg = paper_res.message or "Rejected by PaperBroker"
                        with _get_orders_db() as conn:
                            conn.execute(
                                """
                                UPDATE orders_ledger
                                SET status = 'REJECTED', rejection_reason = ?, updated_at = ?
                                WHERE order_id = ?
                                """,
                                (rej_msg, now_iso, c_order_id),
                            )
                            conn.commit()
                        _record_order_event(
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
                        with _get_orders_db() as conn:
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

        with _get_orders_db() as conn:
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
                chg_res = calculate_transaction_charges(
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
                record_execution_fill(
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
                _record_tco_nonfatal(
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
                with _get_orders_db() as conn:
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
                    with _get_orders_db() as conn:
                        conn.execute(
                            "UPDATE orders_ledger SET gtt_order_id = ? WHERE order_id = ?",
                            (d["gtt_order_id"], order_id),
                        )
                        conn.commit()
                    _record_order_event(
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

        record_audit_event(
            event_type="ORDER_FILLED_PAPER" if d["status"] == "FILLED_PAPER" else "ORDER_REJECTED",
            mode=mode_info.mode.name,
            details={
                "order_id": order_id,
                "broker_order_id": d["broker_order_id"],
                "status": d["status"],
                "rejection_reason": d.get("rejection_reason"),
            },
        )
    else:
        # ── Live broker execution ───────────────────────────────────────────
        # Safety gate 2: pre-trade validation with live market context
        from engine.pretrade import validate_pretrade
        from engine.observability import new_correlation_id
        from market.instruments import resolve_canonical_instrument

        pretrade_correlation_id = new_correlation_id("live_order")
        inst = resolve_canonical_instrument(d["symbol"])
        from market.instrument_master import get_verified_contract

        verified = get_verified_contract(d["symbol"])
        execution_lot = int(verified["lot_size"]) if verified else inst.lot_size
        execution_tick = float(verified["tick_size"]) if verified else inst.tick_size
        _live_exchange = d.get("exchange") or inst.exchange
        _live_segment = d.get("segment") or inst.segment
        from engine.pilot_safety import assert_pilot_execution_allowed

        assert_pilot_execution_allowed(
            segment=_live_segment,
            product=d["product"],
            notional=float(d["price"]) * int(d["quantity"]),
        )

        # Fetch live quote + broker funds BEFORE calling validate_pretrade.
        _ltp: float | None = None
        _quote_age_seconds: float | None = None
        _available_cash: float | None = None
        _account: str | None = None

        try:
            from brokers.session import get_execution_broker, get_execution_broker_key
            from market.quotes import get_quote

            _ctx_broker = get_execution_broker()
            if _ctx_broker is None:
                raise RuntimeError("No authenticated broker session for pretrade context fetch.")

            _account = getattr(_ctx_broker, "account_id", None) or getattr(
                _ctx_broker, "client_id", None
            )

            # Fetch quote through the data-provider boundary.  Market age comes
            # from the received event, never the REST round-trip duration.
            _instrument = f"{_live_exchange}:{d['symbol']}"
            _quotes = get_quote([_instrument])
            _q = _quotes.get(_instrument) or _quotes.get(d["symbol"])
            if _q is not None:
                _ltp = getattr(_q, "last_price", None)
                _quote_age_seconds = getattr(_q, "age_seconds", None)
                if callable(_quote_age_seconds):
                    _quote_age_seconds = _quote_age_seconds()
                if getattr(_q, "data_state", "UNAVAILABLE") != "LIVE":
                    raise RuntimeError(
                        f"Live execution requires fresh LIVE data; received {getattr(_q, 'data_state', 'UNAVAILABLE')} "
                        f"from {getattr(_q, 'provider', 'unknown')}"
                    )
            if _ltp is None or _ltp <= 0 or _quote_age_seconds is None:
                raise RuntimeError(
                    "No timestamped fresh quote was available for live pre-trade validation."
                )

            _funds = get_cached_broker_funds(_ctx_broker, max_age=5.0)
            _available_cash = (
                _funds.available_cash
                if hasattr(_funds, "available_cash")
                else float(_funds.get("available_cash", 0.0))
                if isinstance(_funds, dict)
                else None
            )
            _prev_close = getattr(_q, "prev_close", None) or getattr(_q, "close", None)
            _portfolio_val = (
                getattr(_funds, "total_balance", None)
                or getattr(_funds, "equity_balance", None)
                or _available_cash
                if _funds is not None
                else None
            )
            try:
                from engine.risk_limits import get_pnl_tracker

                _daily_pnl = get_pnl_tracker().get_daily_pnl(account_id=_account, mode="EXECUTE")
            except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc_pnl:
                logger.warning(
                    f"[order_lifecycle] Daily PnL tracker unavailable for {_account}: {exc_pnl}"
                )
                _daily_pnl = None

            _held_qty: int | None = None
            _open_positions: list[dict[str, Any]] | None = None
            try:
                if hasattr(_ctx_broker, "get_positions"):
                    raw_pos = _ctx_broker.get_positions() or []
                    _open_positions = []
                    _sym_clean = str(d["symbol"] or "").upper().split(":", 1)[-1]
                    for p_item in raw_pos:
                        if isinstance(p_item, dict):
                            p_sym = str(p_item.get("symbol") or "").upper().split(":", 1)[-1]
                            p_qty = int(p_item.get("quantity") or p_item.get("netQty") or 0)
                            _open_positions.append(p_item)
                        else:
                            p_sym = (
                                str(getattr(p_item, "symbol", "") or "").upper().split(":", 1)[-1]
                            )
                            p_qty = int(getattr(p_item, "quantity", 0) or 0)
                            _open_positions.append({"symbol": p_sym, "quantity": p_qty})
                        if p_sym == _sym_clean:
                            _held_qty = (_held_qty or 0) + p_qty
                    if _held_qty is None:
                        _held_qty = 0
            except Exception as exc_pos:
                logger.warning(
                    f"[order_lifecycle] Broker positions context unavailable for {_account}: {exc_pos}"
                )
                _held_qty = None
                _open_positions = None

        except Exception as _ctx_exc:
            # Order remains CONFIRMED (no broker call occurred, not UNKNOWN_FREEZE)
            logger.warning(
                f"[order_lifecycle] Live pretrade context fetch failed for {order_id}: {_ctx_exc}"
            )
            raise RuntimeError(
                f"Live order {order_id} blocked: pretrade context fetch failed: {_ctx_exc}"
            ) from _ctx_exc

        _no_chase = None
        _depth_sweep_vwap = None
        if isinstance(charges_d, dict):
            _raw_nc = charges_d.get("no_chase_boundary")
            if isinstance(_raw_nc, (int, float)) and _raw_nc > 0:
                _no_chase = float(_raw_nc)
            _raw_vwap = charges_d.get("depth_sweep_vwap") or charges_d.get(
                "orderbook_expected_vwap"
            )
            if isinstance(_raw_vwap, (int, float)) and _raw_vwap > 0:
                _depth_sweep_vwap = float(_raw_vwap)

        _pending_exit_qty = 0
        try:
            comm_sum = get_account_commitment_summary(
                _account or "", d["symbol"], lot_size=execution_lot
            )
            if str(d.get("side") or "").upper() == "SELL":
                _pending_exit_qty = int(comm_sum.get("P_sell_units") or 0)
            elif str(d.get("side") or "").upper() == "BUY":
                _pending_exit_qty = int(comm_sum.get("P_buy_units") or 0)
            # Subtract this order's own pending residual so it doesn't count against itself
            self_rem = max(0, int(d.get("quantity") or 0) - int(d.get("filled_quantity") or 0))
            _pending_exit_qty = max(0, _pending_exit_qty - self_rem)
        except Exception as _e_res:
            logger.debug(
                f"[order_lifecycle] Pending exit residual lookup note for {order_id}: {_e_res}"
            )

        pretrade = validate_pretrade(
            symbol=d["symbol"],
            side=d["side"],
            quantity=d["quantity"],
            order_type=d["order_type"],
            price=d["price"] if d["price"] else None,
            segment=_live_segment,
            exchange=canonical_exchange,
            account=_account,
            broker=get_execution_broker_key(),
            lot_size=execution_lot,
            tick_size=execution_tick,
            ltp=_ltp,
            prev_close=_prev_close,
            quote_age_seconds=_quote_age_seconds,
            available_cash=_available_cash,
            portfolio_value=_portfolio_val,
            daily_pnl=_daily_pnl,
            trigger_price=d["price"] if d.get("order_type") == "MARKET" else None,
            held_quantity=_held_qty,
            open_positions=_open_positions,
            no_chase_boundary=_no_chase,
            depth_sweep_vwap=_depth_sweep_vwap,
            require_context=True,
            correlation_id=pretrade_correlation_id,
            pending_exit_quantity=_pending_exit_qty,
            strategy=(charges_d.get("strategy") if isinstance(charges_d, dict) else None),
            enforce_stage1_lot_cap=True,
        )
        if not pretrade.is_eligible:
            reasons = "; ".join(pretrade.blocking_reasons)
            d["status"] = "REJECTED"
            d["rejection_code"] = "LOCAL_PRETRADE_REJECTED"
            d["rejection_reason"] = f"Pre-trade validation blocked: {reasons}"
            with _get_orders_db() as conn:
                conn.execute(
                    "UPDATE orders_ledger SET status = ?, rejection_reason = ?, rejection_code = ?, updated_at = ? WHERE order_id = ? AND status = 'CONFIRMED'",
                    (
                        d["status"],
                        d["rejection_reason"],
                        "LOCAL_PRETRADE_REJECTED",
                        now_iso,
                        order_id,
                    ),
                )
                conn.execute(
                    "UPDATE account_risk_reservations SET status = 'RELEASED', updated_at = ? WHERE order_id = ? AND status = 'ACTIVE'",
                    (now_iso, order_id),
                )
                conn.commit()
            _record_order_event(
                order_id,
                "LOCAL_PRETRADE_REJECTED",
                correlation_id=pretrade_correlation_id,
                broker_name=get_execution_broker_key(),
                payload={
                    "rejection_code": "LOCAL_PRETRADE_REJECTED",
                    "reasons": pretrade.blocking_reasons,
                },
            )
            record_audit_event(
                event_type="ORDER_LOCAL_PRETRADE_REJECTED",
                mode=mode_info.mode.name,
                details={
                    "order_id": order_id,
                    "correlation_id": pretrade_correlation_id,
                    "rejection_code": "LOCAL_PRETRADE_REJECTED",
                    "reasons": pretrade.blocking_reasons,
                },
            )
            raise ValueError(f"Pre-trade validation blocked: {reasons}")

        from engine.recovery_worker import has_active_unknown_freeze

        if has_active_unknown_freeze(_account):
            raise PermissionError(
                f"Live order submission blocked: Account {_account} has active UNKNOWN_FREEZE orders "
                "requiring reconciliation. Resolve outstanding frozen orders before placing new trades."
            )

        # All local safety gates passed! Atomic transition CONFIRMED -> SUBMITTING right before broker place_order
        with _get_orders_db() as conn:
            cursor = conn.execute(
                """
                UPDATE orders_ledger
                SET status = 'SUBMITTING', updated_at = ?
                WHERE order_id = ? AND status = 'CONFIRMED' AND mode = ?
                """,
                (now_iso, order_id, mode_info.mode.name),
            )
            conn.commit()
            if cursor.rowcount == 0:
                raise ValueError(
                    f"Order {order_id} state transition to SUBMITTING failed (order is not CONFIRMED, mode mismatched, or already submitted)."
                )
        d["status"] = "SUBMITTING"

        # Safety gate 3: submit to real broker adapter
        try:
            from brokers.session import get_execution_broker, get_execution_broker_key
            from brokers.base import OrderRequest

            live_broker = get_execution_broker()
            if live_broker is None:
                raise RuntimeError("No authenticated broker session available for live execution.")

            from engine.smart_order_router import slice_quantity_by_freeze_limit

            inst_lot = getattr(inst, "lot_size", 1) or 1
            slices = slice_quantity_by_freeze_limit(
                d["symbol"] if ":" in str(d["symbol"]) else f"{d['exchange']}:{d['symbol']}",
                d["quantity"],
                inst_lot,
                segment=d.get("segment"),
            )
            if not slices:
                slices = [d["quantity"]]

            execution_provider = (
                get_execution_broker_key() or live_broker.__class__.__name__.lower()
            )

            charges_dict = (
                json.loads(d.get("charges_json") or "{}")
                if isinstance(d.get("charges_json"), str)
                else (d.get("charges") or {})
            )
            trigger_px = charges_dict.get("trigger_price")

            from market.compliance import canonical_broker_order_tag

            if len(slices) == 1:
                _ref_ltp = float(_ltp or d.get("price") or 0.0)
                if (
                    str(d["order_type"]).upper() == "MARKET"
                    and _smart_router_chase_enabled()
                    and _ref_ltp > 0
                ):
                    _multi_chase = bool(
                        live_broker.__class__.__name__ == "FyersAPI"
                        or getattr(live_broker, "_enable_multi_step_chase", False)
                    )
                    broker_res, sor_meta = _execute_via_marketable_limit_chase(
                        broker_obj=live_broker,
                        symbol=d["symbol"],
                        exchange=_live_exchange,
                        side=d["side"],
                        product=d["product"],
                        quantity=int(d["quantity"]),
                        ltp=_ref_ltp,
                        bid_price=float(getattr(_q, "bid", 0.0) or 0.0)
                        if "_q" in locals() and _q
                        else 0.0,
                        ask_price=float(getattr(_q, "ask", 0.0) or 0.0)
                        if "_q" in locals() and _q
                        else 0.0,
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
                    updated, latest_row = _update_order_status_monotonic(
                        order_id,
                        target_status,
                        now_iso=now_iso,
                        broker_order_id=broker_res.order_id,
                    )
                    if updated or latest_row is None:
                        d["status"] = target_status
                        d["broker_order_id"] = (latest_row or {}).get(
                            "broker_order_id"
                        ) or broker_res.order_id
                    else:
                        d["status"] = latest_row.get("status", target_status)
                        d["broker_order_id"] = (
                            latest_row.get("broker_order_id") or broker_res.order_id
                        )
                        if latest_row.get("filled_quantity") is not None:
                            d["filled_quantity"] = latest_row["filled_quantity"]
                        if latest_row.get("average_fill_price") is not None:
                            d["average_fill_price"] = latest_row["average_fill_price"]

                    # Ingest authentic fills on OPEN, SUBMITTED, FILLED, or PARTIALLY_FILLED
                    if d["status"] in ("FILLED", "PARTIALLY_FILLED", "OPEN", "SUBMITTED"):
                        try:
                            recorded = ingest_broker_executions(
                                order_id=order_id,
                                broker_order_id=str(d["broker_order_id"]),
                                live_broker=live_broker,
                                broker_res=broker_res,
                                order_details=d,
                            )
                            if not recorded:
                                d["ledger_status"] = (
                                    "RECORDED"
                                    if d["status"] in ("OPEN", "SUBMITTED")
                                    else "PENDING_FACTS"
                                )
                            else:
                                d["ledger_status"] = "RECORDED"
                        except Exception as e_fill_record:
                            logger.error(
                                f"[order_lifecycle] Execution fill ingestion failed for {order_id}: {e_fill_record}"
                            )
                            d["ledger_status"] = "INGESTION_FAILED"
                            d["ledger_error"] = str(e_fill_record)
                            with _get_orders_db() as conn:
                                conn.execute(
                                    "UPDATE orders_ledger SET ledger_status = ?, ledger_error = ?, updated_at = ? WHERE order_id = ?",
                                    ("INGESTION_FAILED", str(e_fill_record), now_iso, order_id),
                                )
                                conn.commit()
                            _record_order_event(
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

                    _record_order_event(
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
                        try:
                            from brokers.base import GTTLeg, GTTRequest

                            exit_side = "SELL" if d["side"] == "BUY" else "BUY"
                            sl_val = float(d["stop_loss"])
                            sl_limit = (
                                round(sl_val * 0.995, 2)
                                if exit_side == "SELL"
                                else round(sl_val * 1.005, 2)
                            )
                            leg1 = GTTLeg(
                                price=sl_limit, trigger_price=sl_val, quantity=d["quantity"]
                            )
                            leg2 = None
                            trigger_type = "SINGLE"
                            if d.get("target"):
                                tgt_val = float(d["target"])
                                leg2 = GTTLeg(
                                    price=tgt_val, trigger_price=tgt_val, quantity=d["quantity"]
                                )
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
                            if hasattr(live_broker, "place_gtt"):
                                gtt_res = live_broker.place_gtt(gtt_req)
                                if getattr(gtt_res, "status", None) == "ACTIVE":
                                    d["gtt_order_id"] = gtt_res.gtt_id
                                    with _get_orders_db() as conn_gtt:
                                        conn_gtt.execute(
                                            "UPDATE orders_ledger SET gtt_order_id = ? WHERE order_id = ?",
                                            (d["gtt_order_id"], order_id),
                                        )
                                        conn_gtt.commit()
                                    _record_order_event(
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
                        except Exception as e_gtt:
                            logger.warning(
                                f"[order_lifecycle] Live GTT auto-arming failed: {e_gtt}"
                            )

                elif broker_res.status == "REJECTED":
                    rej_reason = broker_res.message or "Rejected by live broker"
                    updated, latest_row = _update_order_status_monotonic(
                        order_id,
                        "REJECTED",
                        now_iso=now_iso,
                        rejection_reason=rej_reason,
                        release_reservation=True,
                    )
                    if (
                        not updated
                        and latest_row is not None
                        and latest_row.get("status") != "REJECTED"
                    ):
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
                        logger.debug(
                            f"[engine.order_lifecycle] Non-fatal exception suppressed: {e_suppressed}"
                        )

                    _record_order_event(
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
                    updated, latest_row = _update_order_status_monotonic(
                        order_id,
                        "UNKNOWN_FREEZE",
                        now_iso=now_iso,
                        broker_order_id=ambig_broker_id if ambig_broker_id else _UNSET,
                        rejection_reason=ambig_reason,
                    )
                    if (
                        not updated
                        and latest_row is not None
                        and latest_row.get("status") != "UNKNOWN_FREEZE"
                    ):
                        d.update(latest_row)
                        logger.info(
                            f"[order_lifecycle] Skipped ambiguous UNKNOWN_FREEZE overwrite for {order_id}; "
                            f"OrderSocket already updated status to {d['status']}."
                        )
                        return _row_to_intent(d)
                    d["status"] = "UNKNOWN_FREEZE"
                    d["broker_order_id"] = (latest_row or {}).get(
                        "broker_order_id"
                    ) or ambig_broker_id
                    d["rejection_reason"] = ambig_reason

                    record_audit_event(
                        event_type="ORDER_UNKNOWN_FREEZE",
                        mode=mode_info.mode.name,
                        details={
                            "order_id": order_id,
                            "correlation_id": pretrade_correlation_id,
                            "broker_response_status": broker_res.status,
                        },
                    )
                    _record_order_event(
                        order_id,
                        "UNKNOWN_FREEZE",
                        correlation_id=pretrade_correlation_id,
                        broker_name=execution_provider,
                        payload={"reason": d["rejection_reason"]},
                    )
            else:
                # Sliced institutional execution across child tranches with durable tracking
                tranche_order_ids = []
                all_complete = True
                any_rejected = False
                rej_msg = ""
                total_filled_qty = 0
                total_cost = 0.0

                # Pre-persist all child tranches in orders_ledger before dispatching to broker
                with _get_orders_db() as conn:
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

                for idx, s_qty in enumerate(slices):
                    c_order_id = f"{order_id}-C{idx + 1}"
                    with _get_orders_db() as conn:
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
                            c_avg_px = float(
                                getattr(b_res, "average_price", d["price"]) or d["price"]
                            )
                            tranche_order_ids.append(c_broker_id)
                            total_filled_qty += c_filled
                            total_cost += c_filled * c_avg_px
                            if norm_status != "COMPLETE":
                                all_complete = False

                            _update_order_status_monotonic(
                                c_order_id,
                                c_status,
                                now_iso=now_iso,
                                broker_order_id=c_broker_id,
                                filled_quantity=c_filled,
                                average_fill_price=c_avg_px if c_avg_px > 0 else None,
                            )

                            _record_order_event(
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
                            _update_order_status_monotonic(
                                c_order_id,
                                "REJECTED",
                                now_iso=now_iso,
                                rejection_reason=rej_msg,
                                release_reservation=True,
                            )
                            _record_order_event(
                                c_order_id,
                                "CHILD_ORDER_REJECTED",
                                correlation_id=pretrade_correlation_id,
                                broker_name=execution_provider,
                                payload={"reason": rej_msg},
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
                        _update_order_status_monotonic(
                            c_order_id,
                            "UNKNOWN_FREEZE",
                            now_iso=now_iso,
                            broker_order_id=None,
                            rejection_reason=c_reason,
                        )
                        _record_order_event(
                            c_order_id,
                            "UNKNOWN_FREEZE",
                            correlation_id=pretrade_correlation_id,
                            payload={"reason": c_reason},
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
                        _update_order_status_monotonic(
                            order_id,
                            d["status"],
                            now_iso=now_iso,
                            broker_order_id=d["broker_order_id"],
                            rejection_reason=d["rejection_reason"],
                            filled_quantity=d["filled_quantity"],
                            average_fill_price=d["average_fill_price"],
                        )
                        record_audit_event(
                            event_type="ORDER_UNKNOWN_FREEZE",
                            mode=mode_info.mode.name,
                            details={
                                "order_id": order_id,
                                "correlation_id": pretrade_correlation_id,
                                "exception": str(tranche_exc),
                            },
                        )
                        return _row_to_intent(d)

                d["filled_quantity"] = total_filled_qty
                d["average_fill_price"] = (
                    (total_cost / total_filled_qty) if total_filled_qty > 0 else None
                )

                if any_rejected and not tranche_order_ids:
                    d["status"] = "REJECTED"
                    d["rejection_reason"] = rej_msg
                elif any_rejected:
                    d["status"] = "PARTIALLY_FILLED"
                    d["rejection_reason"] = (
                        f"Partial fill: {len(tranche_order_ids)} tranches submitted before rejection: {rej_msg}"
                    )
                    d["broker_order_id"] = (
                        f"SLICED:{','.join(str(tid) for tid in tranche_order_ids)}"
                    )
                else:
                    d["status"] = "FILLED" if all_complete else "OPEN"
                    d["broker_order_id"] = (
                        f"SLICED:{','.join(str(tid) for tid in tranche_order_ids)}"
                    )

                _update_order_status_monotonic(
                    order_id,
                    d["status"],
                    now_iso=now_iso,
                    broker_order_id=d["broker_order_id"],
                    rejection_reason=d.get("rejection_reason"),
                    filled_quantity=d["filled_quantity"],
                    average_fill_price=d["average_fill_price"],
                )

                _record_order_event(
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

        except Exception as live_exc:
            # Ambiguous or timed-out broker call: MUST NOT fabricate order ID or set OPEN,
            # and MUST NOT clobber an authoritative OrderSocket advancement past SUBMITTING.
            freeze_reason = (
                f"Live broker call raised {type(live_exc).__name__}: {live_exc}. "
                "Order status ambiguous; frozen for manual reconciliation."
            )
            updated, latest_row = _update_order_status_monotonic(
                order_id,
                "UNKNOWN_FREEZE",
                now_iso=now_iso,
                broker_order_id=None,
                rejection_reason=freeze_reason,
            )
            if (
                not updated
                and latest_row is not None
                and latest_row.get("status") != "UNKNOWN_FREEZE"
            ):
                d.update(latest_row)
                logger.info(
                    f"[order_lifecycle] Live REST raised {type(live_exc).__name__} for {order_id}, "
                    f"but ledger already holds authoritative state {d['status']}."
                )
                return _row_to_intent(d)

            d["status"] = "UNKNOWN_FREEZE"
            d["broker_order_id"] = None
            d["rejection_reason"] = freeze_reason

            record_audit_event(
                event_type="ORDER_UNKNOWN_FREEZE",
                mode=mode_info.mode.name,
                details={
                    "order_id": order_id,
                    "correlation_id": pretrade_correlation_id,
                    "exception": str(live_exc),
                },
            )
            _record_order_event(
                order_id,
                "UNKNOWN_FREEZE",
                correlation_id=pretrade_correlation_id,
                payload={"reason": d["rejection_reason"]},
            )
            raise RuntimeError(
                f"Live order {order_id} frozen in UNKNOWN_FREEZE state due to broker exception: {live_exc}"
            ) from live_exc

    return _row_to_intent(d)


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
        return [execute_order_intent(order_ids[0])]

    _init_orders_db()

    # Institutional Spread Leg Sequencing Invariant:
    # BUY legs MUST strictly execute before SELL legs so the long hedge is registered
    # with broker RMS, providing ~70%+ margin relief and preventing false naked margin rejections.
    with _get_orders_db() as conn:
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

    mode_info = get_trading_mode()

    # If in OBSERVE or SIMULATE mode, execute sequentially via execute_order_intent
    # (paper execution maintains accurate sequential fill sequence and balances)
    if not mode_info.is_execute:
        return [execute_order_intent(oid) for oid in sorted_order_ids]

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


def modify_order_intent(
    order_id: str,
    *,
    new_price: Optional[float] = None,
    new_trigger_price: Optional[float] = None,
    new_quantity: Optional[int] = None,
    actor: str = "SYSTEM",
    ref_dt: Optional[datetime] = None,
    skip_session_check: bool = False,
) -> OrderIntent:
    """
    Modifies an active in-flight or resting order intent and synchronizes with broker.
    Enforces mode boundaries (SIMULATE/PAPER vs EXECUTE/LIVE) and fail-closed safety semantics.
    """
    _init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE order_id = ? OR broker_order_id = ? LIMIT 1",
            (order_id, order_id),
        ).fetchone()

    if not row:
        raise ValueError(f"Order intent {order_id} not found in ledger.")

    d = dict(row)
    current_status = d.get("status")
    if current_status not in ("OPEN", "SUBMITTED_PAPER"):
        raise ValueError(
            f"Cannot modify order {order_id} with non-modifiable status '{current_status}'."
        )

    mod_px = float(new_price if new_price is not None else d.get("price", 0.0))
    mod_q = int(new_quantity if new_quantity is not None else d.get("quantity", 0))
    from engine.risk_limits import risk_limits, RiskLimitError

    try:
        risk_limits.check(
            symbol=d["symbol"], action=d["side"], quantity=mod_q, price=mod_px, allow_override=False
        )
    except RiskLimitError as rle:
        raise ValueError(f"Order modification violates risk limits: {rle}") from rle

    mode_str = d.get("mode", "SIMULATE")
    active_mode = get_trading_mode().mode.name
    if mode_str != active_mode:
        raise PermissionError(
            f"Cross-mode order modification prohibited (order mode={mode_str}, active={active_mode})."
        )
    correlation_id = new_correlation_id("order_modify")
    exch_upper = str(d.get("exchange") or "").upper().strip()
    mod_segment = d.get("segment") or (
        "FUT" if exch_upper in ("NFO", "BFO", "MCX", "CDS") else "EQ"
    )
    from engine.pretrade import _gate_cas_window_transition

    cas_mod_gate = _gate_cas_window_transition(
        symbol=d["symbol"],
        segment=mod_segment,
        order_type=d.get("order_type", "LIMIT"),
        ref_dt=ref_dt,
        is_modification=True,
    )
    if cas_mod_gate.blocked:
        raise ValueError(
            cas_mod_gate.reason or "Order modification blocked during SEBI Phase 2 CAS transition."
        )

    # In SIMULATE / PAPER mode
    if mode_str == "SIMULATE":
        updated_price = float(new_price) if new_price is not None else float(d["price"])
        updated_qty = int(new_quantity) if new_quantity is not None else int(d["quantity"])

        charges = {}
        try:
            charges = json.loads(d.get("charges_json") or "{}")
        except (json.JSONDecodeError, TypeError, ValueError) as exc_chg:
            logger.warning(
                f"[order_lifecycle] Corrupt charges_json for order {order_id}: {exc_chg}"
            )
            charges = {}
        if new_trigger_price is not None:
            charges["trigger_price"] = float(new_trigger_price)

        charges_str = json.dumps(charges)

        from engine.paper import PaperBroker

        paper_broker = PaperBroker()
        broker_order_id = d.get("broker_order_id") or order_id
        try:
            paper_broker.modify_order(
                order_id=broker_order_id,
                price=new_price,
                qty=new_quantity,
                trigger_price=new_trigger_price,
            )
        except Exception as e_paper:
            logger.debug(f"[order_lifecycle] Paper broker modify note: {e_paper}")

        with _get_orders_db() as conn:
            conn.execute(
                """
                UPDATE orders_ledger
                SET price = ?, quantity = ?, charges_json = ?, updated_at = ?
                WHERE order_id = ?
                """,
                (updated_price, updated_qty, charges_str, now_iso, order_id),
            )
            conn.commit()

        _record_order_event(
            order_id,
            "ORDER_MODIFIED_PAPER",
            correlation_id=correlation_id,
            broker_name="paper",
            payload={
                "new_price": updated_price,
                "new_trigger_price": new_trigger_price,
                "new_quantity": updated_qty,
                "actor": actor,
            },
        )

        d["price"] = updated_price
        d["quantity"] = updated_qty
        d["charges_json"] = charges_str
        d["updated_at"] = now_iso
        return _row_to_intent(d)

    # In EXECUTE / LIVE mode
    elif mode_str == "EXECUTE":
        from engine.modes import assert_live_execution_allowed
        from engine.pretrade import validate_pretrade

        assert_live_execution_allowed()

        broker_order_id = d.get("broker_order_id")
        if not broker_order_id:
            raise ValueError(f"Live order {order_id} has no broker_order_id to modify.")

        from brokers.session import get_execution_broker, get_execution_broker_key

        live_broker = get_execution_broker()
        if live_broker is None:
            raise RuntimeError(
                "No authenticated broker session available for live order modification."
            )
        active_account_id = _resolve_broker_account_id(live_broker)
        order_account_id = d.get("account_id")
        if (
            active_account_id
            and order_account_id
            and str(order_account_id).strip() != str(active_account_id).strip()
        ):
            raise PermissionError(
                f"Account mismatch on live order modification ({order_account_id} != {active_account_id})."
            )

        mod_side = d.get("side", "BUY")
        pre_res = validate_pretrade(
            symbol=d["symbol"],
            side=mod_side,
            quantity=mod_q,
            order_type=d.get("order_type", "LIMIT"),
            price=mod_px,
            segment=mod_segment,
            exchange=d.get("exchange") or "NSE",
            ref_dt=ref_dt,
            skip_session_check=skip_session_check,
            is_modification=True,
        )
        if hasattr(pre_res, "is_eligible") and not pre_res.is_eligible:
            reasons = getattr(pre_res, "blocking_reasons", None) or getattr(
                pre_res, "reasons", pre_res
            )
            raise ValueError(f"Live modification blocked by pre-trade risk check: {reasons}")

        execution_provider = get_execution_broker_key() or live_broker.__class__.__name__.lower()
        res = live_broker.modify_order(
            order_id=broker_order_id,
            price=new_price,
            qty=new_quantity,
            trigger_price=new_trigger_price,
        )

        if getattr(res, "status", None) not in ("OPEN", "COMPLETE", "SUBMITTED"):
            msg = getattr(res, "message", "Unknown error")
            _record_order_event(
                order_id,
                "ORDER_MODIFY_REJECTED",
                correlation_id=correlation_id,
                broker_name=execution_provider,
                broker_order_id=broker_order_id,
                payload={"reason": msg},
            )
            raise RuntimeError(f"Live broker rejected order modification: {msg}")

        updated_price = float(new_price) if new_price is not None else float(d["price"])
        updated_qty = int(new_quantity) if new_quantity is not None else int(d["quantity"])
        charges = {}
        try:
            charges = json.loads(d.get("charges_json") or "{}")
        except (json.JSONDecodeError, TypeError, ValueError) as exc_chg:
            logger.warning(
                f"[order_lifecycle] Corrupt charges_json for order {order_id}: {exc_chg}"
            )
            charges = {}
        if new_trigger_price is not None:
            charges["trigger_price"] = float(new_trigger_price)
        charges_str = json.dumps(charges)

        with _get_orders_db() as conn:
            conn.execute(
                """
                UPDATE orders_ledger
                SET price = ?, quantity = ?, charges_json = ?, updated_at = ?
                WHERE order_id = ?
                """,
                (updated_price, updated_qty, charges_str, now_iso, order_id),
            )
            conn.commit()

        _record_order_event(
            order_id,
            "ORDER_MODIFIED_LIVE",
            correlation_id=correlation_id,
            broker_name=execution_provider,
            broker_order_id=broker_order_id,
            payload={
                "new_price": updated_price,
                "new_trigger_price": new_trigger_price,
                "new_quantity": updated_qty,
                "actor": actor,
            },
        )

        d["price"] = updated_price
        d["quantity"] = updated_qty
        d["charges_json"] = charges_str
        d["updated_at"] = now_iso
        return _row_to_intent(d)

    else:
        raise ValueError(f"Cannot modify order in OBSERVE or unsupported mode '{mode_str}'.")


def ratchet_stop_loss_on_milestone(
    symbol: str,
    new_stop_loss: float,
    milestone: str = "T1_ACHIEVED",
    *,
    actor: str = "AUTO_ALERT_ENGINE",
) -> list[OrderIntent]:
    """
    Ratchets resting stop loss orders to breakeven or trailing level upon milestone reach.
    Finds resting OPEN stop-loss orders for the given symbol and updates trigger price.
    """
    clean_sym = symbol.upper().replace("NSE:", "").replace("BSE:", "").replace("NFO:", "").strip()
    _init_orders_db()
    with _get_orders_db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM orders_ledger
            WHERE (symbol = ? OR symbol = ?)
              AND status IN ('OPEN', 'SUBMITTED_PAPER')
              AND order_type IN ('SL', 'SL_LIMIT', 'SL_MARKET', 'SL-M')
            """,
            (symbol, clean_sym),
        ).fetchall()

    modified: list[OrderIntent] = []
    for r in rows:
        d = dict(r)
        current_price = float(d["price"])
        side = d["side"].upper()
        # For long position protection (side == 'SELL'), ratchet stops upward
        if side == "SELL" and new_stop_loss <= current_price:
            continue
        # For short position protection (side == 'BUY'), ratchet stops downward
        if side == "BUY" and new_stop_loss >= current_price:
            continue

        try:
            updated = modify_order_intent(
                order_id=d["order_id"],
                new_trigger_price=new_stop_loss,
                new_price=new_stop_loss,
                actor=f"{actor}:{milestone}",
            )
            modified.append(updated)
            logger.info(
                f"[order_lifecycle] Ratcheted SL for {clean_sym} ({d['order_id']}) to ₹{new_stop_loss:.2f} on {milestone}"
            )
        except Exception as e_mod:
            logger.warning(
                f"[order_lifecycle] Failed to ratchet SL for {clean_sym} ({d['order_id']}): {e_mod}"
            )

    return modified


def _smart_router_chase_enabled() -> bool:
    """Return True when MARKET orders should route through bounded marketable limit chase (default ON)."""
    raw = os.environ.get("SMART_ORDER_ROUTER_ENABLED", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _execute_via_marketable_limit_chase(
    *,
    broker_obj: Any,
    symbol: str,
    exchange: str,
    side: str,
    product: str,
    quantity: int,
    ltp: float,
    bid_price: float = 0.0,
    ask_price: float = 0.0,
    trigger_price: Optional[float] = None,
    tag: str = "",
    max_slippage_bps: float = 35.0,
    enable_multi_step: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """
    Route a naive MARKET request through ``execute_marketable_limit_chase`` so zero
    unbounded market orders hit exchange MPP. Returns ``(broker_response, router_meta)``.
    """
    from brokers.base import OrderRequest
    from engine.smart_order_router import execute_marketable_limit_chase

    last_resp: dict[str, Any] = {"val": None}

    def _place_fn(limit_px: float, qty_chunk: int) -> Any:
        req = OrderRequest(
            symbol=symbol,
            exchange=exchange,
            transaction_type=side,
            order_type="LIMIT",
            product=product,
            quantity=int(qty_chunk),
            price=float(limit_px),
            trigger_price=trigger_price,
            tag=tag,
        )
        res = broker_obj.place_order(req)
        last_resp["val"] = res
        return res

    def _poll_fn(oid: str) -> Any:
        if not enable_multi_step or not hasattr(broker_obj, "get_order_status"):
            return last_resp["val"] or {}
        try:
            return broker_obj.get_order_status(oid)
        except Exception as exc_p:
            logger.debug(f"[order_lifecycle] Limit-chase poll note for {oid}: {exc_p}")
            return last_resp["val"] or {}

    def _cancel_fn(oid: str) -> bool:
        if not enable_multi_step or not hasattr(broker_obj, "cancel_order"):
            return False
        try:
            return bool(broker_obj.cancel_order(oid))
        except Exception as exc_c:
            logger.debug(f"[order_lifecycle] Limit-chase cancel note for {oid}: {exc_c}")
            return False

    chase_res = execute_marketable_limit_chase(
        symbol=symbol,
        side="BUY" if str(side).upper() == "BUY" else "SELL",
        quantity=int(quantity),
        ltp=float(ltp),
        bid_price=float(bid_price or 0.0),
        ask_price=float(ask_price or 0.0),
        max_slippage_bps=float(max_slippage_bps),
        max_steps=4 if enable_multi_step else 1,
        step_interval_ms=100.0 if enable_multi_step else 0.0,
        place_fn=_place_fn,
        poll_fn=_poll_fn if enable_multi_step else None,
        cancel_fn=_cancel_fn if enable_multi_step else None,
    )
    meta = {
        "routing_mode": "MARKETABLE_LIMIT_CHASE",
        "initial_limit_price": chase_res.initial_limit_price,
        "final_limit_price": chase_res.final_limit_price,
        "mpp_cap_price": chase_res.mpp_cap_price,
        "steps_used": chase_res.steps_used,
        "chase_status": chase_res.status,
    }
    if last_resp["val"] is not None:
        return last_resp["val"], meta
    from brokers.base import OrderResponse

    return (
        OrderResponse(
            order_id=chase_res.order_ids[-1] if chase_res.order_ids else "",
            status="COMPLETE" if chase_res.status == "FILLED" else "REJECTED",
            message=chase_res.reason,
            filled_quantity=chase_res.filled_qty,
            average_price=chase_res.avg_fill_price,
        ),
        meta,
    )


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
        record_execution_tco(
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


def set_ledger_cash_baseline(account_id: str, opening_cash: float, *, actor: str = "USER") -> None:
    """Explicitly establish a cash baseline for honest broker reconciliation.

    This is deliberately never inferred from a live broker balance: using that
    balance as the internal ledger would recreate the self-comparison bug.
    """
    if not account_id or not account_id.strip():
        raise ValueError("account_id is required for a reconciliation baseline")
    if (
        not isinstance(opening_cash, (int, float))
        or not math.isfinite(opening_cash)
        or opening_cash < 0
    ):
        raise ValueError("opening_cash must be a finite non-negative amount")
    _init_orders_db()
    with _get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO ledger_cash_baselines(account_id, opening_cash, established_at, established_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                opening_cash = excluded.opening_cash,
                established_at = excluded.established_at,
                established_by = excluded.established_by
            """,
            (
                account_id.strip(),
                float(opening_cash),
                datetime.now(timezone.utc).isoformat(),
                actor,
            ),
        )
        conn.commit()


def establish_reconciliation_baseline(
    opening_cash: float,
    *,
    account_id: Optional[str] = None,
    actor: str = "USER_CLI",
) -> dict[str, Any]:
    """Resolve active/paper account identity and store explicit opening-cash reconciliation baseline."""
    resolved_acct = str(account_id or "").strip()
    if not resolved_acct:
        try:
            from brokers.session import get_execution_broker

            brk = get_execution_broker()
            resolved_acct = str(
                getattr(brk, "account_id", None) or getattr(brk, "client_id", None) or ""
            ).strip()
        except Exception as exc_brk:
            logger.debug(
                "[order_lifecycle] Execution broker account lookup skipped for baseline: %s",
                exc_brk,
            )
    if not resolved_acct:
        try:
            from engine.modes import get_trading_mode

            if get_trading_mode().is_execute:
                raise RuntimeError(
                    "Authenticated broker account_id is required to set LIVE reconciliation baseline."
                )
        except RuntimeError:
            raise
        except Exception as exc_mode:
            logger.debug("[order_lifecycle] Trading mode check skipped for baseline: %s", exc_mode)
        resolved_acct = "SIMULATED_PAPER_ACCOUNT"

    set_ledger_cash_baseline(resolved_acct, float(opening_cash), actor=actor)
    return {
        "status": "ok",
        "account_id": resolved_acct,
        "opening_cash": float(opening_cash),
        "actor": actor,
    }


def record_execution_fill(
    account_id: str,
    broker_name: str,
    order_id: str,
    broker_order_id: str,
    broker_trade_id: str,
    symbol: str,
    exchange: str,
    segment: str,
    side: str,
    quantity: int | float,
    fill_price: float,
    fill_time: Optional[str] = None,
    charges: float = 0.0,
    product: str = "MIS",
) -> dict[str, Any]:
    """Record an immutable execution fill for honest account-scoped reconciliation.

    Guarantees:
    - Rejects invalid/nonfinite prices, negative/fractional quantities, empty identities, or placeholder LIVE_ACCOUNT.
    - Idempotent retry on identical execution facts.
    - Authorized fee adjustment when identical facts have updated charges.
    - Fails visibly on conflicting duplicate retries for the same broker_trade_id.
    - Serialized atomic sequence allocation per account using explicit BEGIN IMMEDIATE transaction.
    """
    if not account_id or not account_id.strip():
        raise ValueError("account_id is required")
    clean_account = account_id.strip()
    if clean_account.upper() == "LIVE_ACCOUNT":
        raise ValueError("account_id cannot be generic placeholder 'LIVE_ACCOUNT'")
    if not broker_trade_id or not broker_trade_id.strip():
        raise ValueError("broker_trade_id is required")
    if not broker_name or not broker_name.strip():
        raise ValueError("broker_name is required")
    if not broker_order_id or not broker_order_id.strip():
        raise ValueError("broker_order_id is required")
    if not symbol or not symbol.strip():
        raise ValueError("symbol is required")
    if not exchange or not exchange.strip():
        raise ValueError("exchange is required")
    if not segment or not segment.strip():
        raise ValueError("segment is required")

    # Strict numeric validation
    if not isinstance(quantity, (int, float)) or not math.isfinite(quantity) or quantity <= 0:
        raise ValueError("quantity must be a finite positive number")
    if not float(quantity).is_integer():
        raise ValueError("quantity must be an integer, fractional shares are unsupported")
    int_qty = int(quantity)

    if not isinstance(fill_price, (int, float)) or not math.isfinite(fill_price) or fill_price <= 0:
        raise ValueError("fill_price must be a finite positive price")

    if not isinstance(charges, (int, float)) or not math.isfinite(charges) or charges < 0:
        raise ValueError("charges must be a finite non-negative amount")

    clean_broker = broker_name.strip().upper()
    clean_side = side.upper().strip()
    if clean_side not in ("BUY", "SELL"):
        raise ValueError(f"Invalid side: {side}")

    clean_symbol = symbol.upper().strip()
    clean_exchange = exchange.upper().strip()
    clean_segment = segment.upper().strip()
    clean_product = product.upper().strip() if product else "MIS"

    now_iso = datetime.now(timezone.utc).isoformat()
    if fill_time:
        try:
            # Enforce timezone-aware ISO timestamp
            dt = datetime.fromisoformat(str(fill_time).replace("Z", "+00:00"))
            if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
                raise ValueError("fill_time must be timezone-aware (ISO8601 with timezone offset)")
            fill_time_str = dt.isoformat()
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"Invalid fill_time format: {fill_time}") from e
    else:
        fill_time_str = now_iso

    fill_id = f"fill-{clean_broker}-{clean_account}-{broker_trade_id.strip()}"

    _init_orders_db()
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                """
                SELECT fill_id, account_id, broker_name, exchange, segment, product,
                       symbol, side, quantity, fill_price, fill_time, broker_order_id,
                       charges, sequence_num
                FROM execution_fills
                WHERE account_id = ? AND broker_name = ? AND broker_trade_id = ?
                """,
                (clean_account, clean_broker, broker_trade_id.strip()),
            ).fetchone()

            if existing:
                ex_sym = existing["symbol"]
                ex_broker = existing["broker_name"]
                ex_exchange = existing["exchange"]
                ex_segment = existing["segment"]
                ex_product = existing["product"]
                ex_side = existing["side"]
                ex_qty = int(existing["quantity"])
                ex_price = float(existing["fill_price"])
                ex_b_order = existing["broker_order_id"]
                ex_charges = float(existing["charges"] or 0.0)
                ex_time = existing["fill_time"]

                # Timestamp comparison: parse both as timezone-aware
                time_matches = False
                try:
                    t1 = datetime.fromisoformat(str(ex_time).replace("Z", "+00:00"))
                    t2 = datetime.fromisoformat(str(fill_time_str).replace("Z", "+00:00"))
                    time_matches = abs((t1 - t2).total_seconds()) < 1.0
                except (ValueError, TypeError):
                    time_matches = ex_time == fill_time_str

                immutable_facts_match = (
                    ex_sym == clean_symbol
                    and ex_broker == clean_broker
                    and ex_exchange == clean_exchange
                    and ex_segment == clean_segment
                    and ex_product == clean_product
                    and ex_side == clean_side
                    and ex_qty == int_qty
                    and abs(ex_price - float(fill_price)) < 1e-6
                    and ex_b_order == broker_order_id
                    and time_matches
                )

                if immutable_facts_match:
                    # Fee adjustment check
                    if abs(ex_charges - float(charges)) > 1e-4:
                        logger.info(
                            f"[order_lifecycle] Authorized fee adjustment for {broker_trade_id}: "
                            f"charges updated from {ex_charges} to {charges}"
                        )
                        conn.execute(
                            "UPDATE execution_fills SET charges = ?, updated_at = ? WHERE fill_id = ?",
                            (
                                float(charges),
                                datetime.now(timezone.utc).isoformat(),
                                existing["fill_id"],
                            ),
                        )
                        conn.execute("COMMIT")
                        return {
                            "fill_id": existing["fill_id"],
                            "account_id": clean_account,
                            "broker_trade_id": broker_trade_id.strip(),
                            "sequence_num": int(existing["sequence_num"]),
                            "symbol": ex_sym,
                            "side": ex_side,
                            "quantity": ex_qty,
                            "fill_price": ex_price,
                            "fill_time": fill_time_str,
                            "charges": float(charges),
                            "is_idempotent_retry": True,
                            "is_fee_adjustment": True,
                        }

                    conn.execute("COMMIT")
                    return {
                        "fill_id": existing["fill_id"],
                        "account_id": clean_account,
                        "broker_trade_id": broker_trade_id.strip(),
                        "sequence_num": int(existing["sequence_num"]),
                        "symbol": ex_sym,
                        "side": ex_side,
                        "quantity": ex_qty,
                        "fill_price": ex_price,
                        "fill_time": fill_time_str,
                        "charges": ex_charges,
                        "is_idempotent_retry": True,
                        "is_fee_adjustment": False,
                    }
                else:
                    conn.execute("ROLLBACK")
                    raise ValueError(
                        f"Conflicting duplicate broker execution retry for {broker_trade_id.strip()}: "
                        f"existing execution facts ({ex_sym} {ex_side} {ex_qty} @ {ex_price}) "
                        f"differ from incoming fill ({clean_symbol} {clean_side} {int_qty} @ {fill_price})"
                    )

            seq_row = conn.execute(
                "SELECT COALESCE(MAX(sequence_num), 0) + 1 FROM execution_fills WHERE account_id = ?",
                (clean_account,),
            ).fetchone()
            sequence_num = int(seq_row[0]) if seq_row else 1

            conn.execute(
                """
                INSERT INTO execution_fills (
                    fill_id, account_id, broker_name, order_id, broker_order_id,
                    broker_trade_id, symbol, exchange, segment, product, side, quantity,
                    fill_price, fill_time, charges, sequence_num, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fill_id,
                    clean_account,
                    clean_broker,
                    order_id,
                    broker_order_id,
                    broker_trade_id.strip(),
                    clean_symbol,
                    clean_exchange,
                    clean_segment,
                    clean_product,
                    clean_side,
                    int_qty,
                    float(fill_price),
                    fill_time_str,
                    float(charges),
                    sequence_num,
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception as e_rb:
                logger.debug(f"[order_lifecycle] Rollback exception suppressed: {e_rb}")
            raise

    return {
        "fill_id": fill_id,
        "account_id": clean_account,
        "broker_trade_id": broker_trade_id.strip(),
        "sequence_num": sequence_num,
        "symbol": clean_symbol,
        "side": clean_side,
        "quantity": int_qty,
        "fill_price": float(fill_price),
        "fill_time": fill_time_str,
        "charges": float(charges),
        "is_idempotent_retry": False,
        "is_fee_adjustment": False,
    }


def ingest_broker_executions(
    order_id: str,
    broker_order_id: str,
    live_broker: Any,
    broker_res: Optional[Any] = None,
    order_details: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """
    Ingest authentic broker execution trade records into execution_fills.

    Sanctity Invariants:
    1. Rejects fabricated trade IDs (such as TRD-{broker_order_id}).
    2. Rejects placeholder accounts (such as LIVE_ACCOUNT).
    3. Rejects preview/requested prices or quantities as fill facts.
    4. Partial fills are recorded with their distinct authentic trade IDs, quantities, and prices.
    5. Ingestion failures or charges calculation failures raise visibly to propagate to status.
    """
    _init_orders_db()
    d = dict(order_details) if order_details else {}
    if not d:
        with _get_orders_db() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM orders_ledger WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row:
                d = dict(row)

    account_id = d.get("account_id")
    if not account_id:
        account_id = getattr(live_broker, "account_id", None) or getattr(
            live_broker, "client_id", None
        )
        if not account_id and hasattr(live_broker, "get_profile"):
            try:
                prof = live_broker.get_profile()
                account_id = getattr(prof, "client_id", None)
            except Exception as e_prof:
                logger.debug(
                    f"[order_lifecycle] Failed resolving broker profile for account_id: {e_prof}"
                )

    if (
        not account_id
        or not str(account_id).strip()
        or str(account_id).strip().upper() == "LIVE_ACCOUNT"
    ):
        logger.warning(
            f"[order_lifecycle] Authentic account_id missing or generic placeholder for order {order_id}. "
            "Execution fill cannot enter institutional ledger."
        )
        return []

    clean_account = str(account_id).strip()
    provider = (
        str(
            d.get("broker")
            or (
                live_broker.__class__.__name__.replace("Broker", "").upper()
                if live_broker
                else "LIVE"
            )
        )
        .upper()
        .strip()
    )

    trade_items: list[dict[str, Any]] = []

    # 1. From broker_res object or raw payload
    if broker_res is not None:
        if getattr(broker_res, "trades", None) and isinstance(broker_res.trades, list):
            trade_items.extend(broker_res.trades)
        elif getattr(broker_res, "executions", None) and isinstance(broker_res.executions, list):
            trade_items.extend(broker_res.executions)
        elif getattr(broker_res, "raw", None) and isinstance(broker_res.raw, dict):
            raw_t = (
                broker_res.raw.get("trades")
                or broker_res.raw.get("tradeBook")
                or broker_res.raw.get("executions")
            )
            if isinstance(raw_t, list):
                trade_items.extend(raw_t)

        # Single trade on broker_res with authentic attributes
        if not trade_items:
            t_id = getattr(broker_res, "trade_id", None)
            avg_p = getattr(broker_res, "average_price", None)
            fq = getattr(broker_res, "filled_quantity", None)
            if t_id and avg_p is not None and avg_p > 0 and fq is not None and fq > 0:
                trade_items.append(
                    {
                        "trade_id": str(t_id),
                        "price": float(avg_p),
                        "quantity": int(fq),
                        "fill_time": getattr(broker_res, "fill_time", None)
                        or datetime.now(timezone.utc).isoformat(),
                    }
                )

    # 2. From live broker API methods
    if not trade_items and live_broker is not None:
        if hasattr(live_broker, "get_trades"):
            try:
                res_trades = live_broker.get_trades(broker_order_id)
                if isinstance(res_trades, list):
                    trade_items.extend(res_trades)
            except Exception as e_gt:
                logger.debug(f"[order_lifecycle] live_broker.get_trades error: {e_gt}")
        elif hasattr(live_broker, "get_trade_history"):
            try:
                all_trades = live_broker.get_trade_history()
                if isinstance(all_trades, list):
                    for tr in all_trades:
                        b_ord = (
                            tr.get("orderNumber")
                            or tr.get("order_id")
                            or tr.get("ordId")
                            or tr.get("order_number")
                        )
                        if str(b_ord) == str(broker_order_id):
                            trade_items.append(tr)
            except Exception as e_th:
                logger.debug(f"[order_lifecycle] live_broker.get_trade_history error: {e_th}")

    if not trade_items:
        # Authentic trade facts pending
        return []

    recorded_fills: list[dict[str, Any]] = []
    prod = str(d.get("product") or "MIS").upper()
    resolved_seg = str(
        d.get("segment") or ("EQUITY_DELIVERY" if prod == "CNC" else "EQUITY_INTRADAY")
    ).upper()

    try:
        for item in trade_items:
            raw_trade_id = (
                item.get("trade_id")
                or item.get("tradeNumber")
                or item.get("id")
                or item.get("trade_no")
            )
            if (
                not raw_trade_id
                or str(raw_trade_id).strip() == ""
                or str(raw_trade_id).startswith("TRD-")
            ):
                raise ValueError(
                    f"Authentic broker trade ID is required; found invalid '{raw_trade_id}'"
                )

            clean_trade_id = str(raw_trade_id).strip()
            raw_price = (
                item.get("price")
                or item.get("tradedPrice")
                or item.get("fill_price")
                or item.get("trade_price")
            )
            if raw_price is None or float(raw_price) <= 0:
                raise ValueError(f"Authentic execution price is required; found '{raw_price}'")
            f_price = float(raw_price)

            raw_qty = (
                item.get("quantity")
                or item.get("tradedQty")
                or item.get("qty")
                or item.get("fill_qty")
            )
            if raw_qty is None or int(raw_qty) <= 0:
                raise ValueError(f"Authentic execution quantity is required; found '{raw_qty}'")
            f_qty = int(raw_qty)

            raw_time = (
                item.get("fill_time")
                or item.get("orderDateTime")
                or item.get("trade_time")
                or datetime.now(timezone.utc).isoformat()
            )
            t_str = str(raw_time)
            if "Z" not in t_str and "+" not in t_str and "-" not in t_str[10:]:
                t_str = f"{t_str}+00:00"

            # Calculate charges
            chg_breakdown = calculate_transaction_charges(
                price=f_price,
                quantity=f_qty,
                segment=resolved_seg,  # type: ignore
                side=d["side"],  # type: ignore
                exchange=d.get("exchange", "NSE"),
                broker=provider,
                broker_plan=(
                    os.environ.get("FYERS_PLAN", "PRIME").upper()
                    if str(provider or "").lower() == "fyers"
                    else None
                ),
            )
            total_chg = float(chg_breakdown.total_charges)

            res_fill = record_execution_fill(
                account_id=clean_account,
                broker_name=provider,
                order_id=order_id,
                broker_order_id=broker_order_id,
                broker_trade_id=clean_trade_id,
                symbol=d["symbol"],
                exchange=d.get("exchange", "NSE"),
                segment=resolved_seg,
                side=d["side"],
                quantity=f_qty,
                fill_price=f_price,
                fill_time=t_str,
                charges=total_chg,
                product=prod,
            )
            recorded_fills.append(res_fill)
            if not res_fill.get("is_idempotent_retry"):
                _record_tco_nonfatal(
                    order_id=order_id,
                    account_id=clean_account,
                    symbol=d["symbol"],
                    exchange=d.get("exchange", "NSE"),
                    segment=resolved_seg,
                    side=d["side"],
                    quantity=f_qty,
                    arrival_price=float(d.get("price") or f_price),
                    fill_price=f_price,
                    broker=provider,
                    routing_mode=str(d.get("routing_mode") or "DIRECT_LIMIT"),
                )

        with _get_orders_db() as conn:
            conn.execute(
                "UPDATE orders_ledger SET ledger_status = 'RECORDED', ledger_error = NULL, updated_at = ? WHERE order_id = ?",
                (datetime.now(timezone.utc).isoformat(), order_id),
            )
            conn.commit()
    except Exception as e_ingest:
        logger.error(f"[order_lifecycle] Ingestion failure for order {order_id}: {e_ingest}")
        with _get_orders_db() as conn:
            conn.execute(
                "UPDATE orders_ledger SET ledger_status = 'INGESTION_FAILED', ledger_error = ?, updated_at = ? WHERE order_id = ?",
                (str(e_ingest), datetime.now(timezone.utc).isoformat(), order_id),
            )
            conn.commit()
        raise

    return recorded_fills


def get_internal_ledger_snapshot(account_id: str) -> Optional[dict[str, Any]]:
    """Return calculated internal ledger snapshot from persisted fills and cash baseline.

    Uses weighted-average inventory accounting across partial closes, increases, full closes,
    crossing through zero, and reopening. Keyed by (broker, exchange, symbol, product).
    If cash baseline is missing or unsupported segment detected, fails honestly.
    """
    if not account_id or not account_id.strip():
        return None

    clean_account = account_id.strip()
    _init_orders_db()
    with _get_orders_db() as conn:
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
        unsupported_segments = {"FUTURES", "NFO_FUT", "MCX_FUT", "COMMODITY_FUT"}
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

            else:  # SELL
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


_BROKER_ORDER_STATUS_MAP: dict[str, str] = {
    "COMPLETE": "FILLED",
    "FILLED": "FILLED",
    "TRADED": "FILLED",
    "OPEN": "OPEN",
    "PENDING": "OPEN",
    "TRANSIT": "OPEN",
    "PARTIAL": "PARTIALLY_FILLED",
    "PARTIALLY_FILLED": "PARTIALLY_FILLED",
    "CARRIED_TO_CAS": "CARRIED_TO_CAS",
    "CAS_PENDING": "CARRIED_TO_CAS",
    "CARRIED_FORWARD_CAS": "CARRIED_TO_CAS",
    "AUC_PENDING": "CARRIED_TO_CAS",
    "CANCELLED": "CANCELLED",
    "CANCELED": "CANCELLED",
    "REJECTED": "REJECTED",
    "EXPIRED": "EXPIRED",
    "1": "CANCELLED",
    "2": "FILLED",
    "4": "OPEN",
    "5": "REJECTED",
    "6": "OPEN",
    "7": "EXPIRED",
}

_FYERS_STREAM_BIND_LOCK = threading.Lock()
_FYERS_STREAM_BOUND = False


def _apply_fyers_stream_order_update_core(message: Any) -> dict[str, Any]:
    """Core ledger reconciliation for an incoming Fyers OrderSocket OnOrders payload."""
    if not isinstance(message, dict):
        return {"updated": False, "reason": "INVALID_PAYLOAD"}
    payload = message.get("orders") if isinstance(message.get("orders"), dict) else message
    broker_order_id = str(payload.get("id") or payload.get("orderId") or "").strip()
    local_tag = str(payload.get("orderTag") or "").strip()
    raw_status = str(payload.get("status") or "").upper().strip()
    mapped_status = _BROKER_ORDER_STATUS_MAP.get(raw_status)
    if not broker_order_id and not local_tag:
        return {"updated": False, "reason": "NO_ORDER_IDENTIFIER"}
    if not mapped_status:
        return {"updated": False, "reason": f"UNMAPPED_STATUS:{raw_status}"}

    filled_qty = int(float(payload.get("filledQty") or payload.get("filled_quantity") or 0) or 0)
    avg_px = float(payload.get("tradedPrice") or payload.get("average_price") or 0.0)
    msg_account = str(
        payload.get("clientId") or payload.get("fyId") or payload.get("account_id") or ""
    ).strip()

    _init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    audit_order_id: Optional[str] = None
    audit_broker_id: Optional[str] = None
    unreg_symbol: Optional[str] = None

    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = None
            if broker_order_id:
                row = conn.execute(
                    "SELECT * FROM orders_ledger WHERE broker_order_id = ? LIMIT 1",
                    (broker_order_id,),
                ).fetchone()
            if row is None and local_tag:
                row = conn.execute(
                    "SELECT * FROM orders_ledger WHERE order_id = ? AND status IN ('SUBMITTING', 'UNKNOWN_FREEZE', 'OPEN', 'PARTIALLY_FILLED', 'CARRIED_TO_CAS') LIMIT 1",
                    (local_tag,),
                ).fetchone()
            if row is None:
                conn.rollback()
                return {"updated": False, "reason": "ORDER_NOT_IN_LEDGER"}

            row_account = str(row["account_id"] or "").strip()
            if row_account and msg_account and row_account.upper() != msg_account.upper():
                conn.rollback()
                logger.warning(
                    "[order_lifecycle] Ignoring OrderSocket update due to account mismatch: row=%s msg=%s",
                    row_account,
                    msg_account,
                )
                return {"updated": False, "reason": "ACCOUNT_MISMATCH"}

            cur_status = str(row["status"] or "").upper().strip()
            if not is_valid_order_transition(cur_status, mapped_status):
                conn.rollback()
                logger.info(
                    "[order_lifecycle] Ignored out-of-order/regressive OrderSocket update %s: %s -> %s",
                    row["order_id"],
                    cur_status,
                    mapped_status,
                )
                return {
                    "updated": False,
                    "reason": "MONOTONIC_STATE_GUARD",
                    "current_status": cur_status,
                    "target_status": mapped_status,
                }

            cur_cas = conn.execute(
                """
                UPDATE orders_ledger
                SET status = ?,
                    broker_order_id = COALESCE(broker_order_id, ?),
                    filled_quantity = MAX(filled_quantity, ?),
                    average_fill_price = COALESCE(?, average_fill_price),
                    last_sync_at = ?,
                    updated_at = ?
                WHERE order_id = ? AND status = ?
                """,
                (
                    mapped_status,
                    broker_order_id or None,
                    filled_qty,
                    avg_px if avg_px > 0 else None,
                    now_iso,
                    now_iso,
                    row["order_id"],
                    row["status"],
                ),
            )
            if cur_cas.rowcount != 1:
                conn.rollback()
                return {"updated": False, "reason": "OPTIMISTIC_CAS_CONFLICT"}
            if row["parent_order_id"]:
                _reconcile_parent_order_in_conn(conn, str(row["parent_order_id"]), now_iso)
            if mapped_status in ("FILLED", "FILLED_PAPER", "REJECTED", "CANCELLED", "EXPIRED"):
                conn.execute(
                    "UPDATE account_risk_reservations SET status = 'RELEASED', updated_at = ? WHERE order_id = ? AND status = 'ACTIVE'",
                    (now_iso, str(row["order_id"])),
                )
            conn.commit()
            audit_order_id = str(row["order_id"])
            audit_broker_id = broker_order_id or row["broker_order_id"]
            if mapped_status in ("CANCELLED", "REJECTED", "EXPIRED", "FILLED"):
                unreg_symbol = str(row["symbol"] or "")
        except Exception:
            conn.rollback()
            raise

    if unreg_symbol:
        try:
            from market.fyers_tbt_manager import FyersTbtManager

            FyersTbtManager().unregister_in_flight(unreg_symbol)
        except Exception as e_unreg:
            logger.debug(f"[order_lifecycle] TBT unregister note: {e_unreg}")

    if audit_order_id:
        _record_order_event(
            audit_order_id,
            "ORDER_STREAM_UPDATE",
            broker_name="fyers",
            broker_order_id=audit_broker_id,
            payload={
                "status": mapped_status,
                "filled_quantity": filled_qty,
                "average_fill_price": avg_px if avg_px > 0 else None,
            },
        )
    return {
        "updated": True,
        "order_id": audit_order_id,
        "broker_order_id": audit_broker_id,
        "status": mapped_status,
        "filled_quantity": filled_qty,
    }


_EARLY_TRADES_LOCK = threading.Lock()
_EARLY_FYERS_TRADES: dict[str, list[dict[str, Any]]] = {}
_MAX_EARLY_TRADE_ORDERS = 200


def _normalize_fyers_tag(tag: Any) -> str:
    from market.compliance import canonical_broker_order_tag

    return canonical_broker_order_tag(str(tag or ""))


def _buffer_early_fyers_trade(broker_order_id: str, payload: dict[str, Any]) -> None:
    if not broker_order_id:
        return
    with _EARLY_TRADES_LOCK:
        if (
            broker_order_id not in _EARLY_FYERS_TRADES
            and len(_EARLY_FYERS_TRADES) >= _MAX_EARLY_TRADE_ORDERS
        ):
            oldest_key = next(iter(_EARLY_FYERS_TRADES))
            _EARLY_FYERS_TRADES.pop(oldest_key, None)
        bucket = _EARLY_FYERS_TRADES.setdefault(broker_order_id, [])
        if len(bucket) < 10:
            bucket.append(dict(payload))


def _replay_early_fyers_trades(broker_order_id: str) -> list[dict[str, Any]]:
    if not broker_order_id:
        return []
    with _EARLY_TRADES_LOCK:
        pending = _EARLY_FYERS_TRADES.pop(str(broker_order_id).strip(), [])
    replayed: list[dict[str, Any]] = []
    for p in pending:
        try:
            replayed.append(apply_fyers_stream_trade_fill({"trades": p}))
        except Exception as exc:
            logger.debug(
                "[order_lifecycle] Early fill replay skipped for %s: %s", broker_order_id, exc
            )
    return replayed


def apply_fyers_stream_order_update(message: Any) -> dict[str, Any]:
    """Handle Fyers OnOrders stream push with normalized orderTag fallback & early OnTrades replay."""
    res = _apply_fyers_stream_order_update_core(message)
    if (
        not res.get("updated")
        and res.get("reason") in ("ORDER_NOT_IN_LEDGER", "ORDER_NOT_FOUND")
        and isinstance(message, dict)
    ):
        payload = message.get("orders") if isinstance(message.get("orders"), dict) else message
        raw_tag = str(payload.get("orderTag") or "").strip()
        norm_tag = _normalize_fyers_tag(raw_tag)
        if norm_tag:
            _init_orders_db()
            with _get_orders_db() as conn:
                conn.row_factory = sqlite3.Row
                candidates = conn.execute(
                    "SELECT order_id FROM orders_ledger WHERE broker_order_id IS NULL AND status IN ('SUBMITTING', 'UNKNOWN_FREEZE', 'OPEN', 'PARTIALLY_FILLED')"
                ).fetchall()
                for c in candidates:
                    if _normalize_fyers_tag(c["order_id"]) == norm_tag:
                        patched_payload = dict(payload)
                        patched_payload["orderTag"] = str(c["order_id"])
                        res = _apply_fyers_stream_order_update_core({"orders": patched_payload})
                        break
    broker_oid = str(res.get("broker_order_id") or "").strip()
    if res.get("updated") and broker_oid:
        _replay_early_fyers_trades(broker_oid)
    return res


def apply_fyers_stream_trade_fill(message: Any) -> dict[str, Any]:
    """Ingest an incoming Fyers OrderSocket OnTrades fill into execution_fills idempotently."""
    if not isinstance(message, dict):
        return {"recorded": False, "reason": "INVALID_PAYLOAD"}
    payload = message.get("trades") if isinstance(message.get("trades"), dict) else message
    broker_order_id = str(payload.get("orderNumber") or payload.get("id") or "").strip()
    trade_id = str(payload.get("tradeNumber") or payload.get("exchangeOrderNo") or "").strip()
    traded_qty = int(float(payload.get("tradedQty") or payload.get("qty") or 0) or 0)
    trade_px = float(payload.get("tradePrice") or payload.get("tradedPrice") or 0.0)
    if not broker_order_id or not trade_id or traded_qty <= 0 or trade_px <= 0:
        return {"recorded": False, "reason": "INCOMPLETE_TRADE_PAYLOAD"}

    _init_orders_db()
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE broker_order_id = ? LIMIT 1",
            (broker_order_id,),
        ).fetchone()
        if row is None:
            raw_tag = str(payload.get("orderTag") or "").strip()
            norm_tag = _normalize_fyers_tag(raw_tag)
            if norm_tag:
                pending_rows = conn.execute(
                    "SELECT * FROM orders_ledger WHERE broker_order_id IS NULL AND status IN ('SUBMITTING', 'UNKNOWN_FREEZE')"
                ).fetchall()
                for cand in pending_rows:
                    if (
                        str(cand["order_id"]) == raw_tag
                        or _normalize_fyers_tag(cand["order_id"]) == norm_tag
                    ):
                        cand_acct = str(cand["account_id"] or "").strip()
                        msg_acct = str(payload.get("clientId") or payload.get("fyId") or "").strip()
                        if cand_acct and msg_acct and cand_acct != msg_acct:
                            return {"recorded": False, "reason": "ACCOUNT_MISMATCH"}
                        conn.execute(
                            "UPDATE orders_ledger SET broker_order_id = ?, updated_at = ? WHERE order_id = ?",
                            (
                                broker_order_id,
                                datetime.now(timezone.utc).isoformat(),
                                cand["order_id"],
                            ),
                        )
                        conn.commit()
                        row = conn.execute(
                            "SELECT * FROM orders_ledger WHERE order_id = ? LIMIT 1",
                            (cand["order_id"],),
                        ).fetchone()
                        break
    if row is None:
        _buffer_early_fyers_trade(broker_order_id, payload)
        return {"recorded": False, "buffered": True, "reason": "ORDER_NOT_IN_LEDGER"}

    account_id = str(
        row["account_id"] or payload.get("clientId") or payload.get("fyId") or ""
    ).strip()
    if not account_id:
        return {"recorded": False, "reason": "MISSING_ACCOUNT_ID"}

    raw_ts = (
        payload.get("orderDateTime")
        or payload.get("fill_time")
        or row["last_sync_at"]
        or row["updated_at"]
    )
    if raw_ts:
        try:
            dt_fill = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            if dt_fill.tzinfo is None:
                from config.constants import IST

                dt_fill = dt_fill.replace(tzinfo=IST).astimezone(timezone.utc)
            fill_time_str = dt_fill.isoformat()
        except (ValueError, TypeError) as exc_ts:
            logger.debug(
                f"[order_lifecycle] Trade fill timestamp fallback for {raw_ts!r}: {exc_ts}"
            )
            fill_time_str = datetime.now(timezone.utc).isoformat()
    else:
        fill_time_str = datetime.now(timezone.utc).isoformat()

    raw_side = payload.get("side")
    side = (
        "BUY"
        if str(raw_side).upper() in ("1", "BUY")
        else ("SELL" if str(raw_side).upper() in ("-1", "SELL") else str(row["side"] or "BUY"))
    )
    fill_res = record_execution_fill(
        account_id=account_id,
        broker_name="fyers",
        order_id=str(row["order_id"]),
        broker_order_id=broker_order_id,
        broker_trade_id=trade_id,
        symbol=str(row["symbol"]),
        exchange=str(row["exchange"] or "NSE"),
        segment=str(row["segment"] or "EQUITY_INTRADAY"),
        side=side,
        quantity=traded_qty,
        fill_price=trade_px,
        fill_time=fill_time_str,
        product=str(row["product"] or "MIS"),
    )
    prot_res = reconcile_fill_driven_protection(str(row["order_id"]))
    return {"recorded": True, "fill": fill_res, "protection": prot_res}


def reconcile_fill_driven_protection(order_id: str) -> dict[str, Any]:
    """Synchronize cumulative verified fills onto orders_ledger and stage fill-driven protection.

    Strictly bases protection size on persisted verified execution_fills (never order qty).
    Live automatic GTT submission stays blocked per docs/SAFETY_CONTRACTS.md while recording
    durable partial/full fill protection state and audit lineage.
    """
    _init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE order_id = ? LIMIT 1",
            (order_id,),
        ).fetchone()
        if row is None:
            return {"status": "NOT_FOUND", "order_id": order_id}

        fills = conn.execute(
            "SELECT quantity, fill_price FROM execution_fills WHERE order_id = ?",
            (order_id,),
        ).fetchall()
        verified_qty = sum(int(f["quantity"] or 0) for f in fills)
        weighted_cost = sum(int(f["quantity"] or 0) * float(f["fill_price"] or 0.0) for f in fills)
        avg_fill_px = (
            round(weighted_cost / verified_qty, 4)
            if verified_qty > 0
            else row["average_fill_price"]
        )

        auto_gtt = bool(row["auto_gtt_oco"]) if "auto_gtt_oco" in row.keys() else False
        sl_val = float(row["stop_loss"] or 0.0) if "stop_loss" in row.keys() else 0.0
        tgt_val = float(row["target"] or 0.0) if "target" in row.keys() else 0.0
        mode_val = str(row["mode"] or "PAPER").upper()
        order_qty = int(row["quantity"] or 0)
        cur_status = str(row["status"] or "")
        next_status = cur_status
        if verified_qty > 0 and cur_status in (
            "SUBMITTING",
            "OPEN",
            "PARTIALLY_FILLED",
            "SUBMITTED_PAPER",
        ):
            if order_qty > 0 and verified_qty >= order_qty:
                next_status = "FILLED_PAPER" if mode_val in ("PAPER", "SIMULATE") else "FILLED"
            else:
                next_status = "PARTIALLY_FILLED"

        prev_prot_qty = (
            int(row["protected_quantity"] or 0) if "protected_quantity" in row.keys() else 0
        )

        if not auto_gtt or sl_val <= 0 or verified_qty <= 0:
            conn.execute(
                """
                UPDATE orders_ledger
                SET status = ?,
                    filled_quantity = MAX(filled_quantity, ?),
                    average_fill_price = COALESCE(?, average_fill_price),
                    updated_at = ?
                WHERE order_id = ?
                """,
                (next_status, verified_qty, avg_fill_px, now_iso, order_id),
            )
            if row["parent_order_id"]:
                _reconcile_parent_order_in_conn(conn, str(row["parent_order_id"]), now_iso)
            if next_status in ("FILLED", "FILLED_PAPER", "REJECTED", "CANCELLED", "EXPIRED"):
                conn.execute(
                    "UPDATE account_risk_reservations SET status = 'RELEASED', updated_at = ? WHERE order_id = ? AND status = 'ACTIVE'",
                    (now_iso, order_id),
                )
            conn.commit()
            return {
                "status": "SKIPPED",
                "order_status": next_status,
                "order_id": order_id,
                "verified_filled_qty": verified_qty,
                "average_fill_price": avg_fill_px,
            }

        gtt_id = row["gtt_order_id"] if "gtt_order_id" in row.keys() else None
        if mode_val in ("PAPER", "SIMULATE"):
            prot_status = (
                "ACTIVE"
                if verified_qty >= int(row["quantity"] or verified_qty)
                else "PARTIAL_ACTIVE"
            )
            if verified_qty != prev_prot_qty:
                try:
                    from brokers.base import GTTLeg, GTTRequest
                    from engine.paper import PaperBroker

                    paper_broker = PaperBroker()
                    if gtt_id and hasattr(paper_broker, "cancel_gtt"):
                        try:
                            paper_broker.cancel_gtt(str(gtt_id))
                        except Exception as e_c_gtt:
                            logger.debug(
                                f"[order_lifecycle] Paper GTT replace cancel note: {e_c_gtt}"
                            )
                    exit_side = "SELL" if str(row["side"]).upper() == "BUY" else "BUY"
                    leg1 = GTTLeg(price=sl_val, trigger_price=sl_val, quantity=verified_qty)
                    leg2 = (
                        GTTLeg(price=tgt_val, trigger_price=tgt_val, quantity=verified_qty)
                        if tgt_val > 0
                        else None
                    )
                    gtt_res = paper_broker.place_gtt(
                        GTTRequest(
                            symbol=str(row["symbol"]),
                            exchange=str(row["exchange"] or "NSE"),
                            transaction_type=exit_side,
                            trigger_type="OCO" if leg2 else "SINGLE",
                            product=str(row["product"] or "MIS"),
                            leg1=leg1,
                            leg2=leg2,
                        )
                    )
                    if getattr(gtt_res, "gtt_id", None):
                        gtt_id = gtt_res.gtt_id
                except Exception as e_gtt:
                    logger.debug(f"[order_lifecycle] Paper fill GTT staging note: {e_gtt}")
                    prot_status = "DEGRADED"
        else:
            # SAFETY_CONTRACTS: Live automatic protective GTT submission remains blocked
            prot_status = "BLOCKED_LIVE_SAFETY"

        conn.execute(
            """
            UPDATE orders_ledger
            SET status = ?,
                filled_quantity = MAX(filled_quantity, ?),
                average_fill_price = COALESCE(?, average_fill_price),
                protection_status = ?,
                protected_quantity = ?,
                gtt_order_id = COALESCE(?, gtt_order_id),
                updated_at = ?
            WHERE order_id = ?
            """,
            (
                next_status,
                verified_qty,
                avg_fill_px,
                prot_status,
                verified_qty,
                gtt_id,
                now_iso,
                order_id,
            ),
        )
        if row["parent_order_id"]:
            _reconcile_parent_order_in_conn(conn, str(row["parent_order_id"]), now_iso)
        if next_status in ("FILLED", "FILLED_PAPER", "REJECTED", "CANCELLED"):
            conn.execute(
                "UPDATE account_risk_reservations SET status = 'RELEASED', updated_at = ? WHERE order_id = ? AND status = 'ACTIVE'",
                (now_iso, order_id),
            )
        conn.commit()

    _record_order_event(
        order_id,
        "FILL_DRIVEN_PROTECTION_SYNC",
        broker_name="fyers",
        broker_order_id=row["broker_order_id"],
        payload={
            "verified_filled_qty": verified_qty,
            "protection_status": prot_status,
            "protected_quantity": verified_qty,
            "stop_loss": sl_val,
            "target": tgt_val if tgt_val > 0 else None,
        },
    )
    return {
        "status": prot_status,
        "order_id": order_id,
        "verified_filled_qty": verified_qty,
        "protected_quantity": verified_qty,
        "gtt_order_id": gtt_id,
    }


def bind_fyers_order_stream() -> bool:
    """Attach idempotent order and fill reconciliation callbacks to fyers_order_stream."""
    global _FYERS_STREAM_BOUND
    with _FYERS_STREAM_BIND_LOCK:
        if _FYERS_STREAM_BOUND:
            return True
        from market.fyers_order_stream import fyers_order_stream

        fyers_order_stream.on_order(apply_fyers_stream_order_update)
        fyers_order_stream.on_trade(apply_fyers_stream_trade_fill)
        _FYERS_STREAM_BOUND = True
        return True


def mark_order_carried_to_cas(
    order_id: str,
    *,
    cas_phase: str = "CAS_ORDER_ENTRY_ALL",
    reason: str = "Carried over from CTS into Feb 2027 Phase 2 Closing Auction Session",
) -> dict[str, Any]:
    """Transition a resting OPEN / PARTIALLY_FILLED limit/iceberg order into CARRIED_TO_CAS."""
    _init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_oid = str(order_id or "").strip()
    if not clean_oid:
        return {"updated": False, "reason": "EMPTY_ORDER_ID"}
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE order_id = ?", (clean_oid,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return {"updated": False, "order_id": clean_oid, "reason": "ORDER_NOT_FOUND"}
        curr = str(row["status"] or "").upper().strip()
        if not is_valid_order_transition(curr, "CARRIED_TO_CAS"):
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
    _record_order_event(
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
    _init_orders_db()
    clean_acct = account_id.strip() if isinstance(account_id, str) and account_id.strip() else None
    now_iso = datetime.now(timezone.utc).isoformat()
    expired_ids: list[str] = []
    with _get_orders_db() as conn:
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
        _record_order_event(oid, "CAS_POST_CLOSE_EXPIRED", payload={"status": "EXPIRED"})
    return {
        "account_id": clean_acct,
        "carried_to_cas_count": len(pending_ids),
        "carried_order_ids": pending_ids,
        "expired_order_ids": expired_ids,
    }


def recover_stale_inflight_orders(account_id: Optional[str] = None) -> dict[str, Any]:
    """Reconcile broker orders and report remaining SUBMITTING / UNKNOWN_FREEZE intents."""
    try:
        sync_report = sync_execution_orders()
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
    _init_orders_db()
    with _get_orders_db() as conn:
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

    _init_orders_db()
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
            norm_t = _normalize_fyers_tag(raw_t)
            if norm_t and norm_t not in by_tag:
                by_tag[norm_t] = order
    changed = 0
    unknown_broker_orders = 0
    status_map = _BROKER_ORDER_STATUS_MAP
    events_to_record: list[tuple[str, str, int]] = []
    now_sync_iso = datetime.now(timezone.utc).isoformat()
    replayed_broker_ids: list[str] = []

    # Step 1: Resolve missing broker_order_id tags and snapshot known orders, then immediately release DB slot
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            pending_tag_rows = conn.execute(
                "SELECT * FROM orders_ledger WHERE broker_order_id IS NULL AND status IN ('SUBMITTING', 'UNKNOWN_FREEZE')"
            ).fetchall()
            for p_row in pending_tag_rows:
                p_oid = str(p_row["order_id"])
                matched_tag_order = by_tag.get(p_oid) or by_tag.get(_normalize_fyers_tag(p_oid))
                if not matched_tag_order or not getattr(matched_tag_order, "order_id", None):
                    continue
                b_oid_matched = str(matched_tag_order.order_id)
                cur_tag_up = conn.execute(
                    "UPDATE orders_ledger SET broker_order_id = ?, updated_at = ? WHERE order_id = ? AND broker_order_id IS NULL",
                    (b_oid_matched, now_sync_iso, p_oid),
                )
                if cur_tag_up.rowcount == 1:
                    replayed_broker_ids.append(b_oid_matched)

            known_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM orders_ledger WHERE broker_order_id IS NOT NULL"
                ).fetchall()
            ]
            conn.commit()
        except Exception:
            conn.rollback()
            raise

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
                ingest_broker_executions(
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
        with _get_orders_db() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            try:
                for row, new_status, b_filled_qty, b_avg_price in pending_status_updates:
                    cur_row = conn.execute(
                        "SELECT status, filled_quantity, symbol FROM orders_ledger WHERE order_id = ? LIMIT 1",
                        (row["order_id"],),
                    ).fetchone()
                    if cur_row is None:
                        continue
                    cur_status = str(cur_row["status"] or "").upper()
                    cur_filled = int(cur_row["filled_quantity"] or 0)
                    effective_status = new_status or cur_status
                    if new_status and not is_valid_order_transition(cur_status, effective_status):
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
                    _reconcile_parent_order_in_conn(conn, pid, now_parent_iso)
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
        _record_order_event(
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
        _replay_early_fyers_trades(b_oid)
    return {
        "provider": provider,
        "broker_orders_seen": len(by_id),
        "ledger_orders_updated": changed,
        "unknown_broker_orders": unknown_broker_orders,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }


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
    mode_info = get_trading_mode()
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
    preview = preview_order_intent(
        symbol=sym,
        side=side,  # type: ignore
        quantity=qty,
        price=px,
        order_type=order_type,  # type: ignore
        product="MIS",
    )

    # Step 2: Confirm Order Intent
    confirmed = confirm_order_intent(preview.order_id, preview.preview_hash)

    # Step 3: Execute Order Intent
    executed = execute_order_intent(confirmed.order_id)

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
    set_emergency_lockout(3600.0)
    broker = None
    positions_verified = True
    try:
        if mode == "SIMULATE":
            from engine.paper import PaperBroker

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
        lockout_until = set_emergency_lockout(3600.0)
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
            if oid and norm_st in ("OPEN", "SUBMITTED"):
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
            native_exit_requested = True
            flattened_positions.append(
                {"method": "native_exit_all_positions", "response": str(res)}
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
                getattr(p, "net_qty", None)
                or (p.get("net_qty") if isinstance(p, dict) else None)
                or (p.get("qty") if isinstance(p, dict) else 0)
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

    # 3. Activate 60-Minute Circuit Breaker Lockout
    lockout_until = set_emergency_lockout(3600.0)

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
    _init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    eff_mode = mode or get_trading_mode().mode.name
    eff_account = account_id or (
        "SIMULATED_PAPER_ACCOUNT" if eff_mode in ("OBSERVE", "SIMULATE") else None
    )
    payload_json = json.dumps(legs_snapshot or [])
    with _get_orders_db() as conn:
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
    _init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_orders_db() as conn:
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
    _init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_orders_db() as conn:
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


def _hydrate_spread_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    try:
        legs = json.loads(d.get("legs_json") or "[]")
    except (json.JSONDecodeError, TypeError, ValueError):
        legs = []
    children = get_child_orders(str(d["spread_id"]))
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
        "child_orders": [c.to_dict() for c in children],
        "created_at": d.get("created_at"),
        "updated_at": d.get("updated_at"),
    }


def get_spread_order(spread_id: str) -> Optional[dict[str, Any]]:
    """Retrieve a single multi-leg spread execution envelope with hydrated child intents."""
    _init_orders_db()
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM multi_leg_spreads WHERE spread_id = ? LIMIT 1",
            (spread_id,),
        ).fetchone()
    return _hydrate_spread_row(row) if row else None


def get_spread_orders(limit: int = 50) -> list[dict[str, Any]]:
    """List recent multi-leg spread execution envelopes with hydrated child intents."""
    _init_orders_db()
    lim = max(1, min(200, int(limit)))
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM multi_leg_spreads ORDER BY updated_at DESC LIMIT ?",
            (lim,),
        ).fetchall()
    return [_hydrate_spread_row(r) for r in rows]


def reconcile_spread_orders() -> list[dict[str, Any]]:
    """Reconcile non-terminal multi-leg spreads from durable child leg rows after crash or recovery."""
    _init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    reconciled: list[dict[str, Any]] = []
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        pending_spreads = conn.execute(
            """
            SELECT * FROM multi_leg_spreads
            WHERE status IN ('PENDING', 'SUBMITTING_HEDGES', 'SUBMITTING_SHORTS', 'UNKNOWN_FREEZE', 'PARTIALLY_FILLED')
            """
        ).fetchall()

        for sp in pending_spreads:
            spread_id = str(sp["spread_id"])
            try:
                planned_legs = json.loads(sp["legs_json"] or "[]")
            except (json.JSONDecodeError, TypeError, ValueError):
                planned_legs = []
            planned_count = len(planned_legs)

            children = conn.execute(
                "SELECT * FROM orders_ledger WHERE parent_order_id = ? ORDER BY slice_index ASC",
                (spread_id,),
            ).fetchall()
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
                record_audit_event(
                    event_type="SPREAD_RECONCILED",
                    mode=str(sp["mode"]),
                    actor="RECOVERY_WORKER",
                    details={
                        "spread_id": spread_id,
                        "previous_status": sp["status"],
                        "reconciled_status": new_status,
                        "net_fill_price": round(net_val, 2),
                    },
                )
                reconciled.append(
                    {
                        "spread_id": spread_id,
                        "previous_status": sp["status"],
                        "reconciled_status": new_status,
                        "net_fill_price": round(net_val, 2),
                    }
                )
        conn.commit()
    return reconciled
