"""
engine/maintenance.py
─────────────────────
Central Production-Grade Storage Maintenance & Purge Engine for ChanakyaTrade.

Enforces institutional storage quotas tailored for a 100 GB SSD environment:
  - Target total storage footprint: < 10 GB (keeping 90+ GB free for SSD health & wear-leveling).
  - Tier A (Business Data): Permanent / strictly retained (orders, audit logs, accounts, journal).
  - Tier B (EOD & Models): 90-180 days retention (eod_snapshots, persona track records).
  - Tier C (Analytical Cache): 7-14 days retention (AI analyses, macro snapshots, FTS search index).
  - Tier D (Ephemeral & Diagnostics): 3-7 days retention (raw market ticks, disk JSON cache, rotated logs).
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from config.paths import app_data_dir, app_data_path

logger = logging.getLogger(__name__)


@dataclass
class StorageBreakdown:
    business_data_mb: float
    market_data_mb: float
    analysis_cache_mb: float
    disk_cache_mb: float
    telemetry_mb: float
    total_app_data_mb: float
    free_ssd_gb: float
    total_ssd_gb: float
    wal_mb: float = 0.0

    def to_dict(self) -> dict:
        return {
            "business_data_mb": round(self.business_data_mb, 2),
            "market_data_mb": round(self.market_data_mb, 2),
            "analysis_cache_mb": round(self.analysis_cache_mb, 2),
            "disk_cache_mb": round(self.disk_cache_mb, 2),
            "telemetry_mb": round(self.telemetry_mb, 2),
            "total_app_data_mb": round(self.total_app_data_mb, 2),
            "free_ssd_gb": round(self.free_ssd_gb, 2),
            "ssd_free_gb": round(self.free_ssd_gb, 2),
            "total_ssd_gb": round(self.total_ssd_gb, 2),
            "total_size_mb": round(self.total_app_data_mb, 2),
            "wal_mb": round(self.wal_mb, 2),
            "tiers": {
                "business": {
                    "size_mb": round(self.business_data_mb, 2),
                    "wal_mb": round(self.wal_mb, 2),
                },
                "market_data": {
                    "size_mb": round(self.market_data_mb, 2),
                },
                "analytics": {
                    "size_mb": round(self.analysis_cache_mb, 2),
                },
                "telemetry": {
                    "size_mb": round(self.telemetry_mb, 2),
                },
            },
        }


@dataclass
class MaintenanceReport:
    timestamp: str
    actions_taken: List[str]
    items_deleted: int
    bytes_reclaimed: int
    before_breakdown: StorageBreakdown
    after_breakdown: StorageBreakdown

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp,
            "actions_taken": self.actions_taken,
            "items_deleted": self.items_deleted,
            "bytes_reclaimed": self.bytes_reclaimed,
            "reclaimed_mb": round(self.bytes_reclaimed / (1024 * 1024), 2),
            "storage_before": self.before_breakdown.to_dict(),
            "storage_after": self.after_breakdown.to_dict(),
        }


def _file_or_dir_size_bytes(path: Path) -> int:
    """Return total bytes for a file or directory tree using fast scandir metadata."""
    try:
        if not path.exists():
            return 0
        if path.is_file():
            return path.stat().st_size
    except OSError:
        return 0
    total = 0
    stack = [os.fspath(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError as e_entry_stat:
                        logger.debug(
                            f"[engine.maintenance] Storage entry stat OSError suppressed: {e_entry_stat}"
                        )
        except OSError as e_os:
            logger.debug(f"[engine.maintenance] Storage walk OSError suppressed: {e_os}")
    return total


_STORAGE_CACHE_TTL_SECONDS = 300.0
_storage_lock = threading.Lock()
_storage_refresh_in_flight = False
_last_storage_breakdown: Optional[tuple[float, StorageBreakdown]] = None


def _compute_storage_breakdown_sync() -> StorageBreakdown:
    """Synchronously compute storage metrics across all tiers."""
    global _last_storage_breakdown
    now = time.time()
    root = app_data_dir()

    from storage.consolidated_topology import resolve_store_path

    # Business files
    business_files = list(
        dict.fromkeys(
            [
                resolve_store_path("oms", "orders.db"),
                resolve_store_path("oms", "audit.db"),
                resolve_store_path("oms", "risk_limits.db"),
                resolve_store_path("platform", "users.db"),
                root / "paper_portfolio.json",
                root / "trade_journal.json",
                root / "trade_memory.json",
            ]
        )
    )
    b_bytes = sum(_file_or_dir_size_bytes(f) for f in business_files)

    # Market data
    try:
        from engine.eod_store import _get_db_path as _get_eod_db_path

        _eod_db_path = _get_eod_db_path()
    except Exception:
        _eod_db_path = Path("data/eod_bars.db")
    m_bytes = (
        _file_or_dir_size_bytes(root / "market_data.db")
        + _file_or_dir_size_bytes(root / "persona_track_records.db")
        + _file_or_dir_size_bytes(_eod_db_path)
    )

    # Analysis Cache
    ac_paths = dict.fromkeys(
        [
            resolve_store_path("platform", "analysis_cache.db"),
            resolve_store_path("platform", "analysis_search.db"),
        ]
    )
    ac_bytes = sum(_file_or_dir_size_bytes(p) for p in ac_paths)

    # Disk Cache JSON files
    dc_bytes = _file_or_dir_size_bytes(root / "cache")

    # Telemetry and logs
    t_bytes = _file_or_dir_size_bytes(root / "telemetry")

    # Compute remaining root entries without re-walking cache/ and telemetry/ twice.
    total_bytes = dc_bytes + t_bytes
    try:
        skip_dirs = {"cache", "telemetry"}
        with os.scandir(root) as it:
            for entry in it:
                if entry.name in skip_dirs:
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        total_bytes += _file_or_dir_size_bytes(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total_bytes += entry.stat(follow_symlinks=False).st_size
                except OSError as e_root_stat:
                    logger.debug(
                        f"[engine.maintenance] Root storage entry stat OSError suppressed: {e_root_stat}"
                    )
    except OSError as e_os:
        logger.debug(f"[engine.maintenance] Root storage walk OSError suppressed: {e_os}")

    # Free SSD space
    try:
        usage = shutil.disk_usage(root)
        free_ssd_gb = usage.free / (1024**3)
        total_ssd_gb = usage.total / (1024**3)
    except Exception:
        free_ssd_gb = 0.0
        total_ssd_gb = 0.0

    # WAL files size
    wal_files = list(root.glob("*.db-wal")) + list(Path("data").glob("*.db-wal"))
    wal_bytes = sum(_file_or_dir_size_bytes(f) for f in wal_files)

    res = StorageBreakdown(
        business_data_mb=b_bytes / (1024 * 1024),
        market_data_mb=m_bytes / (1024 * 1024),
        analysis_cache_mb=ac_bytes / (1024 * 1024),
        disk_cache_mb=dc_bytes / (1024 * 1024),
        telemetry_mb=t_bytes / (1024 * 1024),
        total_app_data_mb=total_bytes / (1024 * 1024),
        free_ssd_gb=free_ssd_gb,
        total_ssd_gb=total_ssd_gb,
        wal_mb=wal_bytes / (1024 * 1024),
    )
    with _storage_lock:
        _last_storage_breakdown = (now, res)
    return res


def _trigger_storage_refresh_bg() -> None:
    """Spawn a single-flight background thread to refresh storage breakdown."""
    global _storage_refresh_in_flight
    with _storage_lock:
        if _storage_refresh_in_flight:
            return
        _storage_refresh_in_flight = True

    def _worker() -> None:
        global _storage_refresh_in_flight
        try:
            _compute_storage_breakdown_sync()
        except Exception as exc:
            logger.debug(f"[engine.maintenance] Background storage breakdown note: {exc}")
        finally:
            with _storage_lock:
                _storage_refresh_in_flight = False

    threading.Thread(target=_worker, daemon=True, name="storage-breakdown-bg").start()


def get_storage_breakdown(force: bool = False, stale_ok: bool = False) -> StorageBreakdown:
    """Analyze current storage allocation across tiers and SSD free space with 300s caching."""
    now = time.time()
    with _storage_lock:
        cached = _last_storage_breakdown
    if not force and cached:
        cached_ts, cached_res = cached
        if (now - cached_ts) < _STORAGE_CACHE_TTL_SECONDS:
            return cached_res
        if stale_ok:
            _trigger_storage_refresh_bg()
            return cached_res

    if stale_ok and not force:
        _trigger_storage_refresh_bg()
        root = app_data_dir()
        try:
            usage = shutil.disk_usage(root)
            free_ssd_gb = usage.free / (1024**3)
            total_ssd_gb = usage.total / (1024**3)
        except Exception:
            free_ssd_gb = 0.0
            total_ssd_gb = 0.0
        return StorageBreakdown(
            business_data_mb=0.0,
            market_data_mb=0.0,
            analysis_cache_mb=0.0,
            disk_cache_mb=0.0,
            telemetry_mb=0.0,
            total_app_data_mb=0.0,
            free_ssd_gb=free_ssd_gb,
            total_ssd_gb=total_ssd_gb,
            wal_mb=0.0,
        )

    return _compute_storage_breakdown_sync()


def run_maintenance_purge(
    raw_tick_retention_days: int = 30,
    disk_cache_retention_days: int = 30,
    alert_retention_days: int = 30,
    export_retention_days: int = 30,
    vacuum_databases: bool = False,
) -> MaintenanceReport:
    """
    Execute institutional purge policy across ephemeral data while preserving business data.
    """
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat()
    before_breakdown = get_storage_breakdown()
    actions: List[str] = []
    items_deleted = 0

    # 1. Tier D: Purge raw market ticks (high write churn)
    try:
        from market.tick_store import prune_tick_archive

        deleted_ticks = prune_tick_archive(
            retention_days=min(raw_tick_retention_days, 7), max_rows=50_000
        )
        if deleted_ticks > 0:
            actions.append(
                f"Pruned {deleted_ticks} ephemeral market ticks older than {raw_tick_retention_days} days."
            )
            items_deleted += deleted_ticks
    except Exception as e:
        logger.warning(f"Error pruning market ticks: {e}")

    # 1b. Tier D: Enforce Parquet tick warehouse retention + compact segments.
    # Without this the 30-day retention is advisory only and segment directories
    # would grow without bound (previously reachable via API only).
    try:
        from engine.tick_warehouse import get_tick_warehouse

        warehouse = get_tick_warehouse()
        purged_partitions = warehouse.purge_expired_partitions(
            retention_days=raw_tick_retention_days
        )
        if purged_partitions > 0:
            actions.append(
                f"Purged {purged_partitions} expired tick warehouse partitions "
                f"older than {raw_tick_retention_days} days."
            )
            items_deleted += purged_partitions
        absorbed_segments = warehouse.compact_all_partitions(rollup_closed=True)
        if absorbed_segments > 0:
            actions.append(
                f"Compacted {absorbed_segments} tick warehouse segments into merged generations."
            )
    except Exception as e:
        logger.warning(f"Error maintaining tick warehouse: {e}")

    # 1c. Tier D: Compact the historical bar warehouse (append-only segments).
    try:
        from engine.historical_warehouse import historical_warehouse

        absorbed_bars = historical_warehouse.compact_all()
        if absorbed_bars > 0:
            actions.append(
                f"Compacted {absorbed_bars} historical bar segments into merged datasets."
            )
    except Exception as e:
        logger.warning(f"Error compacting historical warehouse: {e}")

    # 2. Tier D: Prune JSON disk cache files
    try:
        from market.disk_cache import prune_disk_cache

        deleted_files = prune_disk_cache(
            max_age_days=disk_cache_retention_days, max_total_mb=2048.0
        )
        if deleted_files > 0:
            actions.append(
                f"Purged {deleted_files} stale OHLCV JSON cache files from ~/.trading_platform/cache/."
            )
            items_deleted += deleted_files
    except Exception as e:
        logger.warning(f"Error pruning disk cache: {e}")

    # 3. Tier C: Prune expired AI analysis & macro entries
    try:
        from engine.analysis_cache import analysis_cache

        deleted_analyses = analysis_cache.prune()
        if deleted_analyses > 0:
            actions.append(
                f"Pruned {deleted_analyses} expired AI multi-agent & macro analyses from analysis_cache.db."
            )
            items_deleted += deleted_analyses
    except Exception as e:
        logger.warning(f"Error pruning analysis cache: {e}")

    # 3b. Tier B: Auto-verify EOD store physical envelope sanity
    try:
        from engine.eod_store import repair_eod_store_anomalies

        repair_res = repair_eod_store_anomalies()
        repaired = repair_res.get("repaired_bars", 0)
        deleted = repair_res.get("deleted_bars", 0)
        if repaired > 0 or deleted > 0:
            actions.append(
                f"Repaired {repaired} envelope anomalies and pruned {deleted} non-physical bars in eod_bars.db."
            )
            items_deleted += deleted
    except Exception as e:
        logger.warning(f"Error checking EOD store anomalies: {e}")

    # 3c. Tier D: Purge zombie, expired, and quarantined records from auto_alerts.json
    try:
        from engine.auto_alert_engine import auto_alert_engine

        purged_alerts = auto_alert_engine.cleanup_archived_records(
            max_age_days=alert_retention_days
        )
        purged_expired = auto_alert_engine.purge_expired_alerts()
        total_alert_purges = purged_alerts + purged_expired
        if total_alert_purges > 0:
            actions.append(
                f"Purged {total_alert_purges} stale, expired, and quarantined records from auto_alerts.json (older than {alert_retention_days}d)."
            )
            items_deleted += total_alert_purges
    except Exception as e:
        logger.warning(f"Error pruning auto alerts: {e}")

    # 4. Tier D: Prune old exported PDFs & reports
    try:
        exports_dir = app_data_path("exports")
        if exports_dir.exists():
            cutoff = (now - timedelta(days=export_retention_days)).timestamp()
            deleted_exports = 0
            for f in exports_dir.glob("*"):
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    deleted_exports += 1
            if deleted_exports > 0:
                actions.append(
                    f"Purged {deleted_exports} exported reports older than {export_retention_days} days."
                )
                items_deleted += deleted_exports
    except Exception as e:
        logger.warning(f"Error pruning exports: {e}")

    # 4b. Tier D: Purge orphaned temporary files (NEVER delete backups/ archive directory!)
    try:
        app_dir = app_data_dir()
        backups_root = (app_dir / "backups").resolve()
        cutoff_tmp = (now - timedelta(hours=24)).timestamp()
        deleted_tmp = 0
        for f in app_dir.glob("*"):
            if f.is_file() and f.resolve().parent != backups_root:
                name = f.name
                is_obsolete = name.endswith(".tmp") or ".remediated." in name or ".tmp." in name
                if is_obsolete and f.stat().st_mtime < cutoff_tmp:
                    f.unlink(missing_ok=True)
                    deleted_tmp += 1
        if deleted_tmp > 0:
            actions.append(
                f"Purged {deleted_tmp} orphaned temporary files older than 24 hours (operator .bak/backups preserved)."
            )
            items_deleted += deleted_tmp
    except Exception as e:
        logger.warning(f"Error pruning temporary files: {e}")

    # 4c. Compress legacy bloated SQLite alert/outbox JSON payloads before vacuum pass
    try:
        from engine.sqlite_store import alert_sqlite_store

        compacted_rows = alert_sqlite_store.compact_bloated_payloads()
        if compacted_rows > 0:
            actions.append(f"Compressed {compacted_rows} legacy alert/outbox SQLite payloads.")
    except Exception as e_cmp:
        logger.debug(f"Alert payload compression note: {e_cmp}")

    # 5. Checkpoint WAL logs for SQLite databases with active TRUNCATE
    try:
        from engine.eod_store import _get_db_path as _get_eod_db_path

        _eod_db_path = _get_eod_db_path()
    except Exception:
        _eod_db_path = Path("data/eod_bars.db")
    from storage.consolidated_topology import resolve_store_path

    databases = list(
        dict.fromkeys(
            [
                resolve_store_path("oms", "orders.db"),
                resolve_store_path("oms", "audit.db"),
                resolve_store_path("oms", "risk_limits.db"),
                resolve_store_path("platform", "users.db"),
                resolve_store_path("platform", "analysis_cache.db"),
                resolve_store_path("platform", "analysis_search.db"),
                resolve_store_path("platform", "backtest_results.db"),
                resolve_store_path("alerts", "chanakya_ledger.db"),
                resolve_store_path("alerts", "learning_memory.db"),
                resolve_store_path("alerts", "persona_track_records.db"),
                resolve_store_path("alerts", "memory/trade_episodes.db"),
                resolve_store_path("alerts", "incubation_pipeline.db"),
                resolve_store_path("alerts", "stage1_rollout.db"),
                app_data_path("market_data.db"),
                app_data_path("instrument_master.db"),
                app_data_path("iv_history.db"),
                _eod_db_path,
            ]
        )
    )

    from engine.db_pool import vacuum_sqlite_db

    vacuumed_dbs: list[str] = []
    for db_file in databases:
        if db_file.exists():
            try:
                vres = vacuum_sqlite_db(db_file, full=vacuum_databases)
                if vres.get("action") != "none":
                    vacuumed_dbs.append(
                        f"{db_file.name}({vres['action']}: {vres['size_before_mb']}MB->{vres['size_after_mb']}MB)"
                    )
            except Exception as e_wal:
                logger.debug(f"WAL/vacuum maintenance note for {db_file.name}: {e_wal}")

    if vacuum_databases:
        detail = f" ({', '.join(vacuumed_dbs)})" if vacuumed_dbs else ""
        actions.append(
            f"Checkpointed SQLite WAL logs and executed VACUUM across databases to reclaim fragmented pages{detail}."
        )
    elif vacuumed_dbs:
        actions.append(
            "Checkpointed SQLite WAL logs & reclaimed fragmented pages (VACUUM): "
            + ", ".join(vacuumed_dbs)
        )

    after_breakdown = get_storage_breakdown()
    bytes_reclaimed = max(
        0,
        int((before_breakdown.total_app_data_mb - after_breakdown.total_app_data_mb) * 1024 * 1024),
    )

    if not actions:
        actions.append("All storage tiers within retention quotas. No purge required.")

    report = MaintenanceReport(
        timestamp=timestamp,
        actions_taken=actions,
        items_deleted=items_deleted,
        bytes_reclaimed=bytes_reclaimed,
        before_breakdown=before_breakdown,
        after_breakdown=after_breakdown,
    )
    return report
