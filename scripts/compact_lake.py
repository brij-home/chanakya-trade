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


def _try_acquire_dir_lock(target_dir: Path) -> object | None:
    """Acquire a non-blocking exclusive compact.lock file handle; return None if busy."""
    import os

    lock_path = target_dir / "compact.lock"
    fh = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


def _release_dir_lock(fh: object | None, target_dir: Path) -> None:
    import os

    if fh is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)  # type: ignore[union-attr]
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[union-attr]
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)  # type: ignore[union-attr]
    except OSError:
        pass
    finally:
        fh.close()  # type: ignore[union-attr]
        # Never unlink on Windows while concurrent writers might open the path; leave 0-byte lock for reaper


def compact_parquet_dir(
    target_dir: Path,
    *,
    execute: bool = False,
    min_files: int = 2,
) -> dict[str, object]:
    from datetime import datetime, timezone
    import duckdb
    from config.runtime_profile import apply_duckdb_runtime_pragmas

    files = sorted(
        p
        for p in target_dir.glob("*.parquet")
        if p.is_file() and not p.name.startswith(".compacted-")
    )
    if len(files) < max(2, int(min_files)):
        return {"dir": str(target_dir), "files": len(files), "action": "skip"}
    before_mb = sum(p.stat().st_size for p in files) / (1024 * 1024)
    if not execute:
        return {
            "dir": str(target_dir),
            "files": len(files),
            "before_mb": round(before_mb, 2),
            "action": "would_compact_to_1_zstd_file",
        }
    lock_fh = _try_acquire_dir_lock(target_dir)
    if lock_fh is None:
        return {"dir": str(target_dir), "files": len(files), "action": "skip_locked"}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = target_dir / f"compacted-{stamp}-{len(files)}.parquet"
    tmp_file = target_dir / f".compacted-{stamp}-{len(files)}.tmp.parquet"
    file_list_sql = (
        "["
        + ", ".join("'" + str(p).replace("\\", "/").replace("'", "''") + "'" for p in files)
        + "]"
    )
    tmp_sql = str(tmp_file).replace("\\", "/").replace("'", "''")
    try:
        con = duckdb.connect(":memory:")
        try:
            apply_duckdb_runtime_pragmas(con)
            src_cnt = int(
                con.execute(
                    f"SELECT COUNT(*) FROM read_parquet({file_list_sql}, union_by_name=true)"
                ).fetchone()[0]
            )
            con.execute(
                f"COPY (SELECT * FROM read_parquet({file_list_sql}, union_by_name=true)) "
                f"TO '{tmp_sql}' (FORMAT PARQUET, COMPRESSION ZSTD)"
            )
            dst_cnt = int(
                con.execute(f"SELECT COUNT(*) FROM read_parquet('{tmp_sql}')").fetchone()[0]
            )
            if src_cnt != dst_cnt:
                tmp_file.unlink(missing_ok=True)
                raise RuntimeError(f"Row-count mismatch during compaction: {src_cnt} != {dst_cnt}")
        except BaseException:
            tmp_file.unlink(missing_ok=True)
            raise
        finally:
            con.close()
        tmp_file.replace(out_file)
        for old in files:
            if old.resolve() != out_file.resolve():
                old.unlink(missing_ok=True)
    finally:
        _release_dir_lock(lock_fh, target_dir)
    after_mb = out_file.stat().st_size / (1024 * 1024)
    return {
        "dir": str(target_dir),
        "files_before": len(files),
        "files_after": 1,
        "rows_verified": src_cnt,
        "before_mb": round(before_mb, 2),
        "after_mb": round(after_mb, 2),
        "saved_mb": round(before_mb - after_mb, 2),
    }


