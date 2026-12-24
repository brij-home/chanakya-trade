"""Tests for backup retention pruner, expired F&O gap audit, and edge expansion lab helpers."""

from __future__ import annotations

import json
from types import SimpleNamespace

from research.edge_expansion_lab import _portfolio_stats, run_suppressed_gate_audit
from scripts.audit_expired_gaps import audit_expired_gaps
from scripts.clean_eod_weekend_artifacts import clean_eod_weekend_artifacts
from scripts.prune_backups import prune_backup_snapshots


def test_prune_backups_dry_run_and_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    bdir = tmp_path / "backups"
    for name in ("snap-20261201", "snap-20261202", "snap-20261203"):
        d = bdir / name
        d.mkdir(parents=True)
        (d / "dummy.bin").write_bytes(b"x" * 1024)

    dry = prune_backup_snapshots(keep=2, apply=False)
    assert dry["status"] == "DRY_RUN"
    assert dry["remove_snapshots"] == ["snap-20261201"]
    assert (bdir / "snap-20261201").exists()

    app = prune_backup_snapshots(keep=2, apply=True)
    assert app["status"] == "APPLIED"
    assert app["removed_count"] == 1
    assert not (bdir / "snap-20261201").exists()
    assert (bdir / "snap-20261202").exists()
    assert (bdir / "snap-20261203").exists()


def test_audit_expired_gaps_reset_failed_only(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    mf = tmp_path / "warehouse" / "lake" / "_manifests" / "fyers_expired_manifest.json"
    mf.parent.mkdir(parents=True)
    mf.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": {
                    "NIFTY|2026-11-23|SYM1|5m": {"status": "COMPLETED", "rows": 100},
                    "BANKNIFTY|2026-11-23|SYM2|5m": {"status": "FAILED", "error": "provider_error"},
                    "SENSEX|2026-11-19|SYM3|5m": {"status": "EMPTY", "rows": 0},
                },
            }
        ),
        encoding="utf-8",
    )
    res_audit = audit_expired_gaps(reset_failed=False)
    assert res_audit["failed_count"] == 1
    res_reset = audit_expired_gaps(reset_failed=True)
    assert res_reset["reset_count"] == 1
    after = json.loads(mf.read_text(encoding="utf-8"))
    assert "NIFTY|2026-11-23|SYM1|5m" in after["entries"]
    assert "SENSEX|2026-11-19|SYM3|5m" in after["entries"]
    assert "BANKNIFTY|2026-11-23|SYM2|5m" not in after["entries"]


def test_edge_expansion_helpers(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    sc = tmp_path / "shadow_candidates.json"
    sc.write_text(
        json.dumps(
            [
                {"suppressed_by_gate": "GATE_A", "evaluated": True, "net_outcome_r": -1.0},
                {"suppressed_by_gate": "GATE_A", "evaluated": True, "net_outcome_r": 0.5},
                {"suppressed_by_gate": "GATE_B", "evaluated": False, "net_outcome_r": None},
            ]
        ),
        encoding="utf-8",
    )
    aud = run_suppressed_gate_audit()
    assert aud["total_candidates"] == 3
    assert aud["by_gate"]["GATE_A"]["avoided_loss"] == 1
    assert aud["by_gate"]["GATE_A"]["missed_win"] == 1

    trades = [
        SimpleNamespace(
            trigger_time=f"2026-12-{10 + i:02d}T10:00:00+05:30",
            net_pnl_inr=2000.0 if i % 2 == 0 else -1000.0,
            charges_inr=100.0,
            slippage_inr=50.0,
            net_r=1.5 if i % 2 == 0 else -0.8,
        )
        for i in range(10)
    ]
    st = _portfolio_stats(trades, label="UNIT")
    assert st["pf"] == 2.0
    assert st["trades"] == 10


def test_clean_eod_weekend_artifacts_preserves_crypto_and_special_sessions(tmp_path, monkeypatch):
    from engine.db_pool import open_sqlite_connection

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    db_path = tmp_path / "eod_bars.db"
    conn = open_sqlite_connection(db_path, timeout_sec=5.0)
    conn.execute(
        "CREATE TABLE ohlcv_daily (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)"
    )
    rows = [
        ("NIFTY 50", "2026-01-05", 26300, 26400, 26200, 26250, 338800),  # Mon valid
        ("NIFTY 50", "2026-01-04", 26300, 26400, 26200, 26250, 338800),  # Sun corrupt clone
        ("BTCUSDT", "2026-01-04", 90000, 91000, 89000, 90500, 12345),  # Crypto valid
    ]
    # Real special weekend session (2026-02-01 Budget Day) with >= 100 symbols -> simulated with threshold 3
    for i in range(4):
        rows.append((f"SYM{i}", "2026-02-01", 100, 102, 99, 101, 1000))
    conn.executemany("INSERT INTO ohlcv_daily VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()

    dry = clean_eod_weekend_artifacts(apply=False, min_special_session_symbols=3)
    assert dry["candidate_rows"] == 1
    assert dry["preserved_special_sessions"] == ["2026-02-01"]

    app = clean_eod_weekend_artifacts(apply=True, min_special_session_symbols=3)
    assert app["deleted_rows"] == 1
    assert app["backup_path"] is not None

    conn = open_sqlite_connection(db_path, timeout_sec=5.0)
    remaining = {
        (r[0], r[1]) for r in conn.execute("SELECT symbol, date FROM ohlcv_daily").fetchall()
    }
    conn.close()
    assert ("NIFTY 50", "2026-01-05") in remaining
    assert ("BTCUSDT", "2026-01-04") in remaining
    assert ("SYM0", "2026-02-01") in remaining
    assert ("NIFTY 50", "2026-01-04") not in remaining
