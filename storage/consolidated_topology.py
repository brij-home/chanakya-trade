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

import os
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


def resolve_consolidated_mode_readonly() -> tuple[bool, str]:
    """Detect active consolidated DB topology even when invoked outside dotenv boot."""
    if os.environ.get("CHANAKYA_USE_CONSOLIDATED_DBS", "").strip() == "1":
        return True, "env"
    if os.environ.get("CHANAKYA_TESTING") != "1" and app_data_path("oms.db").exists():
        for env_p in (Path(__file__).resolve().parent.parent / ".env", app_data_path(".env")):
            if not env_p.exists():
                continue
            try:
                for raw_ln in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    ln = raw_ln.strip().lstrip("\ufeff")
                    if ln.startswith("CHANAKYA_USE_CONSOLIDATED_DBS="):
                        if ln.split("=", 1)[1].strip() == "1":
                            return True, f"dotenv:{env_p.name}"
            except OSError:
                continue
    return False, "legacy"


def resolve_store_path(store_key: str, legacy_filename: str) -> Path:
    """Resolve DB path: legacy file by default, consolidated 4-DB store when opted in.

    Requires ``CHANAKYA_USE_CONSOLIDATED_DBS=1`` (in env, or active ``.env`` outside tests)
    AND a pre-built consolidated target file (``scripts/consolidate_dbs.py --execute && --verify``).
    """
    use_cons, _ = resolve_consolidated_mode_readonly()
    if use_cons and store_key in CONSOLIDATED_STORES:
        target = get_target_db_path(store_key)
        if target.exists():
            return target
    return app_data_path(legacy_filename)


def get_component_schema_version(
    conn: object,
    *,
    component: str,
    fallback_user_version: bool = False,
) -> int:
    """Read a component's schema version from ``_schema_migrations``.

    When ``fallback_user_version`` is True (legacy single-component DBs only),
    falls back to ``PRAGMA user_version`` if ``_schema_migrations`` or the row is absent.
    For consolidated multi-component DBs keep it False so missing component rows fail closed as 0.
    """
    has_table = conn.execute(  # type: ignore[attr-defined]
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_schema_migrations'"
    ).fetchone()
    if has_table:
        row = conn.execute(  # type: ignore[attr-defined]
            "SELECT version FROM _schema_migrations WHERE component = ?",
            (component,),
        ).fetchone()
        if row is not None and row[0] is not None:
            return int(row[0])
    if fallback_user_version:
        uv_row = conn.execute("PRAGMA user_version").fetchone()  # type: ignore[attr-defined]
        return int(uv_row[0] or 0) if uv_row else 0
    return 0


def apply_component_migrations(
    conn: object,
    *,
    component: str,
    migrations: dict[int, object],
) -> int:
    """Apply collision-free per-component schema migrations inside a shared consolidated DB.

    Because SQLite ``PRAGMA user_version`` is database-wide (e.g. both ``chanakya_ledger`` and
    ``learning_memory`` start at v1 inside ``alerts.db``), consolidated stores MUST track versions
    per component in ``_schema_migrations(component TEXT PRIMARY KEY, version INTEGER)``.
    """
    conn.execute(  # type: ignore[attr-defined]
        """
        CREATE TABLE IF NOT EXISTS _schema_migrations (
            component TEXT PRIMARY KEY,
            version INTEGER NOT NULL,
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    row = conn.execute(  # type: ignore[attr-defined]
        "SELECT version FROM _schema_migrations WHERE component = ?",
        (component,),
    ).fetchone()
    current = int(row[0]) if row else 0
    for target_ver in sorted(v for v in migrations if v > current):
        fn = migrations[target_ver]
        fn(conn)  # type: ignore[operator]
        conn.execute(  # type: ignore[attr-defined]
            """
            INSERT INTO _schema_migrations (component, version, updated_at)
            VALUES (?, ?, datetime('now'))
            ON CONFLICT(component) DO UPDATE SET
                version = excluded.version,
                updated_at = excluded.updated_at
            """,
            (component, int(target_ver)),
        )
        current = int(target_ver)
    return current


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
