"""
engine/historical_warehouse.py
──────────────────────────────
High-Performance Local Parquet Historical Market Warehouse.

Storage model (append-only, bar-keyed):
  1. Writes are IMMUTABLE SEGMENTS: save_bars() appends a new
     part-<seq>-p<pid>.parquet under <interval>/<SYMBOL>/. Existing history is
     never read and rewritten, so the classic read-modify-write lost-update and
     WinError 32 failure modes do not exist. The write path takes no file lock.
  2. Compaction merges segments into merged-<gen>.parquet where gen is the
     highest segment sequence it covers. Readers take the newest merged
     generation plus only the segments with seq > gen, so a crash between
     "write merged" and "delete covered segments" cannot double count.
  3. Legacy single-file layout <interval>/<SYMBOL>.parquet is still read as a
     read-only base and is never modified.

Durability: every segment is written to a temp file, fsynced and atomically
renamed, so a reader never observes a partial file.

Architecture:
  - Columnar Apache Parquet storage with Snappy compression.
  - Delta synchronization: bars dedupe on the datetime index, newest wins.
  - Timezone Normalization: enforces timezone-naive DatetimeIndex (Invariant 13).
  - Multi-threaded batch ingestion from the active broker.
"""

from __future__ import annotations

import concurrent.futures
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Optional

import pandas as pd

from config.constants import IST
from config.paths import app_data_path
from engine.file_lock import file_lock

logger = logging.getLogger("chanakya.historical_warehouse")

# Thread lock for concurrent compaction per process.
_warehouse_lock = threading.Lock()

# Segments per dataset that trigger opportunistic compaction.
_SEGMENT_COMPACT_THRESHOLD = 3

_BAR_COLUMNS = ["open", "high", "low", "close", "volume"]
_DAILY_INTERVALS = ("day", "1d", "d", "week", "1w", "month", "1mo", "1m_month")


def get_warehouse_dir() -> Path:
    """Returns the root directory for local historical parquet datasets."""
    env_dir = os.environ.get("CHANAKYA_WAREHOUSE_DIR")
    if env_dir:
        p = Path(env_dir)
    elif os.environ.get("CHANAKYA_TESTING") == "1":
        test_dir = Path(os.environ.get("TRADING_PLATFORM_DATA", ".pytest_trading_platform"))
        p = test_dir / "warehouse"
    else:
        p = app_data_path("warehouse")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _clean_symbol(symbol: str) -> str:
    """Canonical symbol sanitizer for Parquet bar warehouse delegating to market.instruments."""
    from market.instruments import strip_exchange_prefix

    return strip_exchange_prefix(symbol, replace_slash=True)


