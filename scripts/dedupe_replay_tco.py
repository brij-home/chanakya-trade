"""Idempotent backup-first deduplicator for offline REPLAY rows in execution_tco_logs.

Never touches live/PAPER/SHADOW/EXECUTE rows. Defaults to --dry-run.
Usage:
    python -m scripts.dedupe_replay_tco
    python -m scripts.dedupe_replay_tco --apply
"""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime
from typing import Optional

from config.constants import IST
from config.paths import app_data_path
from engine.db_pool import open_sqlite_connection


def dedupe_replay_tco_logs(*, apply: bool = False) -> dict:
    oms_path = app_data_path("oms.db")
    if not oms_path.exists():
        return {"status": "MISSING_OMS_DB", "path": str(oms_path)}

    conn = open_sqlite_connection(oms_path, timeout_sec=10.0)
    try:
        dup_groups = conn.execute(
            """
            SELECT order_id, UPPER(symbol), UPPER(side), COUNT(*) AS c
            FROM execution_tco_logs
            WHERE UPPER(COALESCE(mode, 'SHADOW')) = 'REPLAY'
            GROUP BY order_id, UPPER(symbol), UPPER(side)
            HAVING c > 1
            """
        ).fetchall()
        extra_rows = sum(int(r[3]) - 1 for r in dup_groups)
        non_replay_dups = conn.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT 1 FROM execution_tco_logs
                WHERE UPPER(COALESCE(mode, 'SHADOW')) != 'REPLAY'
                GROUP BY order_id, UPPER(symbol), UPPER(side)
                HAVING COUNT(*) > 1
            )
            """
        ).fetchone()[0]
        if non_replay_dups:
            return {
                "status": "ABORTED_NON_REPLAY_DUPLICATES",
                "non_replay_dup_groups": int(non_replay_dups),
            }

        report = {
            "status": "DRY_RUN" if not apply else "APPLIED",
            "oms_path": str(oms_path),
            "replay_dup_groups": len(dup_groups),
            "extra_replay_rows": extra_rows,
            "deleted_rows": 0,
            "backup_path": None,
        }
        if not apply or extra_rows == 0:
            return report

        ts = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
        backup_dir = app_data_path("backups")
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"oms_pre_replay_dedupe_{ts}.db"
        shutil.copy2(oms_path, backup_path)
        report["backup_path"] = str(backup_path)

        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            DELETE FROM execution_tco_logs
            WHERE UPPER(COALESCE(mode, 'SHADOW')) = 'REPLAY'
              AND rowid NOT IN (
                  SELECT MIN(rowid)
                  FROM execution_tco_logs
                  WHERE UPPER(COALESCE(mode, 'SHADOW')) = 'REPLAY'
                  GROUP BY order_id, UPPER(symbol), UPPER(side)
              )
            """
        )
        conn.commit()
        report["deleted_rows"] = int(cur.rowcount or 0)
        return report
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Deduplicate offline REPLAY rows in oms.db")
    parser.add_argument("--apply", action="store_true", default=False)
    args = parser.parse_args(argv)
    print(json.dumps(dedupe_replay_tco_logs(apply=bool(args.apply)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
