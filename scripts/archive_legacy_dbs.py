"""Non-destructive archival utility for superseded legacy SQLite DBs in ~/.trading_platform/.

Defaults to --dry-run. With --apply, moves ONLY verified superseded files (never deletes!)
into ~/.trading_platform/archive_legacy_dbs_<YYYYMMDD>/ with a SHA-256 MANIFEST.json.

Never touches active consolidated stores (oms.db, alerts.db, platform.db) or standalone
market-data stores (eod_bars.db, market_data.db, instrument_master.db, iv_history.db),
and refuses to move any database with a non-empty WAL sidecar.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from config.constants import IST
from config.paths import app_data_path
from engine.db_pool import open_sqlite_connection

# Mapping: superseded legacy filename -> active consolidated SSOT target
LEGACY_DB_MAP: dict[str, str] = {
    "orders.db": "oms.db",
    "audit.db": "oms.db",
    "risk_limits.db": "oms.db",
    "chanakya_ledger.db": "alerts.db",
    "learning_memory.db": "alerts.db",
    "incubation_pipeline.db": "alerts.db",
    "persona_track_records.db": "alerts.db",
    "stage1_rollout.db": "alerts.db",
    "users.db": "platform.db",
    "analysis_search.db": "platform.db",
    "backtest_results.db": "platform.db",
    "analysis_cache.db": "platform.db",
}

PROTECTED_DBS: frozenset[str] = frozenset(
    {
        "oms.db",
        "alerts.db",
        "platform.db",
        "eod_bars.db",
        "market_data.db",
        "instrument_master.db",
        "iv_history.db",
    }
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _db_row_summary(path: Path) -> int:
    conn = open_sqlite_connection(path, timeout_sec=10.0, read_only=True, row_factory=None)
    try:
        tables = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        ]
        total = 0
        for tbl in tables:
            try:
                total += int(conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
            except sqlite3.Error:
                continue
        return total
    finally:
        conn.close()


def inspect_candidates(root: Path) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for name, target_name in sorted(LEGACY_DB_MAP.items()):
        if name in PROTECTED_DBS:
            continue
        p = root / name
        if not p.exists():
            continue
        target_p = root / target_name
        wal_p = Path(f"{p}-wal")
        shm_p = Path(f"{p}-shm")
        wal_bytes = wal_p.stat().st_size if wal_p.exists() else 0
        safe_reason = "OK"
        eligible = True
        if not target_p.exists():
            eligible = False
            safe_reason = f"MISSING_TARGET:{target_name}"
        elif wal_bytes > 0:
            eligible = False
            safe_reason = f"ACTIVE_WAL:{wal_bytes}_bytes"
        candidates.append(
            {
                "file": name,
                "path": str(p),
                "target_ssot": target_name,
                "size_mb": round(p.stat().st_size / (1024 * 1024), 3),
                "wal_bytes": wal_bytes,
                "has_shm": shm_p.exists(),
                "total_rows": _db_row_summary(p),
                "eligible": eligible,
                "reason": safe_reason,
            }
        )
    return candidates


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Move eligible superseded DB files to a timestamped archive folder with MANIFEST.json.",
    )
    args = parser.parse_args()

    root = Path(app_data_path())
    candidates = inspect_candidates(root)
    if not candidates:
        print("No legacy DB files found to archive.")
        return 0

    total_mb = sum(c["size_mb"] for c in candidates)
    print(f"Found {len(candidates)} legacy DB files ({total_mb:.2f} MB) under {root}:")
    for c in candidates:
        flag = "ELIGIBLE" if c["eligible"] else f"SKIP({c['reason']})"
        print(
            f"  - {c['file']:26s} -> {c['target_ssot']:12s} | {c['size_mb']:6.2f} MB | "
            f"rows={c['total_rows']:6d} | {flag}"
        )

    if not args.apply:
        print("\nDry-run complete. Re-run with --apply to archive eligible files (zero deletions).")
        return 0

    stamp = datetime.now(IST).strftime("%Y%m%d")
    archive_dir = root / f"archive_legacy_dbs_{stamp}"
    archive_dir.mkdir(parents=True, exist_ok=True)
    moved: list[dict[str, Any]] = []
    for c in candidates:
        if not c["eligible"]:
            continue
        src = Path(c["path"])
        dst = archive_dir / src.name
        checksum = _sha256(src)
        shutil.move(str(src), str(dst))
        # Also move zero-byte -wal and corresponding -shm index sidecar so root stays spotless
        wal_sidecar = Path(f"{src}-wal")
        wal_empty_or_absent = (not wal_sidecar.exists()) or wal_sidecar.stat().st_size == 0
        if wal_sidecar.exists() and wal_empty_or_absent:
            shutil.move(str(wal_sidecar), str(archive_dir / wal_sidecar.name))
        shm_sidecar = Path(f"{src}-shm")
        if shm_sidecar.exists() and wal_empty_or_absent:
            shutil.move(str(shm_sidecar), str(archive_dir / shm_sidecar.name))
        moved.append({**c, "archived_to": str(dst), "sha256": checksum})

    manifest_path = archive_dir / "MANIFEST.json"
    manifest_path.write_text(
        json.dumps(
            {
                "archived_at_ist": datetime.now(IST).isoformat(),
                "source_root": str(root),
                "archive_dir": str(archive_dir),
                "moved_count": len(moved),
                "moved_files": moved,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nArchived {len(moved)} legacy DB files to {archive_dir}")
    print(f"Manifest written: {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