class HistoricalWarehouse:
    """Append-only columnar bar warehouse with generation-based compaction."""

    def __init__(self, base_dir: Optional[Path] = None):
        self.base_dir = base_dir or get_warehouse_dir()
        self._seq_lock = threading.Lock()
        self._last_seq = 0

    # ── Paths ────────────────────────────────────────────────────────────────
    def _interval_key(self, interval: str) -> str:
        from config.constants import normalize_bar_interval

        key = normalize_bar_interval(interval)
        if key.isdigit():
            raise ValueError(
                f"Ambiguous numeric bar interval {interval!r}; use explicit unit (e.g. '3m', 'day')."
            )
        return key

    def _legacy_path(self, symbol: str, interval: str) -> Path:
        """Legacy single-file location (read-only base for pre-segment data)."""
        folder = self.base_dir / self._interval_key(interval)
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{_clean_symbol(symbol)}.parquet"

    def _get_file_path(self, symbol: str, interval: str) -> Path:
        """Backwards-compatible alias for the legacy base path."""
        return self._legacy_path(symbol, interval)

    def _dataset_dir(self, symbol: str, interval: str) -> Path:
        """Directory holding immutable segments for one symbol/interval."""
        return self.base_dir / self._interval_key(interval) / _clean_symbol(symbol)

    # ── Segment sequencing ───────────────────────────────────────────────────
    def _next_seq(self, min_exclusive: int = 0) -> int:
        """Strictly increasing sequence that always clears the given watermark.

        Readers only see segments with seq > merged generation, so a segment
        stamped below the watermark (clock rollback) would be invisible forever.
        """
        with self._seq_lock:
            seq = max(time.time_ns(), self._last_seq + 1, min_exclusive + 1)
            self._last_seq = seq
            return seq

    @staticmethod
    def _parse_seq(path: Path) -> int:
        stem = path.name[: -len(".parquet")]
        try:
            head = stem.split("-", 1)[1]
            return int(head.split("-", 1)[0])
        except (IndexError, ValueError):
            return -1

    def _latest_merged(self, dataset_dir: Path) -> tuple[int, Optional[Path]]:
        if not dataset_dir.exists():
            return 0, None
        best_gen, best_path = 0, None
        for p in dataset_dir.glob("merged-*.parquet"):
            gen = self._parse_seq(p)
            if gen > best_gen:
                best_gen, best_path = gen, p
        return best_gen, best_path

    def _visible_segments(self, dataset_dir: Path, merged_gen: int) -> list[Path]:
        if not dataset_dir.exists():
            return []
        return sorted(
            (p for p in dataset_dir.glob("part-*.parquet") if self._parse_seq(p) > merged_gen),
            key=self._parse_seq,
        )

    # ── Durable IO ───────────────────────────────────────────────────────────
    def _write_frame_atomic(
        self, df: pd.DataFrame, target: Path, *, compression: str = "snappy"
    ) -> None:
        """Write a dataframe durably: temp file -> fsync -> atomic rename."""
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f"{target.name}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            with open(temp, "wb") as fh:
                df.to_parquet(fh, compression=compression)
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(5):
                try:
                    os.replace(temp, target)
                    break
                except (PermissionError, OSError) as e_replace:
                    if attempt == 4:
                        logger.error(
                            f"[HistoricalWarehouse] Atomic replace failed for {target}: {e_replace}"
                        )
                        raise
                    time.sleep(0.05 * (2**attempt))
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except OSError as e_cleanup:
                    logger.debug(
                        f"[HistoricalWarehouse] Temp cleanup deferred for {temp.name}: {e_cleanup}"
                    )

    def _read_parquet_with_retry(
        self, file_path: Path, max_retries: int = 5
    ) -> Optional[pd.DataFrame]:
        """Reads a parquet file with retry for Windows sharing violations.

        A transient external lock (antivirus, indexer, another reader) raises
        PermissionError/OSError on Windows; those are retried with backoff and
        then re-raised so callers never mistake a lock for corruption.
        If the file was removed/absorbed concurrently by compaction, returns None.
        """
        last_error: Optional[Exception] = None
        for attempt in range(max_retries):
            if not file_path.exists():
                return None
            try:
                return pd.read_parquet(file_path)
            except FileNotFoundError:
                # Concurrently unlinked by compaction
                return None
            except (PermissionError, OSError) as e:
                # If file disappeared during the read attempt, treat as unlinked
                if not file_path.exists():
                    return None
                last_error = e
                if attempt < max_retries - 1:
                    time.sleep(0.05 * (2**attempt))
                    continue
                logger.warning(
                    f"[HistoricalWarehouse] File locked beyond retry budget: {file_path} ({e})"
                )
                raise
        raise last_error if last_error else RuntimeError("unreachable")

    def _read_safely(self, file_path: Path) -> Optional[pd.DataFrame]:
        """Best-effort read for the query path: returns None and logs on failure."""
        if not file_path.exists():
            return None
        try:
            return self._read_parquet_with_retry(file_path)
        except FileNotFoundError:
            return None
        except Exception as e_read:
            # If the file was unlinked while attempting to read, it was superseded by compaction
            if not file_path.exists():
                return None
            logger.warning(
                f"[HistoricalWarehouse] Skipping unreadable file {file_path.name}: {e_read}"
            )
            return None

    # ── Normalization ────────────────────────────────────────────────────────
    def _normalize(self, df: pd.DataFrame, interval: str) -> pd.DataFrame:
        norm_df = df.copy()
        norm_df.columns = [str(c).lower() for c in norm_df.columns]

        if "date" in norm_df.columns and not isinstance(norm_df.index, pd.DatetimeIndex):
            norm_df["date"] = pd.to_datetime(norm_df["date"], format="mixed", dayfirst=True)
            norm_df = norm_df.set_index("date")

        if not isinstance(norm_df.index, pd.DatetimeIndex):
            norm_df.index = pd.to_datetime(norm_df.index, format="mixed", dayfirst=True)

        from market.ohlcv_utils import ensure_tz_naive_index

        norm_df = ensure_tz_naive_index(norm_df, tz_convert="Asia/Kolkata")

        # Note: Do NOT apply an `hour < 9 -> +5:30` shift here; providers must normalize
        # tz-aware timestamps before ingress, and shifting hours < 9 corrupts UTC & crypto bars.

        for req in ("open", "high", "low", "close"):
            if req not in norm_df.columns:
                raise ValueError(f"Missing required OHLCV column '{req}' in dataframe")
        if "volume" not in norm_df.columns:
            norm_df["volume"] = 0

        if not norm_df.empty and isinstance(norm_df.index, pd.DatetimeIndex):
            from config.constants import IST_ZONE as _IST_Z

            today_ist_ts = pd.Timestamp(datetime.now(_IST_Z).date())
            future_mask = norm_df.index.normalize() > today_ist_ts
            if future_mask.any():
                logger.warning(
                    f"[HistoricalWarehouse] Dropping {int(future_mask.sum())} future-dated bar(s) (> {today_ist_ts.date()})"
                )
                norm_df = norm_df[~future_mask]

        return norm_df[_BAR_COLUMNS]

    # ── Read model ───────────────────────────────────────────────────────────
    def _frame(self, symbol: str, interval: str) -> pd.DataFrame:
        """Assembles legacy base + newest merged generation + live segments."""
        dataset_dir = self._dataset_dir(symbol, interval)
        merged_gen, merged_path = self._latest_merged(dataset_dir)

        frames: list[pd.DataFrame] = []

        legacy = self._read_safely(self._legacy_path(symbol, interval))
        if legacy is not None and not legacy.empty:
            frames.append(legacy)

        if merged_path is not None:
            merged = self._read_safely(merged_path)
            if merged is not None and not merged.empty:
                frames.append(merged)

        for part in self._visible_segments(dataset_dir, merged_gen):
            segment = self._read_safely(part)
            if segment is not None and not segment.empty:
                frames.append(segment)

        if not frames:
            return pd.DataFrame()

        combined = frames[0] if len(frames) == 1 else pd.concat(frames)
        combined = combined[~combined.index.duplicated(keep="last")]
        combined = combined[[c for c in _BAR_COLUMNS if c in combined.columns]]
        return combined.sort_index()

    # ── Write path ───────────────────────────────────────────────────────────
    def save_bars(
        self,
        symbol: str,
        interval: str,
        df: pd.DataFrame,
        provider: str = "fyers",
    ) -> int:
        """Appends bars as an immutable segment and returns the dataset row count."""
        if df is None or df.empty:
            return 0

        norm_df = self._normalize(df, interval)
        norm_df = norm_df[~norm_df.index.duplicated(keep="last")].sort_index()
        if norm_df.empty:
            return 0

        dataset_dir = self._dataset_dir(symbol, interval)
        merged_gen, _ = self._latest_merged(dataset_dir)
        seq = self._next_seq(merged_gen)
        target = dataset_dir / f"part-{seq:020d}-p{os.getpid()}.parquet"
        self._write_frame_atomic(norm_df, target)
        try:
            from engine.storage.atomic_json import atomic_write_json

            atomic_write_json(
                dataset_dir / "_provenance_manifest.json",
                {
                    "schema_version": 2,
                    "symbol": str(symbol).upper(),
                    "interval": str(interval).lower(),
                    "last_provider": str(provider or "unknown").lower(),
                    "last_segment": target.name,
                    "last_segment_rows": int(len(norm_df)),
                    "min_ts": str(norm_df.index[0]),
                    "max_ts": str(norm_df.index[-1]),
                    "adjusted": None,
                    "written_at_utc": datetime.now(timezone.utc).isoformat(),
                },
                indent=None,
                compact=True,
                fsync=False,
            )
        except Exception as e_man:
            logger.debug(
                "[HistoricalWarehouse] Provenance manifest write skipped for %s %s: %s",
                symbol,
                interval,
                e_man,
            )

        if self._count_segments(symbol, interval) >= _SEGMENT_COMPACT_THRESHOLD:
            try:
                self.compact(symbol, interval, lock_timeout_s=0.5)
            except Exception as e_compact:
                logger.warning(
                    f"[HistoricalWarehouse] Opportunistic compaction failed for "
                    f"{symbol} {interval}: {e_compact}"
                )

        # The segment is already durable. Row counting is best-effort: a locked
        # or unreadable file must never turn a successful write into an error.
        try:
            total = self.count_bars(symbol, interval)
        except Exception as e_count:
            logger.warning(
                f"[HistoricalWarehouse] Row count unavailable for {symbol} "
                f"{interval} (write succeeded): {e_count}"
            )
            total = 0
        # When history cannot be read right now, report what this call wrote.
        return total if total > 0 else len(norm_df)

    # ── Compaction ───────────────────────────────────────────────────────────
    def _count_segments(self, symbol: str, interval: str) -> int:
        dataset_dir = self._dataset_dir(symbol, interval)
        merged_gen, _ = self._latest_merged(dataset_dir)
        return len(self._visible_segments(dataset_dir, merged_gen))

    def compact(self, symbol: str, interval: str, lock_timeout_s: float = 2.0) -> int:
        """Merges visible segments into merged-<gen>.parquet. Returns count absorbed."""
        dataset_dir = self._dataset_dir(symbol, interval)
        if not dataset_dir.exists():
            return 0

        with _warehouse_lock:
            with file_lock(
                dataset_dir / "compact",
                timeout_s=lock_timeout_s,
                raise_on_timeout=False,
            ) as got:
                if not got:
                    logger.warning(
                        f"[HistoricalWarehouse] Compaction skipped for {symbol} "
                        f"{interval}: lock busy"
                    )
                    return 0

                merged_gen, merged_path = self._latest_merged(dataset_dir)
                segments = self._visible_segments(dataset_dir, merged_gen)
                if not segments and merged_path is None:
                    return 0

                frames: list[pd.DataFrame] = []
                absorbed: list[Path] = []
                if merged_path is not None:
                    current = self._read_safely(merged_path)
                    if current is None:
                        logger.warning(
                            f"[HistoricalWarehouse] Compaction skipped for {symbol} "
                            f"{interval}: merged generation unreadable"
                        )
                        return 0
                    frames.append(current)

                # Watermark invariant: merged-<gen> holds every segment with
                # seq <= gen, so only a contiguous ascending prefix may absorb.
                new_gen = merged_gen
                for segment in segments:
                    frame = self._read_safely(segment)
                    if frame is None:
                        logger.warning(
                            f"[HistoricalWarehouse] Compaction stopped before "
                            f"{segment.name} (unreadable); it stays visible"
                        )
                        break
                    frames.append(frame)
                    absorbed.append(segment)
                    new_gen = self._parse_seq(segment)

                if not absorbed:
                    return 0

                combined = frames[0] if len(frames) == 1 else pd.concat(frames)
                combined = combined[~combined.index.duplicated(keep="last")]
                combined = combined[[c for c in _BAR_COLUMNS if c in combined.columns]]
                combined = combined.sort_index()

                out_path = dataset_dir / f"merged-{new_gen:020d}.parquet"
                self._write_frame_atomic(combined, out_path, compression="zstd")

                removed = 0
                for segment in absorbed:
                    for attempt in range(3):
                        try:
                            segment.unlink(missing_ok=True)
                            removed += 1
                            break
                        except OSError as e_unlink:
                            if attempt < 2 and getattr(e_unlink, "winerror", None) == 32:
                                import gc

                                gc.collect()
                                time.sleep(0.05)
                            else:
                                logger.warning(
                                    f"[HistoricalWarehouse] Could not delete merged segment "
                                    f"{segment.name}: {e_unlink}"
                                )
                if merged_path is not None and merged_path != out_path:
                    for attempt in range(3):
                        try:
                            merged_path.unlink(missing_ok=True)
                            break
                        except OSError as e_unlink:
                            if attempt < 2 and getattr(e_unlink, "winerror", None) == 32:
                                import gc

                                gc.collect()
                                time.sleep(0.05)
                            else:
                                logger.warning(
                                    f"[HistoricalWarehouse] Could not delete superseded merged "
                                    f"generation {merged_path.name}: {e_unlink}"
                                )
                return removed

    def compact_all(self, stale_tmp_age_sec: float = 3600.0) -> int:
        """Compacts every dataset with pending segments and reaps stale .tmp files."""
        total = 0
        now_ts = time.time()
        for symbol_dir in sorted(self.base_dir.glob("*/*")):
            if not symbol_dir.is_dir():
                continue
            interval = symbol_dir.parent.name
            for tmp_f in symbol_dir.glob("*.tmp"):
                try:
                    if (now_ts - tmp_f.stat().st_mtime) >= stale_tmp_age_sec:
                        tmp_f.unlink(missing_ok=True)
                except OSError as exc_tmp:
                    logger.debug(
                        f"[HistoricalWarehouse] Temp reap skipped for {tmp_f.name}: {exc_tmp}"
                    )
            try:
                if self._count_segments(symbol_dir.name, interval) >= 2:
                    total += self.compact(symbol_dir.name, interval, lock_timeout_s=0.5)
            except Exception as e_compact:
                logger.warning(
                    f"[HistoricalWarehouse] Compact-all skipped "
                    f"{symbol_dir.name}/{interval}: {e_compact}"
                )
            # Reap superseded older merged-*.parquet and part-*.parquet strictly below max merged gen
            # (orphaned previously on Windows WinError 32 and invisible to readers where seq > merged_gen).
            merged_files = sorted(symbol_dir.glob("merged-*.parquet"), key=self._parse_seq)
            if merged_files:
                max_gen = self._parse_seq(merged_files[-1])
                stale_candidates = [
                    *merged_files[:-1],
                    *(
                        p
                        for p in symbol_dir.glob("part-*.parquet")
                        if self._parse_seq(p) <= max_gen
                    ),
                ]
                for sf in stale_candidates:
                    try:
                        if (now_ts - sf.stat().st_mtime) >= stale_tmp_age_sec:
                            sf.unlink(missing_ok=True)
                            total += 1
                    except OSError as exc_sf:
                        logger.debug(
                            f"[HistoricalWarehouse] Superseded segment reap skipped for {sf.name}: {exc_sf}"
                        )
        return total

    # ── Query path ───────────────────────────────────────────────────────────
    def load_bars(
        self,
        symbol: str,
        interval: str = "day",
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
        days: Optional[int] = None,
    ) -> pd.DataFrame:
        """Loads OHLCV bars from the local warehouse.

        Returns:
            pd.DataFrame: Sliced dataframe with timezone-naive DatetimeIndex, or empty.
        """
        try:
            df = self._frame(symbol, interval)
        except Exception as e_frame:
            logger.warning(
                f"[HistoricalWarehouse] Frame assembly failed for {symbol} {interval}: {e_frame}"
            )
            return pd.DataFrame()

        if df.empty:
            return df

        from market.ohlcv_utils import ensure_tz_naive_index

        df = ensure_tz_naive_index(df, tz_convert="Asia/Kolkata")

        norm_inv = str(interval).lower()

        if from_date or to_date:
            start = from_date.replace(tzinfo=None) if from_date else df.index[0]
            end = to_date.replace(tzinfo=None) if to_date else df.index[-1]
            sliced = df.loc[start:end]
            if not sliced.empty:
                return sliced.copy()

        if days and days > 0:
            cutoff = df.index[-1] - timedelta(days=days)
            sliced = df.loc[cutoff:]
            if not sliced.empty:
                return sliced.copy()
            bars_to_take = min(
                len(df),
                max(10, days * (75 if norm_inv not in _DAILY_INTERVALS else 1)),
            )
            return df.iloc[-bars_to_take:].copy()

        return df.copy()

    def count_bars(self, symbol: str, interval: str = "day") -> int:
        """Return total stored bar count quickly using parquet metadata when available."""
        dataset_dir = self._dataset_dir(symbol, interval)
        merged_gen, merged_path = self._latest_merged(dataset_dir)
        files: list[Path] = []
        leg = self._legacy_path(symbol, interval)
        if leg.exists():
            files.append(leg)
        if merged_path is not None and merged_path.exists():
            files.append(merged_path)
        files.extend(p for p in self._visible_segments(dataset_dir, merged_gen) if p.exists())
        if not files:
            return 0
        try:
            import pyarrow.parquet as pq

            if len(files) == 1:
                return int(pq.read_metadata(files[0]).num_rows)
            # Multiple unmerged segments can share timestamps; deduplicate via load_bars().
            df = self.load_bars(symbol, interval=interval)
            return int(len(df)) if df is not None else 0
        except Exception as exc_cnt:
            logger.debug(
                "[HistoricalWarehouse] Metadata count fallback for %s %s: %s",
                symbol,
                interval,
                exc_cnt,
            )
            df = self.load_bars(symbol, interval=interval)
            return int(len(df)) if df is not None else 0

    def has_bars(self, symbol: str, interval: str = "day", min_bars: int = 10) -> bool:
        """Checks if a valid dataset exists locally for the given symbol and interval."""
        try:
            return self.count_bars(symbol, interval=interval) >= min_bars
        except Exception as e_check:
            logger.debug(
                f"[HistoricalWarehouse] has_bars check failed for {symbol} {interval}: {e_check}"
            )
            return False

    def sync_symbol_from_broker(
        self,
        symbol: str,
        exchange: str = "NSE",
        interval: str = "5minute",
        days: int = 15,
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
    ) -> int:
        """Synchronizes historical candles from the active data broker."""
        try:
            from brokers.session import get_data_broker, get_data_broker_key

            broker = get_data_broker()
            if not broker or getattr(broker, "_is_mock", False):
                logger.debug(
                    f"[HistoricalWarehouse] Cannot sync {symbol}: No active real data broker"
                )
                return 0

            to_dt = to_date or datetime.now(IST).replace(tzinfo=None)
            from_dt = from_date or (to_dt - timedelta(days=days))

            fetch_fn = getattr(broker, "get_historical_data", None)
            if not callable(fetch_fn):
                return 0

            raw = fetch_fn(
                symbol=symbol,
                exchange=exchange,
                interval=interval,
                from_date=from_dt,
                to_date=to_dt,
            )

            if raw:
                df = pd.DataFrame(raw)
                provider = get_data_broker_key() or "fyers"
                return self.save_bars(symbol, interval=interval, df=df, provider=provider)

        except Exception as e:
            logger.warning(f"[HistoricalWarehouse] Sync failed for {symbol} ({interval}): {e}")

        return 0

    def sync_universe(
        self,
        symbols: list[str],
        exchange: Optional[str] = None,
        interval: str = "5minute",
        days: int = 10,
        max_workers: int = 4,
    ) -> dict[str, int]:
        """Concurrently syncs a list of symbols into the local warehouse."""
        results: dict[str, int] = {}

        def _sym_exchange(raw_sym: str) -> str:
            if exchange:
                return exchange
            clean_u = str(raw_sym or "").upper().split(":")[-1].strip()
            return "BSE" if clean_u in ("SENSEX", "BANKEX") else "NSE"

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_sym = {
                executor.submit(
                    self.sync_symbol_from_broker,
                    sym,
                    exchange=_sym_exchange(sym),
                    interval=interval,
                    days=days,
                ): sym
                for sym in symbols
            }
            for future in concurrent.futures.as_completed(future_to_sym):
                sym = future_to_sym[future]
                try:
                    results[sym] = future.result()
                except Exception as e:
                    logger.debug(f"[HistoricalWarehouse] Error in sync task for {sym}: {e}")
                    results[sym] = 0
        return results

    def capture_offpeak_seconds_and_expired(
        self,
        symbols: Optional[list[str]] = None,
        *,
        seconds_interval: str = "30S",
        expired_underlyings: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Off-peak Fyers Prime archive capture: seconds (`5S`-`30S`) + expired F&O history."""
        summary: dict[str, Any] = {
            "status": "SKIPPED",
            "seconds_saved": {},
            "expired_contracts_checked": 0,
            "expired_bars_saved": 0,
        }
        try:
            from brokers.session import get_data_broker, get_data_broker_key
            from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

            bkey = (get_data_broker_key() or "").lower()
            broker = get_data_broker()
            if (
                broker is None
                or getattr(broker, "_is_mock", False)
                or bkey != "fyers"
                or get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL)
            ):
                return summary
        except Exception:
            return summary

        targets = list(symbols or ["NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"])
        seconds_saved: dict[str, int] = {}
        to_dt = datetime.now(IST).replace(tzinfo=None)
        from_dt = to_dt - timedelta(days=5)
        for sym in targets:
            try:
                clean_s = str(sym or "").upper().split(":")[-1].strip()
                sym_exch = "BSE" if clean_s in ("SENSEX", "BANKEX") else "NSE"
                sec_bars = self.sync_symbol_from_broker(
                    sym,
                    exchange=sym_exch,
                    interval=seconds_interval,
                    from_date=from_dt,
                    to_date=to_dt,
                )
                seconds_saved[sym] = int(sec_bars)
            except Exception as exc:
                logger.debug(
                    "[HistoricalWarehouse] Off-peak seconds sync skipped (%s): %s", sym, exc
                )
                seconds_saved[sym] = 0

        exp_checked = 0
        exp_bars = 0
        exp_roots = list(expired_underlyings or ["NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"])
        if callable(getattr(broker, "get_expired_expiries", None)) and callable(
            getattr(broker, "get_expired_fno_history", None)
        ):
            for und in exp_roots:
                try:
                    exps = broker.get_expired_expiries(und)
                    exp_list = (
                        exps
                        if isinstance(exps, list)
                        else (exps.get("data", []) if isinstance(exps, dict) else [])
                    )
                    parsed_exps: list[str] = []
                    today_iso = datetime.now(IST).strftime("%Y-%m-%d")
                    for exp_item in exp_list:
                        exp_s = str(
                            exp_item.get("date") or exp_item.get("expiry") or exp_item
                            if isinstance(exp_item, dict)
                            else exp_item
                        ).strip()[:10]
                        if len(exp_s) == 10 and exp_s <= today_iso and exp_s not in parsed_exps:
                            parsed_exps.append(exp_s)
                    # Sort most-recent expiries first so pre-market archive never stalls on stale chains
                    recent_exps = sorted(parsed_exps, reverse=True)[:2]

                    und_spot_anchor = 0.0
                    for _anchor_iv in ("5minute", "day"):
                        try:
                            df_spot = self.load_bars(und, interval=_anchor_iv)
                            if df_spot is not None and not getattr(df_spot, "empty", True):
                                und_spot_anchor = float(df_spot["close"].iloc[-1])
                                if und_spot_anchor > 0:
                                    break
                        except Exception as exc_anchor:
                            logger.debug(
                                "[HistoricalWarehouse] Spot anchor load skipped (%s/%s): %s",
                                und,
                                _anchor_iv,
                                exc_anchor,
                            )
                            und_spot_anchor = 0.0

                    for exp_str in recent_exps:
                        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
                            break
                        exp_checked += 1
                        if callable(getattr(broker, "get_expired_fno_contracts", None)):
                            contracts_res = broker.get_expired_fno_contracts(und, exp_str)
                            if isinstance(contracts_res, list):
                                contracts = contracts_res
                            elif isinstance(contracts_res, dict):
                                raw_c = contracts_res.get("contracts")
                                if raw_c is None and isinstance(contracts_res.get("data"), dict):
                                    raw_c = contracts_res["data"].get("contracts")
                                if isinstance(raw_c, dict):
                                    contracts = list(raw_c.get("options") or []) or list(
                                        raw_c.get("futures") or []
                                    )
                                elif isinstance(raw_c, list):
                                    contracts = raw_c
                                else:
                                    contracts = (
                                        contracts_res.get("data")
                                        if isinstance(contracts_res.get("data"), list)
                                        else []
                                    )
                            else:
                                contracts = []
                            try:
                                _exp_dt = datetime.strptime(exp_str[:10], "%Y-%m-%d")
                                _exp_to = min(
                                    datetime.now(IST).replace(tzinfo=None),
                                    _exp_dt + timedelta(hours=16),
                                )
                                _exp_from = _exp_dt - timedelta(days=5)
                            except ValueError:
                                _exp_from, _exp_to = None, None

                            # Select near-ATM CE & PE pair around spot anchor (or median chain strike)
                            # instead of unsorted deep tail strikes (e.g. 66500CE) that time out.
                            opt_cands: list[tuple[float, str, str]] = []
                            fallback_syms: list[str] = []
                            for c in contracts:
                                c_sym = str(
                                    c.get("symbol") or c.get("fySymbol") or c
                                    if isinstance(c, dict)
                                    else c
                                ).strip()
                                if not c_sym:
                                    continue
                                m_opt = re.search(r"(\d+(?:\.\d+)?)(CE|PE)$", c_sym.upper())
                                if m_opt:
                                    opt_cands.append((float(m_opt.group(1)), m_opt.group(2), c_sym))
                                else:
                                    fallback_syms.append(c_sym)

                            selected_syms: list[str] = []
                            if opt_cands:
                                strikes_sorted = sorted({k for k, _, _ in opt_cands})
                                anchor_k = (
                                    und_spot_anchor
                                    if und_spot_anchor > 0
                                    else strikes_sorted[len(strikes_sorted) // 2]
                                )
                                for side_t in ("CE", "PE"):
                                    side_pool = [
                                        (abs(k - anchor_k), sym)
                                        for k, tp, sym in opt_cands
                                        if tp == side_t
                                    ]
                                    if side_pool:
                                        side_pool.sort(key=lambda item: item[0])
                                        selected_syms.append(side_pool[0][1])
                            if not selected_syms:
                                selected_syms = fallback_syms[:2]

                            for c_sym in selected_syms:
                                if _exp_from is not None and exp_str[:10] < today_iso:
                                    try:
                                        existing_exp = self.load_bars(c_sym, interval="5minute")
                                        # Only skip when at least 10 5m bars exist through expiry (partial fragments still backfill).
                                        if (
                                            existing_exp is not None
                                            and len(existing_exp) >= 10
                                            and existing_exp.index.max().date()
                                            >= (_exp_dt.date() - timedelta(days=1))
                                        ):
                                            logger.debug(
                                                "[HistoricalWarehouse] Skipping already-archived expired contract %s (expiry=%s, bars=%d)",
                                                c_sym,
                                                exp_str,
                                                len(existing_exp),
                                            )
                                            continue
                                    except Exception as exc_chk:
                                        logger.debug(
                                            "[HistoricalWarehouse] Archive check skipped (%s): %s",
                                            c_sym,
                                            exc_chk,
                                        )
                                h_res = broker.get_expired_fno_history(
                                    c_sym,
                                    exchange="BFO"
                                    if und.upper() in ("SENSEX", "BANKEX")
                                    else "NFO",
                                    interval="5minute",
                                    from_date=_exp_from,
                                    to_date=_exp_to,
                                )
                                h_rows = (
                                    h_res
                                    if isinstance(h_res, list)
                                    else (
                                        h_res.get("candles", []) if isinstance(h_res, dict) else []
                                    )
                                )
                                if h_rows:
                                    df_exp = pd.DataFrame(h_rows)
                                    exp_bars += self.save_bars(
                                        c_sym,
                                        interval="5minute",
                                        df=df_exp,
                                        provider="fyers_expired",
                                    )
                                    try:
                                        from storage.market_lake import get_market_lake

                                        _exch_exp = (
                                            "BFO" if und.upper() in ("SENSEX", "BANKEX") else "NFO"
                                        )
                                        _m_opt_exp = re.search(
                                            r"(\d+(?:\.\d+)?)(CE|PE)$", c_sym.upper()
                                        )
                                        if _m_opt_exp:
                                            get_market_lake().upsert_expired_fno_history(
                                                df_exp,
                                                symbol=c_sym,
                                                underlying=und.upper(),
                                                expiry_date=exp_str[:10],
                                                strike=float(_m_opt_exp.group(1)),
                                                option_type=_m_opt_exp.group(2),
                                                exchange=_exch_exp,
                                                instrument="OPT",
                                                interval="5m",
                                                provider="fyers_expired",
                                            )
                                        elif "FUT" in c_sym.upper():
                                            get_market_lake().upsert_expired_fno_history(
                                                df_exp,
                                                symbol=c_sym,
                                                underlying=und.upper(),
                                                expiry_date=exp_str[:10],
                                                strike=0.0,
                                                option_type="FUT",
                                                exchange=_exch_exp,
                                                instrument="FUT",
                                                interval="5m",
                                                provider="fyers_expired",
                                            )
                                        else:
                                            logger.warning(
                                                "[HistoricalWarehouse] Skipping fno_history lake "
                                                "replication for unparsed contract %s (expiry=%s)",
                                                c_sym,
                                                exp_str,
                                            )
                                    except Exception as exc_lake:
                                        logger.debug(
                                            "[HistoricalWarehouse] Market lake replication skipped (%s): %s",
                                            c_sym,
                                            exc_lake,
                                        )
                except Exception as exc:
                    logger.debug(
                        "[HistoricalWarehouse] Expired F&O capture skipped (%s): %s", und, exc
                    )

        summary["status"] = "OK"
        summary["seconds_saved"] = seconds_saved
        summary["expired_contracts_checked"] = exp_checked
        summary["expired_bars_saved"] = exp_bars
        return summary

    def get_warehouse_stats(self) -> dict[str, Any]:
        """Returns storage metrics and inventory of the local warehouse."""
        stats: dict[str, Any] = {
            "total_files": 0,
            "total_size_mb": 0.0,
            "intervals": {},
            "storage_model": "append_only_segments",
        }
        if not self.base_dir.exists():
            return stats

        total_bytes = 0
        for p in self.base_dir.rglob("*.parquet"):
            stats["total_files"] += 1
            total_bytes += p.stat().st_size
            try:
                inv = p.relative_to(self.base_dir).parts[0]
            except ValueError:
                inv = p.parent.name
            stats["intervals"][inv] = stats["intervals"].get(inv, 0) + 1

        stats["total_size_mb"] = round(total_bytes / (1024 * 1024), 2)
        return stats


# Global Singleton Instance
historical_warehouse = HistoricalWarehouse()
