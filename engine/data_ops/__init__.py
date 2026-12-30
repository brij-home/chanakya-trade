"""Wave 2 Domain Barrel: Data Operations, Warehousing, Gap-Filling & Health.

Zero-breakage namespace grouping existing canonical modules without breaking
direct imports or monkeypatch targets.
"""

from __future__ import annotations

from engine.data_health_contract import evaluate_data_health_contract
from engine.data_sync_scheduler import DataSyncScheduler, data_sync_scheduler
from engine.fyers_5s_gap_filler import backfill_5s_gap_window, rollup_5s_to_intraday
from engine.fyers_preopen_watchdog import check_preopen_fyers_auth
from engine.fyers_tx_audit import fetch_fyers_tx_audit_snapshot
from engine.historical_warehouse import HistoricalWarehouse, historical_warehouse
from engine.option_chain_archiver import archive_active_index_option_chains
from engine.tick_warehouse import TickWarehouse, get_tick_warehouse

__all__ = [
    "DataSyncScheduler",
    "HistoricalWarehouse",
    "TickWarehouse",
    "archive_active_index_option_chains",
    "backfill_5s_gap_window",
    "check_preopen_fyers_auth",
    "data_sync_scheduler",
    "evaluate_data_health_contract",
    "fetch_fyers_tx_audit_snapshot",
    "get_tick_warehouse",
    "historical_warehouse",
    "rollup_5s_to_intraday",
]
