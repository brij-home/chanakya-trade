"""
storage/market_lake.py
──────────────────────
Phase 2 Unified Partitioned Parquet + DuckDB Market Lake (B13).

Provides:
- Hive-partitioned append-only Parquet storage under canonical DATA_ROOT (`warehouse/lake/`):
    `<dataset>/exchange=<EXCH>/instrument=<INST>/year=<YYYY>/month=<MM>/part-<seq_ns>.parquet`
- Strict separation between `official_close` (CAS/EOD official close) and
  `expiry_settlement_price` (15:00-15:30 IST continuous trading VWAP settlement),
  plus effective-dated `session_regime_tag`:
    * `LEGACY_PRE_AUG2026`   (< 2026-08-03)
    * `INTERIM_AUG_DEC2026`  (2026-08-03 .. 2026-12-06)
    * `SEBI_CAS_DEC2026`     (>= 2026-12-07)
- Expired F&O history + historical Greeks persistence (null-preserving; never interpolated)
- Point-in-time (`as_of_ts`) DuckDB SQL query engine preventing backtest-to-live leakage
- Incremental non-destructive SQLite EOD -> Parquet lake migrator utility
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional, Sequence, Union

import duckdb
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from config.paths import app_data_path

logger = logging.getLogger("storage.market_lake")

_REGIME_INTERIM_START = date(2026, 8, 3)
_REGIME_CAS_START = date(2026, 12, 7)

LAKE_BAR_COLUMNS = (
    "ts",
    "symbol",
    "interval",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "oi",
    "official_close",
    "expiry_settlement_price",
    "session_regime_tag",
    "provider",
    "ingest_seq",
)

EXPIRED_FNO_COLUMNS = (
    "ts",
    "symbol",
    "underlying",
    "expiry_date",
    "strike",
    "option_type",
    "interval",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "oi",
    "iv",
    "delta",
    "gamma",
    "theta",
    "vega",
    "official_close",
    "expiry_settlement_price",
    "session_regime_tag",
    "provider",
    "ingest_seq",
)


def session_regime_tag_for_date(dt_val: Union[date, datetime, pd.Timestamp, str]) -> str:
    """Return regulatory market-regime tag for historical vs post-CAS session data."""
    if isinstance(dt_val, str):
        d = pd.Timestamp(dt_val).date()
    elif isinstance(dt_val, (datetime, pd.Timestamp)):
        d = dt_val.date()
    else:
        d = dt_val
    if d >= _REGIME_CAS_START:
        return "SEBI_CAS_DEC2026"
    if d >= _REGIME_INTERIM_START:
        return "INTERIM_AUG_DEC2026"
    return "LEGACY_PRE_AUG2026"


def compute_expiry_settlement_vwap(bars_df: pd.DataFrame) -> Optional[float]:
    """
    Compute the 30-minute closing VWAP (15:00-15:30 IST) from continuous trading bars.

    Never uses post-15:30 Closing Auction Session equilibrium prices for expiry settlement.
    """
    if bars_df is None or bars_df.empty:
        return None
    df = bars_df.copy()
    if "ts" in df.columns and not isinstance(df.index, pd.DatetimeIndex):
        df = df.set_index(pd.to_datetime(df["ts"]))
    elif not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index)
    if df.index.tz is not None:
        df.index = df.index.tz_convert("Asia/Kolkata").tz_localize(None)

    from market.rule_schedule import closing_vwap_window

    last_d = df.index[-1].date()
    mask = [
        (ts_val.date() == last_d) and closing_vwap_window(ts_val.to_pydatetime(), is_expiry=True)
        for ts_val in df.index
    ]
    win = df.loc[mask]
    if win.empty:
        return None

    close_s = pd.to_numeric(win["close"], errors="coerce")
    vol_s = (
        pd.to_numeric(win["volume"], errors="coerce").fillna(0.0)
        if "volume" in win.columns
        else pd.Series(0.0, index=win.index)
    )
    tot_vol = float(vol_s.sum())
    if tot_vol > 0:
        vwap = float((close_s * vol_s).sum() / tot_vol)
    else:
        # Index spot feeds with zero reported volume fall back to time-weighted continuous mean
        vwap = float(close_s.mean())
    return round(vwap, 4) if np.isfinite(vwap) and vwap > 0 else None


def _default_lake_root() -> Path:
    env_dir = os.environ.get("CHANAKYA_LAKE_DIR")
    if env_dir:
        p = Path(env_dir)
    else:
        p = app_data_path("warehouse", "lake")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _normalize_instrument(symbol: str, explicit: Optional[str] = None) -> str:
    if explicit and explicit.strip():
        return explicit.strip().upper()
    s = str(symbol or "").upper()
    if s.endswith(("CE", "PE")):
        return "OPT"
    if "FUT" in s:
        return "FUT"
    if "-INDEX" in s:
        return "INDEX"
    return "EQ"


def _normalize_exchange(symbol: str, explicit: Optional[str] = None) -> str:
    if explicit and explicit.strip():
        return explicit.strip().upper()
    s = str(symbol or "").upper().strip()
    if ":" in s:
        return s.split(":", 1)[0]
    if "_" in s and s.split("_", 1)[0] in ("NSE", "BSE", "NFO", "BFO", "MCX", "CDS"):
        return s.split("_", 1)[0]
    return "NSE"


class DuckDBMarketLake:
    """
    Partitioned Parquet + DuckDB query lake inside canonical `DATA_ROOT`.

    Storage layout:
      `<root>/<dataset>/exchange=<EXCH>/instrument=<INST>/year=<YYYY>/month=<MM>/part-<seq>.parquet`
    """

    def __init__(self, base_dir: Optional[Union[str, Path]] = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else _default_lake_root()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._seq_lock = threading.Lock()
        self._last_seq = 0

    @staticmethod
    def _open_duckdb() -> duckdb.DuckDBPyConnection:
        """Open an in-memory DuckDB query session bounded by local laptop memory PRAGMAs."""
        from config.runtime_profile import apply_duckdb_runtime_pragmas

        con = duckdb.connect(":memory:")
        apply_duckdb_runtime_pragmas(con)
        return con

    def _next_seq(self) -> int:
        with self._seq_lock:
            seq = max(time.time_ns(), self._last_seq + 1)
            self._last_seq = seq
            return seq

    @staticmethod
    def _atomic_write_parquet(
        df: pd.DataFrame, target: Path, *, schema: Optional[pa.Schema] = None
    ) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        table = (
            pa.Table.from_pandas(df, schema=schema, preserve_index=False)
            if schema is not None
            else pa.Table.from_pandas(df, preserve_index=False)
        )
        try:
            with open(tmp, "wb") as fh:
                pq.write_table(table, fh, compression="snappy")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError as exc:
                    logger.debug(f"[DuckDBMarketLake] Temp file cleanup deferred: {exc}")

    @staticmethod
    def _prepare_ts_index(df: pd.DataFrame) -> pd.DataFrame:
        work = df.copy()
        work.columns = [str(c).lower() for c in work.columns]
        if "ts" in work.columns:
            work["ts"] = pd.to_datetime(work["ts"])
        elif "date" in work.columns:
            work["ts"] = pd.to_datetime(work["date"])
        elif "timestamp" in work.columns:
            work["ts"] = pd.to_datetime(work["timestamp"])
        elif isinstance(work.index, pd.DatetimeIndex):
            work["ts"] = work.index
        else:
            work["ts"] = pd.to_datetime(work.index)
        if work["ts"].dt.tz is not None:
            work["ts"] = work["ts"].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        return work.reset_index(drop=True)

    def upsert_bars(
        self,
        df: pd.DataFrame,
        *,
        symbol: str,
        exchange: Optional[str] = None,
        instrument: Optional[str] = None,
        interval: str = "day",
        provider: str = "fyers",
        dataset: str = "ohlcv",
    ) -> int:
        """Write OHLCV bars into exchange/instrument/year/month partitioned Parquet files."""
        if df is None or df.empty:
            return 0
        exch = _normalize_exchange(symbol, exchange)
        inst = _normalize_instrument(symbol, instrument)
        work = self._prepare_ts_index(df)
        for req in ("open", "high", "low", "close"):
            if req not in work.columns:
                raise ValueError(f"Missing required column '{req}' for market lake upsert")

        work["symbol"] = str(symbol).upper().strip()
        work["interval"] = str(interval).lower().strip()
        if "volume" not in work.columns:
            work["volume"] = 0.0
        if "oi" not in work.columns:
            work["oi"] = np.nan
        if "official_close" not in work.columns:
            work["official_close"] = pd.to_numeric(work["close"], errors="coerce")
        if "expiry_settlement_price" not in work.columns:
            work["expiry_settlement_price"] = np.nan
        if "session_regime_tag" not in work.columns:
            work["session_regime_tag"] = [session_regime_tag_for_date(t) for t in work["ts"]]
        work["provider"] = str(provider)
        seq = self._next_seq()
        work["ingest_seq"] = seq

        # Normalize numeric types
        for col in (
            "open",
            "high",
            "low",
            "close",
            "volume",
            "oi",
            "official_close",
            "expiry_settlement_price",
        ):
            work[col] = pd.to_numeric(work[col], errors="coerce").astype("float64")

        work = work[list(LAKE_BAR_COLUMNS)]
        work["_y"] = work["ts"].dt.year
        work["_m"] = work["ts"].dt.month

        total_rows = 0
        for (yr, mo), chunk in work.groupby(["_y", "_m"], sort=True):
            out_chunk = chunk.drop(columns=["_y", "_m"]).reset_index(drop=True)
            part_dir = (
                self.base_dir
                / dataset
                / f"exchange={exch}"
                / f"instrument={inst}"
                / f"year={int(yr):04d}"
                / f"month={int(mo):02d}"
            )
            part_file = part_dir / f"part-{seq}.parquet"
            self._atomic_write_parquet(out_chunk, part_file)
            total_rows += len(out_chunk)
        return total_rows

    def upsert_bars_batch(
        self,
        df: pd.DataFrame,
        *,
        exchange: str,
        instrument: str,
        interval: str = "day",
        provider: str = "udiff",
        dataset: str = "ohlcv",
    ) -> int:
        """
        Batch-write multi-symbol OHLCV bars into single-file exchange/instrument/year/month
        Parquet partitions (avoids small-file explosion during full-market Bhavcopy sync).
        """
        if df is None or df.empty:
            return 0
        exch = str(exchange).upper().strip()
        inst = str(instrument).upper().strip()
        work = self._prepare_ts_index(df)
        if "symbol" not in work.columns:
            raise ValueError("Missing required column 'symbol' for batch lake upsert")
        for req in ("open", "high", "low", "close"):
            if req not in work.columns:
                raise ValueError(f"Missing required column '{req}' for batch lake upsert")

        work["symbol"] = work["symbol"].astype(str).str.upper().str.strip()
        work["interval"] = (
            work["interval"].astype(str).str.lower().str.strip()
            if "interval" in work.columns
            else str(interval).lower().strip()
        )
        if "volume" not in work.columns:
            work["volume"] = 0.0
        if "oi" not in work.columns:
            work["oi"] = np.nan
        if "official_close" not in work.columns:
            work["official_close"] = pd.to_numeric(work["close"], errors="coerce")
        if "expiry_settlement_price" not in work.columns:
            work["expiry_settlement_price"] = np.nan
        if "session_regime_tag" not in work.columns:
            work["session_regime_tag"] = [session_regime_tag_for_date(t) for t in work["ts"]]
        work["provider"] = str(provider)
        seq = self._next_seq()
        work["ingest_seq"] = seq

        for col in (
            "open",
            "high",
            "low",
            "close",
            "volume",
            "oi",
            "official_close",
            "expiry_settlement_price",
        ):
            work[col] = pd.to_numeric(work[col], errors="coerce").astype("float64")

        work = work[list(LAKE_BAR_COLUMNS)]
        work["_y"] = work["ts"].dt.year
        work["_m"] = work["ts"].dt.month

        total_rows = 0
        for (yr, mo), chunk in work.groupby(["_y", "_m"], sort=True):
            out_chunk = chunk.drop(columns=["_y", "_m"]).reset_index(drop=True)
            part_dir = (
                self.base_dir
                / dataset
                / f"exchange={exch}"
                / f"instrument={inst}"
                / f"year={int(yr):04d}"
                / f"month={int(mo):02d}"
            )
            part_file = part_dir / f"part-{seq}.parquet"
            self._atomic_write_parquet(out_chunk, part_file)
            total_rows += len(out_chunk)
        return total_rows

    def upsert_expired_fno_history(
        self,
        df: pd.DataFrame,
        *,
        symbol: str,
        underlying: str,
        expiry_date: str,
        strike: float,
        option_type: str,
        exchange: str = "NFO",
        instrument: Optional[str] = None,
        interval: str = "5m",
        provider: str = "fyers_expired",
    ) -> int:
        """
        Persist historical/expired F&O contract bars + Greeks (null-preserving).

        Missing `iv`, `delta`, `gamma`, `theta`, `vega`, or `expiry_settlement_price`
        remain explicit NULLs/NaNs and are never fabricated.
        """
        if df is None or df.empty:
            return 0
        inst = instrument or ("OPT" if str(option_type).upper() in ("CE", "PE") else "FUT")
        exch = exchange.upper().strip()
        work = self._prepare_ts_index(df)
        work["symbol"] = str(symbol).upper().strip()
        work["underlying"] = str(underlying).upper().strip()
        work["expiry_date"] = str(expiry_date)[:10]
        work["strike"] = float(strike)
        work["option_type"] = str(option_type).upper().strip()
        work["interval"] = str(interval).lower().strip()
        if "volume" not in work.columns:
            work["volume"] = 0.0
        for opt_col in ("oi", "iv", "delta", "gamma", "theta", "vega", "expiry_settlement_price"):
            if opt_col not in work.columns:
                work[opt_col] = np.nan
        if "official_close" not in work.columns:
            work["official_close"] = pd.to_numeric(work["close"], errors="coerce")
        if "session_regime_tag" not in work.columns:
            work["session_regime_tag"] = [session_regime_tag_for_date(t) for t in work["ts"]]
        work["provider"] = str(provider)
        seq = self._next_seq()
        work["ingest_seq"] = seq

        float_cols = (
            "strike",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "oi",
            "iv",
            "delta",
            "gamma",
            "theta",
            "vega",
            "official_close",
            "expiry_settlement_price",
        )
        for col in float_cols:
            work[col] = pd.to_numeric(work[col], errors="coerce").astype("float64")

        work = work[list(EXPIRED_FNO_COLUMNS)]
        work["_y"] = work["ts"].dt.year
        work["_m"] = work["ts"].dt.month

        total_rows = 0
        for (yr, mo), chunk in work.groupby(["_y", "_m"], sort=True):
            out_chunk = chunk.drop(columns=["_y", "_m"]).reset_index(drop=True)
            part_dir = (
                self.base_dir
                / "fno_history"
                / f"exchange={exch}"
                / f"instrument={inst}"
                / f"year={int(yr):04d}"
                / f"month={int(mo):02d}"
            )
            part_file = part_dir / f"part-{seq}.parquet"
            self._atomic_write_parquet(out_chunk, part_file)
            total_rows += len(out_chunk)
        return total_rows

    def _dataset_glob(
        self,
        dataset: str,
        *,
        exchange: Optional[str] = None,
        instrument: Optional[str] = None,
    ) -> Optional[str]:
        ds_dir = self.base_dir / dataset
        if not ds_dir.exists():
            return None
        exch_part = f"exchange={exchange.upper().strip()}" if exchange else "exchange=*"
        inst_part = f"instrument={instrument.upper().strip()}" if instrument else "instrument=*"
        pattern = ds_dir / exch_part / inst_part / "year=*" / "month=*" / "*.parquet"
        matches = list(ds_dir.glob(f"{exch_part}/{inst_part}/year=*/month=*/*.parquet"))
        if not matches:
            return None
        return str(pattern).replace("\\", "/")

    def query_bars(
        self,
        *,
        symbol: Optional[str] = None,
        exchange: Optional[str] = None,
        instrument: Optional[str] = None,
        interval: Optional[str] = None,
        start_ts: Optional[Union[str, datetime, pd.Timestamp]] = None,
        end_ts: Optional[Union[str, datetime, pd.Timestamp]] = None,
        as_of_ts: Optional[Union[str, datetime, pd.Timestamp]] = None,
        dataset: str = "ohlcv",
        columns: Optional[Sequence[str]] = None,
    ) -> pd.DataFrame:
        """
        Point-in-time DuckDB SQL query across partitioned Parquet files.

        When `as_of_ts` is supplied, strictly enforces `ts <= as_of_ts` to guarantee
        zero future lookahead leakage in backtests and research pipelines.
        """
        glob_str = self._dataset_glob(dataset, exchange=exchange, instrument=instrument)
        if not glob_str:
            return pd.DataFrame()

        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("upper(symbol) = ?")
            params.append(str(symbol).upper().strip())
        if interval:
            clauses.append("lower(interval) = ?")
            params.append(str(interval).lower().strip())
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(pd.Timestamp(start_ts).tz_localize(None).to_pydatetime())
        if end_ts is not None:
            clauses.append("ts <= ?")
            params.append(pd.Timestamp(end_ts).tz_localize(None).to_pydatetime())
        if as_of_ts is not None:
            clauses.append("ts <= ?")
            params.append(pd.Timestamp(as_of_ts).tz_localize(None).to_pydatetime())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_glob = glob_str.replace("'", "''")
        sel_cols = ", ".join(columns) if columns else "*"

        sql = f"""
            WITH ranked AS (
                SELECT *,
                       ROW_NUMBER() OVER (PARTITION BY symbol, interval, ts ORDER BY ingest_seq DESC) AS _rn
                FROM read_parquet('{safe_glob}', hive_partitioning=true, union_by_name=true)
                {where_sql}
            )
            SELECT {sel_cols}
            FROM ranked
            WHERE _rn = 1
            ORDER BY ts ASC
        """
        con = self._open_duckdb()
        try:
            df = con.execute(sql, params).df()
        finally:
            con.close()
        if not df.empty and "_rn" in df.columns:
            df = df.drop(columns=["_rn"])
        return df

    def query_expired_fno_history(
        self,
        *,
        underlying: Optional[str] = None,
        symbol: Optional[str] = None,
        expiry_date: Optional[str] = None,
        exchange: Optional[str] = None,
        as_of_ts: Optional[Union[str, datetime, pd.Timestamp]] = None,
    ) -> pd.DataFrame:
        """Query expired F&O history + historical Greeks via DuckDB with strict PIT guard."""
        glob_str = self._dataset_glob("fno_history", exchange=exchange)
        if not glob_str:
            return pd.DataFrame()
        clauses: list[str] = []
        params: list[Any] = []
        if underlying:
            clauses.append("upper(underlying) = ?")
            params.append(str(underlying).upper().strip())
        if symbol:
            clauses.append("upper(symbol) = ?")
            params.append(str(symbol).upper().strip())
        if expiry_date:
            clauses.append("expiry_date = ?")
            params.append(str(expiry_date)[:10])
        if as_of_ts is not None:
            clauses.append("ts <= ?")
            params.append(pd.Timestamp(as_of_ts).tz_localize(None).to_pydatetime())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_glob = glob_str.replace("'", "''")
        sql = f"""
            WITH ranked AS (
                SELECT *,
                       ROW_NUMBER() OVER (PARTITION BY symbol, interval, ts ORDER BY ingest_seq DESC) AS _rn
                FROM read_parquet('{safe_glob}', hive_partitioning=true, union_by_name=true)
                {where_sql}
            )
            SELECT * EXCLUDE (_rn)
            FROM ranked
            WHERE _rn = 1
            ORDER BY ts ASC
        """
        con = self._open_duckdb()
        try:
            return con.execute(sql, params).df()
        finally:
            con.close()

    def migrate_sqlite_eod_to_parquet(
        self,
        *,
        eod_db_path: Optional[Path] = None,
        symbols: Optional[Sequence[str]] = None,
        batch_symbols: int = 50,
    ) -> dict[str, Any]:
        """Non-destructively copy SQLite `ohlcv_daily` bars into partitioned Parquet lake."""
        from engine.db_pool import open_sqlite_connection
        from engine.eod_store import _get_db_path as _get_eod_path

        src = Path(eod_db_path) if eod_db_path else _get_eod_path()
        if not src.exists():
            return {"status": "NOT_FOUND", "source": str(src), "symbols": 0, "rows": 0}

        conn = open_sqlite_connection(src, timeout_sec=30.0)
        try:
            if symbols:
                sym_list = [str(s).upper().strip() for s in symbols if str(s).strip()]
            else:
                sym_rows = conn.execute(
                    "SELECT DISTINCT symbol FROM ohlcv_daily ORDER BY symbol"
                ).fetchall()
                sym_list = [str(r[0]) for r in sym_rows]

            migrated_rows = 0
            migrated_syms = 0
            for i in range(0, len(sym_list), max(1, batch_symbols)):
                for sym in sym_list[i : i + max(1, batch_symbols)]:
                    rows = conn.execute(
                        "SELECT date, open, high, low, close, volume FROM ohlcv_daily WHERE symbol = ? ORDER BY date ASC",
                        (sym,),
                    ).fetchall()
                    if not rows:
                        continue
                    df = pd.DataFrame([dict(r) for r in rows])
                    migrated_rows += self.upsert_bars(
                        df,
                        symbol=sym,
                        exchange="NSE",
                        instrument="INDEX" if "NIFTY" in sym or "SENSEX" in sym else "EQ",
                        interval="day",
                        provider="sqlite_eod_migration",
                    )
                    migrated_syms += 1
        finally:
            conn.close()
        return {
            "status": "OK",
            "source": str(src),
            "symbols": migrated_syms,
            "rows": migrated_rows,
            "lake_root": str(self.base_dir),
        }

    def get_stats(self) -> dict[str, Any]:
        files = list(self.base_dir.rglob("*.parquet"))
        size_mb = round(sum(f.stat().st_size for f in files) / (1024 * 1024), 3)
        return {
            "lake_root": str(self.base_dir),
            "parquet_files": len(files),
            "total_size_mb": size_mb,
            "duckdb_version": duckdb.__version__,
        }


_DEFAULT_LAKE: Optional[DuckDBMarketLake] = None
_LAKE_LOCK = threading.Lock()


def get_market_lake() -> DuckDBMarketLake:
    global _DEFAULT_LAKE
    if _DEFAULT_LAKE is None:
        with _LAKE_LOCK:
            if _DEFAULT_LAKE is None:
                _DEFAULT_LAKE = DuckDBMarketLake()
    return _DEFAULT_LAKE
