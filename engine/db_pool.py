"""
engine/db_pool.py
─────────────────
Thread-Safe Bounded SQLite Connection Pool for High-Frequency Read/Cache DBs.

Provides LIFO connection reuse to maximize CPU cache and SQLite page-cache warmness,
executes PRAGMAs once upon connection creation, and ensures deterministic teardown.
"""

from __future__ import annotations

import logging
import os
import queue
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Callable, Generator, Mapping, Optional, Sequence, Union

logger = logging.getLogger("chanakya.db_pool")


class SQLiteConnectionPool:
    """
    Thread-safe bounded SQLite connection pool.

    Attributes:
        db_path: Filesystem path to the SQLite database.
        max_conns: Maximum number of persistent connections to create.
        timeout: Lock wait timeout in seconds.
    """

    def __init__(
        self,
        db_path: str,
        max_conns: int = 5,
        timeout: float = 30.0,
        page_cache_kb: int = 32000,
        mmap_size: int = 134217728,
        synchronous: str = "NORMAL",
        foreign_keys: Optional[bool] = None,
        incremental_vacuum: bool = True,
    ) -> None:
        self.db_path = str(db_path)
        self.max_conns = max(1, max_conns)
        self.timeout = timeout
        self.page_cache_kb = page_cache_kb
        self.mmap_size = mmap_size
        self.synchronous = synchronous
        self.foreign_keys = foreign_keys
        self.incremental_vacuum = incremental_vacuum

        self._pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(maxsize=self.max_conns)
        self._lock = threading.Lock()
        self._created = 0
        self._closed = False

    def _create_connection(self) -> sqlite3.Connection:
        """Create a new SQLite connection with tuned institutional PRAGMAs."""
        parent_dir = os.path.dirname(self.db_path)
        if parent_dir and not os.path.exists(parent_dir):
            os.makedirs(parent_dir, exist_ok=True)

        conn = sqlite3.connect(
            self.db_path,
            timeout=self.timeout,
            check_same_thread=False,
            isolation_level=None,  # Autocommit mode by default; explicit transactions when needed
        )
        conn.row_factory = sqlite3.Row
        return configure_sqlite_connection(
            conn,
            timeout_sec=self.timeout,
            page_cache_kb=self.page_cache_kb,
            mmap_size=self.mmap_size,
            synchronous=self.synchronous,
            foreign_keys=self.foreign_keys,
            incremental_vacuum=self.incremental_vacuum,
        )

    @contextmanager
    def acquire(self) -> Generator[sqlite3.Connection, None, None]:
        """
        Check out a connection from the pool, yielding it to the caller,
        and automatically returning it to the pool upon block exit.
        """
        if self._closed:
            raise RuntimeError(f"SQLiteConnectionPool for {self.db_path} is closed.")

        conn: sqlite3.Connection | None = None
        created_new = False

        # 1. Try to get an idle connection from the LIFO pool without blocking
        try:
            conn = self._pool.get_nowait()
        except queue.Empty:
            # 2. If no idle connection, check if we can spawn a new one under max_conns
            with self._lock:
                if self._closed:
                    raise RuntimeError(f"SQLiteConnectionPool for {self.db_path} is closed.")
                if self._created < self.max_conns:
                    conn = self._create_connection()
                    self._created += 1
                    created_new = True

            # 3. If pool is saturated at max_conns, wait for an available connection
            if not created_new:
                try:
                    conn = self._pool.get(block=True, timeout=self.timeout)
                except queue.Empty:
                    raise TimeoutError(
                        f"SQLiteConnectionPool timed out after {self.timeout}s waiting for {self.db_path}"
                    )

        try:
            yield conn
        except BaseException:
            if conn is not None and conn.in_transaction:
                conn.rollback()
            raise
        finally:
            if conn is not None:
                if self._closed:
                    try:
                        conn.close()
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[engine.db_pool] Non-fatal exception suppressed: {e_suppressed}"
                        )
                else:
                    try:
                        # Return to pool
                        self._pool.put_nowait(conn)
                    except queue.Full:
                        # Safety fallback if pool is full
                        try:
                            conn.close()
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[engine.db_pool] Non-fatal exception suppressed: {e_suppressed}"
                            )
                        with self._lock:
                            self._created = max(0, self._created - 1)

    @contextmanager
    def transaction(self):
        """Serialized writer transaction; never span network calls."""
        with self.acquire() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def close(self) -> None:
        """Close all connections in the pool and mark the pool as closed."""
        with self._lock:
            self._closed = True
            while not self._pool.empty():
                try:
                    conn = self._pool.get_nowait()
                    conn.close()
                except Exception as e_suppressed:
                    logger.debug(f"[engine.db_pool] Non-fatal exception suppressed: {e_suppressed}")
            self._created = 0


