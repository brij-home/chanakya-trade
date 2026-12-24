"""
scripts/backup_dbs.py
─────────────────────
Online SQLite backup, SHA-256 manifest verification, retention, and restore drill
for ChanakyaTrade (covers both current DBs and target 4-DB topology).

Usage:
  python scripts/backup_dbs.py backup [--retain 14]
  python scripts/backup_dbs.py verify <backup_dir>
  python scripts/backup_dbs.py restore <backup_dir> --target-dir <dir> [--force]
  python scripts/backup_dbs.py drill [backup_dir]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.paths import app_data_dir  # noqa: E402
from engine.db_pool import open_sqlite_connection  # noqa: E402

MANAGED_DBS = (
    # Target 4-DB consolidated names
    "oms.db",
    "alerts.db",
    "platform.db",
    # Current active DB names
    "orders.db",
    "risk_limits.db",
    "audit.db",
    "chanakya_ledger.db",
    "learning_memory.db",
    "persona_track_records.db",
    "incubation_pipeline.db",
    "stage1_rollout.db",
    "users.db",
    "analysis_cache.db",
    "analysis_search.db",
    "backtest_results.db",
    "iv_history.db",
    "instrument_master.db",
    "eod_bars.db",
    "market_data.db",
    "telemetry.db",
    "risk_state.db",
    "calibration/cusum_watchdog.db",
    "memory/trade_episodes.db",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _prune_backups(backups_root: Path, *, retain: int, max_total_mb: int) -> int:
    """Enforce snapshot-count AND total byte-budget retention (always keeps newest snapshot)."""
    snaps = sorted([p for p in backups_root.glob("snap-*") if p.is_dir()], reverse=True)
    removed = 0
    keep_min = max(1, int(retain))
    for old_snap in snaps[keep_min:]:
        shutil.rmtree(old_snap, ignore_errors=True)
        removed += 1

    remaining = snaps[:keep_min]
    if max_total_mb > 0 and len(remaining) > 1:
        budget_bytes = int(max_total_mb) * 1024 * 1024
        used_bytes = 0
        for idx, snap in enumerate(remaining):
            sz = sum(f.stat().st_size for f in snap.rglob("*") if f.is_file())
            if idx == 0 or (used_bytes + sz) <= budget_bytes:
                used_bytes += sz
            else:
                shutil.rmtree(snap, ignore_errors=True)
                removed += 1
    return removed


def run_backup(*, retain: int = 7, max_total_mb: int = 500) -> Path:
    data_root = app_data_dir()
    backups_root = data_root / "backups"
    backups_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest_dir = backups_root / f"snap-{stamp}"
    dest_dir.mkdir(parents=True, exist_ok=False)

    manifest: dict[str, object] = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_root": str(data_root),
        "databases": {},
    }
    db_entries: dict[str, dict[str, object]] = {}

    for name in MANAGED_DBS:
        src = data_root / name
        if not src.exists() or src.stat().st_size == 0:
            continue
        dst = dest_dir / name
        src_conn = open_sqlite_connection(src, timeout_sec=10.0, read_only=True, row_factory=None)
        dst_conn = open_sqlite_connection(dst, timeout_sec=10.0, row_factory=None)
        try:
            src_conn.backup(dst_conn)
            chk = dst_conn.execute("PRAGMA quick_check").fetchone()
            ok = bool(chk and chk[0] == "ok")
        finally:
            dst_conn.close()
            src_conn.close()
        if not ok:
            raise RuntimeError(f"Backup integrity check failed for {name}")
        db_entries[name] = {
            "bytes": dst.stat().st_size,
            "sha256": _sha256_file(dst),
            "quick_check": "ok",
        }

    manifest["databases"] = db_entries
    (dest_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Retention pruning (count + byte budget; always keeps newest verified snapshot)
    pruned = _prune_backups(backups_root, retain=retain, max_total_mb=max_total_mb)
    if pruned:
        print(f"Pruned {pruned} old backup snapshot(s) (retain={retain}, max_mb={max_total_mb})")

    print(f"Backed up {len(db_entries)} databases -> {dest_dir}")
    return dest_dir


def verify_backup(backup_dir: Path) -> bool:
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Missing manifest.json in {backup_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest.get("databases") or {}
    for name, meta in entries.items():
        fp = backup_dir / name
        if not fp.exists():
            raise FileNotFoundError(f"Missing backup file {fp}")
        actual = _sha256_file(fp)
        if actual != meta["sha256"]:
            raise ValueError(f"SHA-256 mismatch for {name}: {actual} != {meta['sha256']}")
        conn = open_sqlite_connection(fp, timeout_sec=10.0, read_only=True, row_factory=None)
        try:
            res = conn.execute("PRAGMA quick_check").fetchone()
            if not res or res[0] != "ok":
                raise RuntimeError(f"quick_check failed for {name}: {res}")
        finally:
            conn.close()
    print(f"Verified {len(entries)} databases in {backup_dir}: OK")
    return True


def restore_backup(backup_dir: Path, target_dir: Path, *, force: bool = False) -> None:
    verify_backup(backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    for name in (manifest.get("databases") or {}).keys():
        src = backup_dir / name
        dst = target_dir / name
        if dst.exists() and not force:
            raise FileExistsError(f"{dst} exists; pass --force to overwrite")
        shutil.copy2(src, dst)
        for wal_ext in ("-wal", "-shm"):
            stale = target_dir / f"{name}{wal_ext}"
            if stale.exists():
                stale.unlink()
    print(f"Restored backup from {backup_dir} -> {target_dir}")


def drill_restore(backup_dir: Path | None = None) -> dict[str, object]:
    """Restore a backup snapshot (latest if omitted) into an ephemeral temp dir and verify integrity."""
    data_root = app_data_dir()
    if backup_dir is None:
        snaps = sorted(
            [p for p in (data_root / "backups").glob("snap-*") if p.is_dir()], reverse=True
        )
        if not snaps:
            raise FileNotFoundError(
                f"No snap-* backup directories found under {data_root / 'backups'}"
            )
        backup_dir = snaps[0]

    with tempfile.TemporaryDirectory(prefix="chanakya-dr-drill-") as td:
        target = Path(td)
        restore_backup(backup_dir, target, force=True)
        manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
        checked: dict[str, dict[str, object]] = {}
        for name in (manifest.get("databases") or {}).keys():
            fp = target / name
            conn = open_sqlite_connection(fp, timeout_sec=10.0, read_only=True, row_factory=None)
            try:
                chk = conn.execute("PRAGMA quick_check").fetchone()
                tables = conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchone()
            finally:
                conn.close()
            if not chk or chk[0] != "ok":
                raise RuntimeError(f"DR drill quick_check failed for {name}: {chk}")
            checked[name] = {
                "quick_check": "ok",
                "tables": int(tables[0]) if tables else 0,
                "bytes": fp.stat().st_size,
            }
        report = {
            "ok": True,
            "backup_dir": str(backup_dir),
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "databases_verified": len(checked),
            "databases": checked,
        }
        print(json.dumps(report, indent=2))
        return report


def main() -> None:
    parser = argparse.ArgumentParser(description="ChanakyaTrade online SQLite backup & DR tool")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_bak = sub.add_parser("backup")
    p_bak.add_argument("--retain", type=int, default=7)
    p_bak.add_argument("--max-total-mb", type=int, default=500)
    p_ver = sub.add_parser("verify")
    p_ver.add_argument("backup_dir", type=Path)
    p_res = sub.add_parser("restore")
    p_res.add_argument("backup_dir", type=Path)
    p_res.add_argument("--target-dir", type=Path, required=True)
    p_res.add_argument("--force", action="store_true")
    p_drl = sub.add_parser("drill")
    p_drl.add_argument("backup_dir", type=Path, nargs="?", default=None)
    args = parser.parse_args()
    if args.cmd == "backup":
        run_backup(retain=args.retain, max_total_mb=args.max_total_mb)
    elif args.cmd == "verify":
        verify_backup(args.backup_dir)
    elif args.cmd == "restore":
        restore_backup(args.backup_dir, args.target_dir, force=args.force)
    elif args.cmd == "drill":
        drill_restore(args.backup_dir)


if __name__ == "__main__":
    main()
