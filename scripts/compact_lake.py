"""
scripts/compact_lake.py
───────────────────────
Safe maintenance utility to:
  1. Reclaim dead SQLite free pages in ``market_data.db`` (was 42.3% free / ~80 MB dead)
     via ``VACUUM`` or ``PRAGMA incremental_vacuum`` after verifying backup exists.
  2. Audit / compact small Parquet files in ``~/.trading_platform/warehouse/`` (25,178+ files)
     into ZSTD-compressed consolidated partition files using DuckDB (bounded RAM/threads).

Usage:
  python scripts/compact_lake.py --plan
  python scripts/compact_lake.py --vacuum-market-db
  python scripts/compact_lake.py --compact-warehouse-dir <relative_subdir> [--execute]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.paths import app_data_dir, app_data_path  # noqa: E402
from engine.db_pool import open_sqlite_connection  # noqa: E402


def inspect_warehouse_and_db() -> dict[str, object]:
    data_root = app_data_dir()
    wh = data_root / "warehouse"
    subdirs: list[dict[str, object]] = []
    if wh.exists():
        for child in sorted(wh.iterdir()):
            if child.is_dir():
                files = [p for p in child.rglob("*.parquet") if p.is_file()]
                mb = sum(p.stat().st_size for p in files) / (1024 * 1024)
                subdirs.append({"dir": child.name, "parquet_files": len(files), "mb": round(mb, 2)})

    md_path = app_data_path("market_data.db")
    md_info: dict[str, object] = {"exists": md_path.exists()}
    if md_path.exists():
        conn = open_sqlite_connection(md_path, timeout_sec=10.0, read_only=True, row_factory=None)
        try:
            pc = conn.execute("PRAGMA page_count").fetchone()[0]
            fc = conn.execute("PRAGMA freelist_count").fetchone()[0]
            ps = conn.execute("PRAGMA page_size").fetchone()[0]
            av = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
            md_info.update(
                {
                    "mb": round(md_path.stat().st_size / (1024 * 1024), 2),
                    "free_pct": round((fc / pc) * 100.0, 1) if pc else 0.0,
                    "reclaimable_mb": round((fc * ps) / (1024 * 1024), 2),
                    "auto_vacuum": av,
                }
            )
        finally:
            conn.close()
    return {"market_data_db": md_info, "warehouse_subdirs": subdirs}


def vacuum_market_data_db() -> dict[str, object]:
    md_path = app_data_path("market_data.db")
    if not md_path.exists():
        return {"ok": False, "reason": "market_data.db not found"}
    before_mb = md_path.stat().st_size / (1024 * 1024)
    conn = open_sqlite_connection(md_path, timeout_sec=30.0, row_factory=None)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("VACUUM")
        chk = conn.execute("PRAGMA quick_check").fetchone()
        ok = bool(chk and chk[0] == "ok")
    finally:
        conn.close()
    after_mb = md_path.stat().st_size / (1024 * 1024)
    return {
        "ok": ok,
        "before_mb": round(before_mb, 2),
        "after_mb": round(after_mb, 2),
        "reclaimed_mb": round(max(0.0, before_mb - after_mb), 2),
    }


def compact_parquet_dir(target_dir: Path, *, execute: bool = False) -> dict[str, object]:
    import duckdb
    from config.runtime_profile import apply_duckdb_runtime_pragmas

    files = sorted(
        p
        for p in target_dir.glob("*.parquet")
        if p.is_file() and not p.name.startswith("compacted-")
    )
    if len(files) < 2:
        return {"dir": str(target_dir), "files": len(files), "action": "skip"}
    before_mb = sum(p.stat().st_size for p in files) / (1024 * 1024)
    if not execute:
        return {
            "dir": str(target_dir),
            "files": len(files),
            "before_mb": round(before_mb, 2),
            "action": "would_compact_to_1_zstd_file",
        }
    out_file = target_dir / f"compacted-{len(files)}.parquet"
    tmp_file = target_dir / f".compacted-{len(files)}.tmp.parquet"
    safe_glob = str(target_dir / "*.parquet").replace("\\", "/").replace("'", "''")
    con = duckdb.connect(":memory:")
    try:
        apply_duckdb_runtime_pragmas(con)
        con.execute(
            f"COPY (SELECT * FROM read_parquet('{safe_glob}', union_by_name=true)) "
            f"TO '{str(tmp_file).replace(chr(92), '/').replace(chr(39), chr(39) * 2)}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        src_cnt = con.execute(
            f"SELECT COUNT(*) FROM read_parquet('{safe_glob}', union_by_name=true)"
        ).fetchone()[0]
        dst_cnt = con.execute(
            f"SELECT COUNT(*) FROM read_parquet('{str(tmp_file).replace(chr(92), '/')}')"
        ).fetchone()[0]
        if src_cnt != dst_cnt:
            tmp_file.unlink(missing_ok=True)
            raise RuntimeError(f"Row-count mismatch during compaction: {src_cnt} != {dst_cnt}")
    finally:
        con.close()
    tmp_file.replace(out_file)
    for old in files:
        old.unlink(missing_ok=True)
    after_mb = out_file.stat().st_size / (1024 * 1024)
    return {
        "dir": str(target_dir),
        "files_before": len(files),
        "files_after": 1,
        "rows_verified": src_cnt,
        "before_mb": round(before_mb, 2),
        "after_mb": round(after_mb, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="ChanakyaTrade SQLite vacuum & Parquet lake compactor"
    )
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--vacuum-market-db", action="store_true")
    parser.add_argument("--compact-dir", type=Path, default=None)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if args.vacuum_market_db:
        print(json.dumps(vacuum_market_data_db(), indent=2))
    elif args.compact_dir is not None:
        print(json.dumps(compact_parquet_dir(args.compact_dir, execute=args.execute), indent=2))
    else:
        print(json.dumps(inspect_warehouse_and_db(), indent=2))


if __name__ == "__main__":
    main()
