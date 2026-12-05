"""
config/runtime_profile.py
─────────────────────────
Phase A Local-Laptop Runtime Profile (strict 8 GB RAM budget, Windows 11).

Provides:
  - Bounded DuckDB connection PRAGMAs (`memory_limit='1.5GB'`, `threads=4`,
    `temp_directory='<DATA_ROOT>/duckdb_tmp'`) preventing OOM on local machines.
  - Lightweight `HEADLESS_DESK_MODE=1` flag for running FastAPI `:8765` + browser
    dashboard without heavy Electron renderer overhead during backfills/expiry.
  - Real-time `psutil` process RSS + system RAM pressure telemetry (`> 80%` alert).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.paths import app_data_path

logger = logging.getLogger("config.runtime_profile")

DEFAULT_DUCKDB_MEMORY_LIMIT = "1.5GB"
DEFAULT_DUCKDB_THREADS = 4
MEMORY_PRESSURE_WARN_PCT = 80.0


def _entry_pause_state_file() -> Path:
    p = app_data_path("oms", "entry_pause_state.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def set_new_entries_paused(
    paused: bool, *, reason: str = "", actor: str = "SUPERVISOR"
) -> dict[str, Any]:
    """Persist new-entry pause state (protective exits remain permitted)."""
    payload = {
        "paused": bool(paused),
        "reason": str(reason or "").strip(),
        "actor": str(actor or "SUPERVISOR").strip(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    target = _entry_pause_state_file()
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)
    return payload


def is_new_entries_paused() -> tuple[bool, str, str]:
    """Return `(paused, reason, actor)` from disk without masking read failures."""
    target = _entry_pause_state_file()
    if not target.exists():
        return False, "", ""
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return (
            bool(raw.get("paused", False)),
            str(raw.get("reason") or ""),
            str(raw.get("actor") or ""),
        )
    except Exception as exc:
        logger.warning(
            "[runtime_profile] Failed reading entry pause state (fail-safe allow): %s", exc
        )
        return False, "", ""


def is_headless_desk_mode() -> bool:
    """Return True when running in lightweight browser-only headless desk profile."""
    return os.environ.get("HEADLESS_DESK_MODE", "").strip().lower() in ("1", "true", "yes", "on")


def get_duckdb_memory_limit() -> str:
    """Resolve configured DuckDB memory ceiling (default 1.5GB for 8 GB laptops)."""
    raw = os.environ.get("CHANAKYA_DUCKDB_MEMORY_LIMIT", "").strip()
    return raw or DEFAULT_DUCKDB_MEMORY_LIMIT


def get_duckdb_threads() -> int:
    """Resolve bounded DuckDB worker threads (default 4)."""
    raw = os.environ.get("CHANAKYA_DUCKDB_THREADS", "").strip()
    if raw:
        try:
            return max(1, min(16, int(raw)))
        except ValueError as exc:
            logger.debug("[runtime_profile] Invalid CHANAKYA_DUCKDB_THREADS %r: %s", raw, exc)
    return DEFAULT_DUCKDB_THREADS


def get_duckdb_temp_dir() -> Path:
    """Return and initialize canonical DuckDB spill directory inside DATA_ROOT."""
    tmp_dir = app_data_path("duckdb_tmp")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir


def apply_duckdb_runtime_pragmas(con: Any) -> dict[str, Any]:
    """Apply strict local memory, thread, and spill-directory PRAGMAs on a DuckDB connection."""
    mem_limit = get_duckdb_memory_limit()
    threads = get_duckdb_threads()
    tmp_dir = get_duckdb_temp_dir()
    safe_mem = mem_limit.replace("'", "''")
    safe_tmp = str(tmp_dir).replace("'", "''")
    con.execute(f"PRAGMA memory_limit='{safe_mem}'")
    con.execute(f"PRAGMA threads={int(threads)}")
    con.execute(f"PRAGMA temp_directory='{safe_tmp}'")
    return {
        "memory_limit": mem_limit,
        "threads": threads,
        "temp_directory": str(tmp_dir),
    }


def get_memory_pressure_snapshot() -> dict[str, Any]:
    """Collect current process RSS MB and host system RAM % cleanly (psutil or Windows native)."""
    mem_limit = get_duckdb_memory_limit()
    threads = get_duckdb_threads()
    tmp_dir = str(get_duckdb_temp_dir())
    headless = is_headless_desk_mode()
    try:
        from engine.memory_guard import get_memory_status

        st = get_memory_status(force=True)
        sys_pct = round(float(st.used_ram_pct), 2)
        return {
            "telemetry_source": "engine.memory_guard",
            "process_rss_mb": round(float(st.process_rss_mb), 2),
            "system_total_mb": round(float(st.total_ram_mb), 1),
            "system_available_mb": round(float(st.available_ram_mb), 1),
            "system_ram_pct": sys_pct,
            "warning_threshold_pct": MEMORY_PRESSURE_WARN_PCT,
            "high_pressure_warning": sys_pct > MEMORY_PRESSURE_WARN_PCT,
            "pressure_level": st.pressure_level,
            "headless_desk_mode": headless,
            "duckdb_memory_limit": mem_limit,
            "duckdb_threads": threads,
            "duckdb_temp_dir": tmp_dir,
        }
    except Exception as exc:
        logger.debug("[runtime_profile] Memory status telemetry fallback: %s", exc)
        return {
            "telemetry_source": "UNAVAILABLE",
            "process_rss_mb": None,
            "system_total_mb": None,
            "system_available_mb": None,
            "system_ram_pct": None,
            "warning_threshold_pct": MEMORY_PRESSURE_WARN_PCT,
            "high_pressure_warning": False,
            "headless_desk_mode": headless,
            "duckdb_memory_limit": mem_limit,
            "duckdb_threads": threads,
            "duckdb_temp_dir": tmp_dir,
        }
