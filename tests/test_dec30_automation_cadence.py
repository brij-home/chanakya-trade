"""Tests for EOH LODR poller, UDiFF-derived PIT membership, EOW truth digest & EOM edge audit."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from config.constants import IST
from engine.data_sync_scheduler import DataSyncScheduler
from engine.event_risk_shield import evaluate_symbol_event_shield
import engine.governance_rss_poller as grp
from engine.truth_cadence_jobs import run_monthly_edge_audit, run_weekly_truth_digest
import market.pit_universe as pit


def _write_mock_udiff_fut(root: Path, rows: list[dict], exchange: str = "NFO") -> None:
    part_dir = (
        root / "udiff_fo" / f"exchange={exchange}" / "instrument=FUT" / "year=2026" / "month=12"
    )
    part_dir.mkdir(parents=True, exist_ok=True)
    tbl = pa.Table.from_pylist(rows)
    pq.write_table(tbl, part_dir / "part-test.parquet")


def test_lodr_poller_caches_classifies_backs_off_and_wires_event_shield(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    grp.reset_all()
    try:
        # Unpopulated cache returns None honestly (never fake CLEAR)
        assert grp.get_cached_governance_filings("RELIANCE") is None

        sample_rows = [
            {
                "symbol": "ACME",
                "desc": "Statutory auditor resignation effective immediately",
                "attchmntText": "Auditor cited scope limitation",
                "an_dt": "29-Dec-2026 17:30:00",
                "attchmntFile": "https://nsearchives.nseindia.com/test.pdf",
            },
            {
                "symbol": "INFY",
                "desc": "Press release on cloud deal",
                "attchmntText": "Routine announcement",
                "an_dt": "29-Dec-2026 12:00:00",
            },
        ]
        now_dt = datetime(2026, 12, 30, 10, 0, 0, tzinfo=IST)
        with patch.object(grp, "_fetch_nse_announcements_json", return_value=sample_rows):
            res = grp.poll_lodr_governance_announcements(force=True, now_dt=now_dt)
        assert res["status"] == "SUCCESS"
        assert res["new_flagged_disclosures"] == 1

        # Zero-network lookup from event_risk_shield blocks ACME fresh entries automatically
        shield = evaluate_symbol_event_shield("ACME", as_of_dt=now_dt)
        assert shield["allow_fresh_entry"] is False
        assert shield["governance_risk"]["status"] == "CRITICAL_RED_FLAG"

        summary = grp.get_governance_feed_summary()
        assert summary["critical_count"] == 1

        # Negative backoff activates on feed outage
        grp.reset_all()
        with (
            patch.object(grp, "_fetch_nse_announcements_json", side_effect=RuntimeError("403")),
            patch.object(grp, "_fetch_nse_rss_fallback", return_value=[]),
        ):
            fail_res = grp.poll_lodr_governance_announcements(force=True, now_dt=now_dt)
        assert fail_res["status"] == "UNAVAILABLE"
        throttled = grp.poll_lodr_governance_announcements(force=False, now_dt=now_dt)
        assert throttled["status"] == "BACKOFF"
    finally:
        grp.reset_all()


def test_pit_membership_builds_from_udiff_fo_and_audits_exits(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    pit.reset_all()
    try:
        lake_root = tmp_path / "warehouse" / "lake"
        _write_mock_udiff_fut(
            lake_root,
            [
                {"ts": "2026-12-28", "underlying": "RELIANCE"},
                {"ts": "2026-12-29", "underlying": "RELIANCE"},
                {"ts": "2026-12-30", "underlying": "RELIANCE"},
                {"ts": "2026-12-28", "underlying": "EXITEDCO"},
                {"ts": "2026-12-29", "underlying": "EXITEDCO"},
                # EXITEDCO absent on 2026-12-30 -> survivorship trap if omitted!
            ],
        )
        man = pit.build_pit_membership_from_udiff_fo(lake_root=lake_root, persist=True)
        assert man["status"] == "OK"
        assert man["provenance"] == "UDIFF_FO_EXCHANGE_ARCHIVE"
        assert man["symbols_count"] == 2
        assert pit.is_fno_eligible_as_of("EXITEDCO", date(2026, 12, 29))[0] is True
        assert pit.is_fno_eligible_as_of("EXITEDCO", date(2026, 12, 30))[0] is False
        assert pit.is_fno_eligible_as_of("RELIANCE", date(2026, 12, 30))[0] is True

        audit = pit.audit_backtest_universe_biases(
            ["RELIANCE"],
            start_date=date(2026, 12, 28),
            end_date=date(2026, 12, 30),
        )
        assert audit["status"] == "WARN_BIAS_DETECTED"
        assert audit["provenance"] == "UDIFF_FO_EXCHANGE_ARCHIVE"
        omitted = {x["symbol"] for x in audit["survivorship_omissions"]}
        assert "EXITEDCO" in omitted
    finally:
        pit.reset_all()


def test_weekly_truth_digest_and_monthly_edge_audit_persist_reports(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    pit.reset_all()
    grp.reset_all()
    try:
        now_dt = datetime(2026, 12, 30, 19, 30, 0, tzinfo=IST)
        wk = run_weekly_truth_digest(now_dt=now_dt, dispatch_telegram=True)
        assert wk["status"] == "SUCCESS"
        assert wk["telegram_status"] == "SKIPPED"  # testing env guard
        assert Path(wk["report_path"]).exists()

        mo = run_monthly_edge_audit(now_dt=now_dt)
        assert mo["status"] == "SUCCESS"
        assert Path(mo["report_path"]).exists()

        sched = DataSyncScheduler()
        st = sched.get_sync_status()
        assert "last_lodr_rss_slot" in st
        assert "last_monthly_audit_month" in st
    finally:
        pit.reset_all()
        grp.reset_all()


def test_pit_membership_unifies_nfo_and_bfo_exchanges(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    pit.reset_all()
    try:
        lake_root = tmp_path / "warehouse" / "lake"
        _write_mock_udiff_fut(
            lake_root,
            [{"ts": "2026-12-29", "underlying": "NIFTY"}],
            exchange="NFO",
        )
        _write_mock_udiff_fut(
            lake_root,
            [{"ts": "2026-12-29", "underlying": "SENSEX"}],
            exchange="BFO",
        )
        man = pit.build_pit_membership_from_udiff_fo(lake_root=lake_root, persist=True)
        assert man["status"] == "OK"
        assert man["exchanges_covered"] == ["BFO", "NFO"]
        assert "NIFTY" in man["by_exchange"]["NFO"]["by_symbol"]
        assert "SENSEX" in man["by_exchange"]["BFO"]["by_symbol"]
        assert pit.is_fno_eligible_as_of("SENSEX", date(2026, 12, 29))[0] is True
    finally:
        pit.reset_all()


def test_event_driven_expiry_monitor_and_scheduler_interval():
    from engine.expiry_distortion_shield import is_high_res_expiry_monitor_window

    # Tuesday Dec 29, 2026 15:00 IST -> NIFTY monthly/weekly expiry window active
    tue_exp = datetime(2026, 12, 29, 15, 0, 0, tzinfo=IST)
    act, idxs = is_high_res_expiry_monitor_window(tue_exp)
    assert act is True
    assert "NIFTY" in idxs
    assert DataSyncScheduler._next_poll_interval_sec(tue_exp) == 60.0

    # Wednesday Dec 30, 2026 15:00 IST -> no index expiry
    wed = datetime(2026, 12, 30, 15, 0, 0, tzinfo=IST)
    act_w, idxs_w = is_high_res_expiry_monitor_window(wed)
    assert act_w is False
    assert idxs_w == []
    assert DataSyncScheduler._next_poll_interval_sec(wed) == 900.0

    # Thursday Dec 31, 2026 15:05 IST -> SENSEX expiry window active
    thu = datetime(2026, 12, 31, 15, 5, 0, tzinfo=IST)
    act_t, idxs_t = is_high_res_expiry_monitor_window(thu)
    assert act_t is True
    assert "SENSEX" in idxs_t
    assert DataSyncScheduler._next_poll_interval_sec(thu) == 60.0

    # Morning pre-open stays 60s
    assert (
        DataSyncScheduler._next_poll_interval_sec(datetime(2026, 12, 30, 8, 45, 0, tzinfo=IST))
        == 60.0
    )


def test_reconciled_execution_truth_and_inbox_dropin(tmp_path, monkeypatch):
    from engine.truth_cadence_jobs import (
        reconcile_dropin_contract_notes,
        summarize_reconciled_execution_truth,
    )

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    empty = summarize_reconciled_execution_truth()
    assert empty["status"] == "NO_CONTRACT_NOTES_YET"
    assert empty["provenance"] == "RECONCILED_CONTRACT_NOTE_ONLY"
    assert reconcile_dropin_contract_notes()["status"] == "NO_INBOX_FILES"

    inbox = tmp_path / "inbox" / "contract_notes"
    inbox.mkdir(parents=True, exist_ok=True)
    csv_file = inbox / "fyers_2026-12-30.csv"
    csv_file.write_text(
        "symbol,exchange,segment,side,quantity,price,order_id\n"
        "NIFTY26DEC24500CE,NFO,OPTIONS,BUY,65,120.0,OID-1\n",
        encoding="utf-8",
    )
    res = reconcile_dropin_contract_notes()
    assert res["status"] == "PROCESSED"
    assert res["processed"] == 1
    assert not csv_file.exists()
    assert (inbox / "processed" / csv_file.name).exists()

    post = summarize_reconciled_execution_truth()
    assert post["status"] == "AVAILABLE"
    assert post["sessions_reconciled"] == 1
