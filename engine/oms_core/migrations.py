"""
engine/oms_core/migrations.py — Idempotent SQLite schema initialization and migrations for orders.db.
"""

from __future__ import annotations

import logging
import sqlite3
import threading

from engine.oms_core._facade import ol_facade

logger = logging.getLogger("chanakya.order_lifecycle")


_ORDERS_SCHEMA_LOCK = threading.Lock()


_INITIALIZED_ORDER_DB_PATHS: set[str] = set()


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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders_ledger(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_parent ON orders_ledger(parent_order_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_acc_mode_parent_created ON orders_ledger(account_id, mode, parent_order_id, created_at, status)"
    )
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
        "CREATE INDEX IF NOT EXISTS idx_fills_account_symbol ON execution_fills(account_id, symbol)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_fills_order_id ON execution_fills(order_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fills_account_seq_time ON execution_fills(account_id, sequence_num, fill_time)"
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
            side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            arrival_price REAL NOT NULL CHECK (arrival_price > 0.0),
            fill_price REAL NOT NULL CHECK (fill_price > 0.0),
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
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS early_broker_fills (
            broker_name TEXT NOT NULL,
            broker_trade_id TEXT NOT NULL,
            broker_order_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (broker_name, broker_trade_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_early_fills_order ON early_broker_fills(broker_name, broker_order_id)"
    )


def _init_orders_db():
    """Ensure the orders SQLite database matches ORDER_SCHEMA_VERSION once per DB path (no hot-path DDL)."""
    from engine.db_pool import apply_sqlite_migrations

    db_file = ol_facade()._get_db_path()
    current_path = str(db_file)
    if current_path in _INITIALIZED_ORDER_DB_PATHS and db_file.exists():
        return
    with _ORDERS_SCHEMA_LOCK:
        if current_path in _INITIALIZED_ORDER_DB_PATHS and db_file.exists():
            return
        with ol_facade()._get_orders_db() as conn:
            order_migs = {
                1: _migrate_orders_v1,
                2: _migrate_orders_v2,
                3: _migrate_orders_v3,
            }
            if db_file.name == "oms.db":
                from storage.consolidated_topology import apply_component_migrations

                apply_component_migrations(conn, component="orders", migrations=order_migs)
            else:
                apply_sqlite_migrations(conn, order_migs)
            _ensure_tco_mode_column(conn)
            _INITIALIZED_ORDER_DB_PATHS.add(current_path)


def clear_schema_ready_cache() -> None:
    """Clear cached initialized DB paths during pool close or test reset."""
    with _ORDERS_SCHEMA_LOCK:
        _INITIALIZED_ORDER_DB_PATHS.clear()
