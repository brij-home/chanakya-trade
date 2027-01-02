"""Hermetic tests for EOD provenance, UDiFF reconciliation, quarantine, and durable sync latches."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from engine.data_sync_scheduler import DataSyncScheduler
from engine.eod_quality import (
    audit_eod_quality,
    classify_symbol_asset_class,
    ensure_eod_quality_schema,
    get_last_successful_sync_dates,
    get_recent_sync_runs,
    quarantine_commodity_unit_outlier_bars,
    quarantine_corrupt_renamed_collision,
    reconcile_eod_with_udiff_cm,
    record_sync_run,
)
from engine.eod_store import init_eod_store, save_ohlcv_batch


def _create_bare_eod_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE ohlcv_daily (
                symbol TEXT NOT NULL,
                date TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                volume INTEGER,
                turnover REAL,
                PRIMARY KEY (symbol, date)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE symbol_meta (
                symbol TEXT PRIMARY KEY,
                first_date TEXT,
                last_date TEXT,
                bar_count INTEGER,
                last_close REAL,
                updated_at TEXT
            )
            """
        )
        conn.execute("CREATE TABLE company_fundamentals (symbol TEXT PRIMARY KEY, updated_at TEXT)")
        conn.execute("CREATE TABLE company_forensics (symbol TEXT PRIMARY KEY, updated_at TEXT)")
        conn.commit()
    finally:
        conn.close()


def test_ensure_eod_quality_schema_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "eod_bare.db"
    _create_bare_eod_db(db_path)

    conn = sqlite3.connect(str(db_path))
    try:
        first = ensure_eod_quality_schema(conn, db_key=str(db_path))
        second = ensure_eod_quality_schema(conn, db_key=str(db_path))
        assert first["columns_added"] > 0
        assert second["already_initialized"] == 1

        ohlcv_cols = {r[1] for r in conn.execute("PRAGMA table_info(ohlcv_daily)").fetchall()}
        assert {
            "source",
            "exchange",
            "asset_class",
            "delivery_qty",
            "delivery_pct",
            "is_adjusted",
            "ingested_at",
        }.issubset(ohlcv_cols)
        meta_cols = {r[1] for r in conn.execute("PRAGMA table_info(symbol_meta)").fetchall()}
        assert {"exchange", "asset_class", "status"}.issubset(meta_cols)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "eod_data_quality_quarantine" in tables
    finally:
        conn.close()


