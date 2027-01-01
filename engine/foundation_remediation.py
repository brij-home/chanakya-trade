"""engine/foundation_remediation.py — Safe non-destructive archive/quarantine helper.

Separated from read-only ``engine/foundation_integrity.py`` audit logic so both modules stay
concise, focused, and strictly under 800 lines.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_dir
from engine.db_pool import open_sqlite_connection


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def apply_foundation_remediation(
    data_root: Optional[Path] = None,
    *,
    offline_confirmed: bool = False,
    create_backup: bool = True,
) -> dict[str, Any]:
    """Archive/quarantine corrupt rows without deleting history (requires offline_confirmed=True)."""
    if not offline_confirmed:
        raise RuntimeError(
            "Refusing to mutate databases without offline_confirmed=True "
            "(stop uvicorn/worker_runner after market close first)."
        )
    root = Path(data_root) if data_root else app_data_dir()
    backup_dir: Optional[str] = None
    if create_backup and root.resolve() == app_data_dir().resolve():
        from scripts.backup_dbs import run_backup

        backup_dir = str(run_backup(retain=14))

    now_iso = datetime.now(IST).isoformat()
    summary: dict[str, Any] = {
        "data_root": str(root),
        "backup_dir": backup_dir,
        "archived_trade_episodes": 0,
        "archived_pattern_outcomes": 0,
        "quarantined_iv_rows": 0,
        "nulled_iv_extreme_rows": 0,
        "removed_orphan_sidecars": [],
    }

    alerts_p = root / "alerts.db"
    if alerts_p.exists():
        conn = open_sqlite_connection(alerts_p, timeout_sec=15.0, row_factory=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if _table_exists(conn, "trade_episodes"):
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS trade_episodes_archive AS "
                    "SELECT *, '' AS archive_reason, '' AS archived_at FROM trade_episodes WHERE 0"
                )
                bad_ep_where = "provenance = 'CORRUPTED_TRAILED_SL' OR ABS(r_multiple) > 10.0"
                cur_ins = conn.execute(
                    f"INSERT OR IGNORE INTO trade_episodes_archive "
                    f"SELECT *, 'CORRUPTED_TRAILED_SL_OR_EXTREME_R', ? "
                    f"FROM trade_episodes WHERE {bad_ep_where}",
                    (now_iso,),
                )
                if cur_ins.rowcount and cur_ins.rowcount > 0:
                    summary["archived_trade_episodes"] = int(cur_ins.rowcount)
                    conn.execute(f"DELETE FROM trade_episodes WHERE {bad_ep_where}")
            if _table_exists(conn, "pattern_outcomes") and "provenance" in _table_columns(
                conn, "pattern_outcomes"
            ):
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS pattern_outcomes_archive AS "
                    "SELECT *, '' AS archive_reason, '' AS archived_at FROM pattern_outcomes WHERE 0"
                )
                po_where = "provenance IS NULL OR provenance = 'LEGACY_UNVERIFIED'"
                cur_po = conn.execute(
                    f"INSERT OR IGNORE INTO pattern_outcomes_archive "
                    f"SELECT *, 'LEGACY_UNVERIFIED', ? FROM pattern_outcomes WHERE {po_where}",
                    (now_iso,),
                )
                if cur_po.rowcount and cur_po.rowcount > 0:
                    summary["archived_pattern_outcomes"] = int(cur_po.rowcount)
                    conn.execute(f"DELETE FROM pattern_outcomes WHERE {po_where}")
            conn.commit()
            chk = (conn.execute("PRAGMA quick_check").fetchone() or ["ERROR"])[0]
            if chk != "ok":
                raise RuntimeError(f"alerts.db quick_check failed after remediation: {chk}")
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    iv_p = root / "iv_history.db"
    if iv_p.exists():
        conn = open_sqlite_connection(iv_p, timeout_sec=15.0, row_factory=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if _table_exists(conn, "iv_daily_surface"):
                cols = _table_columns(conn, "iv_daily_surface")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS iv_daily_surface_quarantine AS "
                    "SELECT *, '' AS quarantine_reason, '' AS quarantined_at "
                    "FROM iv_daily_surface WHERE 0"
                )
                rules = [
                    (
                        "OUT_OF_RANGE_IV",
                        "atm_iv_30d <= 0 OR atm_iv_30d > 200"
                        + (
                            " OR (atm_iv_7d IS NOT NULL AND (atm_iv_7d <= 0 OR atm_iv_7d > 200))"
                            if "atm_iv_7d" in cols
                            else ""
                        ),
                    ),
                    (
                        "INVALID_DTE",
                        "(near_dte IS NOT NULL AND near_dte < 0) "
                        "OR (next_dte IS NOT NULL AND next_dte < 0) "
                        "OR (near_dte IS NOT NULL AND next_dte IS NOT NULL AND next_dte < near_dte)",
                    ),
                ]
                if "source_provenance" in cols:
                    rules.append(
                        (
                            "NULL_SOURCE_PROVENANCE",
                            "source_provenance IS NULL OR length(trim(source_provenance)) = 0",
                        )
                    )
                for reason, where_sql in rules:
                    cur_q = conn.execute(
                        f"INSERT OR IGNORE INTO iv_daily_surface_quarantine "
                        f"SELECT *, ?, ? FROM iv_daily_surface WHERE {where_sql}",
                        (reason, now_iso),
                    )
                    if cur_q.rowcount and cur_q.rowcount > 0:
                        summary["quarantined_iv_rows"] += int(cur_q.rowcount)
                        conn.execute(f"DELETE FROM iv_daily_surface WHERE {where_sql}")
                # Non-destructively archive original extreme skew/slope rows, then NULL only bad columns
                from engine.iv_surface_core import MAX_ABS_SKEW_25D, MAX_ABS_TERM_SLOPE

                ext_preds = []
                ext_params: list[object] = [now_iso]
                if "skew_25d" in cols:
                    ext_preds.append("(skew_25d IS NOT NULL AND ABS(skew_25d) > ?)")
                    ext_params.append(MAX_ABS_SKEW_25D)
                if "term_structure_slope" in cols:
                    ext_preds.append(
                        "(term_structure_slope IS NOT NULL AND ABS(term_structure_slope) > ?)"
                    )
                    ext_params.append(MAX_ABS_TERM_SLOPE)
                if ext_preds:
                    ext_where = " OR ".join(ext_preds)
                    cur_ext = conn.execute(
                        f"INSERT OR IGNORE INTO iv_daily_surface_quarantine "
                        f"SELECT *, 'EXTREME_SKEW_OR_SLOPE_NULLED', ? "
                        f"FROM iv_daily_surface WHERE {ext_where}",
                        tuple(ext_params),
                    )
                    nulled_cnt = 0
                    if "skew_25d" in cols:
                        c_sk = conn.execute(
                            "UPDATE iv_daily_surface SET skew_25d = NULL "
                            "WHERE skew_25d IS NOT NULL AND ABS(skew_25d) > ?",
                            (MAX_ABS_SKEW_25D,),
                        )
                        nulled_cnt = max(nulled_cnt, int(c_sk.rowcount or 0))
                    if "term_structure_slope" in cols:
                        c_sl = conn.execute(
                            "UPDATE iv_daily_surface SET term_structure_slope = NULL "
                            "WHERE term_structure_slope IS NOT NULL AND ABS(term_structure_slope) > ?",
                            (MAX_ABS_TERM_SLOPE,),
                        )
                        nulled_cnt = max(nulled_cnt, int(c_sl.rowcount or 0))
                    summary["nulled_iv_extreme_rows"] = int(
                        max(nulled_cnt, int(cur_ext.rowcount or 0))
                    )
            conn.commit()
            chk = (conn.execute("PRAGMA quick_check").fetchone() or ["ERROR"])[0]
            if chk != "ok":
                raise RuntimeError(f"iv_history.db quick_check failed after remediation: {chk}")
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    orphans = [
        p
        for p in sorted(root.glob("*.db-*"))
        if (p.name.endswith("-shm") or p.name.endswith("-wal"))
        and not (root / p.name[:-4]).exists()
    ]
    if orphans:
        qdir = root / f"quarantine_orphan_sidecars_{datetime.now(IST).strftime('%Y%m%d_%H%M%S')}"
        qdir.mkdir(parents=True, exist_ok=True)
        for p in orphans:
            dst = qdir / p.name
            shutil.move(str(p), str(dst))
            summary["removed_orphan_sidecars"].append(p.name)

    return summary
