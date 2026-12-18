"""
storage/consolidated_topology.py
────────────────────────────────
Canonical target 4-DB + Compacted Parquet Lake topology mapping approved by owner:
  1. oms.db       — orders, reservations, fills, early_fills, daily_trades, risk_breaches, audit chain
  2. alerts.db    — alerts, alert_events, alert_outbox, learning/episodes, calibration, compute_commands
  3. platform.db  — users, sessions, cache, search, backtest results, telemetry
  4. lake/        — compacted ZSTD Parquet partitions (eod_bars, market_data, iv_history, ticks)

Provides safe read-only audit and online table-copy helpers used by ``scripts/consolidate_dbs.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from config.paths import app_data_path


@dataclass(frozen=True)
class TargetStoreSpec:
    name: str
    filename: str
    purpose: str
    source_dbs: tuple[str, ...]


CONSOLIDATED_STORES: Mapping[str, TargetStoreSpec] = {
    "oms": TargetStoreSpec(
        name="oms",
        filename="oms.db",
        purpose="Single ACID boundary for orders, reservations, fills, daily risk limits, GTTs & hash-chained audit",
        source_dbs=("orders.db", "risk_limits.db", "audit.db"),
    ),
    "alerts": TargetStoreSpec(
        name="alerts",
        filename="alerts.db",
        purpose="Alerts, WAL events, destination-aware outbox, compute commands, calibration & episodic memory",
        source_dbs=(
            "chanakya_ledger.db",
            "learning_memory.db",
            "persona_track_records.db",
            "incubation_pipeline.db",
            "stage1_rollout.db",
            "calibration/cusum_watchdog.db",
            "memory/trade_episodes.db",
        ),
    ),
    "platform": TargetStoreSpec(
        name="platform",
        filename="platform.db",
        purpose="Auth users/sessions, analysis cache/search, backtest artifacts & ops telemetry",
        source_dbs=(
            "users.db",
            "analysis_cache.db",
            "analysis_search.db",
            "backtest_results.db",
        ),
    ),
}

LAKE_SOURCE_DBS: tuple[str, ...] = ("market_data.db", "iv_history.db")


def get_target_db_path(store_key: str) -> Path:
    spec = CONSOLIDATED_STORES[store_key]
    return app_data_path(spec.filename)


def inspect_topology_footprint() -> dict[str, object]:
    """Read-only report of current source DB sizes vs consolidated targets."""
    report: dict[str, object] = {"targets": {}, "lake_sources": {}}
    targets: dict[str, dict[str, object]] = {}
    for key, spec in CONSOLIDATED_STORES.items():
        sources = []
        total_bytes = 0
        for rel in spec.source_dbs:
            fp = app_data_path(rel)
            if fp.exists():
                sz = fp.stat().st_size
                total_bytes += sz
                sources.append({"path": str(fp), "bytes": sz})
        targets[key] = {
            "target_path": str(app_data_path(spec.filename)),
            "target_exists": app_data_path(spec.filename).exists(),
            "source_count": len(sources),
            "source_mb": round(total_bytes / (1024 * 1024), 2),
            "sources": sources,
        }
    report["targets"] = targets
    lake_info = []
    for rel in LAKE_SOURCE_DBS:
        fp = app_data_path(rel)
        if fp.exists():
            lake_info.append({"path": str(fp), "mb": round(fp.stat().st_size / (1024 * 1024), 2)})
    shadow_eod = Path("data/eod_bars.db")
    if shadow_eod.exists():
        lake_info.append(
            {
                "path": str(shadow_eod.resolve()),
                "mb": round(shadow_eod.stat().st_size / (1024 * 1024), 2),
            }
        )
    report["lake_sources"] = lake_info
    return report
