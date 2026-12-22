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
from pathlib import Path
from typing import Any, Callable, Generator, Mapping, Optional, Sequence, Union

logger = logging.getLogger("chanakya.db_pool")

_POOL_REGISTRY_LOCK = threading.Lock()
_SHARED_POOLS: dict[str, "SQLiteConnectionPool"] = {}
_RESOLVED_PATH_CACHE: dict[str, str] = {}


def _resolve_pool_key(db_path: Union[str, os.PathLike[str]]) -> str:
    raw = os.path.abspath(os.fspath(db_path))
    cached = _RESOLVED_PATH_CACHE.get(raw)
    if cached is not None:
        return cached
    resolved = str(Path(raw).resolve())
    with _POOL_REGISTRY_LOCK:
        _RESOLVED_PATH_CACHE[raw] = resolved
    return resolved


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
        foreign_keys: Optional[bool] = True,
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
            # 2. Reserve a capacity slot under _lock, then construct the connection
            # (with its 8 PRAGMAs) OUTSIDE _lock so sibling threads are never stalled.
            reserved_slot = False
            with self._lock:
                if self._closed:
                    raise RuntimeError(f"SQLiteConnectionPool for {self.db_path} is closed.")
                if self._created < self.max_conns:
                    self._created += 1
                    reserved_slot = True

            if reserved_slot:
                try:
                    conn = self._create_connection()
                    if self._closed:
                        raise RuntimeError(f"SQLiteConnectionPool for {self.db_path} is closed.")
                    created_new = True
                except BaseException:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception as e_close:
                            logger.debug(f"[engine.db_pool] Connection close note: {e_close}")
                        conn = None
                    with self._lock:
                        self._created = max(0, self._created - 1)
                    raise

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
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except Exception as e_rb:
                        logger.debug(f"[engine.db_pool] Dangling transaction rollback note: {e_rb}")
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
                if conn.in_transaction:
                    conn.commit()
            except BaseException:
                if conn.in_transaction:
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
    foreign_keys: Optional[bool] = True,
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
        busy_ms = max(5000, int(float(timeout_sec) * 1000))
        conn.execute(f"PRAGMA busy_timeout = {busy_ms}")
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
        try:
            _dl = conn.execute("PRAGMA database_list").fetchone()
            _db_label = str(_dl[2]) if _dl and len(_dl) >= 3 and _dl[2] else "<memory>"
        except Exception:
            _db_label = "<unknown>"
        logger.warning(f"[engine.db_pool] PRAGMA configuration failed for {_db_label}: {exc}")
        if _db_label.endswith(("orders.db", "oms.db", "alerts.db")):
            raise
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
    conn = open_sqlite_connection(conn_or_path, timeout_sec=30.0) if owns_conn else conn_or_path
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


def open_sqlite_connection(
    db_path: Union[str, os.PathLike[str]],
    *,
    timeout_sec: float = 30.0,
    row_factory: Any = sqlite3.Row,
    check_same_thread: bool = False,
    isolation_level: Optional[str] = "",
    page_cache_kb: int = 32000,
    mmap_size: int = 134217728,
    synchronous: str = "NORMAL",
    foreign_keys: Optional[bool] = True,
    incremental_vacuum: bool = True,
    read_only: bool = False,
) -> sqlite3.Connection:
    """Single canonical helper to open a SQLite connection with institutional WAL + FK PRAGMAs."""
    target = Path(db_path)
    if read_only:
        conn = sqlite3.connect(
            f"file:{target}?mode=ro",
            uri=True,
            timeout=max(5.0, float(timeout_sec)),
            check_same_thread=check_same_thread,
        )
        if row_factory is not None:
            conn.row_factory = row_factory
        conn.execute(f"PRAGMA busy_timeout = {max(5000, int(float(timeout_sec) * 1000))}")
        return conn
    target.parent.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "timeout": max(5.0, float(timeout_sec)),
        "check_same_thread": check_same_thread,
    }
    if isolation_level is None:
        kwargs["isolation_level"] = None
    conn = sqlite3.connect(str(target), **kwargs)
    if row_factory is not None:
        conn.row_factory = row_factory
    return configure_sqlite_connection(
        conn,
        timeout_sec=max(5.0, float(timeout_sec)),
        page_cache_kb=page_cache_kb,
        mmap_size=mmap_size,
        synchronous=synchronous,
        foreign_keys=foreign_keys,
        incremental_vacuum=incremental_vacuum,
    )


