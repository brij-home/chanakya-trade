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


def _copy_sqlite_tables(src_path: Path, dst_conn: sqlite3.Connection) -> list[str]:
    copied: list[str] = []
    src_conn = open_sqlite_connection(src_path, timeout_sec=10.0, read_only=True, row_factory=None)
    try:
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
    return copied


def execute_consolidation() -> dict[str, object]:
    from scripts.backup_dbs import run_backup

    backup_dir = run_backup(retain=14)
    results: dict[str, object] = {"backup_dir": str(backup_dir), "consolidated": {}}
    cons: dict[str, object] = {}

    for key, spec in CONSOLIDATED_STORES.items():
        dst_path = app_data_path(spec.filename)
        dst_conn = open_sqlite_connection(dst_path, timeout_sec=15.0, row_factory=None)
        try:
            dst_conn.execute("PRAGMA journal_mode=WAL")
            dst_conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            dst_conn.execute("PRAGMA foreign_keys=ON")
            table_summary: dict[str, list[str]] = {}
            for rel in spec.source_dbs:
                src_path = app_data_path(rel)
                if not src_path.exists() or src_path.stat().st_size == 0:
                    continue
                table_summary[rel] = _copy_sqlite_tables(src_path, dst_conn)
            dst_conn.commit()
            chk = dst_conn.execute("PRAGMA quick_check").fetchone()
            if not chk or chk[0] != "ok":
                raise RuntimeError(f"Consolidation quick_check failed for {spec.filename}: {chk}")
            cons[key] = {
                "target": str(dst_path),
                "bytes": dst_path.stat().st_size,
                "tables": table_summary,
            }
        finally:
            dst_conn.close()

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
    elif args.execute:
        out = execute_consolidation()
        print(json.dumps(out, indent=2))
    else:
        print(json.dumps(inspect_topology_footprint(), indent=2))


if __name__ == "__main__":
    main()
