"""Hermetic tests for Wave A/B/C standardization: corporate actions, latches, health envelope, locks."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from config.constants import IST
from engine.data_sync_scheduler import DataSyncScheduler
from engine.foundation_integrity import run_foundation_integrity_audit
from market.corporate_actions import (
    get_legacy_aliases,
    get_verified_corporate_actions,
    resolve_canonical_symbol,
)
from scripts.compact_lake import reap_stale_warehouse_locks


def test_corporate_actions_resolve_canonical_symbol_effective_dated() -> None:
    assert resolve_canonical_symbol("ICICIPRULI") == "ICICILIFE"
    assert resolve_canonical_symbol("ICICIPRULI", as_of_date="2026-10-22") == "ICICIPRULI"
    assert resolve_canonical_symbol("ICICIPRULI", as_of_date="2026-10-23") == "ICICILIFE"
    assert resolve_canonical_symbol("LTIM") == "LTM"
    assert resolve_canonical_symbol("HEG") == "HEGRAPHITE"
    assert "ICICIPRULI" in get_legacy_aliases("ICICILIFE")
    assert any(a["symbol"] == "BOSCHLTD" for a in get_verified_corporate_actions())


def test_universe_json_files_contain_no_stale_renamed_tickers() -> None:
    u_dir = Path(__file__).resolve().parent.parent / "data" / "universes"
    stale = {"HEG", "ICICIPRULI", "LTIM"}
    for jf in sorted(u_dir.glob("nifty*.json")):
        rows = json.loads(jf.read_text(encoding="utf-8"))
        syms = [str(r["symbol"]).upper() for r in rows if isinstance(r, dict) and "symbol" in r]
        assert len(syms) == len(set(syms)), f"Duplicate symbols in {jf.name}"
        overlap = stale.intersection(syms)
        assert not overlap, f"Stale renamed symbols in {jf.name}: {overlap}"


def test_scheduler_udiff_partial_does_not_latch_ram(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeSync:
        def sync_all(self, _d: str):
            return {
                "nse_cm": SimpleNamespace(status="OK", rows_written=100),
                "nse_fo": SimpleNamespace(status="UNAVAILABLE", rows_written=0),
            }

        def sync_missing_recent_dates(self, **_kw):
            return {}

    monkeypatch.setattr("data.exchange_udiff_sync.ExchangeUDiFFSync", _FakeSync)
    monkeypatch.setattr(
        "engine.eod_quality.reconcile_eod_with_udiff_cm", lambda **_kw: {"status": "OK"}
    )
    monkeypatch.setattr("engine.eod_quality.record_sync_run", lambda **_kw: None)

    sched = DataSyncScheduler()
    res = sched.sync_daily_udiff_bhavcopy(force=True)
    assert res["status"] == "PARTIAL"
    assert sched._last_udiff_sync_date is None


def test_scheduler_participant_oi_latches_as_of_date_not_today(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "market.participant_oi.get_latest_participant_oi",
        lambda force_refresh=True: SimpleNamespace(
            status="OK", as_of_date="2026-12-28", provenance="LIVE_NSE", market_bias="NEUTRAL"
        ),
    )
    monkeypatch.setattr(
        "engine.eod_quality.record_sync_run",
        lambda **kw: recorded.append((kw["job_name"], kw["session_date"])),
    )
    sched = DataSyncScheduler()
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    res = sched.sync_daily_participant_oi(force=True)
    assert res["as_of_date"] == "2026-12-28"
    assert sched._last_participant_oi_sync_date == "2026-12-28"
    assert sched._last_participant_oi_sync_date != today_str
    assert ("sync_daily_participant_oi", "2026-12-28") in recorded


def test_foundation_integrity_standardized_envelope(tmp_path: Path) -> None:
    rep = run_foundation_integrity_audit(data_root=tmp_path)
    assert {"status", "verdict", "as_of_ist", "checks_ok", "checks_total"}.issubset(rep.keys())
    assert rep["status"] in {"OK", "WARN", "FAIL"}
    assert rep["verdict"] in {"HEALTHY", "DEGRADED", "CRITICAL"}
    assert rep["checks_total"] >= 1


def test_analysis_cache_default_db_path_uses_resolve_store_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from engine.analysis_cache import _default_db_path

    platform_db = tmp_path / "platform.db"
    platform_db.write_bytes(b"")
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.setenv("CHANAKYA_USE_CONSOLIDATED_DBS", "1")
    assert _default_db_path() == platform_db


def test_reap_stale_warehouse_locks_only_removes_stale_empty_locks(tmp_path: Path) -> None:
    stale_empty = tmp_path / "a.lock"
    stale_empty.write_bytes(b"")
    old_ts = time.time() - 3600
    os.utime(stale_empty, (old_ts, old_ts))

    fresh_empty = tmp_path / "b.lock"
    fresh_empty.write_bytes(b"")

    stale_nonempty = tmp_path / "c.lock"
    stale_nonempty.write_bytes(b"active")
    os.utime(stale_nonempty, (old_ts, old_ts))

    dry = reap_stale_warehouse_locks(tmp_path, min_age_seconds=600, execute=False)
    assert dry["stale_locks_found"] == 1
    assert stale_empty.exists()

    exec_res = reap_stale_warehouse_locks(tmp_path, min_age_seconds=600, execute=True)
    assert exec_res["locks_removed"] == 1
    assert not stale_empty.exists()
    assert fresh_empty.exists()
    assert stale_nonempty.exists()