@contextmanager
def managed_sqlite_connection(
    db_path: Union[str, os.PathLike[str]],
    **kwargs: Any,
) -> Generator[sqlite3.Connection, None, None]:
    """Context manager yielding a configured SQLite connection and closing it reliably on exit."""
    conn = open_sqlite_connection(db_path, **kwargs)
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def get_sqlite_pool(
    db_path: Union[str, os.PathLike[str]],
    *,
    max_conns: int = 4,
    timeout: float = 30.0,
    page_cache_kb: int = 32000,
    mmap_size: int = 134217728,
    synchronous: str = "NORMAL",
    foreign_keys: Optional[bool] = True,
    incremental_vacuum: bool = True,
) -> SQLiteConnectionPool:
    """Return a shared, thread-safe bounded SQLiteConnectionPool keyed by resolved path."""
    resolved = _resolve_pool_key(db_path)
    with _POOL_REGISTRY_LOCK:
        pool = _SHARED_POOLS.get(resolved)
        if pool is None or pool._closed:
            pool = SQLiteConnectionPool(
                resolved,
                max_conns=max_conns,
                timeout=timeout,
                page_cache_kb=page_cache_kb,
                mmap_size=mmap_size,
                synchronous=synchronous,
                foreign_keys=foreign_keys,
                incremental_vacuum=incremental_vacuum,
            )
            _SHARED_POOLS[resolved] = pool
        return pool


def close_sqlite_pool(db_path: Union[str, os.PathLike[str]]) -> None:
    """Close and evict a specific shared SQLiteConnectionPool by path."""
    resolved = _resolve_pool_key(db_path)
    with _POOL_REGISTRY_LOCK:
        pool = _SHARED_POOLS.pop(resolved, None)
        if pool is not None:
            try:
                pool.close()
            except Exception as exc:
                logger.debug(f"[engine.db_pool] Error closing pool {resolved}: {exc}")


def close_all_sqlite_pools() -> None:
    """Close all shared SQLite pools cleanly (useful for shutdown and test cleanup)."""
    with _POOL_REGISTRY_LOCK:
        for pool in list(_SHARED_POOLS.values()):
            try:
                pool.close()
            except Exception as exc:
                logger.debug(f"[engine.db_pool] Error closing shared pool {pool.db_path}: {exc}")
        _SHARED_POOLS.clear()
        _RESOLVED_PATH_CACHE.clear()


def migrate_runtime_databases_to_wal(
    root_dir: Optional[Union[str, os.PathLike[str]]] = None,
) -> dict[str, Any]:
    """Migrate all SQLite *.db files under DATA_ROOT to journal_mode=WAL and foreign_keys=ON."""
    from config.paths import app_data_dir

    base = Path(root_dir) if root_dir else app_data_dir()
    migrated: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    if not base.exists():
        return {"root": str(base), "migrated": migrated, "errors": errors, "count": 0}

    for db_file in sorted(base.rglob("*.db")):
        if not db_file.is_file():
            continue
        if db_file.stat().st_size == 0:
            continue
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = open_sqlite_connection(db_file, timeout_sec=15.0)
            mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
            migrated.append(
                {
                    "path": str(db_file),
                    "journal_mode": str(mode_row[0] if mode_row else "unknown").lower(),
                    "foreign_keys": str(fk_row[0] if fk_row else "0"),
                }
            )
        except Exception as exc:
            logger.warning(f"[engine.db_pool] WAL migration failed for {db_file}: {exc}")
            errors.append({"path": str(db_file), "error": str(exc)})
        finally:
            if conn is not None:
                conn.close()

    return {
        "root": str(base),
        "count": len(migrated),
        "migrated": migrated,
        "errors": errors,
    }
