"""
engine/tick_warehouse.py
────────────────────────
High-Performance Local Columnar Tick Warehouse using Apache Parquet & PyArrow.

Storage model (log-structured, append-only):
  1. Writes are IMMUTABLE SEGMENTS: each flush creates a new part-<seq>.parquet
     in date=YYYYMMDD/parts/<SYMBOL>/. Nothing is ever rewritten in place, so
     the historic read-modify-write (and its lost-update / WinError 32 failure
     modes) cannot occur. The write path takes no file lock at all.
  2. Compaction merges segments into a single merged-<gen>.parquet where gen is
     the highest segment sequence it covers. Readers select the newest merged
     generation and only the segments with seq > gen, so a crash between
     "write merged" and "delete covered segments" can never double-count:
     covered segments are ignored by generation, not by deletion success.
  3. Legacy single-file layout date=<d>/<SYMBOL>.parquet (pre-segment writes)
     is still read as a read-only base and is never modified.

Durability: every segment is written to a temp file, fsynced, then atomically
renamed into place, so a reader never observes a partial file.

Concurrency:
  - Cross-process exclusion is needed only for compaction, via a persistent
    compact.lock sidecar (Windows msvcrt / POSIX fcntl). The sidecar is never
    deleted, which removes the classic unlink race where two processes can hold
    locks on different inodes.
  - In-process state is guarded by short, narrowly scoped locks; no lock is held
    across segment I/O for the write path, so one symbol cannot stall another.

Tiering: this is the columnar analytics store. market.tick_store (SQLite) is the
live streaming archive used by the REPL/API for recent ticks; the two are
complementary, not duplicates.

Institutional invariants:
  1. Low latency: bounded in-memory buffers spill to compressed columnar chunks.
  2. Resource bounded: 30-day retention plus generation-based compaction.
  3. Thread-safe: concurrency locked for multi-threaded WebSocket & feed ingestion.
  4. Zero external cost: runs 100% locally on CPU/SSD.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Union

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from config.constants import IST

logger = logging.getLogger("engine.tick_warehouse")

_REPO_LEGACY_WAREHOUSE_DIR = Path(__file__).resolve().parent.parent / "data" / "warehouse"


def _default_tick_warehouse_dir() -> Path:
    """Resolve canonical TickWarehouse directory independent of process CWD."""
    env_dir = os.environ.get("CHANAKYA_TICK_WAREHOUSE_DIR")
    if env_dir:
        p = Path(env_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p
    if _REPO_LEGACY_WAREHOUSE_DIR.exists():
        return _REPO_LEGACY_WAREHOUSE_DIR
    from config.paths import app_data_path

    p = app_data_path("tick_warehouse")
    p.mkdir(parents=True, exist_ok=True)
    return p


DEFAULT_WAREHOUSE_DIR = _default_tick_warehouse_dir()

# Segment count per symbol/date that triggers opportunistic compaction.
_SEGMENT_COMPACT_THRESHOLD = 8
_OPTION_CHAIN_COMPACT_THRESHOLD = 8

# ── Cross-process lock (shared primitive) ────────────────────────────────────
from engine.file_lock import file_lock as _file_lock  # noqa: E402  (after defaults)


# Columnar Arrow Schema
TICK_SCHEMA = pa.schema(
    [
        ("timestamp", pa.int64()),  # Unix epoch in milliseconds
        ("symbol", pa.string()),
        ("ltp", pa.float64()),
        ("bid", pa.float64()),
        ("ask", pa.float64()),
        ("bid_qty", pa.int64()),
        ("ask_qty", pa.int64()),
        ("volume", pa.int64()),
        ("oi", pa.int64()),
        ("iv", pa.float64()),
        ("delta", pa.float64()),
        ("gamma", pa.float64()),
        ("theta", pa.float64()),
        ("vega", pa.float64()),
        ("flag", pa.string()),  # "QUOTE", "TRADE", "L2", "GREEK"
    ]
)

OPTION_CHAIN_SCHEMA = pa.schema(
    [
        ("timestamp", pa.int64()),  # Snapshot receipt Unix epoch in milliseconds
        ("underlying", pa.string()),
        ("symbol", pa.string()),
        ("expiry", pa.string()),
        ("strike", pa.float64()),
        ("option_type", pa.string()),
        ("ltp", pa.float64()),
        ("bid", pa.float64()),
        ("ask", pa.float64()),
        ("oi", pa.int64()),
        ("oi_change", pa.int64()),
        ("volume", pa.int64()),
        ("iv", pa.float64()),
        ("delta", pa.float64()),
        ("gamma", pa.float64()),
        ("theta", pa.float64()),
        ("vega", pa.float64()),
        ("spot", pa.float64()),
        ("vix", pa.float64()),
        ("provider", pa.string()),
    ]
)


@dataclass(slots=True)
class TickRecord:
    timestamp: int  # Epoch ms
    symbol: str
    ltp: float
    bid: float = 0.0
    ask: float = 0.0
    bid_qty: int = 0
    ask_qty: int = 0
    volume: int = 0
    oi: int = 0
    iv: Optional[float] = None
    delta: Optional[float] = None
    gamma: Optional[float] = None
    theta: Optional[float] = None
    vega: Optional[float] = None
    flag: str = "QUOTE"

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "symbol": self.symbol,
            "ltp": float(self.ltp),
            "bid": float(self.bid),
            "ask": float(self.ask),
            "bid_qty": int(self.bid_qty),
            "ask_qty": int(self.ask_qty),
            "volume": int(self.volume),
            "oi": int(self.oi),
            "iv": float(self.iv) if self.iv is not None else None,
            "delta": float(self.delta) if self.delta is not None else None,
            "gamma": float(self.gamma) if self.gamma is not None else None,
            "theta": float(self.theta) if self.theta is not None else None,
            "vega": float(self.vega) if self.vega is not None else None,
            "flag": str(self.flag),
        }


def _clean_symbol(symbol: str) -> str:
    return symbol.upper().replace(":", "_").replace(".", "_").strip()


class TickWarehouse:
    """Append-only columnar tick warehouse with generation-based compaction."""

    def __init__(
        self,
        base_dir: Optional[Path] = None,
        auto_flush_threshold: int = 500,
        retention_days: int = 30,
    ) -> None:
        if base_dir is not None:
            self.base_dir = Path(base_dir)
        elif os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
            test_dir = Path(os.environ.get("TRADING_PLATFORM_DATA", ".pytest_trading_platform"))
            self.base_dir = test_dir / "tick_warehouse"
        else:
            self.base_dir = _default_tick_warehouse_dir()
        self.auto_flush_threshold = max(10, auto_flush_threshold)
        self.retention_days = max(1, retention_days)

        # Narrowly scoped locks: buffers never wait on segment I/O.
        self._buffer_lock = threading.Lock()
        self._compact_lock = threading.Lock()
        self._seq_lock = threading.Lock()
        self._last_seq = 0

        self._buffers: dict[str, list[TickRecord]] = {}
        # O(1) threshold checks: summing every symbol buffer on each tick would be
        # O(subscribed symbols) in the hottest path of the feed.
        self._buffered_rows = 0
        self._last_flush_time = time.monotonic()
        self._async_flush_event = threading.Event()
        self._async_flush_stop = threading.Event()
        self._async_flush_lock = threading.Lock()
        self._async_flush_thread: Optional[threading.Thread] = None

        # Lightweight operational counters surfaced by get_storage_stats().
        self._counter_lock = threading.Lock()
        self._counters: dict[str, int] = {
            "segments_written": 0,
            "batches_requeued": 0,
            "rows_requeued": 0,
            "compaction_runs": 0,
            "segments_compacted": 0,
            "compaction_skipped_locked": 0,
            "compaction_skipped_unreadable": 0,
        }

        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _bump(self, name: str, amount: int = 1) -> None:
        """Increments an operational counter."""
        with self._counter_lock:
            self._counters[name] = self._counters.get(name, 0) + amount

    # ── Paths ────────────────────────────────────────────────────────────────
    def _get_current_date_partition(self) -> str:
        """Returns YYYYMMDD string in IST timezone."""
        return datetime.now(IST).strftime("%Y%m%d")

    def _get_partition_path(self, date_str: str) -> Path:
        """Returns directory for specific date partition."""
        return self.base_dir / f"date={date_str}"

    def _legacy_path(self, symbol: str, date_str: str) -> Path:
        """Legacy single-file location (read-only base for pre-segment data)."""
        return self._get_partition_path(date_str) / f"{_clean_symbol(symbol)}.parquet"

    def _symbol_parts_dir(self, symbol: str, date_str: str) -> Path:
        """Directory holding immutable segments for one symbol/date."""
        return self._get_partition_path(date_str) / "parts" / _clean_symbol(symbol)

    def _get_parquet_file(self, symbol: str, date_str: str) -> Path:
        """Backwards-compatible alias for the legacy base path."""
        return self._legacy_path(symbol, date_str)

    # ── Segment sequencing ───────────────────────────────────────────────────
    def _next_seq(self, min_exclusive: int = 0) -> int:
        """Strictly increasing allocation sequence.

        Guards against in-process reuse and wall-clock rollback. A new segment's
        sequence must always exceed the generation watermark it will be compared
        against, otherwise _visible_parts() hides it permanently and its rows are
        silently never read.
        """
        with self._seq_lock:
            seq = max(time.time_ns(), self._last_seq + 1, min_exclusive + 1)
            self._last_seq = seq
            return seq

    # ── Atomic durable writes ────────────────────────────────────────────────
    @staticmethod
    def _fsync_dir(path: Path) -> None:
        """Best-effort directory fsync (unsupported on Windows; ignored there)."""
        if os.name == "nt":
            return
        try:
            fd = os.open(str(path), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError as e_fsync:
            logger.debug(
                f"[engine.tick_warehouse] Directory fsync unavailable for {path}: {e_fsync}"
            )
        finally:
            os.close(fd)

    def _write_table_atomic(
        self, table: pa.Table, target: Path, *, compression: str = "SNAPPY"
    ) -> None:
        """Write a table durably: temp file -> fsync -> atomic rename."""
        target.parent.mkdir(parents=True, exist_ok=True)
        # Compact unique temp suffix avoids tripping Windows MAX_PATH (260) on nested partitions.
        temp = target.with_name(f".{os.getpid()}.{time.time_ns() & 0xFFFFFFFF:x}.tmp")
        try:
            with open(temp, "wb") as fh:
                pq.write_table(table, fh, compression=compression)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp, target)
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except OSError as e_cleanup:
                    logger.debug(
                        f"[engine.tick_warehouse] Temp cleanup deferred for {temp.name}: {e_cleanup}"
                    )
        self._fsync_dir(target.parent)

    # ── Reading ──────────────────────────────────────────────────────────────
    def _read_parquet_with_retry(
        self, file_path: Path, max_retries: int = 3, filters: Any = None
    ) -> Optional[pa.Table]:
        """Reads a parquet file, retrying transient Windows sharing violations.

        filters is a pyarrow predicate list, e.g. ("timestamp", ">=", ts), so row
        groups outside the query window are never materialised.
        """
        last_error: Optional[Exception] = None
        for attempt in range(max_retries):
            try:
                return pq.read_table(file_path, partitioning=None, filters=filters)
            except FileNotFoundError:
                # Concurrent compaction absorbed and removed this part segment; caller re-snapshots merged file.
                logger.debug(
                    f"[engine.tick_warehouse] Part already compacted/removed before read: {file_path}"
                )
                return None
            except (PermissionError, OSError) as e:
                last_error = e
                if attempt < max_retries - 1:
                    time.sleep(0.08 * (2**attempt))
                    continue
                logger.warning(
                    f"[engine.tick_warehouse] Could not read {file_path} after "
                    f"{max_retries} attempts: {last_error}"
                )
        return None

    @staticmethod
    def _parse_seq(path: Path) -> int:
        """Extracts the sequence from part-<seq>-p<pid>.parquet / merged-<gen>.parquet."""
        stem = path.name[: -len(".parquet")]
        try:
            head = stem.split("-", 1)[1]
            return int(head.split("-", 1)[0])
        except (IndexError, ValueError):
            return -1

    def _latest_merged(self, parts_dir: Path) -> tuple[int, Optional[Path]]:
        """Returns (generation, path) of the newest merged segment, or (0, None)."""
        if not parts_dir.exists():
            return 0, None
        best_gen, best_path = 0, None
        for p in parts_dir.glob("merged-*.parquet"):
            gen = self._parse_seq(p)
            if gen > best_gen:
                best_gen, best_path = gen, p
        return best_gen, best_path

    @staticmethod
    def _manifest_path(merged_path: Path) -> Path:
        return merged_path.with_suffix(".manifest.json")

    def _load_absorbed_manifest(self, merged_path: Optional[Path]) -> Optional[set[str]]:
        """Load the exact set of part filenames absorbed into merged_path, or None if unavailable."""
        if merged_path is None:
            return None
        mpath = self._manifest_path(merged_path)
        if not mpath.exists():
            return None
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
            items = data.get("absorbed")
            if isinstance(items, list):
                return {str(x) for x in items}
        except Exception as exc:
            logger.debug(
                f"[engine.tick_warehouse] Could not read compaction manifest {mpath.name}: {exc}"
            )
        return None

    def _visible_parts(
        self,
        parts_dir: Path,
        merged_gen: int,
        merged_path: Optional[Path] = None,
    ) -> list[Path]:
        """Segments not yet absorbed by merged_path (manifest-backed when present, watermark fallback)."""
        if not parts_dir.exists():
            return []
        if merged_path is None and merged_gen > 0:
            _, merged_path = self._latest_merged(parts_dir)
        absorbed = self._load_absorbed_manifest(merged_path)
        if absorbed is not None:
            return sorted(
                (p for p in parts_dir.glob("part-*.parquet") if p.name not in absorbed),
                key=self._parse_seq,
            )
        return sorted(
            (p for p in parts_dir.glob("part-*.parquet") if self._parse_seq(p) > merged_gen),
            key=self._parse_seq,
        )

    # ── Ingestion ────────────────────────────────────────────────────────────
    def record_tick(
        self,
        symbol: str,
        ltp: float,
        bid: float = 0.0,
        ask: float = 0.0,
        bid_qty: int = 0,
        ask_qty: int = 0,
        volume: int = 0,
        oi: int = 0,
        iv: Optional[float] = None,
        delta: Optional[float] = None,
        gamma: Optional[float] = None,
        theta: Optional[float] = None,
        vega: Optional[float] = None,
        flag: str = "QUOTE",
        timestamp_ms: Optional[int] = None,
    ) -> None:
        """Buffers a single tick; flushes automatically past the threshold."""
        ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
        clean_sym = symbol.upper().strip()
        tick = TickRecord(
            timestamp=ts,
            symbol=clean_sym,
            ltp=ltp,
            bid=bid,
            ask=ask,
            bid_qty=bid_qty,
            ask_qty=ask_qty,
            volume=volume,
            oi=oi,
            iv=iv,
            delta=delta,
            gamma=gamma,
            theta=theta,
            vega=vega,
            flag=flag,
        )
        should_flush = False
        with self._buffer_lock:
            self._buffers.setdefault(clean_sym, []).append(tick)
            self._buffered_rows += 1
            if self._buffered_rows >= self.auto_flush_threshold:
                should_flush = True
        if should_flush:
            self.flush()

    def _ensure_async_flusher_running(self) -> None:
        t = self._async_flush_thread
        if t is not None and t.is_alive():
            return
        with self._async_flush_lock:
            if self._async_flush_thread is not None and self._async_flush_thread.is_alive():
                return
            self._async_flush_stop.clear()
            self._async_flush_thread = threading.Thread(
                target=self._run_async_flush_loop,
                daemon=True,
                name="TickWarehouseAsyncFlusher",
            )
            self._async_flush_thread.start()

    def _run_async_flush_loop(self) -> None:
        while not self._async_flush_stop.is_set():
            self._async_flush_event.wait(timeout=2.0)
            self._async_flush_event.clear()
            if self._async_flush_stop.is_set():
                break
            try:
                with self._buffer_lock:
                    rows_pending = self._buffered_rows
                    age_s = time.monotonic() - self._last_flush_time
                if rows_pending >= self.auto_flush_threshold or (rows_pending > 0 and age_s >= 5.0):
                    self.flush()
            except Exception as exc:
                logger.debug(f"[engine.tick_warehouse] Async flush error: {exc}")

    def stop_async_flusher(self, timeout: float = 1.5, flush_remaining: bool = True) -> None:
        self._async_flush_stop.set()
        self._async_flush_event.set()
        t = self._async_flush_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        self._async_flush_thread = None
        if flush_remaining:
            try:
                self.flush()
            except Exception as exc:
                logger.debug(f"[engine.tick_warehouse] Final flush error: {exc}")

    def record_tick_async(
        self,
        symbol: str,
        ltp: float,
        bid: float = 0.0,
        ask: float = 0.0,
        bid_qty: int = 0,
        ask_qty: int = 0,
        volume: int = 0,
        oi: int = 0,
        iv: Optional[float] = None,
        delta: Optional[float] = None,
        gamma: Optional[float] = None,
        theta: Optional[float] = None,
        vega: Optional[float] = None,
        flag: str = "QUOTE",
        timestamp_ms: Optional[int] = None,
    ) -> None:
        """Non-blocking variant for WebSocket threads: buffers tick in RAM and wakes background flusher."""
        ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
        clean_sym = symbol.upper().strip()
        tick = TickRecord(
            timestamp=ts,
            symbol=clean_sym,
            ltp=ltp,
            bid=bid,
            ask=ask,
            bid_qty=bid_qty,
            ask_qty=ask_qty,
            volume=volume,
            oi=oi,
            iv=iv,
            delta=delta,
            gamma=gamma,
            theta=theta,
            vega=vega,
            flag=flag,
        )
        should_signal = False
        with self._buffer_lock:
            self._buffers.setdefault(clean_sym, []).append(tick)
            self._buffered_rows += 1
            if self._buffered_rows >= self.auto_flush_threshold:
                should_signal = True
        self._ensure_async_flusher_running()
        if should_signal:
            self._async_flush_event.set()

    def record_ticks_batch(self, ticks: Sequence[TickRecord]) -> None:
        """Buffers a batch of pre-constructed tick records."""
        if not ticks:
            return
        should_flush = False
        with self._buffer_lock:
            for t in ticks:
                self._buffers.setdefault(t.symbol.upper().strip(), []).append(t)
            self._buffered_rows += len(ticks)
            if self._buffered_rows >= self.auto_flush_threshold:
                should_flush = True
        if should_flush:
            self.flush()

    # ── Flush (append-only, lock-free) ───────────────────────────────────────
    def flush(self, symbol: Optional[str] = None) -> int:
        """Writes buffered ticks as immutable segments. Returns rows persisted."""
        with self._buffer_lock:
            if symbol:
                clean_sym = symbol.upper().strip()
                records = self._buffers.pop(clean_sym, [])
                self._buffered_rows = max(0, self._buffered_rows - len(records))
                to_flush = {clean_sym: records} if records else {}
            else:
                to_flush = {s: b for s, b in self._buffers.items() if b}
                self._buffers.clear()
                self._buffered_rows = 0
            self._last_flush_time = time.monotonic()

        if not to_flush:
            return 0

        date_str = self._get_current_date_partition()
        total_flushed = 0

        for sym, records in to_flush.items():
            if not records:
                continue
            try:
                # Deduplicate in Python before Arrow/Pandas allocation to avoid redundant
                # PyArrow->Pandas->PyArrow buffer churn in the native memory pool.
                seen_keys: set[tuple[Any, ...]] = set()
                dedup_dicts: list[dict[str, Any]] = []
                for r in records:
                    d = r.to_dict()
                    k = (
                        d["timestamp"],
                        d["symbol"],
                        d["ltp"],
                        d["bid"],
                        d["ask"],
                        d["bid_qty"],
                        d["ask_qty"],
                        d["volume"],
                        d["oi"],
                        d["flag"],
                    )
                    if k not in seen_keys:
                        seen_keys.add(k)
                        dedup_dicts.append(d)
                table = pa.Table.from_pylist(dedup_dicts, schema=TICK_SCHEMA)
                parts_dir = self._symbol_parts_dir(sym, date_str)
                merged_gen, _ = self._latest_merged(parts_dir)
                # PID suffix: Windows timer granularity (~15.6 ms) lets two
                # processes mint the same nanosecond sequence, which would make
                # one segment overwrite the other. The sequence still drives
                # ordering and must clear the watermark so a clock rollback can
                # never park rows behind merged-<gen>.
                seq = self._next_seq(merged_gen)
                target = parts_dir / f"part-{seq:020d}-p{os.getpid()}.parquet"
                self._write_table_atomic(table, target)
                self._bump("segments_written")
                total_flushed += len(records)
            except Exception as e:
                # Never drop ticks: return them to the buffer for the next flush.
                logger.error(
                    f"[engine.tick_warehouse] Segment write failed for {sym}; "
                    f"{len(records)} ticks requeued: {e}",
                    exc_info=True,
                )
                self._bump("batches_requeued")
                self._bump("rows_requeued", len(records))
                with self._buffer_lock:
                    self._buffers.setdefault(sym, []).extend(records)
                    self._buffered_rows += len(records)

        # Bound segment count: merge once a symbol accumulates enough segments.
        for sym in to_flush:
            try:
                if self._count_parts(sym, date_str) >= _SEGMENT_COMPACT_THRESHOLD:
                    self._compact_symbol(sym, date_str, lock_timeout_s=0.25)
            except Exception as e_compact:
                logger.warning(
                    f"[engine.tick_warehouse] Opportunistic compaction failed for "
                    f"{sym}: {e_compact}"
                )

        if total_flushed > 0:
            try:
                with self._counter_lock:
                    segs = int(self._counters.get("segments_written", 0))
                if segs % 25 == 0:
                    pa.default_memory_pool().release_unused()
            except Exception as exc_pa:
                logger.debug(f"[engine.tick_warehouse] Arrow pool release skipped: {exc_pa}")

        return total_flushed

    # ── Compaction (generation watermark) ────────────────────────────────────
    def _count_parts(self, symbol: str, date_str: str) -> int:
        """Counts segments still visible (not covered by a merged generation)."""
        parts_dir = self._symbol_parts_dir(symbol, date_str)
        merged_gen, _ = self._latest_merged(parts_dir)
        return len(self._visible_parts(parts_dir, merged_gen))

    def compact_all_symbols(self, date_str: Optional[str] = None, *, oc_min_parts: int = 2) -> int:
        """Compacts every symbol and option chain partition with pending segments.

        Called by the periodic maintenance scheduler so segment counts stay
        bounded even for symbols that stopped receiving ticks mid-session.
        """
        with self._compact_lock:
            d_str = date_str or self._get_current_date_partition()
            total = 0
            parts_root = self._get_partition_path(d_str) / "parts"
            if parts_root.exists():
                for symbol_dir in sorted(parts_root.iterdir()):
                    if not symbol_dir.is_dir():
                        continue
                    merged_gen, merged_path = self._latest_merged(symbol_dir)
                    vis_cnt = len(self._visible_parts(symbol_dir, merged_gen))
                    if vis_cnt < 2 and not (merged_path is not None and vis_cnt >= 1):
                        continue
                    total += self._compact_symbol(symbol_dir.name, d_str, lock_timeout_s=0.5)
            total += self._compact_option_chains_unlocked(date_str=d_str, min_parts=oc_min_parts)
            return total

    def compact_all_partitions(self, rollup_closed: bool = False) -> int:
        """Compact pending segments across every non-expired date partition on disk."""
        total = 0
        today_str = self._get_current_date_partition()
        stats = self.get_storage_stats()
        partitions = stats.get("date_partitions") or []
        for part_name in sorted(partitions):
            d_part = str(part_name).replace("date=", "").strip()
            if d_part:
                # Strictly closed past dates compact single-part option_chains into ZSTD merged files
                # so cleanup_sidecar_bloat() can reap compact.lock sidecars and zero part- files remain.
                oc_min = 1 if (len(d_part) == 8 and d_part.isdigit() and d_part < today_str) else 2
                total += self.compact_all_symbols(date_str=d_part, oc_min_parts=oc_min)
        if not partitions:
            total += self.compact_all_symbols()
        self.cleanup_sidecar_bloat()
        if rollup_closed:
            self.rollup_closed_partitions()
        return total

    def rollup_closed_partitions(self, min_age_days: int = 1) -> dict[str, int]:
        """Roll up closed historical per-contract tick directories into ZSTD category bundles.

        Reduces thousands of per-option-strike directories per past day into ~10-12
        sorted Parquet bundles under `date=YYYYMMDD/bundles/<CATEGORY>.parquet`,
        verified readable before removing the source `parts/<SYM>` directories.
        """
        from engine.storage.parquet_query import bundle_key_for_symbol, resolve_generation_files

        summary = {"dates_rolled": 0, "symbols_rolled": 0, "bundles_written": 0}
        if not self.base_dir.exists():
            return summary

        cutoff_dt = (datetime.now(IST).date() - timedelta(days=max(1, int(min_age_days)))).strftime(
            "%Y%m%d"
        )
        schema_names = set(TICK_SCHEMA.names)

        with self._compact_lock:
            for date_dir in sorted(self.base_dir.iterdir()):
                if not (date_dir.is_dir() and date_dir.name.startswith("date=")):
                    continue
                d_str = date_dir.name.replace("date=", "").strip()
                if not (d_str and len(d_str) == 8 and d_str.isdigit() and d_str <= cutoff_dt):
                    continue
                parts_root = date_dir / "parts"
                if not parts_root.exists():
                    continue

                # Group source symbol directories by category bundle key
                by_bundle: dict[str, list[Path]] = {}
                for sym_dir in sorted(parts_root.iterdir()):
                    if sym_dir.is_dir():
                        by_bundle.setdefault(bundle_key_for_symbol(sym_dir.name), []).append(
                            sym_dir
                        )

                if not by_bundle:
                    continue

                date_had_rollup = False
                bundles_dir = date_dir / "bundles"
                for b_key, sym_dirs in by_bundle.items():
                    bundle_path = bundles_dir / f"{b_key}.parquet"
                    tables: list[pa.Table] = []
                    rolled_dirs: list[Path] = []

                    if bundle_path.exists():
                        existing_tbl = self._read_parquet_with_retry(bundle_path)
                        if existing_tbl is None:
                            logger.warning(
                                "[engine.tick_warehouse] Skipping rollup for %s/%s: existing bundle unreadable",
                                date_dir.name,
                                b_key,
                            )
                            continue
                        tables.append(existing_tbl)

                    for sdir in sym_dirs:
                        src_files = resolve_generation_files(sdir)
                        sym_tables: list[pa.Table] = []
                        sym_ok = True
                        for sf in src_files:
                            tbl = self._read_parquet_with_retry(sf)
                            if tbl is None:
                                sym_ok = False
                                break
                            extra = [c for c in tbl.column_names if c not in schema_names]
                            if extra:
                                tbl = tbl.drop(extra)
                            sym_tables.append(tbl.cast(TICK_SCHEMA))
                        if not sym_ok:
                            continue
                        tables.extend(sym_tables)
                        rolled_dirs.append(sdir)

                    if not rolled_dirs:
                        continue

                    if tables:
                        combined = pa.concat_tables(tables) if len(tables) > 1 else tables[0]
                        df = combined.to_pandas()
                        if not df.empty:
                            df = (
                                df.drop_duplicates()
                                .sort_values(["symbol", "timestamp"])
                                .reset_index(drop=True)
                            )
                        clean_tbl = pa.Table.from_pandas(
                            df, schema=TICK_SCHEMA, preserve_index=False
                        )
                        self._write_table_atomic(clean_tbl, bundle_path, compression="ZSTD")
                        # Verify committed bundle is readable before unlinking source folders
                        if self._read_parquet_with_retry(bundle_path) is None:
                            logger.warning(
                                "[engine.tick_warehouse] Rollup verification failed for %s; keeping parts",
                                bundle_path,
                            )
                            continue
                        summary["bundles_written"] += 1

                    for rdir in rolled_dirs:
                        shutil.rmtree(rdir, ignore_errors=True)
                        summary["symbols_rolled"] += 1
                    date_had_rollup = True

                # Remove parts/ directory cleanly once empty
                try:
                    if parts_root.exists() and not any(parts_root.iterdir()):
                        parts_root.rmdir()
                except OSError as exc_rmdir:
                    logger.debug(
                        "[engine.tick_warehouse] Empty parts dir cleanup note for %s: %s",
                        date_dir.name,
                        exc_rmdir,
                    )

                if date_had_rollup:
                    summary["dates_rolled"] += 1
                    self._storage_stats_cache = None
                    p_cache = getattr(self, "_partition_stats_cache", None)
                    if isinstance(p_cache, dict):
                        p_cache.pop(date_dir.name, None)

        return summary

    def cleanup_sidecar_bloat(self, stale_tmp_age_sec: float = 3600.0) -> dict[str, int]:
        """Reap orphaned .tmp files, obsolete compaction manifests, and closed-date .lock sidecars."""
        reaped = {"tmp_files": 0, "manifests": 0, "closed_locks": 0}
        if not self.base_dir.exists():
            return reaped

        today_str = self._get_current_date_partition()
        now_ts = time.time()

        with self._compact_lock:
            for date_dir in sorted(self.base_dir.iterdir()):
                if not (date_dir.is_dir() and date_dir.name.startswith("date=")):
                    continue
                d_str = date_dir.name.replace("date=", "").strip()
                is_closed_session = bool(
                    d_str and len(d_str) == 8 and d_str.isdigit() and d_str < today_str
                )

                for bucket_name in ("parts", "option_chains"):
                    bucket = date_dir / bucket_name
                    if not bucket.exists():
                        continue
                    for sub_dir in bucket.iterdir():
                        if not sub_dir.is_dir():
                            continue
                        # 1. Reap orphaned *.tmp files older than threshold
                        for tmp_f in sub_dir.glob("*.tmp"):
                            try:
                                if (now_ts - tmp_f.stat().st_mtime) >= stale_tmp_age_sec:
                                    tmp_f.unlink(missing_ok=True)
                                    reaped["tmp_files"] += 1
                            except OSError as exc_tmp:
                                logger.debug(
                                    f"[engine.tick_warehouse] Temp reap skipped for {tmp_f.name}: {exc_tmp}"
                                )

                        # 2. Prune bloated .manifest.json (and retry unlinking absorbed parts on closed dates)
                        existing_parts = {p.name for p in sub_dir.glob("part-*.parquet")}
                        for mf in sub_dir.glob("merged-*.manifest.json"):
                            try:
                                raw = json.loads(mf.read_text(encoding="utf-8"))
                                absorbed_list = (
                                    raw.get("absorbed") if isinstance(raw, dict) else None
                                )
                                merged_parquet = mf.with_name(
                                    mf.name.replace(".manifest.json", ".parquet")
                                )
                                if (
                                    is_closed_session
                                    and isinstance(absorbed_list, list)
                                    and merged_parquet.exists()
                                    and self._read_parquet_with_retry(merged_parquet) is not None
                                ):
                                    for abs_name in absorbed_list:
                                        ap = sub_dir / str(abs_name)
                                        if ap.exists() and ap.name.startswith("part-"):
                                            try:
                                                ap.unlink(missing_ok=True)
                                                existing_parts.discard(ap.name)
                                            except OSError as exc_ap:
                                                logger.debug(
                                                    f"[engine.tick_warehouse] Deferred absorbed part unlink {ap.name}: {exc_ap}"
                                                )
                                still_present = (
                                    [str(x) for x in absorbed_list if str(x) in existing_parts]
                                    if isinstance(absorbed_list, list)
                                    else []
                                )
                                if not still_present:
                                    mf.unlink(missing_ok=True)
                                    reaped["manifests"] += 1
                            except Exception as exc_mf:
                                logger.debug(
                                    f"[engine.tick_warehouse] Manifest check skipped for {mf.name}: {exc_mf}"
                                )

                        # 3. For strictly closed past dates with zero uncompacted parts, reap compact.lock
                        if is_closed_session and not existing_parts:
                            lock_f = sub_dir / "compact.lock"
                            if lock_f.exists():
                                try:
                                    lock_f.unlink(missing_ok=True)
                                    reaped["closed_locks"] += 1
                                except OSError as exc_lk:
                                    logger.debug(
                                        f"[engine.tick_warehouse] Closed lock reap skipped for {lock_f.name}: {exc_lk}"
                                    )
        return reaped

    def compact_increments(
        self, symbol: Optional[str] = None, date_str: Optional[str] = None
    ) -> int:
        """Compacts segments into a merged generation. Returns segments absorbed."""
        with self._compact_lock:
            return self._compact(symbol, date_str)

    def _compact(self, symbol: Optional[str], date_str: Optional[str]) -> int:
        d_str = date_str or self._get_current_date_partition()
        if symbol:
            symbols: Iterable[str] = [symbol.upper().strip()]
        else:
            parts_root = self._get_partition_path(d_str) / "parts"
            symbols = (
                [p.name for p in parts_root.iterdir() if p.is_dir()] if parts_root.exists() else []
            )
        return sum(self._compact_symbol(s, d_str, lock_timeout_s=2.0) for s in symbols)

    def _compact_symbol(self, symbol: str, date_str: str, lock_timeout_s: float = 2.0) -> int:
        """Merges visible tick segments into merged-<gen>.parquet. Returns count absorbed."""
        return self._compact_parts_dir(
            self._symbol_parts_dir(symbol, date_str),
            lock_timeout_s=lock_timeout_s,
            label=symbol,
            schema=TICK_SCHEMA,
        )

    def _compact_parts_dir(
        self,
        parts_dir: Path,
        lock_timeout_s: float = 2.0,
        *,
        label: str = "",
        schema: Optional[pa.Schema] = None,
    ) -> int:
        """Merges visible segment files in parts_dir into merged-<gen>.parquet."""
        if not parts_dir.exists():
            return 0

        with _file_lock(
            parts_dir / "compact", timeout_s=lock_timeout_s, raise_on_timeout=False
        ) as got:
            if not got:
                self._bump("compaction_skipped_locked")
                logger.debug(
                    f"[engine.tick_warehouse] Compaction skipped for {label or parts_dir.name}: lock busy"
                )
                return 0

            merged_gen, merged_path = self._latest_merged(parts_dir)
            parts = self._visible_parts(parts_dir, merged_gen, merged_path=merged_path)
            if not parts and merged_path is None:
                return 0

            tables: list[pa.Table] = []
            absorbed: list[Path] = []
            schema_names = set(schema.names) if schema is not None else None

            def _align(tbl: pa.Table) -> pa.Table:
                if schema is not None and schema_names is not None:
                    extra = [c for c in tbl.column_names if c not in schema_names]
                    if extra:
                        tbl = tbl.drop(extra)
                    if not tbl.schema.equals(schema):
                        tbl = tbl.cast(schema)
                return tbl

            if merged_path is not None:
                current = self._read_parquet_with_retry(merged_path)
                if current is None:
                    logger.warning(
                        f"[engine.tick_warehouse] Compaction skipped for {label or parts_dir.name}: "
                        f"merged generation unreadable"
                    )
                    return 0
                tables.append(_align(current))

            new_gen = merged_gen
            for part in parts:
                table = self._read_parquet_with_retry(part)
                if table is None:
                    self._bump("compaction_skipped_unreadable")
                    logger.warning(
                        f"[engine.tick_warehouse] Compaction stopped before segment "
                        f"{part.name} (unreadable); it stays visible"
                    )
                    break
                tables.append(_align(table))
                absorbed.append(part)
                new_gen = self._parse_seq(part)

            if not absorbed:
                return 0

            new_gen = max(merged_gen, *(self._parse_seq(p) for p in absorbed))
            out_path = parts_dir / f"merged-{new_gen:020d}.parquet"
            combined = pa.concat_tables(tables) if len(tables) > 1 else tables[0]
            prior_absorbed = self._load_absorbed_manifest(merged_path) or set()
            all_absorbed = sorted(prior_absorbed | {p.name for p in absorbed})
            m_out = self._manifest_path(out_path)
            m_tmp = m_out.with_name(f"{m_out.name}.{os.getpid()}.{time.time_ns()}.tmp")
            try:
                m_tmp.write_text(
                    json.dumps({"merged_gen": new_gen, "absorbed": all_absorbed}),
                    encoding="utf-8",
                )
                os.replace(m_tmp, m_out)
            finally:
                if m_tmp.exists():
                    try:
                        m_tmp.unlink(missing_ok=True)
                    except OSError as exc_m_tmp:
                        logger.debug(
                            f"[engine.tick_warehouse] Manifest temp cleanup skipped: {exc_m_tmp}"
                        )
            self._write_table_atomic(combined, out_path, compression="ZSTD")

            removed = 0
            failed_names: set[str] = set()
            for part in absorbed:
                try:
                    part.unlink(missing_ok=True)
                    removed += 1
                except OSError as e_unlink:
                    failed_names.add(part.name)
                    logger.warning(
                        f"[engine.tick_warehouse] Could not delete merged segment "
                        f"{part.name}: {e_unlink}"
                    )

            # Prune obsolete manifest entries once covered parts are deleted from disk:
            # only still-existing covered segments need manifest tracking against double-counting.
            existing_part_names = {p.name for p in parts_dir.glob("part-*.parquet")}
            remaining_absorbed = sorted((set(all_absorbed) | failed_names) & existing_part_names)
            if not remaining_absorbed:
                try:
                    m_out.unlink(missing_ok=True)
                except OSError as exc_munlink:
                    logger.debug(
                        f"[engine.tick_warehouse] Manifest unlink skipped for {m_out.name}: {exc_munlink}"
                    )
            elif len(remaining_absorbed) < len(all_absorbed):
                from engine.storage.atomic_json import atomic_write_json

                try:
                    atomic_write_json(
                        m_out,
                        {"merged_gen": new_gen, "absorbed": remaining_absorbed},
                        indent=None,
                        compact=True,
                        fsync=False,
                    )
                except OSError as exc_mwrite:
                    logger.debug(
                        f"[engine.tick_warehouse] Manifest rewrite skipped for {m_out.name}: {exc_mwrite}"
                    )
            self._bump("compaction_runs")
            self._bump("segments_compacted", removed)
            self._storage_stats_cache = None
            self._today_part_ttl_cache = None
            self._partition_stats_cache = {}
            if merged_path is not None and merged_path != out_path:
                try:
                    self._manifest_path(merged_path).unlink(missing_ok=True)
                    merged_path.unlink(missing_ok=True)
                except OSError as e_unlink:
                    logger.warning(
                        f"[engine.tick_warehouse] Could not delete superseded merged "
                        f"generation {merged_path.name}: {e_unlink}"
                    )
            return removed

    # ── Query ────────────────────────────────────────────────────────────────
    def query_ticks(
        self,
        symbol: str,
        start_time_ms: Optional[int] = None,
        end_time_ms: Optional[int] = None,
        date_str: Optional[str] = None,
        as_dataframe: bool = True,
    ) -> Union[pd.DataFrame, pa.Table]:
        """Queries ticks across legacy base, newest merged generation and segments."""
        self.flush(symbol)

        d_str = date_str or self._get_current_date_partition()
        parts_dir = self._symbol_parts_dir(symbol, d_str)
        merged_gen, merged_path = self._latest_merged(parts_dir)

        # Push the time window down into every file so out-of-range row groups
        # are skipped instead of being read and filtered in memory.
        pq_filters: Any = None
        if start_time_ms is not None or end_time_ms is not None:
            pq_filters = []
            if start_time_ms is not None:
                pq_filters.append(("timestamp", ">=", start_time_ms))
            if end_time_ms is not None:
                pq_filters.append(("timestamp", "<=", end_time_ms))

        tables: list[pa.Table] = []

        # Closed-session category bundle (checked after rollup merges parts/<SYM>)
        from engine.storage.parquet_query import bundle_key_for_symbol, symbol_filter_candidates

        bundle_path = (
            self._get_partition_path(d_str) / "bundles" / f"{bundle_key_for_symbol(symbol)}.parquet"
        )
        if bundle_path.exists():
            sym_cands = symbol_filter_candidates(symbol)
            bundle_filters = [("symbol", "in", sym_cands)] + list(pq_filters or [])
            b_table = self._read_parquet_with_retry(bundle_path, filters=bundle_filters)
            if b_table is not None and b_table.num_rows > 0:
                tables.append(b_table)

        # Legacy base (read-only, disjoint from segments).
        legacy = self._legacy_path(symbol, d_str)
        if legacy.exists():
            base_table = self._read_parquet_with_retry(legacy, filters=pq_filters)
            if base_table is not None:
                tables.append(base_table)

        # Newest merged generation + unabsorbed segments (retry once if concurrent compaction removes a part).
        for _snap_try in range(2):
            snap_tables: list[pa.Table] = []
            merged_gen, merged_path = self._latest_merged(parts_dir)
            if merged_path is not None:
                merged_table = self._read_parquet_with_retry(merged_path, filters=pq_filters)
                if merged_table is not None:
                    snap_tables.append(merged_table)

            vanished_compacted = False
            for part in self._visible_parts(parts_dir, merged_gen, merged_path=merged_path):
                part_table = self._read_parquet_with_retry(part, filters=pq_filters)
                if part_table is None:
                    if not part.exists() and _snap_try == 0:
                        vanished_compacted = True
                        break
                    logger.warning(
                        f"[engine.tick_warehouse] Segment {part.name} unreadable during query"
                    )
                    continue
                snap_tables.append(part_table)
            if not vanished_compacted:
                tables.extend(snap_tables)
                break

        if not tables:
            empty_table = pa.Table.from_batches([], schema=TICK_SCHEMA)
            return empty_table.to_pandas() if as_dataframe else empty_table

        # Align schemas (drop stray Hive partition columns such as 'date' if present in external merged files)
        schema_names = set(TICK_SCHEMA.names)
        aligned_tables: list[pa.Table] = []
        for tbl in tables:
            extra_cols = [c for c in tbl.column_names if c not in schema_names]
            if extra_cols:
                tbl = tbl.drop(extra_cols)
            aligned_tables.append(tbl.cast(TICK_SCHEMA))

        combined = (
            pa.concat_tables(aligned_tables) if len(aligned_tables) > 1 else aligned_tables[0]
        )

        # Apply zero-copy Arrow timestamp pushdown before deduplication.
        if start_time_ms is not None or end_time_ms is not None:
            try:
                mask = None
                if start_time_ms is not None:
                    mask = pc.greater_equal(combined["timestamp"], int(start_time_ms))
                if end_time_ms is not None:
                    end_mask = pc.less_equal(combined["timestamp"], int(end_time_ms))
                    mask = end_mask if mask is None else pc.and_(mask, end_mask)
                if mask is not None:
                    combined = combined.filter(mask)
            except Exception as e_filter:
                logger.warning(
                    f"[engine.tick_warehouse] Arrow time filter failed for {symbol}: {e_filter}"
                )

        # Source-level duplicate suppression + chronological ordering via zero-copy DuckDB Arrow.
        # Historic single-file appends and repeated polling already stored identical ticks;
        # dedupe is by exact row, so legitimately distinct ticks in the same millisecond survive.
        if combined.num_rows > 0:
            try:
                import duckdb

                with duckdb.connect(":memory:") as con:
                    con.register("_raw_ticks", combined)
                    partition_cols = ", ".join(TICK_SCHEMA.names)
                    query = (
                        "SELECT * EXCLUDE (_ord) "
                        "FROM (SELECT *, row_number() OVER () AS _ord FROM _raw_ticks) "
                        f"QUALIFY row_number() OVER (PARTITION BY {partition_cols} ORDER BY _ord) = 1 "
                        "ORDER BY timestamp ASC, _ord ASC"
                    )
                    arrow_tbl = (
                        con.sql(query).to_arrow_table()
                        if hasattr(con, "sql") and hasattr(con.sql("SELECT 1"), "to_arrow_table")
                        else con.execute(query).fetch_arrow_table()
                    )
                    combined = arrow_tbl.cast(TICK_SCHEMA)
            except Exception as e_dedupe:
                logger.warning(
                    f"[engine.tick_warehouse] DuckDB Arrow dedupe failed for {symbol}, using pandas fallback: {e_dedupe}"
                )
                try:
                    df_fb = combined.to_pandas().drop_duplicates()
                    if not df_fb.empty and "timestamp" in df_fb.columns:
                        df_fb = df_fb.sort_values("timestamp").reset_index(drop=True)
                    if as_dataframe:
                        return df_fb
                    combined = pa.Table.from_pandas(df_fb, schema=TICK_SCHEMA, preserve_index=False)
                except Exception as e_fb:
                    logger.warning(
                        f"[engine.tick_warehouse] Duplicate suppression fallback failed for {symbol}: {e_fb}"
                    )

        if as_dataframe:
            return combined.to_pandas()
        return combined

    def query_ticks_range(
        self,
        symbol: str,
        *,
        dates: Optional[Sequence[str]] = None,
        start_time_ms: Optional[int] = None,
        end_time_ms: Optional[int] = None,
        columns: Optional[Sequence[str]] = None,
    ) -> pd.DataFrame:
        """Multi-date columnar Parquet scan delegating generation resolution & pushdown to parquet_query."""
        from engine.storage.parquet_query import query_tick_partitions

        self.flush(symbol)
        return query_tick_partitions(
            symbol,
            dates=dates,
            start_time_ms=start_time_ms,
            end_time_ms=end_time_ms,
            columns=columns,
            base_dir=self.base_dir,
        )

    def build_seconds_bars(
        self,
        symbol: str,
        interval_sec: int = 5,
        start_time_ms: Optional[int] = None,
        end_time_ms: Optional[int] = None,
        date_str: Optional[str] = None,
    ) -> pd.DataFrame:
        """Resample recorded L1/trade ticks (ltp > 0) into timezone-naive IST seconds OHLCV bars."""
        df = self.query_ticks(
            symbol,
            start_time_ms=start_time_ms,
            end_time_ms=end_time_ms,
            date_str=date_str,
            as_dataframe=True,
        )
        if df is None or df.empty:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

        valid = df[df["ltp"] > 0].copy()
        if valid.empty:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

        from market.ohlcv_utils import ensure_tz_naive_series

        dt_idx = ensure_tz_naive_series(
            pd.to_datetime(valid["timestamp"], unit="ms", utc=True),
            tz_convert="Asia/Kolkata",
        )
        valid = valid.assign(_dt=dt_idx).set_index("_dt").sort_index()
        sec = max(1, int(interval_sec))
        freq = f"{sec}s"
        ohlc = valid["ltp"].resample(freq).ohlc()
        # TickWarehouse stores per-tick delta_volume (see market/websocket.py:722); sum directly per bucket.
        vol = valid["volume"].fillna(0.0).astype(float).resample(freq).sum().rename("volume")
        bars = ohlc.join(vol).dropna(subset=["open", "high", "low", "close"])
        bars.index.name = "date"
        return bars[["open", "high", "low", "close", "volume"]].astype(float)

    def _option_chain_parts_dir(self, underlying: str, date_str: str) -> Path:
        return self._get_partition_path(date_str) / "option_chains" / _clean_symbol(underlying)

    @staticmethod
    def _opt_field(contract: Any, name: str, default: Any = None) -> Any:
        if isinstance(contract, dict):
            return contract.get(name, default)
        return getattr(contract, name, default)

    @staticmethod
    def _opt_float_or_none(val: Any) -> Optional[float]:
        if val is None or val == "":
            return None
        try:
            f = float(val)
            return f if pd.notna(f) else None
        except (TypeError, ValueError):
            return None

    def record_option_chain_snapshot(
        self,
        underlying: str,
        contracts: Sequence[Any],
        *,
        spot: Optional[float] = None,
        vix: Optional[float] = None,
        provider: str = "fyers",
        timestamp_ms: Optional[int] = None,
    ) -> int:
        """Persist an immutable point-in-time option chain snapshot preserving null Greeks/IV."""
        if not underlying or not contracts:
            return 0
        ts = int(timestamp_ms if timestamp_ms is not None else time.time() * 1000)
        clean_und = _clean_symbol(underlying)
        spot_val = self._opt_float_or_none(spot)
        vix_val = self._opt_float_or_none(vix)

        rows: list[dict[str, Any]] = []
        for c in contracts:
            sym = str(self._opt_field(c, "symbol", "") or "").strip()
            strike = self._opt_float_or_none(self._opt_field(c, "strike"))
            opt_type = str(self._opt_field(c, "option_type", "") or "").upper().strip()
            if not sym or strike is None or opt_type not in ("CE", "PE"):
                continue
            rows.append(
                {
                    "timestamp": ts,
                    "underlying": clean_und,
                    "symbol": sym.upper(),
                    "expiry": str(self._opt_field(c, "expiry", "") or ""),
                    "strike": float(strike),
                    "option_type": opt_type,
                    "ltp": float(self._opt_field(c, "last_price", 0.0) or 0.0),
                    "bid": self._opt_float_or_none(self._opt_field(c, "bid")),
                    "ask": self._opt_float_or_none(self._opt_field(c, "ask")),
                    "oi": int(self._opt_field(c, "oi", 0) or 0),
                    "oi_change": int(self._opt_field(c, "oi_change", 0) or 0),
                    "volume": int(self._opt_field(c, "volume", 0) or 0),
                    "iv": self._opt_float_or_none(self._opt_field(c, "iv")),
                    "delta": self._opt_float_or_none(self._opt_field(c, "delta")),
                    "gamma": self._opt_float_or_none(self._opt_field(c, "gamma")),
                    "theta": self._opt_float_or_none(self._opt_field(c, "theta")),
                    "vega": self._opt_float_or_none(self._opt_field(c, "vega")),
                    "spot": spot_val,
                    "vix": vix_val,
                    "provider": str(provider or "unknown"),
                }
            )

        if not rows:
            return 0

        date_str = datetime.fromtimestamp(ts / 1000.0, tz=IST).strftime("%Y%m%d")
        parts_dir = self._option_chain_parts_dir(clean_und, date_str)
        seq = self._next_seq()
        target = parts_dir / f"part-{seq:020d}-p{os.getpid()}.parquet"
        table = pa.Table.from_pylist(rows, schema=OPTION_CHAIN_SCHEMA)
        self._write_table_atomic(table, target)
        self._bump("segments_written")
        try:
            merged_gen, _ = self._latest_merged(parts_dir)
            if len(self._visible_parts(parts_dir, merged_gen)) >= _OPTION_CHAIN_COMPACT_THRESHOLD:
                self._compact_parts_dir(
                    parts_dir,
                    lock_timeout_s=0.25,
                    label=f"option_chain:{clean_und}",
                    schema=OPTION_CHAIN_SCHEMA,
                )
        except Exception as e_oc_compact:
            logger.debug(
                f"[engine.tick_warehouse] Opportunistic option-chain compaction skipped for {clean_und}: {e_oc_compact}"
            )
        return len(rows)

    def _compact_option_chains_unlocked(
        self,
        underlying: Optional[str] = None,
        date_str: Optional[str] = None,
        *,
        min_parts: int = 2,
    ) -> int:
        d_str = (
            str(date_str).replace("-", "").strip()
            if date_str
            else self._get_current_date_partition()
        )
        oc_root = self._get_partition_path(d_str) / "option_chains"
        if not oc_root.exists():
            return 0
        if underlying:
            dirs = [self._option_chain_parts_dir(underlying, d_str)]
        else:
            dirs = [p for p in sorted(oc_root.iterdir()) if p.is_dir()]
        total = 0
        for pdir in dirs:
            if not pdir.exists():
                continue
            merged_gen, merged_path = self._latest_merged(pdir)
            vis = self._visible_parts(pdir, merged_gen)
            if len(vis) < min_parts and not (merged_path is not None and len(vis) >= 1):
                continue
            total += self._compact_parts_dir(
                pdir,
                lock_timeout_s=0.5,
                label=f"option_chain:{pdir.name}",
                schema=OPTION_CHAIN_SCHEMA,
            )
        return total

    def compact_option_chains(
        self,
        underlying: Optional[str] = None,
        date_str: Optional[str] = None,
        *,
        min_parts: int = 2,
    ) -> int:
        """Compacts option-chain snapshot parts into merged-<gen>.parquet."""
        with self._compact_lock:
            return self._compact_option_chains_unlocked(
                underlying=underlying, date_str=date_str, min_parts=min_parts
            )

    def query_option_chain_snapshots(
        self,
        underlying: str,
        date_str: Optional[str] = None,
        start_time_ms: Optional[int] = None,
        end_time_ms: Optional[int] = None,
    ) -> pd.DataFrame:
        """Query archived point-in-time option chain snapshots across merged generations & parts."""
        d_str = (
            str(date_str).replace("-", "").strip()
            if date_str
            else self._get_current_date_partition()
        )
        parts_dir = self._option_chain_parts_dir(underlying, d_str)
        if not parts_dir.exists():
            return pa.Table.from_batches([], schema=OPTION_CHAIN_SCHEMA).to_pandas()

        pq_filters: Any = None
        if start_time_ms is not None or end_time_ms is not None:
            pq_filters = []
            if start_time_ms is not None:
                pq_filters.append(("timestamp", ">=", start_time_ms))
            if end_time_ms is not None:
                pq_filters.append(("timestamp", "<=", end_time_ms))

        schema_names = set(OPTION_CHAIN_SCHEMA.names)
        tables: list[pa.Table] = []
        for _snap_try in range(2):
            snap_tables: list[pa.Table] = []
            merged_gen, merged_path = self._latest_merged(parts_dir)
            sources = ([merged_path] if merged_path is not None else []) + self._visible_parts(
                parts_dir, merged_gen, merged_path=merged_path
            )
            vanished_compacted = False
            for src_path in sources:
                tbl = self._read_parquet_with_retry(src_path, filters=pq_filters)
                if tbl is None:
                    if merged_path != src_path and not src_path.exists() and _snap_try == 0:
                        vanished_compacted = True
                        break
                    continue
                if tbl.num_rows > 0:
                    extra = [c for c in tbl.column_names if c not in schema_names]
                    if extra:
                        tbl = tbl.drop(extra)
                    snap_tables.append(tbl.cast(OPTION_CHAIN_SCHEMA))
            if not vanished_compacted:
                tables = snap_tables
                break

        if not tables:
            return pa.Table.from_batches([], schema=OPTION_CHAIN_SCHEMA).to_pandas()

        combined = pa.concat_tables(tables) if len(tables) > 1 else tables[0]
        df = combined.to_pandas().drop_duplicates()
        if start_time_ms is not None:
            df = df[df["timestamp"] >= start_time_ms]
        if end_time_ms is not None:
            df = df[df["timestamp"] <= end_time_ms]
        if not df.empty:
            df = df.sort_values(["timestamp", "strike", "option_type"]).reset_index(drop=True)
        return df

    # ── Retention & stats ────────────────────────────────────────────────────
    def purge_expired_partitions(self, retention_days: Optional[int] = None) -> int:
        """Deletes date partitions older than the retention window."""
        days = retention_days if retention_days is not None else self.retention_days
        cutoff_date = datetime.now(IST).date() - timedelta(days=days)
        purged_count = 0

        with self._compact_lock:
            if not self.base_dir.exists():
                return 0
            for entry in self.base_dir.iterdir():
                if entry.is_dir() and entry.name.startswith("date="):
                    date_part = entry.name.replace("date=", "").strip()
                    try:
                        part_date = datetime.strptime(date_part, "%Y%m%d").date()
                    except ValueError:
                        continue
                    if part_date < cutoff_date:
                        shutil.rmtree(entry, ignore_errors=True)
                        purged_count += 1
                        logger.info(
                            f"[engine.tick_warehouse] Purged expired tick warehouse "
                            f"partition: {entry.name}"
                        )
        return purged_count

    def get_storage_stats(self, *, max_cache_sec: float = 0.0) -> dict[str, Any]:
        """Returns warehouse disk usage, partition and segment counts (fast os.scandir walk)."""
        now_mono = time.monotonic()
        if max_cache_sec > 0:
            cached = getattr(self, "_storage_stats_cache", None)
            if cached and (now_mono - cached[0]) <= max_cache_sec:
                return dict(cached[1])

        total_bytes = 0
        file_count = 0
        partitions: list[str] = []
        segments = 0
        part_cache: dict[str, tuple[int, int, int, int]] = getattr(
            self, "_partition_stats_cache", {}
        )
        if not isinstance(part_cache, dict):
            part_cache = {}
        from config.constants import IST
        from datetime import datetime as _dt

        today_part = f"date={_dt.now(IST).strftime('%Y%m%d')}"

        if self.base_dir.exists():
            try:
                with os.scandir(self.base_dir) as top_it:
                    top_entries = [
                        e
                        for e in top_it
                        if e.is_dir(follow_symlinks=False) and e.name.startswith("date=")
                    ]
                for entry in top_entries:
                    partitions.append(entry.name)
                    try:
                        dir_mtime_ns = entry.stat(follow_symlinks=False).st_mtime_ns
                    except OSError:
                        dir_mtime_ns = 0
                    cached_part = part_cache.get(entry.name)
                    if (
                        max_cache_sec > 0
                        and cached_part is not None
                        and cached_part[0] == dir_mtime_ns
                        and dir_mtime_ns > 0
                    ):
                        total_bytes += cached_part[1]
                        file_count += cached_part[2]
                        segments += cached_part[3]
                        continue
                    # Fast 30s TTL even if today_part mtime changes during burst flushes
                    if entry.name == today_part and max_cache_sec > 0:
                        today_cached = getattr(self, "_today_part_ttl_cache", None)
                        if today_cached and (now_mono - today_cached[0]) <= min(
                            30.0, max_cache_sec
                        ):
                            total_bytes += today_cached[1]
                            file_count += today_cached[2]
                            segments += today_cached[3]
                            continue

                    p_bytes = 0
                    p_files = 0
                    p_segs = 0
                    stack = [entry.path]
                    while stack:
                        cur_dir = stack.pop()
                        with os.scandir(cur_dir) as it:
                            for sub in it:
                                if sub.is_dir(follow_symlinks=False):
                                    stack.append(sub.path)
                                elif sub.name.endswith(".parquet"):
                                    p_files += 1
                                    try:
                                        p_bytes += sub.stat(follow_symlinks=False).st_size
                                    except OSError as e_stat:
                                        logger.debug(
                                            f"[engine.tick_warehouse] Stat skipped for {sub.name}: {e_stat}"
                                        )
                                    if sub.name.startswith(("part-", "merged-")):
                                        p_segs += 1
                    total_bytes += p_bytes
                    file_count += p_files
                    segments += p_segs
                    if entry.name == today_part:
                        self._today_part_ttl_cache = (time.monotonic(), p_bytes, p_files, p_segs)
                    elif dir_mtime_ns > 0:
                        part_cache[entry.name] = (dir_mtime_ns, p_bytes, p_files, p_segs)
                self._partition_stats_cache = part_cache
            except OSError as e_walk:
                logger.debug(f"[engine.tick_warehouse] Stats walk error: {e_walk}")

        with self._buffer_lock:
            buffered_rows = self._buffered_rows

        result = {
            "warehouse_path": str(self.base_dir),
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / (1024 * 1024), 2),
            "parquet_files": file_count,
            "segment_files": segments,
            "date_partitions": sorted(partitions),
            "buffered_in_memory_rows": buffered_rows,
            "retention_days": self.retention_days,
            "storage_model": "append_only_segments",
            "counters": dict(self._counters),
        }
        self._storage_stats_cache = (now_mono, result)
        return dict(result)


# Global singleton instance
_GLOBAL_WAREHOUSE: Optional[TickWarehouse] = None
_GLOBAL_LOCK = threading.Lock()


def get_tick_warehouse(base_dir: Optional[Path] = None) -> TickWarehouse:
    """Returns the application-wide singleton tick warehouse."""
    global _GLOBAL_WAREHOUSE
    with _GLOBAL_LOCK:
        if _GLOBAL_WAREHOUSE is None:
            _GLOBAL_WAREHOUSE = TickWarehouse(base_dir=base_dir)
        return _GLOBAL_WAREHOUSE