def configure_sqlite_connection(
    conn: sqlite3.Connection,
    timeout_sec: float = 30.0,
    page_cache_kb: int = 32000,
    mmap_size: int = 134217728,
    *,
    synchronous: str = "NORMAL",
    foreign_keys: Optional[bool] = None,
    incremental_vacuum: bool = True,
) -> sqlite3.Connection:
    """
    Apply institutional SQLite PRAGMAs for Windows concurrency, crash-resilience, and high-frequency read/write.
    Ensures WAL mode, busy timeout, foreign_keys, incremental auto_vacuum on fresh DBs, and tuned cache/mmap sizes.
    """
    sync_mode = str(synchronous or "NORMAL").upper()
    if sync_mode not in {"OFF", "NORMAL", "FULL", "EXTRA"}:
        sync_mode = "NORMAL"

    try:
        # Must be set before any tables are created in a brand-new database.
        if incremental_vacuum:
            try:
                page_cnt = int((conn.execute("PRAGMA page_count").fetchone() or [0])[0] or 0)
                cur_av = int((conn.execute("PRAGMA auto_vacuum").fetchone() or [0])[0] or 0)
                if cur_av == 0 and page_cnt <= 2:
                    conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            except Exception as exc_av:
                logger.debug(f"[engine.db_pool] auto_vacuum check note: {exc_av}")

        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(f"PRAGMA synchronous = {sync_mode}")
        conn.execute(f"PRAGMA busy_timeout = {int(timeout_sec * 1000)}")
        if foreign_keys is not None:
            conn.execute(f"PRAGMA foreign_keys = {'ON' if foreign_keys else 'OFF'}")
        conn.execute("PRAGMA temp_store = MEMORY")
        # Cap idle WAL growth at 64 MB so write bursts truncate back cleanly on checkpoint.
        conn.execute("PRAGMA journal_size_limit = 67108864")
        conn.execute("PRAGMA wal_autocheckpoint = 1000")
        if page_cache_kb > 0:
            conn.execute(f"PRAGMA cache_size = -{page_cache_kb}")
        if mmap_size > 0:
            conn.execute(f"PRAGMA mmap_size = {mmap_size}")
    except Exception as exc:
        logger.debug(f"[engine.db_pool] PRAGMA configuration note: {exc}")
    return conn


def apply_sqlite_migrations(
    conn: sqlite3.Connection,
    migrations: Mapping[int, Union[Callable[[sqlite3.Connection], None], Sequence[str]]],
) -> int:
    """Apply forward-only schema migrations keyed by integer `PRAGMA user_version`."""
    row = conn.execute("PRAGMA user_version").fetchone()
    current_version = int(row[0] if row else 0)
    pending = sorted(v for v in migrations if int(v) > current_version)
    if not pending:
        return current_version

    for target_ver in pending:
        step = migrations[target_ver]
        was_autocommit = conn.isolation_level is None
        started_tx = False
        try:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
                started_tx = True
            if callable(step):
                step(conn)
            else:
                for sql in step:
                    if str(sql).strip():
                        conn.execute(str(sql))
            conn.execute(f"PRAGMA user_version = {int(target_ver)}")
            if started_tx or not was_autocommit:
                conn.commit()
            current_version = int(target_ver)
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    return current_version


def vacuum_sqlite_db(
    conn_or_path: Union[sqlite3.Connection, str, os.PathLike[str]],
    *,
    full: bool = False,
    incremental_pages: int = 8192,
) -> dict[str, Any]:
    """Run incremental or full VACUUM + TRUNCATE WAL checkpoint on a SQLite DB."""
    owns_conn = not isinstance(conn_or_path, sqlite3.Connection)
    conn = sqlite3.connect(str(conn_or_path), timeout=30.0) if owns_conn else conn_or_path
    try:
        ps = int((conn.execute("PRAGMA page_size").fetchone() or [4096])[0] or 4096)
        pc_before = int((conn.execute("PRAGMA page_count").fetchone() or [0])[0] or 0)
        fc_before = int((conn.execute("PRAGMA freelist_count").fetchone() or [0])[0] or 0)
        av_mode = int((conn.execute("PRAGMA auto_vacuum").fetchone() or [0])[0] or 0)

        if conn.in_transaction:
            conn.commit()

        action = "none"
        if full:
            conn.execute("VACUUM")
            action = "full_vacuum"
        elif av_mode == 2 and fc_before > 0:
            conn.execute(f"PRAGMA incremental_vacuum({max(1, int(incremental_pages))})")
            action = "incremental_vacuum"
        elif fc_before > max(128, int(pc_before * 0.25)):
            # Legacy DB without INCREMENTAL auto_vacuum and >25% (>512 KB) dead pages:
            # enable INCREMENTAL permanently and compact once.
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            conn.execute("VACUUM")
            action = "enable_incremental_and_vacuum"

        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.DatabaseError as exc_wal:
            logger.debug(f"[engine.db_pool] WAL checkpoint note: {exc_wal}")

        pc_after = int((conn.execute("PRAGMA page_count").fetchone() or [0])[0] or 0)
        fc_after = int((conn.execute("PRAGMA freelist_count").fetchone() or [0])[0] or 0)
        return {
            "action": action,
            "page_size": ps,
            "freelist_before_mb": round((fc_before * ps) / 1048576.0, 2),
            "freelist_after_mb": round((fc_after * ps) / 1048576.0, 2),
            "size_before_mb": round((pc_before * ps) / 1048576.0, 2),
            "size_after_mb": round((pc_after * ps) / 1048576.0, 2),
        }
    finally:
        if owns_conn:
            conn.close()
