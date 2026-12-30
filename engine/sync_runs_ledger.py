"""engine/sync_runs_ledger.py — Durable ``platform.db:data_sync_runs`` audit ledger.

Shared SSOT for scheduler & reconciliation run history so completion latches survive
process restarts without coupling generic job telemetry to ``eod_bars.db`` logic.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from config.constants import IST
from engine.db_pool import open_sqlite_connection
from storage.consolidated_topology import resolve_store_path

logger = logging.getLogger("engine.sync_runs_ledger")

_SYNC_SCHEMA_PATHS: set[str] = set()
_SYNC_SCHEMA_LOCK = threading.Lock()


def _platform_db_path() -> Path:
    return resolve_store_path("platform", "analysis_cache.db")


def ensure_sync_runs_schema(db_path: Path | None = None) -> Path:
    """Create durable ``data_sync_runs`` table inside platform.db."""
    target = db_path or _platform_db_path()
    key = str(target.resolve())
    if key in _SYNC_SCHEMA_PATHS and target.exists():
        return target
    conn = open_sqlite_connection(target, timeout_sec=10.0)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS data_sync_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_name TEXT NOT NULL,
                session_date TEXT NOT NULL,
                status TEXT NOT NULL,
                rows_ok INTEGER NOT NULL DEFAULT 0,
                rows_failed INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                error_summary TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sync_runs_job_date "
            "ON data_sync_runs (job_name, session_date DESC, id DESC)"
        )
        conn.commit()
        with _SYNC_SCHEMA_LOCK:
            _SYNC_SCHEMA_PATHS.add(key)
    finally:
        conn.close()
    return target


def record_sync_run(
    *,
    job_name: str,
    session_date: str,
    status: str,
    rows_ok: int = 0,
    rows_failed: int = 0,
    duration_ms: int = 0,
    error_summary: str = "",
    started_at: str | None = None,
    db_path: Path | None = None,
) -> None:
    """Persist one immutable scheduler run record into ``platform.db:data_sync_runs``."""
    target = ensure_sync_runs_schema(db_path)
    now_iso = datetime.now(IST).isoformat()
    conn = open_sqlite_connection(target, timeout_sec=10.0)
    try:
        conn.execute(
            """
            INSERT INTO data_sync_runs (
                job_name, session_date, status, rows_ok, rows_failed,
                duration_ms, error_summary, started_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(job_name),
                str(session_date)[:10],
                str(status).upper(),
                max(0, int(rows_ok)),
                max(0, int(rows_failed)),
                max(0, int(duration_ms)),
                (str(error_summary or "")[:300] or None),
                started_at or now_iso,
                now_iso,
            ),
        )
        conn.commit()
    except Exception as exc:
        logger.debug("[sync_runs_ledger] Failed recording sync run %s: %s", job_name, exc)
    finally:
        conn.close()


def get_last_successful_sync_dates(db_path: Path | None = None) -> dict[str, str]:
    """Return latest successful ``session_date`` per ``job_name`` (never hydrates PARTIAL)."""
    target = db_path or _platform_db_path()
    if not target.exists():
        return {}
    conn = open_sqlite_connection(target, timeout_sec=5.0, read_only=True, row_factory=None)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_sync_runs'"
        ).fetchone()
        if not exists:
            return {}
        rows = conn.execute(
            "SELECT job_name, MAX(session_date) FROM data_sync_runs "
            "WHERE status IN ('SUCCESS', 'COMPLETED') GROUP BY job_name"
        ).fetchall()
        return {str(r[0]): str(r[1]) for r in rows if r[0] and r[1]}
    except Exception as exc:
        logger.debug("[sync_runs_ledger] Failed reading last sync dates: %s", exc)
        return {}
    finally:
        conn.close()


def get_recent_sync_runs(limit: int = 50, db_path: Path | None = None) -> list[dict[str, Any]]:
    """Return recent durable sync run audit rows (newest first)."""
    target = db_path or _platform_db_path()
    if not target.exists():
        return []
    conn = open_sqlite_connection(target, timeout_sec=5.0, read_only=True)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_sync_runs'"
        ).fetchone()
        if not exists:
            return []
        rows = conn.execute(
            "SELECT id, job_name, session_date, status, rows_ok, rows_failed, "
            "duration_ms, error_summary, started_at, finished_at "
            "FROM data_sync_runs ORDER BY id DESC LIMIT ?",
            (max(1, min(500, int(limit))),),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        logger.debug("[sync_runs_ledger] Failed reading recent sync runs: %s", exc)
        return []
    finally:
        conn.close()


def reset_all() -> None:
    """Clear in-memory schema initialization latches (for hermetic pytest isolation)."""
    with _SYNC_SCHEMA_LOCK:
        _SYNC_SCHEMA_PATHS.clear()
