"""Tests for standardized atomic JSON, SQLite migrations/vacuum, payload compression, and Parquet queries."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from engine.db_pool import (
    apply_sqlite_migrations,
    configure_sqlite_connection,
    vacuum_sqlite_db,
)
from engine.sqlite_store import SQLiteAlertStore
from engine.storage.atomic_json import (
    append_jsonl_record,
    atomic_read_json,
    atomic_write_json,
)
from engine.storage.parquet_query import (
    query_tick_partitions,
    resolve_generation_files,
)
from engine.tick_warehouse import TickWarehouse


def test_atomic_json_roundtrip_and_no_non_atomic_fallback(tmp_path: Path, monkeypatch):
    target = tmp_path / "state.json"
    atomic_write_json(target, {"v": 1, "sym": "NIFTY"})
    assert atomic_read_json(target) == {"v": 1, "sym": "NIFTY"}
    assert not list(tmp_path.glob("*.tmp.*"))

    # Corrupt file falls back cleanly to default
    bad = tmp_path / "corrupt.json"
    bad.write_text("{broken", encoding="utf-8")
    assert atomic_read_json(bad, default={"ok": False}) == {"ok": False}

    # Persistent PermissionError on os.replace MUST raise rather than truncating target non-atomically
    def _blocked_replace(*_args, **_kwargs):
        raise PermissionError("simulated AV lock")

    monkeypatch.setattr(os, "replace", _blocked_replace)
    with pytest.raises(PermissionError):
        atomic_write_json(target, {"v": 2}, retries=2, retry_delay_s=0.001)

    # Original committed contents must remain intact after failed atomic swap
    assert atomic_read_json(target) == {"v": 1, "sym": "NIFTY"}
    assert not list(tmp_path.glob("*.tmp.*"))


def test_append_jsonl_record_rotates_on_max_bytes(tmp_path: Path):
    log_file = tmp_path / "events.jsonl"
    for i in range(15):
        append_jsonl_record(log_file, {"seq": i, "pad": "X" * 80}, max_bytes=300, max_backups=2)

    assert log_file.exists()
    assert (tmp_path / "events.1.jsonl").exists()


def test_sqlite_migrations_foreign_keys_and_incremental_vacuum_reclaim(tmp_path: Path):
    db = tmp_path / "test_mig.db"
    conn = sqlite3.connect(str(db))
    configure_sqlite_connection(conn, foreign_keys=True)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2  # INCREMENTAL

    v1 = apply_sqlite_migrations(
        conn,
        {
            1: [
                "CREATE TABLE parents (id INTEGER PRIMARY KEY);",
                "CREATE TABLE children (id INTEGER PRIMARY KEY, p_id INTEGER REFERENCES parents(id));",
            ],
            2: lambda c: c.execute("ALTER TABLE parents ADD COLUMN label TEXT DEFAULT '';"),
        },
    )
    assert v1 == 2
    # Idempotent re-run keeps user_version=2
    assert apply_sqlite_migrations(conn, {1: ["INVALID SQL SHOULD NOT RUN"], 2: []}) == 2

    # Foreign key constraint actively enforced
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO children (id, p_id) VALUES (1, 999);")

    # Failed migration rolls back without bumping user_version
    def _bad_mig(c: sqlite3.Connection) -> None:
        c.execute("INSERT INTO parents (id, label) VALUES (42, 'tmp');")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        apply_sqlite_migrations(conn, {3: _bad_mig})
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM parents WHERE id = 42").fetchone()[0] == 0
    conn.close()

    # Legacy DB with >25% dead pages automatically enables INCREMENTAL and reclaims space
    legacy_db = tmp_path / "legacy_bloat.db"
    c2 = sqlite3.connect(str(legacy_db))
    c2.execute("CREATE TABLE bloat (id INTEGER PRIMARY KEY, txt TEXT);")
    c2.executemany("INSERT INTO bloat (txt) VALUES (?);", [("A" * 4096,) for _ in range(500)])
    c2.commit()
    c2.execute("DELETE FROM bloat WHERE id <= 450;")
    c2.commit()
    stats = vacuum_sqlite_db(c2, full=False)
    assert stats["action"] == "enable_incremental_and_vacuum"
    assert stats["size_after_mb"] < stats["size_before_mb"]
    c2.close()


def test_sqlite_alert_store_lossless_payload_compression(tmp_path: Path):
    db_path = tmp_path / "ledger.db"
    store = SQLiteAlertStore(db_path=db_path)

    large_metrics = {"sanctity_matrix": {f"k{i}": "V" * 120 for i in range(40)}}
    alert_dict = {
        "alert_id": "aa-index-call-setup-nifty-ce-25600-0915-20261204",
        "symbol": "NIFTY",
        "exchange": "NFO",
        "segment": "OPTIONS",
        "alert_type": "INDEX_CALL_SETUP",
        "stage": "IGNITED",
        "direction": "BULLISH",
        "ltp": 120.5,
        "trigger_level": 115.0,
        "target_level": 180.0,
        "stop_loss": 85.0,
        "confidence": 82.0,
        "metrics": large_metrics,
    }
    store.save_alert_with_outbox(
        alert_dict,
        [{"channel": "TELEGRAM", "event_version": 1, "payload": alert_dict}],
    )

    loaded = store.get_alert(alert_dict["alert_id"])
    assert loaded == alert_dict

    pending = store.get_pending_outbox_entries(channel="TELEGRAM")
    assert len(pending) == 1
    assert pending[0]["payload"] == alert_dict

    # Verify compression actually kicked in inside SQLite
    with sqlite3.connect(str(db_path)) as c:
        row = c.execute("SELECT user_version FROM pragma_user_version;").fetchone()
        assert row[0] >= 1
        a_row = c.execute(
            "SELECT payload_json, LENGTH(payload_z) FROM alerts WHERE alert_id = ?",
            (alert_dict["alert_id"],),
        ).fetchone()
        assert a_row[0] == "{}"
        assert a_row[1] > 0 and a_row[1] < 1000

    # Status update preserves lossless metrics round-trip
    assert store.update_alert_status(alert_dict["alert_id"], "TARGET_HIT", ltp=181.0)
    updated = store.get_alert(alert_dict["alert_id"])
    assert updated is not None
    assert updated["ltp"] == 181.0
    assert updated["metrics"] == large_metrics

    # Legacy plain rows are losslessly compacted via compact_bloated_payloads()
    legacy_id = "aa-index-call-setup-nifty-legacy-20261204"
    with sqlite3.connect(str(db_path)) as c:
        c.execute(
            """
            INSERT INTO alerts (
                alert_id, symbol, exchange, segment, alert_type, stage, direction,
                session_date, ltp, trigger_level, target_level, stop_loss, confidence,
                status, created_at, updated_at, payload_json, payload_z
            ) VALUES (?, 'NIFTY', 'NFO', 'OPTIONS', 'INDEX_CALL_SETUP', 'IGNITED', 'BULLISH',
                '20261204', 100, 100, 150, 80, 80, 'ACTIVE', 't', 't', ?, NULL)
            """,
            (legacy_id, json.dumps({**alert_dict, "alert_id": legacy_id})),
        )
        c.commit()
    assert store.compact_bloated_payloads(min_bytes=512) == 1
    assert store.get_alert(legacy_id)["metrics"] == large_metrics


def test_tick_warehouse_prunes_manifests_closed_locks_and_scans_columnar(tmp_path: Path):
    wh = TickWarehouse(base_dir=tmp_path, auto_flush_threshold=100)
    sym = "NSE_COMP-EQ"
    today = wh._get_current_date_partition()
    parts_dir = wh._symbol_parts_dir(sym, today)

    for i in range(4):
        wh.record_tick(symbol=sym, ltp=100.0 + i, timestamp_ms=1000 + i)
        wh.flush()

    assert wh.compact_increments(sym, today) == 4
    # Once all absorbed parts were unlinked, bloated .manifest.json is removed automatically
    assert not list(parts_dir.glob("merged-*.manifest.json"))

    # Simulate closed past partition with bloated manifest, stale tmp, and leftover compact.lock
    past_parts = wh._symbol_parts_dir(sym, "20250102")
    past_parts.mkdir(parents=True, exist_ok=True)
    stale_tmp = past_parts / "stale.parquet.tmp"
    stale_tmp.write_bytes(b"123")
    old_ts = time.time() - 7200
    os.utime(stale_tmp, (old_ts, old_ts))
    (past_parts / "merged-00000000000000000001.manifest.json").write_text(
        json.dumps({"merged_gen": 1, "absorbed": ["part-00000000000000000001-p1.parquet"]}),
        encoding="utf-8",
    )
    (past_parts / "compact.lock").write_bytes(b"")

    reaped = wh.cleanup_sidecar_bloat(stale_tmp_age_sec=60.0)
    assert reaped["tmp_files"] == 1
    assert reaped["manifests"] == 1
    assert reaped["closed_locks"] == 1
    assert (parts_dir / "compact.lock").exists()  # active today lock preserved

    # Add an extra uncompacted part and scan via columnar parquet_query without double-counting
    wh.record_tick(symbol=sym, ltp=110.0, timestamp_ms=2000)
    wh.flush()
    assert len(resolve_generation_files(parts_dir)) == 2  # merged + new part

    df = query_tick_partitions(
        sym,
        dates=[today],
        start_time_ms=1002,
        end_time_ms=2000,
        columns=["timestamp", "ltp"],
        base_dir=tmp_path,
    )
    assert list(df.columns) == ["timestamp", "ltp"]
    assert list(df["timestamp"]) == [1002, 1003, 2000]


def test_tick_warehouse_closed_partition_rollup_lossless_reads(tmp_path: Path):
    """Closed historical option strikes roll into category ZSTD bundles and query transparently."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from engine.tick_warehouse import TICK_SCHEMA, TickRecord

    wh = TickWarehouse(base_dir=tmp_path, auto_flush_threshold=100)
    past_date = "20261125"
    sym1 = "NSE:NIFTY26DEC25000CE"
    sym2 = "NSE:NIFTY26DEC25100PE"
    for sym, ts_base, px in ((sym1, 1000, 120.0), (sym2, 2000, 95.0)):
        pdir = wh._symbol_parts_dir(sym, past_date)
        pdir.mkdir(parents=True, exist_ok=True)
        tbl = pa.Table.from_pylist(
            [
                TickRecord(timestamp=ts_base, symbol=sym, ltp=px).to_dict(),
                TickRecord(timestamp=ts_base + 50, symbol=sym, ltp=px + 2.0).to_dict(),
            ],
            schema=TICK_SCHEMA,
        )
        pq.write_table(tbl, pdir / "merged-00000000000000000001.parquet")

    res = wh.rollup_closed_partitions(min_age_days=1)
    assert res["dates_rolled"] == 1
    assert res["symbols_rolled"] == 2
    assert res["bundles_written"] == 1
    bundle = tmp_path / f"date={past_date}" / "bundles" / "NIFTY_TICKS.parquet"
    assert bundle.exists()
    assert not (tmp_path / f"date={past_date}" / "parts").exists()

    df1 = wh.query_ticks(sym1, date_str=past_date)
    assert list(df1["ltp"]) == [120.0, 122.0]
    assert set(df1["symbol"]) == {sym1}

    df2 = wh.query_ticks_range(
        "NSE_NIFTY26DEC25100PE", dates=[past_date], columns=["timestamp", "ltp"]
    )
    assert list(df2["timestamp"]) == [2000, 2050]
    assert list(df2["ltp"]) == [95.0, 97.0]


