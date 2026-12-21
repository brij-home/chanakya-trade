"""Bounded asynchronous raw-tick archive for local pilot diagnostics."""

from __future__ import annotations

import json
import logging
import os
import queue
import sqlite3
import threading
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from config.paths import app_data_path
from market.data_events import MarketDataEvent

logger = logging.getLogger(__name__)


def _retention_days() -> int:
    try:
        return min(30, max(1, int(os.environ.get("RAW_TICK_RETENTION_DAYS", "7"))))
    except ValueError:
        return 7


_DEFAULT_MAX_TICKS = 50_000


def _db_path() -> Path:
    path = app_data_path("market_data.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


class TickArchive:
    """A bounded producer queue so storage never delays broker stream callbacks."""

    def __init__(self, max_queue_size: int = 10_000) -> None:
        self._queue: queue.Queue[Optional[MarketDataEvent]] = queue.Queue(maxsize=max_queue_size)
        self._started = False
        self._running = False
        self._worker_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.dropped_events = 0

    def get_diagnostics(self) -> dict[str, int | bool]:
        """Expose bounded archive health including dropped event telemetry."""
        return {
            "running": bool(self._running),
            "queue_depth": int(self._queue.qsize()),
            "max_queue_size": int(self._queue.maxsize),
            "dropped_events": int(self.dropped_events),
            "retention_days": int(_retention_days()),
            "max_rows": int(_DEFAULT_MAX_TICKS),
        }

    def record(self, event: MarketDataEvent) -> None:
        self._ensure_started()
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            self.dropped_events += 1

    def _ensure_started(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._running = True
            self._worker_thread = threading.Thread(
                target=self._run, daemon=True, name="market-tick-archive"
            )
            self._worker_thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Signal worker thread to stop, drain queue, and join cleanly."""
        with self._lock:
            if not self._started or not self._running:
                return
            self._running = False
        try:
            self._queue.put_nowait(None)  # Sentinel to unblock queue.get()
        except Exception as e_suppressed:
            logger.debug(f"[market.tick_store] Non-fatal exception suppressed: {e_suppressed}")
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)
        with self._lock:
            self._started = False
            self._worker_thread = None

    def _init_db(self, conn: sqlite3.Connection) -> None:
        from engine.db_pool import configure_sqlite_connection

        configure_sqlite_connection(
            conn,
            timeout_sec=30.0,
            page_cache_kb=65536,
            mmap_size=268435456,
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS raw_market_ticks (
                received_at TEXT NOT NULL,
                canonical_instrument_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                provider_symbol TEXT NOT NULL,
                source TEXT NOT NULL,
                data_state TEXT NOT NULL,
                last_price REAL NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_ticks_retention ON raw_market_ticks(received_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_ticks_lookup ON raw_market_ticks(canonical_instrument_id, received_at)"
        )
        conn.commit()

    def _run(self) -> None:
        conn = None
        try:
            from engine.db_pool import open_sqlite_connection

            conn = open_sqlite_connection(_db_path(), timeout_sec=30.0, check_same_thread=True)
            self._init_db(conn)
            last_prune_time = time.time()
            while self._running:
                try:
                    first = self._queue.get(timeout=1.0)
                except queue.Empty:
                    continue
                if first is None:
                    break
                batch = [first]
                while len(batch) < 250:
                    try:
                        item = self._queue.get_nowait()
                        if item is None:
                            self._running = False
                            break
                        batch.append(item)
                    except queue.Empty:
                        break
                conn.executemany(
                    """
                    INSERT INTO raw_market_ticks(
                        received_at, canonical_instrument_id, provider, provider_symbol,
                        source, data_state, last_price, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            event.received_at,
                            event.canonical_instrument_id,
                            event.provider,
                            event.provider_symbol,
                            event.source,
                            event.data_state,
                            event.last_price,
                            json.dumps(asdict(event), sort_keys=True, default=str),
                        )
                        for event in batch
                    ],
                )

                # Decoupled periodic prune (runs at most once every 30 minutes, not every 250 ticks)
                now_ts = time.time()
                if now_ts - last_prune_time > 1800.0:
                    last_prune_time = now_ts
                    cutoff = (
                        datetime.now(timezone.utc) - timedelta(days=_retention_days())
                    ).isoformat()
                    conn.execute("DELETE FROM raw_market_ticks WHERE received_at < ?", (cutoff,))
                    row_cnt = (
                        conn.execute("SELECT COUNT(*) FROM raw_market_ticks").fetchone() or [0]
                    )[0]
                    if row_cnt > _DEFAULT_MAX_TICKS:
                        conn.execute(
                            "DELETE FROM raw_market_ticks WHERE rowid IN (SELECT rowid FROM raw_market_ticks ORDER BY received_at ASC LIMIT ?)",
                            (row_cnt - _DEFAULT_MAX_TICKS,),
                        )
                    from engine.db_pool import vacuum_sqlite_db

                    vacuum_sqlite_db(conn, full=False, incremental_pages=2048)
                conn.commit()
        except Exception as e_suppressed:
            # Archival is diagnostic; the live path remains available if disk is full or locked.
            logger.debug(f"[market.tick_store] Non-fatal exception suppressed: {e_suppressed}")
        finally:
            with self._lock:
                self._started = False
                self._running = False
            if conn is not None:
                try:
                    conn.close()
                except Exception as e_suppressed:
                    logger.debug(
                        f"[market.tick_store] Non-fatal exception suppressed: {e_suppressed}"
                    )


def prune_tick_archive(
    retention_days: Optional[int] = None, max_rows: int = _DEFAULT_MAX_TICKS
) -> int:
    """Explicitly prune tick archive to retain within storage budget."""
    days = retention_days or _retention_days()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    deleted = 0
    conn = None
    try:
        from engine.db_pool import open_sqlite_connection

        conn = open_sqlite_connection(_db_path(), timeout_sec=30.0, check_same_thread=True)
        cur = conn.execute("DELETE FROM raw_market_ticks WHERE received_at < ?", (cutoff,))
        deleted += cur.rowcount

        # Enforce max rows ceiling if needed
        count_row = conn.execute("SELECT COUNT(*) FROM raw_market_ticks").fetchone()
        total = count_row[0] if count_row else 0
        if total > max_rows:
            overflow = total - max_rows
            cur2 = conn.execute(
                "DELETE FROM raw_market_ticks WHERE rowid IN (SELECT rowid FROM raw_market_ticks ORDER BY received_at ASC LIMIT ?)",
                (overflow,),
            )
            deleted += cur2.rowcount

        conn.commit()
        if deleted > 0:
            from engine.db_pool import vacuum_sqlite_db

            vacuum_sqlite_db(conn, full=False, incremental_pages=8192)
    except Exception as e_suppressed:
        logger.debug(f"[market.tick_store] Non-fatal exception suppressed: {e_suppressed}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as e_suppressed:
                logger.debug(f"[market.tick_store] Non-fatal exception suppressed: {e_suppressed}")
    return deleted


tick_archive = TickArchive()
