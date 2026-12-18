"""
engine/storage/parquet_query.py
───────────────────────────────
Unified columnar Parquet query layer using PyArrow Dataset (zero extra dependencies)
with optional DuckDB SQL pass-through when installed.

Safely handles ChanakyaTrade's log-structured generation model: selects the newest
`merged-<gen>.parquet` plus only unabsorbed `part-*.parquet` files so reads never
double-count across crash/compaction windows, while supporting column projection
and predicate pushdown.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional, Sequence, Union

import pandas as pd
import pyarrow as pa
import pyarrow.dataset as ds

from config.constants import FNO_INDEX_ROOTS

logger = logging.getLogger("engine.storage.parquet_query")

_INDEX_ROOTS_DESC = tuple(sorted(FNO_INDEX_ROOTS, key=len, reverse=True))


def symbol_filter_candidates(symbol: str) -> list[str]:
    """Return normalized symbol string variants (`EXCH:SYM` and `EXCH_SYM`) for Parquet filters."""
    raw = str(symbol or "").upper().strip()
    if not raw:
        return []
    variants = {raw, raw.replace(":", "_").replace("/", "_")}
    for prefix in ("NSE", "BSE", "NFO", "BFO", "MCX", "CDS"):
        if raw.startswith(f"{prefix}_"):
            variants.add(f"{prefix}:{raw[len(prefix) + 1 :]}")
            break
    return sorted(variants)


def bundle_key_for_symbol(symbol: str) -> str:
    """Map an exchange/contract symbol or directory name to a compact daily Parquet bundle key."""
    norm = str(symbol or "").upper().strip().replace(":", "_").replace("/", "_")
    exch = ""
    core = norm
    for prefix in ("NSE_", "BSE_", "NFO_", "BFO_", "MCX_", "CDS_"):
        if norm.startswith(prefix):
            exch = prefix[:-1]
            core = norm[len(prefix) :]
            break

    if exch == "MCX":
        return "MCX_COM"
    if core.endswith("-INDEX"):
        return "INDICES"
    for root in _INDEX_ROOTS_DESC:
        if core.startswith(root):
            return f"{root}_TICKS"
    if core.endswith(("-EQ", "-BE", "-BZ", "-SM", "-ST")):
        return f"{exch or 'NSE'}_EQ"
    if exch in ("BSE", "BFO"):
        return "BSE_FO_TICKS"
    if exch in ("NSE", "NFO"):
        return "NSE_FO_TICKS"
    return "OTHER_TICKS"


def resolve_generation_files(parts_dir: Union[str, Path]) -> list[Path]:
    """Return active Parquet files (legacy base / newest merged generation + newer parts)."""
    target = Path(parts_dir)
    if not target.exists():
        return []

    def _seq(p: Path) -> int:
        stem = p.stem.split("-")[1] if "-" in p.stem else ""
        try:
            return int(stem)
        except ValueError:
            return -1

    merged_files = list(target.glob("merged-*.parquet"))
    best_gen = -1
    best_merged: Optional[Path] = None
    for mf in merged_files:
        g = _seq(mf)
        if g > best_gen:
            best_gen = g
            best_merged = mf

    selected: list[Path] = []
    if best_merged is not None:
        selected.append(best_merged)
    selected.extend(
        sorted(
            (p for p in target.glob("part-*.parquet") if _seq(p) > best_gen),
            key=_seq,
        )
    )
    return selected


def scan_parquet_files(
    files: Sequence[Union[str, Path]],
    *,
    columns: Optional[Sequence[str]] = None,
    filter_expr: Optional[Any] = None,
) -> pd.DataFrame:
    """Zero-copy columnar projection & predicate pushdown scan across Parquet files."""
    valid_paths = [str(Path(f)) for f in files if Path(f).exists()]
    if not valid_paths:
        return pd.DataFrame()

    dataset = ds.dataset(valid_paths, format="parquet")
    avail_cols = set(dataset.schema.names)
    proj_cols = [c for c in columns if c in avail_cols] if columns else None
    table: pa.Table = dataset.to_table(columns=proj_cols, filter=filter_expr)
    return table.to_pandas()


def query_tick_partitions(
    symbol: str,
    *,
    dates: Optional[Sequence[str]] = None,
    start_time_ms: Optional[int] = None,
    end_time_ms: Optional[int] = None,
    columns: Optional[Sequence[str]] = None,
    base_dir: Optional[Union[str, Path]] = None,
) -> pd.DataFrame:
    """Query compacted + live segment ticks across multiple YYYYMMDD date partitions."""
    from engine.tick_warehouse import get_tick_warehouse

    wh = get_tick_warehouse() if base_dir is None else None
    root = Path(base_dir) if base_dir is not None else wh.base_dir  # type: ignore[union-attr]
    if not root.exists():
        return pd.DataFrame()

    clean_sym = symbol.upper().strip().replace(":", "_").replace("/", "_")
    bundle_key = bundle_key_for_symbol(clean_sym)
    sym_candidates = symbol_filter_candidates(symbol)
    date_dirs: list[Path]
    if dates:
        date_dirs = [root / f"date={str(d).replace('date=', '').strip()}" for d in dates]
    else:
        date_dirs = sorted(d for d in root.iterdir() if d.is_dir() and d.name.startswith("date="))

    part_files: list[Path] = []
    bundle_files: list[Path] = []
    for ddir in date_dirs:
        legacy = ddir / f"{clean_sym}.parquet"
        if legacy.exists():
            part_files.append(legacy)
        part_files.extend(resolve_generation_files(ddir / "parts" / clean_sym))
        bf = ddir / "bundles" / f"{bundle_key}.parquet"
        if bf.exists():
            bundle_files.append(bf)

    if not part_files and not bundle_files:
        return pd.DataFrame()

    ts_filt = None
    if start_time_ms is not None:
        ts_filt = ds.field("timestamp") >= int(start_time_ms)
    if end_time_ms is not None:
        end_expr = ds.field("timestamp") <= int(end_time_ms)
        ts_filt = end_expr if ts_filt is None else (ts_filt & end_expr)

    frames: list[pd.DataFrame] = []
    if part_files:
        df_parts = scan_parquet_files(part_files, columns=columns, filter_expr=ts_filt)
        if not df_parts.empty:
            frames.append(df_parts)
    if bundle_files:
        sym_expr = ds.field("symbol").isin(sym_candidates)
        b_filt = sym_expr if ts_filt is None else (sym_expr & ts_filt)
        df_bundles = scan_parquet_files(bundle_files, columns=columns, filter_expr=b_filt)
        if not df_bundles.empty:
            frames.append(df_bundles)

    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
    if not df.empty and "timestamp" in df.columns:
        df = df.drop_duplicates().sort_values("timestamp").reset_index(drop=True)
    return df


def query_historical_bars_columnar(
    symbol: str,
    *,
    interval: str = "5m",
    columns: Optional[Sequence[str]] = None,
    base_dir: Optional[Union[str, Path]] = None,
) -> pd.DataFrame:
    """Read historical Parquet bars cleanly across legacy flat files & generation parts."""
    from engine.historical_warehouse import historical_warehouse

    root = Path(base_dir) if base_dir is not None else historical_warehouse.base_dir
    clean_sym = symbol.upper().strip().replace(":", "_").replace("/", "_")
    files: list[Path] = []
    legacy = root / interval / f"{clean_sym}.parquet"
    if legacy.exists():
        files.append(legacy)
    files.extend(resolve_generation_files(root / interval / clean_sym))
    if not files:
        return pd.DataFrame()
    return scan_parquet_files(files, columns=columns)


def query_parquet_with_duckdb(
    sql: str,
    *,
    parquet_glob: Optional[str] = None,
) -> pd.DataFrame:
    """Execute SQL directly over Parquet datasets via installed DuckDB (`hive_partitioning=true`)."""
    import duckdb
    from config.runtime_profile import apply_duckdb_runtime_pragmas

    con = duckdb.connect(database=":memory:")
    try:
        apply_duckdb_runtime_pragmas(con)
        if parquet_glob:
            safe_glob = str(parquet_glob).replace("\\", "/").replace("'", "''")
            con.execute(
                f"CREATE VIEW parquet_data AS SELECT * FROM read_parquet('{safe_glob}', hive_partitioning=true, union_by_name=true)"
            )
        return con.execute(sql).df()
    finally:
        con.close()


def query_lake_bars_pit(
    symbol: str,
    *,
    as_of_ts: Optional[Any] = None,
    exchange: Optional[str] = None,
    interval: Optional[str] = None,
) -> pd.DataFrame:
    """Point-in-time SQL query helper over the unified `storage.market_lake.DuckDBMarketLake`."""
    from storage.market_lake import get_market_lake

    return get_market_lake().query_bars(
        symbol=symbol,
        exchange=exchange,
        interval=interval,
        as_of_ts=as_of_ts,
    )
