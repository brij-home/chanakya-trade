"""
engine/storage/learning_store.py
────────────────────────────────
Unified SQLite repository (`learning_memory.db`) consolidating fragmented
adaptive/learning JSON stores (`pattern_outcomes.json`, `pattern_memory.json`,
`invalidation_post_mortems.json`, `symbol_lockouts.json`, `snr_factor_weights.json`,
`trade_memory.json`, `trade_journal.json`) with schema versioning and compression.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from engine.db_pool import SQLiteConnectionPool, apply_sqlite_migrations

logger = logging.getLogger("engine.storage.learning_store")

_COMPRESS_THRESHOLD = 512


def _encode(obj: Any) -> tuple[str, Optional[bytes]]:
    raw = json.dumps(obj, separators=(",", ":"), default=str, ensure_ascii=False)
    b = raw.encode("utf-8")
    if len(b) > _COMPRESS_THRESHOLD:
        return "{}", zlib.compress(b, level=6)
    return raw, None


def _decode(row: sqlite3.Row) -> Any:
    pz = row["payload_z"] if "payload_z" in row.keys() else None
    if pz:
        return json.loads(zlib.decompress(bytes(pz)).decode("utf-8"))
    pj = row["payload_json"]
    return json.loads(pj) if pj else {}


class LearningSQLiteStore:
    """Thread-safe consolidated SQLite store for pattern learning, memory & journal state."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        from storage.consolidated_topology import resolve_store_path

        self.db_path = (
            Path(db_path) if db_path else resolve_store_path("alerts", "learning_memory.db")
        )
        self._lock = threading.RLock()
        self._pool: Optional[SQLiteConnectionPool] = None
        self._init_db()

    def _get_pool(self) -> SQLiteConnectionPool:
        from engine.db_pool import get_sqlite_pool

        with self._lock:
            if self._pool is None or self._pool._closed:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                self._pool = get_sqlite_pool(self.db_path, max_conns=4, timeout=20.0)
            return self._pool

    def reset_all(self) -> None:
        """Hermetic reset helper for tests (drops cached pool handle)."""
        with self._lock:
            self._pool = None

    def _init_db(self) -> None:
        with self._get_pool().transaction() as conn:

            def _mig_v1(c: sqlite3.Connection) -> None:
                c.execute(
                    """
                    CREATE TABLE IF NOT EXISTS learning_kv (
                        namespace TEXT NOT NULL,
                        item_key TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        payload_z BLOB,
                        PRIMARY KEY (namespace, item_key)
                    )
                    """
                )
                c.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pattern_outcomes (
                        alert_id TEXT PRIMARY KEY,
                        symbol TEXT NOT NULL,
                        archetype TEXT NOT NULL,
                        outcome TEXT NOT NULL,
                        realized_rr REAL,
                        provenance TEXT NOT NULL,
                        recorded_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        payload_z BLOB
                    )
                    """
                )
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_learning_outcomes_sym "
                    "ON pattern_outcomes(symbol, archetype)"
                )

            if self.db_path.name == "alerts.db":
                from storage.consolidated_topology import apply_component_migrations

                apply_component_migrations(
                    conn, component="learning_memory", migrations={1: _mig_v1}
                )
            else:
                apply_sqlite_migrations(conn, {1: _mig_v1})

    def load_kv_dict(
        self, namespace: str, legacy_json_path: Optional[Path] = None
    ) -> Optional[dict[str, Any]]:
        """Load mapping from SQLite namespace, importing legacy JSON once if empty."""
        with self._get_pool().acquire() as conn:
            rows = conn.execute(
                "SELECT item_key, payload_json, payload_z FROM learning_kv WHERE namespace = ? ORDER BY rowid ASC",
                (namespace,),
            ).fetchall()
        if rows:
            return {str(r["item_key"]): _decode(r) for r in rows}
        if legacy_json_path and legacy_json_path.exists():
            try:
                parsed = json.loads(legacy_json_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and parsed:
                    self.save_kv_dict(namespace, parsed)
                    return parsed
            except Exception as exc:
                logger.debug("[LearningSQLiteStore] Legacy import note (%s): %s", namespace, exc)
        return None

    def save_kv_dict(self, namespace: str, mapping: dict[str, Any]) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        rows = []
        for k, v in mapping.items():
            pj, pz = _encode(v)
            rows.append((namespace, str(k), now_iso, pj, pz))
        with self._get_pool().transaction() as conn:
            conn.execute("DELETE FROM learning_kv WHERE namespace = ?", (namespace,))
            if rows:
                conn.executemany(
                    "INSERT INTO learning_kv(namespace, item_key, updated_at, payload_json, payload_z) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )

    def load_kv_list(
        self, namespace: str, legacy_json_path: Optional[Path] = None
    ) -> Optional[list[dict[str, Any]]]:
        """Load ordered record list from SQLite namespace, importing legacy JSON once if empty."""
        with self._get_pool().acquire() as conn:
            rows = conn.execute(
                "SELECT payload_json, payload_z FROM learning_kv WHERE namespace = ? ORDER BY rowid ASC",
                (namespace,),
            ).fetchall()
        if rows:
            return [_decode(r) for r in rows]
        if legacy_json_path and legacy_json_path.exists():
            try:
                parsed = json.loads(legacy_json_path.read_text(encoding="utf-8"))
                if isinstance(parsed, list) and parsed:
                    self.save_kv_list(namespace, [x for x in parsed if isinstance(x, dict)])
                    return [x for x in parsed if isinstance(x, dict)]
            except Exception as exc:
                logger.debug(
                    "[LearningSQLiteStore] Legacy list import note (%s): %s", namespace, exc
                )
        return None

    def save_kv_list(self, namespace: str, items: list[dict[str, Any]]) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        rows = []
        for idx, item in enumerate(items):
            pj, pz = _encode(item)
            rows.append((namespace, f"{idx:08d}", now_iso, pj, pz))
        with self._get_pool().transaction() as conn:
            conn.execute("DELETE FROM learning_kv WHERE namespace = ?", (namespace,))
            if rows:
                conn.executemany(
                    "INSERT INTO learning_kv(namespace, item_key, updated_at, payload_json, payload_z) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )

    def load_outcomes(
        self, legacy_json_path: Optional[Path] = None
    ) -> Optional[list[dict[str, Any]]]:
        """Load pattern outcomes from SQLite, importing legacy pattern_outcomes.json once if empty."""
        with self._get_pool().acquire() as conn:
            rows = conn.execute(
                "SELECT payload_json, payload_z FROM pattern_outcomes ORDER BY rowid ASC"
            ).fetchall()
        if rows:
            return [_decode(r) for r in rows]
        if legacy_json_path and legacy_json_path.exists():
            try:
                parsed = json.loads(legacy_json_path.read_text(encoding="utf-8"))
                if isinstance(parsed, list) and parsed:
                    clean = [x for x in parsed if isinstance(x, dict)]
                    self.save_outcomes(clean)
                    return clean
            except Exception as exc:
                logger.debug("[LearningSQLiteStore] Legacy outcomes import note: %s", exc)
        return None

    def save_outcomes(self, outcomes: list[dict[str, Any]]) -> int:
        rows: list[tuple[Any, ...]] = []
        for idx, d in enumerate(outcomes):
            aid = str(d.get("alert_id") or f"legacy-{idx}-{d.get('symbol', 'UNK')}")
            sym = str(d.get("symbol") or "").upper()
            arch = str(d.get("archetype") or "")
            out_s = str(d.get("outcome") or "")
            rr = d.get("realized_rr")
            prov = str(d.get("provenance") or "LEGACY_UNVERIFIED")
            rec_at = str(d.get("recorded_at") or "")
            pj, pz = _encode(d)
            rows.append((aid, sym, arch, out_s, rr, prov, rec_at, pj, pz))
        with self._get_pool().transaction() as conn:
            conn.execute("DELETE FROM pattern_outcomes")
            if rows:
                conn.executemany(
                    """
                    INSERT INTO pattern_outcomes (
                        alert_id, symbol, archetype, outcome, realized_rr,
                        provenance, recorded_at, payload_json, payload_z
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(alert_id) DO UPDATE SET
                        symbol = excluded.symbol,
                        archetype = excluded.archetype,
                        outcome = excluded.outcome,
                        realized_rr = excluded.realized_rr,
                        provenance = excluded.provenance,
                        recorded_at = excluded.recorded_at,
                        payload_json = excluded.payload_json,
                        payload_z = excluded.payload_z
                    """,
                    rows,
                )
        return len(rows)

    def close(self) -> None:
        with self._lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None


_DEFAULT_STORE: Optional[LearningSQLiteStore] = None
_DEFAULT_LOCK = threading.Lock()


def get_learning_sqlite_store() -> LearningSQLiteStore:
    global _DEFAULT_STORE
    with _DEFAULT_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = LearningSQLiteStore()
        return _DEFAULT_STORE