def test_reconcile_eod_with_udiff_cm_prefers_eq_and_quarantines_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "eod.db"
    lake_root = tmp_path / "lake"
    pq_dir = lake_root / "udiff_cm" / "exchange=NSE" / "instrument=EQ" / "year=2026" / "month=12"
    pq_dir.mkdir(parents=True, exist_ok=True)
    _create_bare_eod_db(db_path)

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT INTO ohlcv_daily (symbol, date, open, high, low, close, volume, turnover) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("RELIANCE", "2026-12-28", 1200.0, 1210.0, 1195.0, 1205.0, 1000, 1205000.0),
                ("INFY", "2026-12-29", 1500.0, 1510.0, 1490.0, 1500.0, 1000, 1500000.0),
            ],
        )
        conn.executemany(
            "INSERT INTO symbol_meta (symbol, first_date, last_date, bar_count, last_close, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("RELIANCE", "2026-12-28", "2026-12-28", 1, 1205.0, "2026-12-28T16:00:00+05:30"),
                ("INFY", "2026-12-29", "2026-12-29", 1, 1500.0, "2026-12-29T16:00:00+05:30"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    rows = [
        {
            "ts": "2026-12-29",
            "symbol": "RELIANCE",
            "series": "BE",
            "open": 1000.0,
            "high": 1010.0,
            "low": 990.0,
            "close": 999.0,
            "volume": 50,
            "turnover": 49950.0,
            "delivery_qty": 10.0,
            "delivery_pct": 20.0,
        },
        {
            "ts": "2026-12-29",
            "symbol": "RELIANCE",
            "series": "EQ",
            "open": 1208.0,
            "high": 1225.0,
            "low": 1202.0,
            "close": 1220.0,
            "volume": 500000,
            "turnover": 610000000.0,
            "delivery_qty": 250000.0,
            "delivery_pct": 50.0,
        },
        {
            "ts": "2026-12-29",
            "symbol": "INFY",
            "series": "EQ",
            "open": 1600.0,
            "high": 1620.0,
            "low": 1595.0,
            "close": 1610.0,
            "volume": 300000,
            "turnover": 483000000.0,
            "delivery_qty": float("nan"),
            "delivery_pct": float("nan"),
        },
        {
            "ts": "2026-12-29",
            "symbol": "UNTRACKED",
            "series": "EQ",
            "open": 50.0,
            "high": 52.0,
            "low": 49.0,
            "close": 51.0,
            "volume": 1000,
            "turnover": 51000.0,
            "delivery_qty": 500.0,
            "delivery_pct": 50.0,
        },
    ]
    pq.write_table(pa.Table.from_pylist(rows), pq_dir / "part-test.parquet")

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.setenv("CHANAKYA_USE_CONSOLIDATED_DBS", "0")
    res = reconcile_eod_with_udiff_cm(
        trade_dates=["2026-12-29"],
        mismatch_pct_threshold=0.5,
        only_existing_symbols=True,
        db_path=db_path,
        lake_root=lake_root,
    )
    assert res["status"] == "OK"
    assert res["rows_upserted"] == 2
    assert res["mismatches_quarantined"] == 1
    assert res["delivery_enriched"] == 1

    conn = sqlite3.connect(str(db_path))
    try:
        rel = conn.execute(
            "SELECT close, source, is_adjusted, delivery_qty, delivery_pct, exchange, asset_class "
            "FROM ohlcv_daily WHERE symbol='RELIANCE' AND date='2026-12-29'"
        ).fetchone()
        assert rel == (1220.0, "NSE_UDIFF_CM", 0, 250000.0, 50.0, "NSE", "EQUITY")
        untracked = conn.execute(
            "SELECT COUNT(*) FROM ohlcv_daily WHERE symbol='UNTRACKED'"
        ).fetchone()[0]
        assert untracked == 0
        qrow = conn.execute(
            "SELECT symbol, reason, severity, old_close, new_close FROM eod_data_quality_quarantine"
        ).fetchone()
        assert qrow == ("INFY", "UDIFF_CLOSE_MISMATCH", "P1", 1500.0, 1610.0)
        meta = conn.execute(
            "SELECT last_date, bar_count, last_close FROM symbol_meta WHERE symbol='RELIANCE'"
        ).fetchone()
        assert meta == ("2026-12-29", 2, 1220.0)
    finally:
        conn.close()


def test_quarantine_corrupt_renamed_collision_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "eod.db"
    _create_bare_eod_db(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT INTO ohlcv_daily (symbol, date, open, high, low, close, volume, turnover) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("LTIM", "2026-12-09", 4550.0, 4580.0, 4540.0, 4570.0, 400000, 1.0),
                ("LTIM", "2026-12-10", 42.0, 42.5, 41.5, 41.94, 18043, 1.0),
                ("LTM", "2026-12-10", 4500.0, 4520.0, 4470.0, 4480.0, 559635, 1.0),
                ("FOO", "2026-12-10", 100.0, 102.0, 99.0, 100.0, 1000, 1.0),
                ("BAR", "2026-12-10", 102.0, 104.0, 101.0, 102.0, 1000, 1.0),
            ],
        )
        conn.execute(
            "INSERT INTO symbol_meta (symbol, first_date, last_date, bar_count, last_close, updated_at) "
            "VALUES ('LTIM', '2026-12-09', '2026-12-10', 2, 41.94, '2026-12-10T16:00:00+05:30')"
        )
        conn.commit()
    finally:
        conn.close()

    removed = quarantine_corrupt_renamed_collision(
        "LTIM", "2026-12-10", replacement_symbol="LTM", db_path=db_path
    )
    assert removed["status"] == "QUARANTINED_AND_REMOVED"

    skipped = quarantine_corrupt_renamed_collision(
        "FOO", "2026-12-10", replacement_symbol="BAR", db_path=db_path
    )
    assert skipped["status"] == "SKIPPED"
    assert skipped["reason"] == "prices_consistent_no_collision"

    conn = sqlite3.connect(str(db_path))
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM ohlcv_daily WHERE symbol='LTIM' AND date='2026-12-10'"
            ).fetchone()[0]
            == 0
        )
        assert conn.execute(
            "SELECT status, last_date, last_close FROM symbol_meta WHERE symbol='LTIM'"
        ).fetchone() == (
            "RENAMED_ALIAS",
            "2026-12-09",
            4570.0,
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM ohlcv_daily WHERE symbol='FOO' AND date='2026-12-10'"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()


def test_quarantine_commodity_unit_outlier_bars(tmp_path: Path) -> None:
    db_path = tmp_path / "eod.db"
    _create_bare_eod_db(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT INTO ohlcv_daily (symbol, date, open, high, low, close, volume, turnover) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                # Isolated MCX/USD unit collision -> MUST be removed
                ("CRUDEOIL", "2026-10-01", 8323.0, 8323.0, 8323.0, 8323.0, 10, 1.0),
                ("CRUDEOIL", "2026-10-02", 93.0, 93.5, 88.0, 91.11, 355302, 1.0),
                ("CRUDEOIL", "2026-10-05", 8411.0, 8411.0, 8411.0, 8411.0, 10, 1.0),
                # Continuously USD mini ticker -> MUST NOT be removed
                ("CRUDEOILM", "2026-10-01", 92.8, 93.6, 88.8, 92.87, 337000, 1.0),
                ("CRUDEOILM", "2026-10-02", 93.4, 93.5, 88.0, 91.11, 355302, 1.0),
                ("CRUDEOILM", "2026-10-05", 91.7, 91.8, 88.7, 89.43, 274982, 1.0),
                # Persistent regime shift (not isolated) -> MUST NOT be removed
                ("GOLD", "2026-10-01", 100.0, 100.0, 100.0, 100.0, 10, 1.0),
                ("GOLD", "2026-10-02", 50.0, 50.0, 50.0, 50.0, 10, 1.0),
                ("GOLD", "2026-10-05", 50.0, 50.0, 50.0, 50.0, 10, 1.0),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    res = quarantine_commodity_unit_outlier_bars(since_date="2026-01-01", db_path=db_path)
    assert res["removed_count"] == 1
    assert res["removed"][0]["symbol"] == "CRUDEOIL"
    assert res["removed"][0]["trade_date"] == "2026-10-02"


def test_data_sync_runs_persistence_and_latch_hydration_excludes_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_db = tmp_path / "platform.db"
    monkeypatch.setattr("engine.sync_runs_ledger._platform_db_path", lambda: sync_db)

    record_sync_run(
        job_name="sync_daily_eod", session_date="2026-12-29", status="SUCCESS", rows_ok=498
    )
    record_sync_run(
        job_name="sync_daily_udiff_bhavcopy",
        session_date="2026-12-29",
        status="PARTIAL",
        rows_ok=3,
        rows_failed=1,
    )
    record_sync_run(
        job_name="sync_daily_udiff_bhavcopy", session_date="2026-12-28", status="SUCCESS", rows_ok=4
    )

    last_dates = get_last_successful_sync_dates(db_path=sync_db)
    assert last_dates["sync_daily_eod"] == "2026-12-29"
    # PARTIAL must NEVER suppress retries on restart!
    assert last_dates["sync_daily_udiff_bhavcopy"] == "2026-12-28"
    assert len(get_recent_sync_runs(limit=10, db_path=sync_db)) == 3

    sched = DataSyncScheduler()
    sched._hydrate_persisted_latches()
    assert sched._last_eod_sync_date == "2026-12-29"
    assert sched._last_udiff_sync_date == "2026-12-28"


def test_audit_eod_quality_classifies_jumps() -> None:
    assert classify_symbol_asset_class("CRUDEOIL") == ("COMMODITY", "MCX")
    assert classify_symbol_asset_class("NIFTY26DEC24000CE") == ("DERIVATIVE", "NFO")
    assert classify_symbol_asset_class("SENSEX26DEC82000PE") == ("DERIVATIVE", "BFO")
    assert classify_symbol_asset_class("BTCUSDT") == ("CRYPTO", "CRYPTO")
    assert classify_symbol_asset_class("INDIAVIX") == ("INDEX", "NSE")
    assert classify_symbol_asset_class("RELIANCE") == ("EQUITY", "NSE")


def test_audit_eod_quality_buckets_and_provenance(tmp_path: Path) -> None:
    db_path = tmp_path / "eod.db"
    _create_bare_eod_db(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        ensure_eod_quality_schema(conn, db_key=str(db_path))
        conn.executemany(
            "INSERT INTO ohlcv_daily (symbol, date, open, high, low, close, volume, turnover) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("CRUDEOIL", "2026-10-01", 8000, 8000, 8000, 8000, 10, 1.0),
                ("CRUDEOIL", "2026-10-02", 90, 90, 90, 90, 10, 1.0),
                ("NIFTY26DEC24000CE", "2026-12-01", 100, 100, 100, 100, 10, 1.0),
                ("NIFTY26DEC24000CE", "2026-12-02", 250, 250, 250, 250, 10, 1.0),
                ("BTCUSDT", "2026-12-01", 50000, 50000, 50000, 50000, 10, 1.0),
                ("BTCUSDT", "2026-12-02", 90000, 90000, 90000, 90000, 10, 1.0),
                ("BOSCHLTD", "2026-11-17", 49085, 49085, 49085, 49085, 10, 1.0),
                ("BOSCHLTD", "2026-11-18", 2458, 2458, 2458, 2458, 100, 1.0),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    rep = audit_eod_quality(since_date="2026-01-01", expected_date="2026-12-29", db_path=db_path)
    assert rep["has_provenance_columns"] is True
    assert rep["envelope_violations"] == 0
    assert rep["jump_buckets"] == {
        "COMMODITY_UNIT_COLLISION": 1,
        "DERIVATIVE_SWING": 1,
        "CRYPTO_VOLATILITY": 1,
        "EQUITY_SPLIT_OR_ANOMALY": 1,
        "EQUITY_GAP_DRIFT": 0,
    }


def test_save_ohlcv_batch_stamps_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "eod_batch.db"
    monkeypatch.setenv("CHANAKYA_EOD_DB_PATH", str(db_path))
    init_eod_store()

    df = pd.DataFrame(
        {
            "open": [100.0],
            "high": [105.0],
            "low": [99.0],
            "close": [104.0],
            "volume": [10000],
        },
        index=pd.to_datetime(["2026-12-29"]),
    )
    saved = save_ohlcv_batch({"RELIANCE": df}, source="FYERS_PRIME", is_adjusted=0)
    assert saved == 1

    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT source, is_adjusted, exchange, asset_class, ingested_at "
            "FROM ohlcv_daily WHERE symbol='RELIANCE' AND date='2026-12-29'"
        ).fetchone()
        assert row is not None
        assert row[0] == "FYERS_PRIME"
        assert row[1] == 0
        assert row[2] == "NSE"
        assert row[3] == "EQUITY"
        assert row[4] is not None
    finally:
        conn.close()


def test_scheduler_resolve_universe_symbols_uses_live_get_universe() -> None:
    sched = DataSyncScheduler()
    syms = sched._resolve_universe_symbols("NIFTY500")
    assert isinstance(syms, list)
    assert len(syms) >= 400
    assert "RELIANCE" in syms
