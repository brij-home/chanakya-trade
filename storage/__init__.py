"""Unified institutional storage package (Phase 1B B12)."""

from storage.market_lake import (
    DuckDBMarketLake,
    compute_expiry_settlement_vwap,
    get_market_lake,
    session_regime_tag_for_date,
)
from storage.state_db import (
    apply_sqlite_migrations,
    assert_single_data_root,
    close_all_sqlite_pools,
    configure_sqlite_connection,
    detect_shadow_data_roots,
    get_sqlite_pool,
    managed_sqlite_connection,
    migrate_runtime_databases_to_wal,
    open_sqlite_connection,
    query_recent_daily_mtm_snapshots,
    query_recent_reconciliation_logs,
    query_recent_risk_breaches,
    record_daily_mtm_snapshot,
    record_reconciliation_log,
    record_risk_breach,
)

__all__ = [
    "DuckDBMarketLake",
    "apply_sqlite_migrations",
    "assert_single_data_root",
    "close_all_sqlite_pools",
    "compute_expiry_settlement_vwap",
    "configure_sqlite_connection",
    "detect_shadow_data_roots",
    "get_market_lake",
    "get_sqlite_pool",
    "managed_sqlite_connection",
    "migrate_runtime_databases_to_wal",
    "open_sqlite_connection",
    "query_recent_daily_mtm_snapshots",
    "query_recent_reconciliation_logs",
    "query_recent_risk_breaches",
    "record_daily_mtm_snapshot",
    "record_reconciliation_log",
    "record_risk_breach",
    "session_regime_tag_for_date",
]
