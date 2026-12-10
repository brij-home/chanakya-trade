"""
storage/state_db.py
───────────────────
Phase 1B B12 unified SQLite state access facade bridging `engine.db_pool`,
`config.paths`, and normalized operational ledger tables (`daily_mtm_snapshots`,
`risk_breaches`, `reconciliation_logs`) inside canonical `DATA_ROOT`.
"""

from __future__ import annotations

from config.paths import (
    app_data_dir,
    app_data_path,
    assert_single_data_root,
    detect_shadow_data_roots,
)
from engine.db_pool import (
    SQLiteConnectionPool,
    apply_sqlite_migrations,
    close_all_sqlite_pools,
    configure_sqlite_connection,
    get_sqlite_pool,
    managed_sqlite_connection,
    migrate_runtime_databases_to_wal,
    open_sqlite_connection,
    vacuum_sqlite_db,
)
from engine.order_lifecycle import (
    ORDER_SCHEMA_VERSION,
    establish_reconciliation_baseline,
    get_execution_tco_breakdown,
    mark_order_carried_to_cas,
    query_recent_daily_mtm_snapshots,
    query_recent_reconciliation_logs,
    query_recent_risk_breaches,
    reconcile_cas_carryover_orders,
    record_daily_mtm_snapshot,
    record_execution_tco,
    record_reconciliation_log,
    record_risk_breach,
    summarize_execution_tco,
)

__all__ = [
    "ORDER_SCHEMA_VERSION",
    "SQLiteConnectionPool",
    "app_data_dir",
    "app_data_path",
    "apply_sqlite_migrations",
    "assert_single_data_root",
    "close_all_sqlite_pools",
    "configure_sqlite_connection",
    "detect_shadow_data_roots",
    "establish_reconciliation_baseline",
    "get_execution_tco_breakdown",
    "get_sqlite_pool",
    "managed_sqlite_connection",
    "mark_order_carried_to_cas",
    "migrate_runtime_databases_to_wal",
    "open_sqlite_connection",
    "query_recent_daily_mtm_snapshots",
    "query_recent_reconciliation_logs",
    "query_recent_risk_breaches",
    "reconcile_cas_carryover_orders",
    "record_daily_mtm_snapshot",
    "record_execution_tco",
    "record_reconciliation_log",
    "record_risk_breach",
    "summarize_execution_tco",
    "vacuum_sqlite_db",
]
