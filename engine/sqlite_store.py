"""
engine/sqlite_store.py
──────────────────────
Institutional SQLite Storage Engine with Write-Ahead Logging (WAL) Mode.

Replaces synchronous, lock-bound monolithic JSON file serialization with a high-concurrency,
crash-resilient ACID SQLite database while preserving lossless backward-compatibility
with legacy JSON schemas.

Architectural Guarantees:
1. High-Concurrency: WAL mode allows concurrent readers without blocking writers.
2. Crash Resilience: Atomic transactions eliminate half-written file corruption on sudden reboots.
3. Sub-Millisecond Latency: Indexed queries on session_date, symbol, and status.
4. Lossless Round-Trip: Stores full serialized AutoAlert JSON payload alongside indexed query columns.
5. Dual-Sync Support: Bidirectional sync with legacy auto_alerts.json.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("engine.sqlite_store")
from config.constants import IST

_PAYLOAD_COMPRESS_THRESHOLD = 512


def _encode_payload(obj: Any, *, default: Any = str) -> tuple[str, Optional[bytes]]:
    """Encode JSON payload, storing zlib-compressed bytes in payload_z when >512B."""
    raw_str = json.dumps(obj, separators=(",", ":"), default=default, ensure_ascii=False)
    raw_bytes = raw_str.encode("utf-8")
    if len(raw_bytes) > _PAYLOAD_COMPRESS_THRESHOLD:
        return "{}", zlib.compress(raw_bytes, level=6)
    return raw_str, None


def _decode_payload(row: Any) -> Any:
    """Decode JSON from compressed payload_z (preferred) or legacy payload_json."""
    try:
        pz = row["payload_z"] if "payload_z" in row.keys() else None
    except Exception:
        pz = None
    if pz:
        return json.loads(zlib.decompress(bytes(pz)).decode("utf-8"))
    pj = row["payload_json"]
    if not pj:
        return {}
    return json.loads(pj)


def get_default_db_path() -> Path:
    """Returns canonical path to Chanakya ledger SQLite database (or alerts.db when opted in)."""
    from storage.consolidated_topology import resolve_store_path

    p = resolve_store_path("alerts", "chanakya_ledger.db")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


class _ManagedConnection:
    """Connection wrapper ensuring transactions commit and connections close on exit."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        self._conn.__enter__()
        return self._conn

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            self._conn.__exit__(exc_type, exc_val, exc_tb)
        finally:
            self._conn.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def close(self) -> None:
        self._conn.close()


