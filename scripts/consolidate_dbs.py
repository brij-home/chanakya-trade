"""
scripts/consolidate_dbs.py
──────────────────────────
Safe, backup-first migration tool from legacy 19-SQLite-DB sprawl into the
canonical 4-DB + compacted Parquet lake topology (`oms.db`, `alerts.db`, `platform.db`, `lake/`).

Modes:
  python scripts/consolidate_dbs.py --plan              # Read-only footprint report (default)
  python scripts/consolidate_dbs.py --execute           # Backup first, then copy tables into oms.db/alerts.db/platform.db (non-destructive: keeps sources intact!)
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.paths import app_data_path  # noqa: E402
from engine.db_pool import open_sqlite_connection  # noqa: E402
from storage.consolidated_topology import CONSOLIDATED_STORES, inspect_topology_footprint  # noqa: E402


def _copy_sqlite_tables(src_path: Path, dst_conn: sqlite3.Connection) -> tuple[list[str], int]:
    copied: list[str] = []
    src_conn = open_sqlite_connection(src_path, timeout_sec=10.0, read_only=True, row_factory=None)
    try:
        src_uv = int((src_conn.execute("PRAGMA user_version").fetchone() or [0])[0] or 0)
        tables = src_conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"
        ).fetchall()
        fts_bases = {
            tname
            for tname, ddl in tables
            if "VIRTUAL TABLE" in ddl.upper() and "FTS5" in ddl.upper()
        }
        shadow_suffixes = ("_data", "_idx", "_content", "_docsize", "_config")
        indexes = src_conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"
        ).fetchall()
        # Copy regular tables first, then FTS5 virtual tables (skipping FTS5 shadow tables)
        ordered = [t for t in tables if t[0] not in fts_bases] + [
            t for t in tables if t[0] in fts_bases
        ]
        for tname, ddl in ordered:
            if any(
                tname.startswith(base) and tname.endswith(shadow_suffixes)
                for base in fts_bases
                if tname != base
            ):
                continue
            if "CREATE VIRTUAL TABLE " in ddl.upper():
                safe_ddl = ddl.replace(
                    "CREATE VIRTUAL TABLE ", "CREATE VIRTUAL TABLE IF NOT EXISTS ", 1
                )
                dst_conn.execute(safe_ddl)
                rows = src_conn.execute(f'SELECT rowid, * FROM "{tname}"').fetchall()
                if rows:
                    col_info = [
                        c[1] for c in src_conn.execute(f'PRAGMA table_info("{tname}")').fetchall()
                    ]
                    cols_sql = ", ".join(["rowid"] + [f'"{c}"' for c in col_info])
                    ph = ",".join("?" for _ in range(len(col_info) + 1))
                    dst_conn.executemany(
                        f'INSERT OR IGNORE INTO "{tname}" ({cols_sql}) VALUES ({ph})', rows
                    )
                copied.append(f"{tname}[fts5]({len(rows)})")
                continue
            safe_ddl = ddl.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)
            dst_conn.execute(safe_ddl)
            rows = src_conn.execute(f'SELECT * FROM "{tname}"').fetchall()
            if rows:
                placeholders = ",".join("?" for _ in rows[0])
                dst_conn.executemany(
                    f'INSERT OR IGNORE INTO "{tname}" VALUES ({placeholders})', rows
                )
            copied.append(f"{tname}({len(rows)})")
        for _, idx_ddl in indexes:
            safe_idx = idx_ddl.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1).replace(
                "CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1
            )
            dst_conn.execute(safe_idx)
    finally:
        src_conn.close()
    return copied, src_uv


_COMPONENT_MIGRATION_MAP: dict[str, str] = {
    "orders.db": "orders",
    "chanakya_ledger.db": "alerts_ledger",
    "learning_memory.db": "learning_memory",
}


def execute_consolidation(*, rebuild: bool = False) -> dict[str, object]:
    import os
    from scripts.backup_dbs import run_backup

    backup_dir = run_backup(retain=14)
    results: dict[str, object] = {
        "backup_dir": str(backup_dir),
        "rebuild": rebuild,
        "consolidated": {},
    }
    cons: dict[str, object] = {}

    for key, spec in CONSOLIDATED_STORES.items():
        dst_path = app_data_path(spec.filename)
        work_path = dst_path.with_suffix(".db.rebuild_tmp") if rebuild else dst_path
        if rebuild:
            for suffix in ("", "-wal", "-shm"):
                stale = Path(f"{work_path}{suffix}")
                if stale.exists():
                    stale.unlink()
        dst_conn = open_sqlite_connection(work_path, timeout_sec=15.0, row_factory=None)
        try:
            dst_conn.execute("PRAGMA journal_mode=WAL")
            dst_conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            dst_conn.execute("PRAGMA foreign_keys=ON")
            dst_conn.execute(
                """
                CREATE TABLE IF NOT EXISTS _schema_migrations (
                    component TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            table_summary: dict[str, list[str]] = {}
            for rel in spec.source_dbs:
                src_path = app_data_path(rel)
                if not src_path.exists() or src_path.stat().st_size == 0:
                    continue
                copied_list, src_uv = _copy_sqlite_tables(src_path, dst_conn)
                table_summary[rel] = copied_list
                comp = _COMPONENT_MIGRATION_MAP.get(rel)
                if comp and src_uv > 0:
                    dst_conn.execute(
                        """
                        INSERT INTO _schema_migrations (component, version, updated_at)
                        VALUES (?, ?, datetime('now'))
                        ON CONFLICT(component) DO UPDATE SET
                            version = MAX(version, excluded.version),
                            updated_at = datetime('now')
                        """,
                        (comp, src_uv),
                    )
            dst_conn.commit()
            dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            chk = dst_conn.execute("PRAGMA quick_check").fetchone()
            if not chk or chk[0] != "ok":
                raise RuntimeError(f"Consolidation quick_check failed for {spec.filename}: {chk}")
        finally:
            dst_conn.close()
        if rebuild:
            for suffix in ("-wal", "-shm"):
                side = Path(f"{dst_path}{suffix}")
                if side.exists():
                    side.unlink()
            os.replace(work_path, dst_path)
            for suffix in ("-wal", "-shm"):
                side = Path(f"{work_path}{suffix}")
                if side.exists():
                    side.unlink()
        cons[key] = {
            "target": str(dst_path),
            "bytes": dst_path.stat().st_size,
            "tables": table_summary,
        }

    results["consolidated"] = cons
    return results


def verify_consolidation_parity() -> dict[str, object]:
    """Read-only parity check comparing every legacy DB table row count vs consolidated target."""
    shadow_suffixes = ("_data", "_idx", "_content", "_docsize", "_config")
    report: dict[str, object] = {"ok": True, "stores": {}}
    stores_out: dict[str, object] = {}

    for key, spec in CONSOLIDATED_STORES.items():
        dst_path = app_data_path(spec.filename)
        if not dst_path.exists():
            report["ok"] = False
            stores_out[key] = {"ok": False, "reason": f"Missing {dst_path}"}
            continue
        dst_conn = open_sqlite_connection(
            dst_path, timeout_sec=10.0, read_only=True, row_factory=None
        )
        try:
            chk = dst_conn.execute("PRAGMA quick_check").fetchone()
            quick_ok = bool(chk and chk[0] == "ok")
            dst_tables = {
                r[0]
                for r in dst_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            mismatches: list[dict[str, object]] = []
            checked = 0
            for rel in spec.source_dbs:
                src_path = app_data_path(rel)
                if not src_path.exists() or src_path.stat().st_size == 0:
                    continue
                src_conn = open_sqlite_connection(
                    src_path, timeout_sec=10.0, read_only=True, row_factory=None
                )
                try:
                    raw_tbls = src_conn.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"
                    ).fetchall()
                    fts_bases = {
                        t
                        for t, ddl in raw_tbls
                        if "VIRTUAL TABLE" in ddl.upper() and "FTS5" in ddl.upper()
                    }
                    for tname, _ in raw_tbls:
                        if any(
                            tname.startswith(b) and tname.endswith(shadow_suffixes)
                            for b in fts_bases
                            if tname != b
                        ):
                            continue
                        checked += 1
                        src_cnt = int(
                            src_conn.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()[0]
                        )
                        if tname not in dst_tables:
                            mismatches.append(
                                {"source_db": rel, "table": tname, "src": src_cnt, "dst": None}
                            )
                            continue
                        dst_cnt = int(
                            dst_conn.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()[0]
                        )
                        if dst_cnt < src_cnt:
                            mismatches.append(
                                {"source_db": rel, "table": tname, "src": src_cnt, "dst": dst_cnt}
                            )
                finally:
                    src_conn.close()
            store_ok = quick_ok and len(mismatches) == 0
            if not store_ok:
                report["ok"] = False
            stores_out[key] = {
                "ok": store_ok,
                "target": str(dst_path),
                "quick_check": "ok" if quick_ok else str(chk),
                "tables_checked": checked,
                "mismatches": mismatches,
            }
        finally:
            dst_conn.close()
    report["stores"] = stores_out
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Consolidate ChanakyaTrade SQLite DBs safely")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Backup and build oms.db, alerts.db, platform.db (non-destructive)",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Backup and atomically rebuild oms.db, alerts.db, platform.db from live sources (exact snapshot)",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Read-only row-count parity check between legacy DBs and consolidated targets",
    )
    args = parser.parse_args()
    if args.verify:
        out = verify_consolidation_parity()
        print(json.dumps(out, indent=2))
        if not out["ok"]:
            sys.exit(1)
    elif args.execute or args.rebuild:
        out = execute_consolidation(rebuild=bool(args.rebuild))
        print(json.dumps(out, indent=2))
    else:
        print(json.dumps(inspect_topology_footprint(), indent=2))


if __name__ == "__main__":
    main()
