"""Tests for backup retention pruner, expired F&O gap audit, and edge expansion lab helpers."""

from __future__ import annotations

import json
from types import SimpleNamespace

from research.edge_expansion_lab import _portfolio_stats, run_suppressed_gate_audit
from scripts.audit_expired_gaps import audit_expired_gaps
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