class SQLiteAlertStore:
    """
    Thread-safe SQLite storage engine for ChanakyaTrade market alerts.
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        from engine.db_pool import get_sqlite_pool

        self.db_path = Path(db_path) if db_path else get_default_db_path()
        self._lock = threading.Lock()
        self._pool = get_sqlite_pool(
            self.db_path,
            max_conns=8,
            timeout=30.0,
            page_cache_kb=65536,
            mmap_size=268435456,
            synchronous="NORMAL",
        )
        self._init_db()

    def close(self) -> None:
        """Close all pooled connections cleanly."""
        from engine.db_pool import close_sqlite_pool

        close_sqlite_pool(self.db_path)

    def _get_connection(self) -> _ManagedConnection:
        """Returns SQLite connection with shared institutional PRAGMAs wrapped in auto-closing manager."""
        from engine.db_pool import open_sqlite_connection

        conn = open_sqlite_connection(
            self.db_path,
            timeout_sec=30.0,
            check_same_thread=False,
            page_cache_kb=65536,
            mmap_size=268435456,
        )
        return _ManagedConnection(conn)

    def _init_db(self) -> None:
        """Initializes database schema and indexes."""
        with self._lock, self._pool.acquire() as conn:
            try:
                conn.execute("PRAGMA journal_mode = WAL;")
            except Exception as e_wal:
                logger.debug(f"[SQLiteAlertStore] WAL pragma non-fatal: {e_wal}")
        with self._lock, self._pool.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS alerts (
                    alert_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    segment TEXT NOT NULL,
                    alert_type TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    ltp REAL,
                    trigger_level REAL,
                    target_level REAL,
                    stop_loss REAL,
                    confidence REAL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_z BLOB
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_symbol ON alerts(symbol);")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_alerts_session_date ON alerts(session_date);"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts(status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_alert_type ON alerts(alert_type);")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_outbox (
                    outbox_id TEXT PRIMARY KEY,
                    alert_id TEXT NOT NULL,
                    event_version INTEGER NOT NULL DEFAULT 1,
                    episode_id TEXT NOT NULL DEFAULT '',
                    decision_version INTEGER NOT NULL DEFAULT 1,
                    destination TEXT NOT NULL DEFAULT '',
                    channel TEXT NOT NULL,
                    status TEXT NOT NULL,
                    delivery_state TEXT NOT NULL DEFAULT 'PENDING',
                    payload_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    last_error TEXT,
                    claimed_by TEXT,
                    claimed_at TEXT,
                    lease_expires_at TEXT,
                    dispatched_at TEXT,
                    acknowledged_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    archived INTEGER NOT NULL DEFAULT 0,
                    archived_at TEXT,
                    UNIQUE(alert_id, event_version, channel, destination)
                );
                """
            )
            existing_ob_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(alert_outbox)").fetchall()
            }
            if "episode_id" not in existing_ob_cols:
                conn.execute(
                    "ALTER TABLE alert_outbox ADD COLUMN episode_id TEXT NOT NULL DEFAULT '';"
                )
            if "decision_version" not in existing_ob_cols:
                conn.execute(
                    "ALTER TABLE alert_outbox ADD COLUMN decision_version INTEGER NOT NULL DEFAULT 1;"
                )
            if "destination" not in existing_ob_cols:
                conn.execute(
                    "ALTER TABLE alert_outbox ADD COLUMN destination TEXT NOT NULL DEFAULT '';"
                )
            if "delivery_state" not in existing_ob_cols:
                conn.execute(
                    "ALTER TABLE alert_outbox ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'PENDING';"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_events (
                    event_id TEXT PRIMARY KEY,
                    alert_id TEXT NOT NULL,
                    episode_id TEXT NOT NULL DEFAULT '',
                    decision_version INTEGER NOT NULL DEFAULT 1,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_events_alert ON alert_events(alert_id, episode_id, decision_version);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_pending ON alert_outbox(status, lease_expires_at);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_alert ON alert_outbox(alert_id, event_version);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_channel ON alert_outbox(channel, status);"
            )
            conn.commit()

            from engine.db_pool import apply_sqlite_migrations

            def _migrate_v1_payload_compression(c: sqlite3.Connection) -> None:
                for tbl in ("alerts", "alert_outbox", "alert_events"):
                    cols = {r[1] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall()}
                    if "payload_z" not in cols:
                        c.execute(f"ALTER TABLE {tbl} ADD COLUMN payload_z BLOB;")

            if self.db_path.name == "alerts.db":
                from storage.consolidated_topology import apply_component_migrations

                apply_component_migrations(
                    conn,
                    component="alerts_ledger",
                    migrations={1: _migrate_v1_payload_compression},
                )
            else:
                apply_sqlite_migrations(conn, {1: _migrate_v1_payload_compression})

    def save_alert(self, alert_or_dict: Any) -> None:
        """
        Saves or updates an alert atomically (UPSERT).
        Accepts AutoAlert instance or dict.
        """
        if hasattr(alert_or_dict, "to_dict"):
            d = alert_or_dict.to_dict()
        elif hasattr(alert_or_dict, "as_dict"):
            d = alert_or_dict.as_dict()
        elif isinstance(alert_or_dict, dict):
            d = dict(alert_or_dict)
        else:
            raise TypeError(f"Expected AutoAlert or dict, got {type(alert_or_dict).__name__}")

        alert_id = d.get("alert_id") or ""
        if not alert_id:
            logger.warning("[SQLiteAlertStore] Skipped saving alert missing alert_id")
            return

        from engine.data_sanctity import assert_production_data_sanctity

        if not assert_production_data_sanctity(d, "SQLiteAlertStore"):
            return

        symbol = str(d.get("symbol") or "")
        exchange = str(d.get("exchange") or "NSE")
        segment = str(d.get("segment") or "EQUITY")
        alert_type = str(d.get("alert_type") or "UNKNOWN")
        stage = str(d.get("stage") or "EARLY_WARNING")
        direction = str(d.get("direction") or "BULLISH")

        # Extract session_date: from alert_id suffix or timestamp
        session_date = ""
        parts = alert_id.split("-")
        if parts and len(parts[-1]) == 8 and parts[-1].isdigit():
            session_date = parts[-1]
        if not session_date:
            session_date = datetime.now(IST).strftime("%Y%m%d")

        ltp = float(d.get("ltp") or 0.0)
        trigger_level = float(d.get("trigger_level") or 0.0)
        target_level = float(d.get("target_level") or 0.0)
        stop_loss = float(d.get("stop_loss") or 0.0)
        confidence = float(d.get("confidence") or 0.0)

        # Status
        status = "ACTIVE"
        if d.get("is_invalidated"):
            status = "INVALIDATED"
        elif d.get("is_target_hit"):
            status = "TARGET_HIT"
        elif d.get("is_archived"):
            status = "ARCHIVED"

        now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        created_at = str(d.get("created_at") or d.get("timestamp") or now_str)
        updated_at = now_str
        payload_json, payload_z = _encode_payload(d)

        with self._lock, self._pool.transaction() as conn:
            conn.execute(
                """
                INSERT INTO alerts (
                    alert_id, symbol, exchange, segment, alert_type, stage, direction,
                    session_date, ltp, trigger_level, target_level, stop_loss, confidence,
                    status, created_at, updated_at, payload_json, payload_z
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(alert_id) DO UPDATE SET
                    stage = excluded.stage,
                    ltp = excluded.ltp,
                    trigger_level = excluded.trigger_level,
                    target_level = excluded.target_level,
                    stop_loss = excluded.stop_loss,
                    confidence = excluded.confidence,
                    direction = excluded.direction,
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    payload_json = excluded.payload_json,
                    payload_z = excluded.payload_z;
                """,
                (
                    alert_id,
                    symbol,
                    exchange,
                    segment,
                    alert_type,
                    stage,
                    direction,
                    session_date,
                    ltp,
                    trigger_level,
                    target_level,
                    stop_loss,
                    confidence,
                    status,
                    created_at,
                    updated_at,
                    payload_json,
                    payload_z,
                ),
            )
            conn.commit()

    def save_alerts_batch(self, alerts: list[Any]) -> int:
        """
        Saves or updates a batch of alerts atomically within a single SQLite transaction.
        """
        if not alerts:
            return 0

        from engine.data_sanctity import assert_production_data_sanctity

        alerts = [a for a in alerts if assert_production_data_sanctity(a, "SQLiteAlertStore")]
        if not alerts:
            return 0

        now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        rows_to_insert = []
        for alert_or_dict in alerts:
            if hasattr(alert_or_dict, "to_dict"):
                d = alert_or_dict.to_dict()
            elif hasattr(alert_or_dict, "as_dict"):
                d = alert_or_dict.as_dict()
            elif isinstance(alert_or_dict, dict):
                d = dict(alert_or_dict)
            else:
                continue

            alert_id = d.get("alert_id") or ""
            if not alert_id:
                continue

            symbol = str(d.get("symbol") or "")
            exchange = str(d.get("exchange") or "NSE")
            segment = str(d.get("segment") or "EQUITY")
            alert_type = str(d.get("alert_type") or "UNKNOWN")
            stage = str(d.get("stage") or "EARLY_WARNING")
            direction = str(d.get("direction") or "BULLISH")

            session_date = ""
            parts = alert_id.split("-")
            if parts and len(parts[-1]) == 8 and parts[-1].isdigit():
                session_date = parts[-1]
            if not session_date:
                session_date = datetime.now(IST).strftime("%Y%m%d")

            ltp = float(d.get("ltp") or 0.0)
            trigger_level = float(d.get("trigger_level") or 0.0)
            target_level = float(d.get("target_level") or 0.0)
            stop_loss = float(d.get("stop_loss") or 0.0)
            confidence = float(d.get("confidence") or 0.0)

            status = "ACTIVE"
            if d.get("is_invalidated"):
                status = "INVALIDATED"
            elif d.get("is_target_hit"):
                status = "TARGET_HIT"
            elif d.get("is_archived"):
                status = "ARCHIVED"

            created_at = str(d.get("created_at") or d.get("timestamp") or now_str)
            payload_json, payload_z = _encode_payload(d)
            rows_to_insert.append(
                (
                    alert_id,
                    symbol,
                    exchange,
                    segment,
                    alert_type,
                    stage,
                    direction,
                    session_date,
                    ltp,
                    trigger_level,
                    target_level,
                    stop_loss,
                    confidence,
                    status,
                    created_at,
                    now_str,
                    payload_json,
                    payload_z,
                )
            )

        if not rows_to_insert:
            return 0

        with self._lock, self._pool.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO alerts (
                    alert_id, symbol, exchange, segment, alert_type, stage, direction,
                    session_date, ltp, trigger_level, target_level, stop_loss, confidence,
                    status, created_at, updated_at, payload_json, payload_z
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(alert_id) DO UPDATE SET
                    stage = excluded.stage,
                    ltp = excluded.ltp,
                    trigger_level = excluded.trigger_level,
                    target_level = excluded.target_level,
                    stop_loss = excluded.stop_loss,
                    confidence = excluded.confidence,
                    direction = excluded.direction,
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    payload_json = excluded.payload_json,
                    payload_z = excluded.payload_z;
                """,
                rows_to_insert,
            )
            conn.commit()
        return len(rows_to_insert)

    def save_alert_with_outbox(
        self,
        alert_or_dict: Any,
        outbox_entries: list[dict[str, Any]],
    ) -> tuple[str, list[str]]:
        """
        Atomically saves or updates an alert AND stages outbox delivery intents
        within a single SQLite transaction.

        Guarantees:
        1. Atomic all-or-nothing persistence: alert state and outbox intents are committed together.
        2. Unique constraint enforcement on (alert_id, event_version, channel).
        3. Identical idempotent retry succeeds cleanly; conflicting payload raises ValueError.
        """
        if hasattr(alert_or_dict, "to_dict"):
            d = alert_or_dict.to_dict()
        elif hasattr(alert_or_dict, "as_dict"):
            d = alert_or_dict.as_dict()
        elif isinstance(alert_or_dict, dict):
            d = dict(alert_or_dict)
        else:
            raise TypeError(f"Expected AutoAlert or dict, got {type(alert_or_dict).__name__}")

        alert_id = d.get("alert_id") or ""
        if not alert_id:
            raise ValueError("Alert missing alert_id")

        from engine.data_sanctity import assert_production_data_sanctity

        if not assert_production_data_sanctity(d, "SQLiteAlertStore"):
            raise ValueError(f"Alert {alert_id} failed production data sanctity check")

        symbol = str(d.get("symbol") or "")
        exchange = str(d.get("exchange") or "NSE")
        segment = str(d.get("segment") or "EQUITY")
        alert_type = str(d.get("alert_type") or "UNKNOWN")
        stage = str(d.get("stage") or "EARLY_WARNING")
        direction = str(d.get("direction") or "BULLISH")

        session_date = ""
        parts = alert_id.split("-")
        if parts and len(parts[-1]) == 8 and parts[-1].isdigit():
            session_date = parts[-1]
        if not session_date:
            session_date = datetime.now(IST).strftime("%Y%m%d")

        ltp = float(d.get("ltp") or 0.0)
        trigger_level = float(d.get("trigger_level") or 0.0)
        target_level = float(d.get("target_level") or 0.0)
        stop_loss = float(d.get("stop_loss") or 0.0)
        confidence = float(d.get("confidence") or 0.0)

        status = "ACTIVE"
        if d.get("is_invalidated"):
            status = "INVALIDATED"
        elif d.get("is_target_hit"):
            status = "TARGET_HIT"
        elif d.get("is_archived"):
            status = "ARCHIVED"

        now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        now_iso = datetime.now(timezone.utc).isoformat()
        created_at = str(d.get("created_at") or d.get("timestamp") or now_str)
        updated_at = now_str
        payload_json, payload_z = _encode_payload(d)
        alert_version = int(d.get("version") or d.get("event_version") or 1)

        staged_ids: list[str] = []

        with self._lock, self._pool.transaction() as conn:
            # 1. Upsert alert
            conn.execute(
                """
                INSERT INTO alerts (
                    alert_id, symbol, exchange, segment, alert_type, stage, direction,
                    session_date, ltp, trigger_level, target_level, stop_loss, confidence,
                    status, created_at, updated_at, payload_json, payload_z
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(alert_id) DO UPDATE SET
                    stage = excluded.stage,
                    ltp = excluded.ltp,
                    trigger_level = excluded.trigger_level,
                    target_level = excluded.target_level,
                    stop_loss = excluded.stop_loss,
                    confidence = excluded.confidence,
                    direction = excluded.direction,
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    payload_json = excluded.payload_json,
                    payload_z = excluded.payload_z;
                """,
                (
                    alert_id,
                    symbol,
                    exchange,
                    segment,
                    alert_type,
                    stage,
                    direction,
                    session_date,
                    ltp,
                    trigger_level,
                    target_level,
                    stop_loss,
                    confidence,
                    status,
                    created_at,
                    updated_at,
                    payload_json,
                    payload_z,
                ),
            )

            # 2. Stage outbox entries atomically
            for item in outbox_entries:
                channel = str(item.get("channel") or "").upper().strip()
                if not channel:
                    raise ValueError(f"Outbox entry for alert {alert_id} missing channel")
                entry_version = int(item.get("event_version") or alert_version)
                item_episode = str(item.get("episode_id") or d.get("episode_id") or "")
                item_dec_ver = int(item.get("decision_version") or d.get("decision_version") or 1)
                item_dest = str(item.get("destination") or "")
                item_payload = item.get("payload") if item.get("payload") is not None else d
                entry_payload_json, entry_payload_z = _encode_payload(item_payload)
                max_attempts = int(item.get("max_attempts") or 3)
                import hashlib as _hl

                _dest_suffix = (
                    f"-{_hl.sha256(item_dest.encode('utf-8')).hexdigest()[:8]}" if item_dest else ""
                )
                outbox_id = str(
                    item.get("outbox_id")
                    or f"outbox-{alert_id}-v{entry_version}-{channel.lower()}{_dest_suffix}"
                )

                # Check if entry already exists (include destination to match UNIQUE constraint)
                existing = conn.execute(
                    "SELECT outbox_id, payload_json, payload_z, status FROM alert_outbox WHERE alert_id = ? AND event_version = ? AND channel = ? AND destination = ?;",
                    (alert_id, entry_version, channel, item_dest),
                ).fetchone()

                if existing:
                    existing_payload = _decode_payload(existing)
                    if existing_payload == item_payload:
                        # Idempotent retry: payload is identical
                        staged_ids.append(existing["outbox_id"])
                        continue
                    # Conflicting payload
                    raise ValueError(
                        f"Conflicting outbox delivery intent for alert={alert_id} v{entry_version} channel={channel}"
                    )

                conn.execute(
                    """
                    INSERT INTO alert_outbox (
                        outbox_id, alert_id, event_version, episode_id, decision_version,
                        destination, channel, status, delivery_state, payload_json, payload_z,
                        attempts, max_attempts, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', 'PENDING', ?, ?, 0, ?, ?, ?);
                    """,
                    (
                        outbox_id,
                        alert_id,
                        entry_version,
                        item_episode,
                        item_dec_ver,
                        item_dest,
                        channel,
                        entry_payload_json,
                        entry_payload_z,
                        max_attempts,
                        now_iso,
                        now_iso,
                    ),
                )
                staged_ids.append(outbox_id)

            conn.commit()

        return alert_id, staged_ids

    def get_latest_outbox_version(self, alert_id: str) -> int:
        """Returns the highest event_version currently recorded in the outbox for an alert_id (0 if none)."""
        with self._pool.acquire() as conn:
            row = conn.execute(
                "SELECT MAX(event_version) as max_v FROM alert_outbox WHERE alert_id = ?;",
                (alert_id,),
            ).fetchone()
            if row and row["max_v"] is not None:
                return int(row["max_v"])
            return 0

    def stage_outbox_entry(
        self,
        alert_id: str,
        channel: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
        event_version: int = 1,
        *,
        episode_id: str = "",
        decision_version: int = 1,
        destination: str = "",
    ) -> str:
        """Stages single outbox entry with idempotency check."""
        channel_upper = channel.upper().strip()
        dest_clean = str(destination or "").strip()
        outbox_id = (
            f"outbox-{alert_id}-v{event_version}-{channel_upper.lower()}-{dest_clean}"
            if dest_clean
            else f"outbox-{alert_id}-v{event_version}-{channel_upper.lower()}"
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        payload_json, payload_z = _encode_payload(payload)

        with self._lock, self._pool.transaction() as conn:
            existing = conn.execute(
                "SELECT outbox_id, payload_json, payload_z, status FROM alert_outbox WHERE alert_id = ? AND event_version = ? AND channel = ? AND destination = ?;",
                (alert_id, event_version, channel_upper, dest_clean),
            ).fetchone()
            if existing:
                existing_payload = _decode_payload(existing)
                if existing_payload == payload:
                    return str(existing["outbox_id"])
                raise ValueError(
                    f"Conflicting outbox delivery intent for alert={alert_id} v{event_version} channel={channel_upper}"
                )

            conn.execute(
                """
                INSERT INTO alert_outbox (
                    outbox_id, alert_id, event_version, episode_id, decision_version,
                    destination, channel, status, delivery_state, payload_json, payload_z,
                    attempts, max_attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', 'PENDING', ?, ?, 0, ?, ?, ?);
                """,
                (
                    outbox_id,
                    alert_id,
                    event_version,
                    str(episode_id or ""),
                    int(decision_version or 1),
                    str(destination or ""),
                    channel_upper,
                    payload_json,
                    payload_z,
                    max_attempts,
                    now_iso,
                    now_iso,
                ),
            )
            conn.commit()
            return outbox_id

    def claim_pending_outbox_entries(
        self,
        worker_id: str,
        lease_seconds: float = 30.0,
        limit: int = 50,
        channel: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """
        Atomically leases pending or retryable outbox entries to a single worker.
        Prevents concurrent workers from claiming the same entry.
        Reclaims expired CLAIMED leases automatically.
        """
        if not worker_id:
            raise ValueError("worker_id is required to claim outbox entries")

        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        lease_expiry_iso = (now_dt + timedelta(seconds=lease_seconds)).isoformat()

        chan_upper = channel.upper().strip() if channel else None

        with self._lock, self._pool.transaction() as conn:
            query = """
                SELECT outbox_id, alert_id, event_version, channel, status, payload_json, payload_z,
                       attempts, max_attempts, last_error, claimed_by, claimed_at,
                       lease_expires_at, dispatched_at, acknowledged_at, created_at, updated_at
                FROM alert_outbox
                WHERE archived = 0
                  AND (
                      status IN ('PENDING', 'FAILED_RETRY')
                      OR (status = 'CLAIMED' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?)
                  )
            """
            params: list[Any] = [now_iso]
            if chan_upper:
                query += " AND channel = ?"
                params.append(chan_upper)
            query += " ORDER BY rowid ASC LIMIT ?"
            params.append(limit)

            rows = conn.execute(query, tuple(params)).fetchall()
            if not rows:
                return []

            candidate_ids = [r["outbox_id"] for r in rows]
            placeholders = ",".join("?" for _ in candidate_ids)

            conn.execute(
                f"""
                UPDATE alert_outbox
                SET status = 'CLAIMED',
                    delivery_state = 'IN_FLIGHT',
                    claimed_by = ?,
                    claimed_at = ?,
                    lease_expires_at = ?,
                    attempts = attempts + 1,
                    updated_at = ?
                WHERE outbox_id IN ({placeholders});
                """,
                (worker_id, now_iso, lease_expiry_iso, now_iso, *candidate_ids),
            )
            conn.commit()

            claimed_rows = []
            for r in rows:
                d = dict(r)
                d["status"] = "CLAIMED"
                d["delivery_state"] = "IN_FLIGHT"
                d["claimed_by"] = worker_id
                d["claimed_at"] = now_iso
                d["lease_expires_at"] = lease_expiry_iso
                d["attempts"] = int(d.get("attempts", 0)) + 1
                d["updated_at"] = now_iso
                d["payload"] = _decode_payload(r)
                d.pop("payload_z", None)
                claimed_rows.append(d)

            return claimed_rows

    def mark_outbox_dispatched(
        self,
        outbox_id: str,
        worker_id: Optional[str] = None,
        lease_seconds: float = 60.0,
    ) -> bool:
        """
        Transitions entry to DISPATCHED state with lease expiration for ambiguous detection.
        Validates worker identity if worker_id is provided.
        """
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        lease_expiry_iso = (now_dt + timedelta(seconds=lease_seconds)).isoformat()

        with self._lock, self._pool.transaction() as conn:
            row = conn.execute(
                "SELECT claimed_by, status, attempts FROM alert_outbox WHERE outbox_id = ?;",
                (outbox_id,),
            ).fetchone()
            if not row:
                return False

            if worker_id is not None and row["claimed_by"] and row["claimed_by"] != worker_id:
                raise PermissionError(
                    f"Worker {worker_id} cannot dispatch entry claimed by {row['claimed_by']}"
                )

            attempts_inc = 0 if row["status"] == "CLAIMED" else 1

            conn.execute(
                """
                UPDATE alert_outbox
                SET status = 'DISPATCHED',
                    delivery_state = 'IN_FLIGHT',
                    dispatched_at = ?,
                    lease_expires_at = ?,
                    attempts = attempts + ?,
                    updated_at = ?
                WHERE outbox_id = ?;
                """,
                (now_iso, lease_expiry_iso, attempts_inc, now_iso, outbox_id),
            )
            conn.commit()
            return True

    def mark_outbox_acknowledged(
        self,
        outbox_id: str,
        worker_id: Optional[str] = None,
    ) -> bool:
        """
        Transitions entry to ACKNOWLEDGED state.
        Idempotent: if already ACKNOWLEDGED, returns True.
        """
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._lock, self._pool.transaction() as conn:
            row = conn.execute(
                "SELECT claimed_by, status FROM alert_outbox WHERE outbox_id = ?;",
                (outbox_id,),
            ).fetchone()
            if not row:
                return False

            if row["status"] == "ACKNOWLEDGED":
                return True

            if worker_id is not None and row["claimed_by"] and row["claimed_by"] != worker_id:
                raise PermissionError(
                    f"Worker {worker_id} cannot acknowledge entry claimed by {row['claimed_by']}"
                )

            conn.execute(
                """
                UPDATE alert_outbox
                SET status = 'ACKNOWLEDGED',
                    delivery_state = 'ACKNOWLEDGED',
                    acknowledged_at = ?,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE outbox_id = ?;
                """,
                (now_iso, now_iso, outbox_id),
            )
            conn.commit()
            return True

    def acknowledge_outbox_by_alert_channel(
        self,
        alert_id: str,
        channel: str = "TELEGRAM",
    ) -> int:
        """
        Marks all non-terminal outbox entries for (alert_id, channel) as ACKNOWLEDGED
        after synchronous delivery succeeds, preventing redundant OutboxWorker retries.
        """
        if not alert_id:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        channel_upper = channel.upper().strip()
        with self._lock, self._pool.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE alert_outbox
                SET status = 'ACKNOWLEDGED',
                    delivery_state = 'ACKNOWLEDGED',
                    acknowledged_at = ?,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE alert_id = ?
                  AND channel = ?
                  AND status IN ('PENDING', 'CLAIMED', 'DISPATCHED', 'FAILED_RETRY');
                """,
                (now_iso, now_iso, alert_id, channel_upper),
            )
            conn.commit()
            return int(cur.rowcount or 0)

    def mark_outbox_failed(
        self,
        outbox_id: str,
        error: str,
        worker_id: Optional[str] = None,
        terminal_status: Optional[str] = None,
    ) -> bool:
        """
        Transitions entry to FAILED_RETRY (if attempts < max_attempts) or terminal FAILED.
        When `terminal_status` is provided (e.g. 'SUPPRESSED_BY_GATE'), terminates immediately
        without wasting retry budget or polluting dead-letter failure metrics.
        """
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._lock, self._pool.transaction() as conn:
            row = conn.execute(
                "SELECT claimed_by, status, attempts, max_attempts FROM alert_outbox WHERE outbox_id = ?;",
                (outbox_id,),
            ).fetchone()
            if not row:
                return False

            if worker_id is not None and row["claimed_by"] and row["claimed_by"] != worker_id:
                raise PermissionError(
                    f"Worker {worker_id} cannot fail entry claimed by {row['claimed_by']}"
                )

            current_attempts = int(row["attempts"])
            if row["status"] != "CLAIMED":
                current_attempts += 1

            max_att = int(row["max_attempts"])
            if terminal_status:
                new_status = str(terminal_status).upper().strip()
            else:
                new_status = "FAILED_RETRY" if current_attempts < max_att else "FAILED"

            conn.execute(
                """
                UPDATE alert_outbox
                SET status = ?,
                    delivery_state = ?,
                    attempts = ?,
                    last_error = ?,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE outbox_id = ?;
                """,
                (new_status, new_status, current_attempts, str(error), now_iso, outbox_id),
            )
            conn.commit()
            return True

    def mark_outbox_unknown(self, outbox_id: str, reason: str) -> bool:
        """Marks an ambiguous/unverified outbox entry explicitly UNKNOWN without blind ack."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self._pool.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE alert_outbox
                SET status = 'UNKNOWN',
                    delivery_state = 'UNKNOWN',
                    last_error = ?,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE outbox_id = ?;
                """,
                (str(reason), now_iso, outbox_id),
            )
            conn.commit()
            return int(cur.rowcount or 0) > 0

    def record_alert_event(
        self,
        *,
        alert_id: str,
        event_type: str,
        episode_id: str = "",
        decision_version: int = 1,
        payload: Optional[dict[str, Any]] = None,
    ) -> str:
        """Append immutable alert lifecycle event keyed by alert_id, episode_id and decision_version."""
        import uuid

        event_id = f"aev-{uuid.uuid4().hex[:16]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        pj, pz = _encode_payload(payload or {})
        with self._lock, self._pool.transaction() as conn:
            conn.execute(
                """
                INSERT INTO alert_events (
                    event_id, alert_id, episode_id, decision_version, event_type, occurred_at, payload_json, payload_z
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    event_id,
                    str(alert_id),
                    str(episode_id or ""),
                    int(decision_version or 1),
                    str(event_type),
                    now_iso,
                    pj,
                    pz,
                ),
            )
            conn.commit()
        return event_id

    def get_alert_events(
        self, alert_id: str, episode_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """Read chronological append-only lifecycle events for an alert or specific episode."""
        query = "SELECT * FROM alert_events WHERE alert_id = ?"
        params: list[Any] = [alert_id]
        if episode_id is not None:
            query += " AND episode_id = ?"
            params.append(episode_id)
        query += " ORDER BY rowid ASC;"
        with self._pool.acquire() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["payload"] = _decode_payload(r)
                d.pop("payload_z", None)
                out.append(d)
            return out

    def get_latest_alert_event_rowid(self) -> int:
        """Return the highest current rowid in alert_events (0 if empty)."""
        with self._pool.acquire() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(rowid), 0) AS max_id FROM alert_events;"
            ).fetchone()
            return int(row["max_id"] or 0) if row else 0

    def get_alert_events_since_rowid(
        self, last_rowid: int = 0, limit: int = 200
    ) -> tuple[int, list[dict[str, Any]]]:
        """Tail append-only alert_events with rowid > last_rowid for cross-process WAL IPC."""
        max_seen = int(last_rowid or 0)
        events: list[dict[str, Any]] = []
        with self._pool.acquire() as conn:
            rows = conn.execute(
                """
                SELECT rowid AS _rowid, event_id, alert_id, episode_id, decision_version,
                       event_type, occurred_at, payload_json, payload_z
                FROM alert_events
                WHERE rowid > ?
                ORDER BY rowid ASC
                LIMIT ?;
                """,
                (max_seen, max(1, int(limit or 200))),
            ).fetchall()
            for r in rows:
                rid = int(r["_rowid"])
                if rid > max_seen:
                    max_seen = rid
                d = {
                    "rowid": rid,
                    "event_id": r["event_id"],
                    "alert_id": r["alert_id"],
                    "episode_id": r["episode_id"],
                    "decision_version": r["decision_version"],
                    "event_type": r["event_type"],
                    "occurred_at": r["occurred_at"],
                    "payload": _decode_payload(r),
                }
                events.append(d)
        return max_seen, events

    def get_outbox_entry(self, outbox_id: str) -> Optional[dict[str, Any]]:
        with self._pool.acquire() as conn:
            row = conn.execute(
                "SELECT * FROM alert_outbox WHERE outbox_id = ? LIMIT 1;",
                (outbox_id,),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["payload"] = _decode_payload(row)
            d.pop("payload_z", None)
            return d

    def get_pending_outbox_entries(self, channel: Optional[str] = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM alert_outbox WHERE status IN ('PENDING', 'FAILED_RETRY') AND archived = 0"
        params: list[Any] = []
        if channel:
            query += " AND channel = ?"
            params.append(channel.upper().strip())
        query += " ORDER BY rowid ASC;"
        with self._pool.acquire() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
            results = []
            for r in rows:
                d = dict(r)
                d["payload"] = _decode_payload(r)
                d.pop("payload_z", None)
                results.append(d)
            return results

    def get_ambiguous_outbox_entries(
        self,
        older_than_seconds: float = 60.0,
    ) -> list[dict[str, Any]]:
        """
        Returns entries in DISPATCHED state whose lease has expired without ACK.
        These are ambiguous deliveries needing reconciliation.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        from datetime import timedelta as _td

        cutoff_dt = datetime.now(timezone.utc) - _td(seconds=max(0.0, float(older_than_seconds)))
        cutoff_iso = cutoff_dt.isoformat()
        with self._pool.acquire() as conn:
            rows = conn.execute(
                """
                SELECT * FROM alert_outbox
                WHERE status IN ('CLAIMED', 'DISPATCHED')
                  AND archived = 0
                  AND (
                    (lease_expires_at IS NOT NULL AND lease_expires_at < ?)
                    OR (lease_expires_at IS NULL AND updated_at <= ?)
                  );
                """,
                (now_iso, cutoff_iso),
            ).fetchall()
            results = []
            for r in rows:
                d = dict(r)
                d["payload"] = _decode_payload(r)
                d.pop("payload_z", None)
                results.append(d)
            return results

    def reclaim_ambiguous_entry(
        self,
        outbox_id: str,
        retry: bool = True,
        error: str = "Ambiguous dispatch timeout without broker/channel ack",
    ) -> bool:
        """
        Safely reconciles an ambiguous dispatch entry.
        If retry=True and attempts < max_attempts: transitions to FAILED_RETRY.
        Otherwise transitions to terminal FAILED.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self._pool.transaction() as conn:
            row = conn.execute(
                "SELECT status, attempts, max_attempts FROM alert_outbox WHERE outbox_id = ?;",
                (outbox_id,),
            ).fetchone()
            if not row or row["status"] not in ("CLAIMED", "DISPATCHED"):
                return False

            att = int(row["attempts"])
            max_att = int(row["max_attempts"])
            new_status = "FAILED_RETRY" if (retry and att < max_att) else "FAILED"

            conn.execute(
                """
                UPDATE alert_outbox
                SET status = ?,
                    last_error = ?,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE outbox_id = ?;
                """,
                (new_status, str(error), now_iso, outbox_id),
            )
            conn.commit()
            return True

    def archive_completed_outbox(self, older_than_days: int = 7) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self._pool.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE alert_outbox
                SET archived = 1, archived_at = ?
                WHERE status IN ('ACKNOWLEDGED', 'FAILED', 'SUPPRESSED_BY_GATE')
                  AND archived = 0
                  AND updated_at < ?;
                """,
                (now_iso, cutoff),
            )
            conn.commit()
            return cur.rowcount

    def clear(self) -> None:
        """Clears all records from alerts and alert_outbox tables."""
        with self._lock, self._pool.transaction() as conn:
            conn.execute("DELETE FROM alert_outbox;")
            conn.execute("DELETE FROM alerts;")
            conn.commit()

    def get_alert(self, alert_id: str) -> Optional[dict[str, Any]]:
        """Retrieves single alert payload by alert_id."""
        with self._pool.acquire() as conn:
            row = conn.execute(
                "SELECT payload_json, payload_z FROM alerts WHERE alert_id = ? LIMIT 1;",
                (alert_id,),
            ).fetchone()
            if row:
                return _decode_payload(row)
            return None

    def get_alerts_watermark(self) -> tuple[int, str]:
        """Return (row_count, max_updated_at) from alerts table for split-plane sync."""
        with self._pool.acquire() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), '') AS max_ts FROM alerts;"
            ).fetchone()
            if not row:
                return 0, ""
            return int(row["cnt"] or 0), str(row["max_ts"] or "")

    def get_alerts(
        self,
        session_date: Optional[str] = None,
        symbol: Optional[str] = None,
        status: Optional[str] = None,
        active_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Queries stored alert payloads with optional filters."""
        query = "SELECT payload_json, payload_z FROM alerts WHERE 1=1"
        params: list[Any] = []

        if session_date:
            query += " AND session_date = ?"
            params.append(session_date)

        if symbol:
            query += " AND symbol = ?"
            params.append(symbol.upper())

        if status:
            query += " AND status = ?"
            params.append(status.upper())
        elif active_only:
            query += " AND status = 'ACTIVE'"

        query += " ORDER BY rowid DESC LIMIT ?"
        params.append(limit)

        with self._pool.acquire() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
            return [_decode_payload(r) for r in rows]

    def update_alert_status(
        self,
        alert_id: str,
        status: str,
        ltp: Optional[float] = None,
    ) -> bool:
        """Updates alert status and optionally latest LTP."""
        now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        with self._lock, self._pool.transaction() as conn:
            row = conn.execute(
                "SELECT payload_json, payload_z FROM alerts WHERE alert_id = ? LIMIT 1;",
                (alert_id,),
            ).fetchone()
            if not row:
                return False

            payload = _decode_payload(row)
            payload["status"] = status
            if ltp is not None:
                payload["ltp"] = ltp
            if status == "INVALIDATED":
                payload["is_invalidated"] = True
            elif status == "TARGET_HIT":
                payload["is_target_hit"] = True
            elif status == "ARCHIVED":
                payload["is_archived"] = True

            payload_json, payload_z = _encode_payload(payload)

            if ltp is not None:
                conn.execute(
                    """
                    UPDATE alerts
                    SET status = ?, ltp = ?, updated_at = ?, payload_json = ?, payload_z = ?
                    WHERE alert_id = ?;
                    """,
                    (status, ltp, now_str, payload_json, payload_z, alert_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE alerts
                    SET status = ?, updated_at = ?, payload_json = ?, payload_z = ?
                    WHERE alert_id = ?;
                    """,
                    (status, now_str, payload_json, payload_z, alert_id),
                )
            conn.commit()
            return True

    def compact_bloated_payloads(self, min_bytes: int = 1024) -> int:
        """Losslessly compress legacy plain payload_json rows into payload_z."""
        updated = 0
        with self._lock, self._pool.transaction() as conn:
            for tbl, pk in (
                ("alerts", "alert_id"),
                ("alert_outbox", "outbox_id"),
                ("alert_events", "event_id"),
            ):
                rows = conn.execute(
                    f"SELECT {pk}, payload_json FROM {tbl} WHERE payload_z IS NULL AND LENGTH(payload_json) > ?",
                    (min_bytes,),
                ).fetchall()
                batch = []
                for r in rows:
                    raw_str = r["payload_json"]
                    if not raw_str:
                        continue
                    pz = zlib.compress(raw_str.encode("utf-8"), level=6)
                    batch.append(("{}", pz, r[pk]))
                if batch:
                    conn.executemany(
                        f"UPDATE {tbl} SET payload_json = ?, payload_z = ? WHERE {pk} = ?",
                        batch,
                    )
                    updated += len(batch)
            if updated > 0:
                conn.commit()
        return updated

    def sync_from_legacy_json(self, json_path: Path) -> int:
        """Ingests legacy JSON alerts into SQLite database."""
        p = Path(json_path)
        if not p.exists():
            return 0
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            records = data if isinstance(data, list) else data.get("alerts", [])
            count = 0
            for r in records:
                if isinstance(r, dict) and r.get("alert_id"):
                    self.save_alert(r)
                    count += 1
            logger.info(f"[SQLiteAlertStore] Ingested {count} records from {json_path}")
            return count
        except Exception as e:
            logger.error(f"[SQLiteAlertStore] Error ingesting from {json_path}: {e}")
            return 0

    def export_to_legacy_json(self, json_path: Path, session_date: Optional[str] = None) -> int:
        """Atomically exports SQLite alerts to legacy JSON file for backward compatibility."""
        from engine.storage.atomic_json import atomic_write_json

        p = Path(json_path)
        alerts = self.get_alerts(session_date=session_date, limit=500)
        # Reverse to chronological order (oldest first)
        alerts.reverse()
        atomic_write_json(p, alerts, indent=2, ensure_ascii=False)
        return len(alerts)


# Module-level singleton
alert_sqlite_store = SQLiteAlertStore()
