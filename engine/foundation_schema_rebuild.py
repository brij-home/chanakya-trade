"""engine/foundation_schema_rebuild.py — Offline SQLite CHECK-constraint upgrade utility.

Upgrades existing legacy tables (created before write-boundary CHECK constraints existed)
by copying verified rows into a new constrained table inside a single `BEGIN IMMEDIATE`
transaction, verifying exact row-count parity + `PRAGMA quick_check`, and swapping names.

Strictly fails closed:
  - Refuses execution unless `offline_confirmed=True`.
  - Runs `scripts/backup_dbs.run_backup` before mutating the live data root.
  - Preserves all existing indexes on rebuilt tables.
  - Rolls back cleanly if ANY existing row violates a CHECK constraint (run
    `foundation_integrity_cli.py --apply-remediation --offline-confirmed` first).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Any, Optional

from config.paths import app_data_dir
from engine.db_pool import open_sqlite_connection

logger = logging.getLogger("engine.foundation_schema_rebuild")

# Extra table-level CHECK constraints appended during offline rebuild (keyed by (db, table)).
TABLE_CHECK_CLAUSES: dict[tuple[str, str], tuple[str, ...]] = {
    (
        "iv_history.db",
        "iv_daily_surface",
    ): (
        "CHECK (atm_iv_30d > 0.0 AND atm_iv_30d <= 200.0)",
        "CHECK (atm_iv_7d IS NULL OR (atm_iv_7d > 0.0 AND atm_iv_7d <= 200.0))",
        "CHECK (near_dte IS NULL OR near_dte >= 0)",
        "CHECK (next_dte IS NULL OR next_dte >= 0)",
        "CHECK (next_dte IS NULL OR near_dte IS NULL OR next_dte >= near_dte)",
        "CHECK (source_provenance IS NOT NULL AND length(trim(source_provenance)) > 0)",
    ),
    (
        "alerts.db",
        "trade_episodes",
    ): (
        "CHECK (length(trim(symbol)) > 0)",
        "CHECK (entry_price > 0.0 AND exit_price > 0.0 AND stop_loss > 0.0)",
        "CHECK (ABS(r_multiple) <= 10.0)",
        "CHECK (mfe_r >= 0.0 AND mae_r >= 0.0 AND holding_duration_mins >= 0.0)",
        "CHECK (win_loss IN ('WIN', 'LOSS', 'BREAKEVEN'))",
        "CHECK (length(trim(provenance)) > 0)",
    ),
    (
        "alerts.db",
        "pattern_outcomes",
    ): ("CHECK (provenance IS NOT NULL AND length(trim(provenance)) > 0)",),
    (
        "alerts.db",
        "alerts",
    ): ("CHECK (alert_id IS NOT NULL AND length(trim(alert_id)) > 0)",),
    (
        "oms.db",
        "orders_ledger",
    ): ("CHECK (order_id IS NOT NULL AND length(trim(order_id)) > 0)",),
    (
        "oms.db",
        "execution_tco_logs",
    ): (
        "CHECK (side IN ('BUY', 'SELL'))",
        "CHECK (quantity > 0 AND arrival_price > 0.0 AND fill_price > 0.0)",
    ),
}


def _append_checks_to_create_sql(
    ddl: str, table: str, new_table: str, checks: tuple[str, ...]
) -> str:
    """Rewrite `CREATE TABLE <table> (... )` to `CREATE TABLE <new_table> (..., <checks>)`."""
    replaced = re.sub(
        rf"(?i)(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)(?:`?\"?{re.escape(table)}\"?`?)",
        rf'\1"{new_table}"',
        ddl.strip(),
        count=1,
    )
    last_paren = replaced.rfind(")")
    if last_paren <= 0:
        raise ValueError(f"Unparseable CREATE TABLE DDL for {table}: {ddl}")
    tail = replaced[last_paren:]
    head = replaced[:last_paren].rstrip().rstrip(",")
    checks_sql = ",\n    ".join(checks)
    return f"{head},\n    {checks_sql}\n{tail}"


def _rebuild_single_table(
    conn: sqlite3.Connection, db_name: str, table: str, checks: tuple[str, ...]
) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not row or not row[0]:
        return "SKIPPED_MISSING"
    orig_ddl = str(row[0])
    if "CHECK" in orig_ddl.upper():
        return "SKIPPED_ALREADY_CONSTRAINED"

    col_rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    col_names = [str(r[1]) for r in col_rows]
    # Apply only CHECK clauses whose referenced columns actually exist on this table schema
    applicable_checks = tuple(
        c
        for c in checks
        if all(
            tok
            not in (
                "atm_iv_30d",
                "atm_iv_7d",
                "near_dte",
                "next_dte",
                "source_provenance",
                "entry_price",
                "exit_price",
                "stop_loss",
                "r_multiple",
                "mfe_r",
                "mae_r",
                "holding_duration_mins",
                "win_loss",
                "provenance",
                "alert_id",
                "order_id",
                "side",
                "quantity",
                "arrival_price",
                "fill_price",
                "symbol",
            )
            or tok in col_names
            for tok in re.findall(r"[a-z_][a-z0-9_]*", c.lower())
        )
    )
    if not applicable_checks:
        return "SKIPPED_NO_MATCHING_COLS"

    idx_ddls = [
        str(r[0])
        for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
            (table,),
        ).fetchall()
    ]
    tmp_table = f"{table}__chk_rebuild"
    cols_sql = ", ".join(f'"{c}"' for c in col_names)
    new_ddl = _append_checks_to_create_sql(orig_ddl, table, tmp_table, applicable_checks)

    conn.execute(f'DROP TABLE IF EXISTS "{tmp_table}"')
    conn.execute(new_ddl)
    orig_cnt = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    conn.execute(f'INSERT INTO "{tmp_table}" ({cols_sql}) SELECT {cols_sql} FROM "{table}"')
    new_cnt = int(conn.execute(f'SELECT COUNT(*) FROM "{tmp_table}"').fetchone()[0])
    if orig_cnt != new_cnt:
        raise RuntimeError(
            f"Row count mismatch rebuilding {db_name}.{table}: orig={orig_cnt} new={new_cnt}"
        )
    conn.execute(f'DROP TABLE "{table}"')
    conn.execute(f'ALTER TABLE "{tmp_table}" RENAME TO "{table}"')
    for idx_sql in idx_ddls:
        safe_idx = idx_sql.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1).replace(
            "CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1
        )
        conn.execute(safe_idx)
    return f"REBUILT({new_cnt})"


def rebuild_tables_with_check_constraints(
    data_root: Optional[Path] = None,
    *,
    offline_confirmed: bool = False,
    create_backup: bool = True,
) -> dict[str, Any]:
    """Rebuild existing legacy tables offline to enforce SQLite CHECK constraints."""
    if not offline_confirmed:
        raise RuntimeError(
            "Refusing to rebuild live tables without offline_confirmed=True "
            "(stop uvicorn/worker_runner after market close first)."
        )
    root = Path(data_root) if data_root else app_data_dir()
    backup_dir: Optional[str] = None
    if create_backup and root.resolve() == app_data_dir().resolve():
        from scripts.backup_dbs import run_backup

        backup_dir = str(run_backup(retain=14))

    by_db: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for (db_name, table), checks in TABLE_CHECK_CLAUSES.items():
        by_db.setdefault(db_name, []).append((table, checks))

    results: dict[str, str] = {}
    for db_name, items in by_db.items():
        db_path = root / db_name
        if not db_path.exists():
            continue
        conn = open_sqlite_connection(db_path, timeout_sec=15.0, row_factory=None)
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            for table, checks in items:
                results[f"{db_name}.{table}"] = _rebuild_single_table(conn, db_name, table, checks)
            fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_issues:
                raise RuntimeError(
                    f"foreign_key_check failed during rebuild of {db_name}: {fk_issues[:5]}"
                )
            conn.commit()
            chk = (conn.execute("PRAGMA quick_check").fetchone() or ["ERROR"])[0]
            if chk != "ok":
                raise RuntimeError(f"quick_check failed after rebuild of {db_name}: {chk}")
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.close()

    return {"data_root": str(root), "backup_dir": backup_dir, "tables": results}
