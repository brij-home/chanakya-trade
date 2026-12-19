"""
tests/test_consolidated_db_readiness.py
───────────────────────────────────────
Regression guards for consolidated 4-DB SQLite WAL topology readiness:
  1. `commands_queue` resolves `alerts.db` when `CHANAKYA_USE_CONSOLIDATED_DBS=1`.
  2. `sqlite_store` tracks component version in `_schema_migrations(component='alerts_ledger')`
     without colliding with `learning_memory` on `PRAGMA user_version`.
  3. `cusum_store` routes canonical production JSON target to `alerts.db` while keeping
     custom test paths isolated.
  4. `scripts/consolidate_dbs.py` atomic `--rebuild` seeds `_schema_migrations` and passes
     exact parity verification (`--verify`).
  5. `maintenance`, `preflight`, and `data_sync_scheduler` source resolves via
     `resolve_store_path` (no hardcoded legacy-only blind spots).
"""

from __future__ import annotations

from contextlib import closing
import sqlite3
from pathlib import Path

from engine.cusum_store import _sqlite_path_for
from engine.sqlite_store import SQLiteAlertStore
from engine.storage import commands_queue
from scripts.consolidate_dbs import execute_consolidation, verify_consolidation_parity


def _seed_consolidated_targets(data_root: Path) -> None:
    for name in ("oms.db", "alerts.db", "platform.db"):
        p = data_root / name
        with closing(sqlite3.connect(str(p))) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS _schema_migrations (
                    component TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.commit()


def test_commands_queue_and_sqlite_store_share_alerts_db(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.setenv("CHANAKYA_USE_CONSOLIDATED_DBS", "1")
    _seed_consolidated_targets(tmp_path)

    pool = commands_queue._get_pool()
    assert Path(pool.db_path).resolve() == (tmp_path / "alerts.db").resolve()

    store = SQLiteAlertStore()
    assert store.db_path.resolve() == (tmp_path / "alerts.db").resolve()
    with closing(sqlite3.connect(str(tmp_path / "alerts.db"))) as conn:
        comp_rows = conn.execute(
            "SELECT component, version FROM _schema_migrations WHERE component = 'alerts_ledger'"
        ).fetchall()
        uv = conn.execute("PRAGMA user_version").fetchone()[0]
    assert comp_rows == [("alerts_ledger", 1)]
    assert uv == 0  # component migration must not hijack shared DB user_version


def test_cusum_store_routes_prod_to_alerts_db_and_isolates_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.setenv("CHANAKYA_USE_CONSOLIDATED_DBS", "1")
    _seed_consolidated_targets(tmp_path)

    prod_json = tmp_path / "calibration" / "cusum_watchdog.json"
    assert _sqlite_path_for(prod_json).resolve() == (tmp_path / "alerts.db").resolve()

    other_json = tmp_path / "isolated" / "cusum_watchdog.json"
    assert (
        _sqlite_path_for(other_json).resolve()
        == (tmp_path / "isolated" / "cusum_watchdog.db").resolve()
    )


def test_consolidate_rebuild_seeds_migrations_and_verifies_parity(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.setenv("CHANAKYA_USE_CONSOLIDATED_DBS", "1")

    with closing(sqlite3.connect(str(tmp_path / "orders.db"))) as conn:
        conn.execute("CREATE TABLE orders_ledger (order_id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO orders_ledger VALUES ('o1', 'FILLED_PAPER')")
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
    with closing(sqlite3.connect(str(tmp_path / "chanakya_ledger.db"))) as conn:
        conn.execute("CREATE TABLE alerts (alert_id TEXT PRIMARY KEY, payload_json TEXT)")
        conn.execute("INSERT INTO alerts VALUES ('a1', '{}')")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    with closing(sqlite3.connect(str(tmp_path / "learning_memory.db"))) as conn:
        conn.execute("CREATE TABLE learning_kv (namespace TEXT, item_key TEXT, payload_json TEXT)")
        conn.execute("INSERT INTO learning_kv VALUES ('ns', 'k1', '{}')")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()

    # Pre-seed stale row inside oms.db to verify --rebuild replaces with exact live state.
    with closing(sqlite3.connect(str(tmp_path / "oms.db"))) as conn:
        conn.execute("CREATE TABLE orders_ledger (order_id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO orders_ledger VALUES ('o1', 'CONFIRMED')")
        conn.commit()

    res = execute_consolidation(rebuild=True)
    assert Path(str(res["backup_dir"])).exists()

    verify = verify_consolidation_parity()
    assert verify["ok"] is True

    with closing(sqlite3.connect(str(tmp_path / "oms.db"))) as conn:
        st = conn.execute("SELECT status FROM orders_ledger WHERE order_id = 'o1'").fetchone()[0]
        migs = conn.execute("SELECT component, version FROM _schema_migrations").fetchall()
    assert st == "FILLED_PAPER"
    assert ("orders", 3) in migs

    with closing(sqlite3.connect(str(tmp_path / "alerts.db"))) as conn:
        migs_a = dict(conn.execute("SELECT component, version FROM _schema_migrations").fetchall())
    assert migs_a["alerts_ledger"] == 1
    assert migs_a["learning_memory"] == 1


def test_ops_modules_resolve_consolidated_paths():
    for rel in (
        "engine/eod_report_generator.py",
        "engine/preflight.py",
        "engine/data_sync_scheduler.py",
        "engine/maintenance.py",
        "engine/storage/commands_queue.py",
    ):
        src = Path(rel).read_text(encoding="utf-8")
        assert "resolve_store_path" in src, f"{rel} must resolve consolidated DB paths"