def test_learning_sqlite_store_and_instrument_master_point_lookup(tmp_path: Path, monkeypatch):
    """Verify LearningSQLiteStore legacy JSON migration/compression & O(1) master lookup."""
    from engine.storage.learning_store import LearningSQLiteStore
    from market import instrument_master as im

    legacy_out = tmp_path / "pattern_outcomes.json"
    legacy_out.write_text(
        json.dumps(
            [
                {
                    "alert_id": "aa-orb-nifty-20261204",
                    "symbol": "NIFTY",
                    "archetype": "ORB_BREAKOUT",
                    "outcome": "WIN_T1",
                    "realized_rr": 2.4,
                    "provenance": "VERIFIED",
                    "recorded_at": "2026-12-04 15:00:00 IST",
                    "factors_present": ["rvol_surge", "ce_unwind", "extra_" + ("X" * 600)],
                }
            ]
        ),
        encoding="utf-8",
    )
    lstore = LearningSQLiteStore(db_path=tmp_path / "learning_memory.db")
    loaded = lstore.load_outcomes(legacy_json_path=legacy_out)
    assert loaded is not None and len(loaded) == 1
    assert loaded[0]["alert_id"] == "aa-orb-nifty-20261204"
    # Second load reads directly from SQLite even if legacy JSON is deleted
    legacy_out.unlink()
    assert len(lstore.load_outcomes() or []) == 1
    lstore.save_kv_dict("snr_factor_weights", {"weights": {"ce_unwind": 22}})
    assert lstore.load_kv_dict("snr_factor_weights") == {"weights": {"ce_unwind": 22}}
    lstore.close()

    # Point lookup against master_contracts SQLite index
    monkeypatch.setattr(im, "_db_path", lambda: tmp_path / "instrument_master.db")
    im.close_db()
    im.upsert_master_contracts(
        "NSE_FO",
        {
            "NSE:NIFTY26DEC25000CE": {
                "symTicker": "NSE:NIFTY26DEC25000CE",
                "underSym": "NIFTY",
                "optType": "CE",
                "strikePrice": 25000.0,
                "expiryDate": 1798367400,
                "minLotSize": 65,
                "tickSize": 0.05,
                "fyToken": "1011260001",
            }
        },
    )
    rec = im.get_master_contract_by_symbol(
        "NSE_FO", ["NFO:NIFTY26DEC25000CE", "NSE:NIFTY26DEC25000CE"]
    )
    assert rec is not None
    assert rec["minLotSize"] == 65
    assert rec["_from_sqlite_index"] is True
    im.close_db()
