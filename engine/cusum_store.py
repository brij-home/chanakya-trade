"""
engine/cusum_store.py
─────────────────────
SQLite WAL + atomic JSON persistence layer for Sequential CUSUM Drift Watchdog.
Uses ``engine.db_pool.managed_sqlite_connection`` + ``atomic_write_json`` SSOT helpers.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any

from engine.db_pool import managed_sqlite_connection
from engine.storage.atomic_json import atomic_write_json

logger = logging.getLogger("engine.cusum_watchdog")


def _sqlite_path_for(json_target: Path) -> Path:
    if json_target.name == "cusum_watchdog.json":
        try:
            from config.paths import app_data_path
            from storage.consolidated_topology import resolve_store_path

            if (
                json_target.resolve()
                == app_data_path("calibration", "cusum_watchdog.json").resolve()
            ):
                return resolve_store_path("alerts", "calibration/cusum_watchdog.db")
        except Exception as exc_cusum:
            logger.debug("[cusum_store] Consolidated path check fallback: %s", exc_cusum)
    return json_target.with_suffix(".db")


def _ensure_tables(conn: Any) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cusum_configs (
            detector TEXT NOT NULL,
            stream TEXT NOT NULL,
            mu_0 REAL NOT NULL,
            sigma_0 REAL NOT NULL,
            k REAL NOT NULL,
            h REAL NOT NULL,
            warn_ratio REAL NOT NULL,
            min_warmup INTEGER NOT NULL,
            tail TEXT NOT NULL,
            cooldown_ticks INTEGER NOT NULL,
            PRIMARY KEY (detector, stream)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cusum_states (
            detector TEXT NOT NULL,
            stream TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY (detector, stream)
        )
        """
    )


def persist_cusum_snapshot(
    target: Path,
    configs: dict[tuple[str, str], Any],
    states: dict[tuple[str, str], Any],
) -> None:
    """Persist CUSUM configs & states atomically to SQLite WAL and mirror JSON."""
    payload = {
        "configs": {f"{det}::{st}": asdict(cfg) for (det, st), cfg in configs.items()},
        "states": {
            f"{det}::{st}": {
                "detector": st_obj.detector,
                "stream": st_obj.stream,
                "mu_0": st_obj.mu_0,
                "sigma_0": st_obj.sigma_0,
                "k": st_obj.k,
                "h": st_obj.h,
                "warn_ratio": st_obj.warn_ratio,
                "min_warmup": st_obj.min_warmup,
                "tail": st_obj.tail,
                "cooldown_ticks": st_obj.cooldown_ticks,
                "s_pos": st_obj.s_pos,
                "s_neg": st_obj.s_neg,
                "sample_count": st_obj.sample_count,
                "last_z": st_obj.last_z,
                "last_value": st_obj.last_value,
                "state": st_obj.state,
                "cooldown_remaining": st_obj.cooldown_remaining,
                "alarm_count": st_obj.alarm_count,
                "last_alarm_at": st_obj.last_alarm_at,
                "updated_at": st_obj.updated_at,
                "seen_record_ids": st_obj.seen_record_ids[-100:],
            }
            for (det, st), st_obj in states.items()
        },
    }
    try:
        db_path = _sqlite_path_for(target)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with managed_sqlite_connection(db_path, timeout_sec=10.0) as conn:
            with conn:
                _ensure_tables(conn)
                conn.execute("DELETE FROM cusum_configs")
                for (det, st), cfg in configs.items():
                    conn.execute(
                        """
                        INSERT INTO cusum_configs
                            (detector, stream, mu_0, sigma_0, k, h, warn_ratio, min_warmup, tail, cooldown_ticks)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            det,
                            st,
                            float(cfg.mu_0),
                            float(cfg.sigma_0),
                            float(cfg.k),
                            float(cfg.h),
                            float(cfg.warn_ratio),
                            int(cfg.min_warmup),
                            str(cfg.tail),
                            int(cfg.cooldown_ticks),
                        ),
                    )
                conn.execute("DELETE FROM cusum_states")
                for (det, st), st_obj in states.items():
                    conn.execute(
                        "INSERT INTO cusum_states (detector, stream, payload_json) VALUES (?, ?, ?)",
                        (det, st, json.dumps(payload["states"][f"{det}::{st}"])),
                    )
    except Exception as exc_db:
        logger.debug("[CusumStore] SQLite persist skipped: %s", exc_db)

    try:
        atomic_write_json(target, payload, indent=2)
    except Exception as exc_json:
        logger.debug("[CusumStore] JSON mirror persist skipped: %s", exc_json)


def load_cusum_snapshot(
    target: Path,
    cfg_cls: type,
    state_cls: type,
) -> tuple[dict[tuple[str, str], Any], dict[tuple[str, str], Any]]:
    """Load persisted CUSUM configs and states (SQLite WAL primary, JSON fallback)."""
    configs: dict[tuple[str, str], Any] = {}
    states: dict[tuple[str, str], Any] = {}
    db_path = _sqlite_path_for(target)
    if db_path.exists():
        try:
            with managed_sqlite_connection(db_path, timeout_sec=10.0) as conn:
                _ensure_tables(conn)
                for row in conn.execute(
                    "SELECT detector, stream, mu_0, sigma_0, k, h, warn_ratio, min_warmup, tail, cooldown_ticks FROM cusum_configs"
                ).fetchall():
                    configs[(row[0], row[1])] = cfg_cls(
                        mu_0=row[2],
                        sigma_0=row[3],
                        k=row[4],
                        h=row[5],
                        warn_ratio=row[6],
                        min_warmup=row[7],
                        tail=row[8],
                        cooldown_ticks=row[9],
                    )
                for row in conn.execute(
                    "SELECT detector, stream, payload_json FROM cusum_states"
                ).fetchall():
                    st_raw = json.loads(row[2])
                    if isinstance(st_raw, dict):
                        states[(row[0], row[1])] = state_cls(**st_raw)
            if configs or states:
                return configs, states
        except Exception as exc_db:
            logger.debug("[CusumStore] SQLite load fallback to JSON: %s", exc_db)

    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key_str, cfg_raw in (raw.get("configs") or {}).items():
                    if "::" in key_str and isinstance(cfg_raw, dict):
                        det_u, st_l = key_str.split("::", 1)
                        configs[(det_u, st_l)] = cfg_cls(**cfg_raw)
                for key_str, st_raw in (raw.get("states") or {}).items():
                    if "::" in key_str and isinstance(st_raw, dict):
                        det_u, st_l = key_str.split("::", 1)
                        states[(det_u, st_l)] = state_cls(**st_raw)
        except Exception as exc_json:
            logger.debug("[CusumStore] JSON load skipped (%s): %s", target, exc_json)
    return configs, states