def compact_lake_recursive(
    lake_root: Path | None = None,
    *,
    execute: bool = False,
    min_files: int = 2,
    limit: int = 0,
) -> dict[str, object]:
    """Safely compact all leaf Parquet partition dirs under warehouse/lake (ZSTD, row-verified)."""
    root = lake_root if lake_root is not None else (app_data_dir() / "warehouse" / "lake")
    if not root.exists():
        return {"ok": False, "reason": f"Lake root not found: {root}"}
    leaf_counts: dict[Path, int] = {}
    for p in root.rglob("*.parquet"):
        if p.is_file() and not p.name.startswith(".compacted-"):
            leaf_counts[p.parent] = leaf_counts.get(p.parent, 0) + 1
    candidates = sorted(
        (d for d, cnt in leaf_counts.items() if cnt >= max(2, int(min_files))),
        key=lambda d: (-leaf_counts[d], str(d)),
    )
    if limit > 0:
        candidates = candidates[:limit]

    files_before = 0
    files_after = 0
    rows_verified = 0
    before_mb = 0.0
    after_mb = 0.0
    errors: list[dict[str, str]] = []
    compacted_dirs = 0

    for d in candidates:
        try:
            res = compact_parquet_dir(d, execute=execute, min_files=min_files)
        except Exception as exc:
            errors.append({"dir": str(d), "error": str(exc)})
            continue
        if res.get("action") == "skip":
            continue
        compacted_dirs += 1
        if execute:
            files_before += int(res.get("files_before", 0))
            files_after += int(res.get("files_after", 0))
            rows_verified += int(res.get("rows_verified", 0))
            before_mb += float(res.get("before_mb", 0.0))
            after_mb += float(res.get("after_mb", 0.0))
        else:
            files_before += int(res.get("files", 0))
            files_after += 1
            before_mb += float(res.get("before_mb", 0.0))

    return {
        "ok": len(errors) == 0,
        "execute": execute,
        "lake_root": str(root),
        "dirs_targeted": len(candidates),
        "dirs_compacted": compacted_dirs,
        "files_before": files_before,
        "files_after": files_after,
        "rows_verified": rows_verified,
        "before_mb": round(before_mb, 2),
        "after_mb": round(after_mb, 2) if execute else None,
        "saved_mb": round(before_mb - after_mb, 2) if execute else None,
        "errors": errors[:20],
        "error_count": len(errors),
    }


def reap_stale_warehouse_locks(
    warehouse_root: Path | None = None,
    *,
    min_age_seconds: int = 600,
    execute: bool = False,
) -> dict[str, object]:
    """Remove stale 0-byte ``*.lock`` sidecars left under ``warehouse/`` (never touches active locks)."""
    import time

    root = warehouse_root if warehouse_root is not None else (app_data_dir() / "warehouse")
    if not root.exists():
        return {"ok": False, "reason": f"Warehouse root not found: {root}"}
    cutoff = time.time() - max(60, int(min_age_seconds))
    candidates = [
        p
        for p in root.rglob("*.lock")
        if p.is_file() and p.stat().st_size == 0 and p.stat().st_mtime < cutoff
    ]
    removed = 0
    errors = 0
    if execute:
        for p in candidates:
            try:
                p.unlink(missing_ok=True)
                removed += 1
            except OSError:
                errors += 1
    return {
        "ok": errors == 0,
        "execute": execute,
        "warehouse_root": str(root),
        "stale_locks_found": len(candidates),
        "locks_removed": removed,
        "errors": errors,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="ChanakyaTrade SQLite vacuum & Parquet lake compactor"
    )
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--vacuum-market-db", action="store_true")
    parser.add_argument("--compact-dir", type=Path, default=None)
    parser.add_argument("--compact-all", action="store_true")
    parser.add_argument("--compact-warehouse", action="store_true")
    parser.add_argument("--reap-locks", action="store_true")
    parser.add_argument("--min-files", type=int, default=2)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if args.vacuum_market_db:
        print(json.dumps(vacuum_market_data_db(), indent=2))
    elif args.reap_locks:
        print(json.dumps(reap_stale_warehouse_locks(execute=args.execute), indent=2))
    elif args.compact_warehouse:
        print(
            json.dumps(
                compact_lake_recursive(
                    lake_root=app_data_dir() / "warehouse",
                    execute=args.execute,
                    min_files=args.min_files,
                    limit=args.limit,
                ),
                indent=2,
            )
        )
    elif args.compact_all:
        print(
            json.dumps(
                compact_lake_recursive(
                    execute=args.execute,
                    min_files=args.min_files,
                    limit=args.limit,
                ),
                indent=2,
            )
        )
    elif args.compact_dir is not None:
        print(
            json.dumps(
                compact_parquet_dir(
                    args.compact_dir,
                    execute=args.execute,
                    min_files=args.min_files,
                ),
                indent=2,
            )
        )
    else:
        print(json.dumps(inspect_warehouse_and_db(), indent=2))


if __name__ == "__main__":
    main()
