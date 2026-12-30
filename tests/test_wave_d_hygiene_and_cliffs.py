"""Tests for Wave D: adjusted series, superseded segment reaping, live VIX episode capture, weekly hygiene."""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from config.constants import IST
from engine.data_sync_scheduler import DataSyncScheduler
from engine.episodic_memory import EpisodicTradeMemoryStore, TradeEpisode
from engine.foundation_integrity import run_foundation_integrity_audit
from engine.historical_warehouse import HistoricalWarehouse
from market.corporate_actions import compute_adjusted_close_series


def test_compute_adjusted_close_series_back_adjusts_without_mutating() -> None:
    df = pd.DataFrame(
        {
            "open": [49000.0, 2450.0],
            "high": [49500.0, 2500.0],
            "low": [48800.0, 2400.0],
            "close": [49000.0, 2460.0],
            "volume": [1000.0, 20000.0],
        },
        index=pd.to_datetime(["2026-12-22", "2026-12-23"]),
    )
    adj = compute_adjusted_close_series(df, "BOSCHLTD")
    assert df.loc["2026-12-22", "close"] == 49000.0  # original untouched
    assert adj.loc["2026-12-22", "close"] == pytest.approx(2450.0)
    assert adj.loc["2026-12-22", "volume"] == pytest.approx(20000.0)
    assert adj.loc["2026-12-23", "close"] == pytest.approx(2460.0)
    assert adj.loc["2026-12-23", "corp_action_factor"] == pytest.approx(1.0)


def test_historical_warehouse_compact_all_reaps_superseded_segments(tmp_path: Path) -> None:
    wh = HistoricalWarehouse(base_dir=tmp_path)
    sym_dir = tmp_path / "5m" / "NIFTY"
    sym_dir.mkdir(parents=True, exist_ok=True)
    old_merged = sym_dir / "merged-00000000000000000010.parquet"
    new_merged = sym_dir / "merged-00000000000000000020.parquet"
    old_part = sym_dir / "part-00000000000000000015-p1.parquet"
    recent_old_part = sym_dir / "part-00000000000000000016-p1.parquet"
    for p in (old_merged, new_merged, old_part, recent_old_part):
        p.write_bytes(b"placeholder")
    old_ts = time.time() - 7200
    for p in (old_merged, old_part):
        os.utime(p, (old_ts, old_ts))

    reaped = wh.compact_all(stale_tmp_age_sec=3600.0)
    assert reaped >= 2
    assert not old_merged.exists()
    assert not old_part.exists()
    assert new_merged.exists()
    assert recent_old_part.exists()  # protected by age buffer


def test_episodic_memory_captures_fresh_live_vix_regime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("analysis.regime_governor._fresh_live_vix", lambda: 21.4)
    monkeypatch.setattr("engine.unified_regime_state.get_cached_unified_regime", lambda _s: None)
    store = EpisodicTradeMemoryStore(db_path=tmp_path / "ep_vix.db")
    ep = TradeEpisode(
        episode_id="ep-vix-1",
        session_date=datetime.now(IST).strftime("%Y-%m-%d"),
        symbol="NIFTY",
        direction="LONG",
        entry_price=26000.0,
        exit_price=26100.0,
        stop_loss=25950.0,
        target_1=26100.0,
        pnl_pts=100.0,
        pnl_pct=0.38,
        r_multiple=2.0,
        mfe_r=2.1,
        mae_r=0.2,
        execution_efficiency=0.95,
        vix_regime="UNAVAILABLE",
        day_archetype="UNAVAILABLE",
        vpin_regime="UNAVAILABLE",
        holding_duration_mins=20,
        exit_reason="TARGET_1",
        win_loss="WIN",
        narrative="test",
        provenance="RECONCILED_LIVE",
    )
    assert store.record_episode(ep) is True
    conn = store._connect()
    try:
        row = conn.execute(
            "SELECT vix_regime, day_archetype FROM trade_episodes WHERE episode_id='ep-vix-1'"
        ).fetchone()
        assert row["vix_regime"] == "ELEVATED_IV"
        assert row["day_archetype"] == "UNAVAILABLE"
    finally:
        conn.close()


def test_foundation_integrity_scopes_flat_regime_to_post_dec20(tmp_path: Path) -> None:
    alerts_db = tmp_path / "alerts.db"
    conn = sqlite3.connect(str(alerts_db))
    try:
        conn.execute(
            "CREATE TABLE trade_episodes (episode_id TEXT PRIMARY KEY, session_date TEXT, "
            "r_multiple REAL, provenance TEXT, vix_regime TEXT, day_archetype TEXT)"
        )
        # 40 legacy pre-Dec-20 flat rows + 2 varied recent rows -> must NOT emit FLAT_REGIME_COLLAPSE
        conn.executemany(
            "INSERT INTO trade_episodes VALUES (?, ?, ?, ?, ?, ?)",
            [
                (f"old-{i}", "2026-12-10", 0.5, "ALERT_FORWARD_PATH", "NORMAL_IV", "NORMAL_DAY")
                for i in range(40)
            ]
            + [
                ("new-1", "2026-12-24", 1.2, "ALERT_FORWARD_PATH", "LOW_IV", "BALANCE"),
                ("new-2", "2026-12-29", -0.5, "ALERT_FORWARD_PATH", "ELEVATED_IV", "TREND"),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    rep = run_foundation_integrity_audit(data_root=tmp_path)
    codes = {i["code"] for i in rep["issues"]}
    assert "FLAT_REGIME_COLLAPSE" not in codes
    assert rep["checks"]["alerts_and_learning"]["trade_episodes_legacy_flat"] == 40


def test_scheduler_sync_weekly_hygiene_records_and_dedupes_week(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "engine.historical_warehouse.HistoricalWarehouse.compact_all", lambda self: 12
    )
    monkeypatch.setattr(
        "scripts.compact_lake.compact_lake_recursive",
        lambda **_kw: {"ok": True, "dirs_compacted": 0},
    )
    monkeypatch.setattr(
        "scripts.compact_lake.reap_stale_warehouse_locks", lambda **_kw: {"locks_removed": 0}
    )
    monkeypatch.setattr("engine.eod_quality.audit_eod_quality", lambda: {"status": "OK"})
    monkeypatch.setattr(
        "engine.foundation_integrity.run_foundation_integrity_audit",
        lambda: {"verdict": "HEALTHY", "issue_counts": {"P0": 0, "P1": 0, "P2": 0}},
    )
    monkeypatch.setattr(
        "engine.eod_quality.record_sync_run",
        lambda **kw: recorded.append((kw["job_name"], kw["status"])),
    )
    sched = DataSyncScheduler()
    first = sched.sync_weekly_hygiene()
    second = sched.sync_weekly_hygiene()
    assert first["status"] == "SUCCESS"
    assert first["historical_segments_compacted"] == 12
    assert second["status"] == "SKIPPED"
    assert recorded == [("sync_weekly_hygiene", "SUCCESS")]
