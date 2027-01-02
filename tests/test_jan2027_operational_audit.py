"""Regression tests for 2027-01-01 E2E operational audit findings."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

from agent.llm_policy import get_model_deadline_warnings
from analysis.regime_governor import classify_market_regime
from config.constants import IST
from engine.smt_divergence import evaluate_smt_divergence
from engine.strategic_horizon import generate_strategic_horizon
from market.instruments import get_fno_lot_size, is_derivative_eligible
from market.rule_schedule import (
    FNO_SCHEDULED_EXCLUSIONS,
    NCL_ADDITIONAL_EXPOSURE_MARGIN_EFFECTIVE_DATE,
    NCL_ADDITIONAL_EXPOSURE_MARGIN_PCT,
    get_scheduled_fno_universe_events,
)
from market.universe_depth_radar import clear_radar_cache, get_universe_depth_radar


def test_boschltd_jan2027_lot_and_dec30_additions_and_nbcc_exclusion() -> None:
    # NSE/FAOP/78078 (5:1 split + 3:1 bonus = 20x eff. 2026-12-23 -> Jan 2027+ lot = 300)
    assert get_fno_lot_size("BOSCHLTD", expiry_date=date(2027, 1, 25)) == 300
    assert get_fno_lot_size("NFO:BOSCHLTD27JANFUT") == 300

    # NSE/FAOP/77862 eff. 2026-12-30
    for sym, expected_lot in (
        ("CUPID", 1200),
        ("GROWW", 2200),
        ("HBLENGINE", 700),
        ("LENSKART", 725),
        ("LLOYDSME", 350),
        ("TDPOWERSYS", 800),
        ("WOCKPHARMA", 225),
    ):
        assert get_fno_lot_size(sym, expiry_date=date(2027, 1, 25)) == expected_lot
        assert is_derivative_eligible(sym, as_of=date(2027, 1, 1)) is True

    # INOXWIND exited 2026-12-30; NBCC exits 2027-02-24
    assert is_derivative_eligible("INOXWIND", as_of=date(2027, 1, 1)) is False
    assert "NBCC" in FNO_SCHEDULED_EXCLUSIONS
    assert FNO_SCHEDULED_EXCLUSIONS["NBCC"]["effective_date"] == "2027-02-24"
    assert is_derivative_eligible("NBCC", as_of=date(2027, 1, 1)) is True
    assert is_derivative_eligible("NBCC", as_of=date(2027, 2, 24)) is False

    ev = get_scheduled_fno_universe_events(as_of=date(2027, 1, 1))
    assert any(x["symbol"] == "NBCC" and x["status"] == "UPCOMING" for x in ev["exclusions"])
    assert NCL_ADDITIONAL_EXPOSURE_MARGIN_EFFECTIVE_DATE == date(2027, 1, 1)
    assert NCL_ADDITIONAL_EXPOSURE_MARGIN_PCT == 15.0


def test_regime_governor_marginalizes_unobserved_features() -> None:
    # VIX=13.42 with flat NIFTY change (-0.06%) and NO adx/chop/rv must NOT fabricate
    # 90% TREND_EXPANSION posterior while classifying BALANCED_CHOP.
    cls_res = classify_market_regime(
        vix=13.42,
        nifty_spot=25295.0,
        nifty_chg_pct=-0.06,
        ref_dt=datetime(2027, 1, 1, 11, 10, tzinfo=IST),
    )
    assert cls_res.data_status == "AVAILABLE"
    assert cls_res.regime == "BALANCED_CHOP"
    assert abs(sum(cls_res.regime_posteriors.values()) - 1.0) <= 1e-3
    assert cls_res.regime_posteriors["PINNED_RANGE"] > cls_res.regime_posteriors["TREND_EXPANSION"]

    # Even with only VIX (zero optional features), TREND_EXPANSION must NOT spike to ~0.90.
    vix_only = classify_market_regime(
        vix=13.42,
        ref_dt=datetime(2027, 1, 1, 11, 10, tzinfo=IST),
    )
    assert abs(sum(vix_only.regime_posteriors.values()) - 1.0) <= 1e-3
    assert vix_only.regime_posteriors["TREND_EXPANSION"] < 0.70


def test_smt_and_strategic_horizon_reject_degenerate_collapsed_range() -> None:
    # Collapsed range (day_high == day_low == spot) must NOT fire a false extrema trap.
    bank_quote = SimpleNamespace(
        last_price=62965.7,
        vwap=62757.8,
        high=63050.0,
        low=62600.0,
    )
    res_collapsed = evaluate_smt_divergence(
        "NIFTY",
        "BEARISH",
        25302.5,
        primary_day_high=25302.5,
        primary_day_low=25302.5,
        primary_vwap=25240.9,
        quotes_map={"BANKNIFTY": bank_quote},
    )
    assert res_collapsed.divergence_type != "BULLISH_DIVERGENCE_BEAR_TRAP"

    # strategic_horizon retries REST when initial cached quote omits session high/low.
    ws_stub = SimpleNamespace(last_price=25302.5, high=0.0, low=0.0, vwap=25240.9)
    rest_full = SimpleNamespace(last_price=25296.0, high=25307.05, low=25138.8, vwap=25232.9)

    def _fake_get_quote(sym, bypass_cache=False, **_kw):
        if bypass_cache:
            return {"NSE:NIFTY": rest_full}
        if isinstance(sym, list):
            return {"NSE:BANKNIFTY-INDEX": bank_quote}
        return {"NSE:NIFTY": ws_stub}

    with (
        patch("market.quotes.get_quote", side_effect=_fake_get_quote),
        patch("market.options.get_options_chain", return_value=[]),
        patch(
            "market.sentiment.get_market_breadth",
            return_value=SimpleNamespace(verdict="MIXED", ad_ratio=0.7, advances=200, declines=290),
        ),
    ):
        report = generate_strategic_horizon("NIFTY")

    assert report.day_high == 25307.0
    assert report.day_low == 25138.8
    assert report.smt_alignment.get("divergence_type") != "BULLISH_DIVERGENCE_BEAR_TRAP"


def test_depth_radar_bse_segment_excludes_nse_tbt_leakage() -> None:
    clear_radar_cache()
    fake_tbt = {
        "slots": [
            {"symbol": "NSE:NIFTY27JANFUT", "role": "PRIMARY_CORE"},
            {"symbol": "NSE:NIFTY2710525300CE", "role": "SCOUT"},
        ]
    }
    fake_snap = SimpleNamespace(
        ltp=82300.0,
        spread=10.0,
        spread_bps=1.2,
        spread_status="TIGHT",
        total_bid_qty=100,
        total_ask_qty=100,
        bid_notional_cr=0.8,
        ask_notional_cr=0.8,
        notional_ratio=1.0,
        obi_weighted=0.0,
        obi_5=0.0,
        micro_price=82300.0,
        micro_skew_bps=0.0,
        has_resting_wall=False,
        wall_side=None,
        wall_price=None,
        wall_qty=0,
        wall_ratio=1.0,
        iceberg_detected=False,
        iceberg_side=None,
        iceberg_price=None,
        provenance="BROKER_L2",
        bids=[{"price": 82295.0, "quantity": 100, "orders": 2}],
        asks=[{"price": 82305.0, "quantity": 100, "orders": 2}],
    )
    with (
        patch("market.calendar.is_market_open", return_value=True),
        patch(
            "market.fyers_tbt_manager.fyers_tbt_manager.get_active_slots_status",
            return_value=fake_tbt,
        ),
        patch(
            "engine.index_flow_proxy.resolve_front_month_index_future",
            side_effect=lambda s: f"BFO:{s}27JANFUT",
        ),
        patch("market.order_book.analyze_symbol_order_book", return_value=fake_snap),
    ):
        rows = get_universe_depth_radar(segment="BSE", limit=10, allow_rest_fallback=False)

    assert rows
    assert all(r["symbol"].startswith(("BSE:", "BFO:")) for r in rows)
    assert all(r["is_market_open"] is True for r in rows)
    assert not any("NIFTY" in r["symbol"] for r in rows)


def test_llm_policy_tracks_claude_opus_45_retirement() -> None:
    warnings = get_model_deadline_warnings(as_of_date=date(2027, 1, 1))
    codes = {w["code"]: w for w in warnings}
    assert "ANTHROPIC_CLAUDE_OPUS_45_RETIREMENT" in codes
    assert codes["ANTHROPIC_CLAUDE_OPUS_45_RETIREMENT"]["effective_date"] == "2027-01-22"
    assert codes["ANTHROPIC_CLAUDE_OPUS_45_RETIREMENT"]["days_remaining"] == 21


def test_ncl_exposure_margin_lifecycle_and_advisory_integration(tmp_path, monkeypatch) -> None:
    import io
    import zipfile
    from pathlib import Path

    from engine.event_risk_shield import evaluate_symbol_event_shield
    from engine.pretrade import validate_pretrade
    from market import ncl_exposure_margin as ncl_mod

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    ncl_mod.reset_all()

    # 1. Missing snapshot yields honest UNKNOWN (never NOT_LISTED).
    unk = ncl_mod.get_ncl_exposure_margin_advisory("ADANIENSOL", as_of=date(2027, 1, 1))
    assert unk["status"] == "UNKNOWN"
    assert unk["additional_margin_pct"] is None

    # 2. Index roots are always exempt; pre-effective dates return PRE_EFFECTIVE.
    assert (
        ncl_mod.get_ncl_exposure_margin_advisory("NIFTY", as_of=date(2027, 1, 1))["status"]
        == "INDEX_EXEMPT"
    )
    assert (
        ncl_mod.get_ncl_exposure_margin_advisory("ADANIENSOL", as_of=date(2026, 12, 31))["status"]
        == "PRE_EFFECTIVE"
    )

    # 3. Parse official ZIP containing CSV annexure cleanly.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "annexure.csv",
            "Sr. No.,Symbol,Security Name,ISIN\n1,ADANIENSOL,Adani Energy,INE931S01010\n2,NBCC,NBCC India,INE095N01031\n",
        )
    syms, isins = ncl_mod.parse_ncl_exposure_margin_zip(buf.getvalue())
    assert syms == ["ADANIENSOL", "NBCC"]
    assert isins["ADANIENSOL"] == "INE931S01010"

    ncl_mod.record_ncl_exposure_margin_update(
        syms,
        effective_date="2027-01-01",
        circular_ref="NCL/CMPT/77998 (Circular 0139/2026)",
        isin_map=isins,
    )
    adv_hit = ncl_mod.get_ncl_exposure_margin_advisory("ADANIENSOL27JANFUT", as_of=date(2027, 1, 1))
    assert adv_hit["status"] == "ACTIVE_15PCT"
    assert adv_hit["additional_margin_pct"] == 15.0
    assert (
        ncl_mod.get_ncl_exposure_margin_advisory("RELIANCE", as_of=date(2027, 1, 1))["status"]
        == "NOT_LISTED"
    )

    # 4. Stale (>45d past effective_date) degrades honestly back to UNKNOWN.
    stale_adv = ncl_mod.get_ncl_exposure_margin_advisory("ADANIENSOL", as_of=date(2027, 3, 1))
    assert stale_adv["status"] == "UNKNOWN"
    assert stale_adv["provenance"] == "STALE_SNAPSHOT"

    # 5. Event shield surfaces non-blocking NCL margin advisory.
    shield = evaluate_symbol_event_shield(
        "ADANIENSOL", as_of_dt=datetime(2027, 1, 1, 11, 0, tzinfo=IST)
    )
    assert shield["additional_exposure_margin"]["status"] == "ACTIVE_15PCT"
    assert "NCL_ADDITIONAL_EXPOSURE_MARGIN_15PCT" in shield["reasons"]

    # 6. Pretrade attaches non-blocking warning (does NOT block solely on NCL 15% margin).
    from market.fno_ban import record_fno_ban_update

    record_fno_ban_update([], as_of_date="2027-01-01", source="NSE_OFFICIAL")
    pt = validate_pretrade(
        symbol="ADANIENSOL27JANFUT",
        side="BUY",
        quantity=675,
        price=1000.0,
        order_type="LIMIT",
        segment="FNO",
        lot_size=675,
        tick_size=0.05,
        prev_close=1000.0,
        ltp=1000.0,
        available_cash=5_000_000.0,
        portfolio_value=5_000_000.0,
        skip_session_check=True,
        ref_dt=datetime(2027, 1, 1, 11, 0, tzinfo=IST),
    )
    assert any("15%" in w and "ADANIENSOL" in w for w in pt.warnings)

    # 7. market/fno_ban.py stays under 800-line module cap and re-exports index limit helpers.
    fno_ban_lines = len(Path("market/fno_ban.py").read_text(encoding="utf-8").splitlines())
    assert fno_ban_lines < 800
    from market.fno_ban import (
        evaluate_index_position_limit_status,
        record_index_deriv_position_limits,
    )

    assert callable(evaluate_index_position_limit_status)
    assert callable(record_index_deriv_position_limits)


def test_foundation_integrity_caches_quick_check_and_supports_force(tmp_path) -> None:
    import sqlite3

    from engine import foundation_integrity as fi

    fi.reset_all()
    db_p = tmp_path / "oms.db"
    conn = sqlite3.connect(str(db_p))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY CHECK(id > 0))")
    conn.commit()
    conn.close()

    r1 = fi.run_foundation_integrity_audit(data_root=tmp_path)
    assert r1["checks"]["db_health"]["databases"]["oms.db"]["quick_check"] == "ok"
    assert r1["checks"]["db_health"]["databases"]["oms.db"]["quick_check_cached"] is False

    r2 = fi.run_foundation_integrity_audit(data_root=tmp_path)
    assert r2["checks"]["db_health"]["databases"]["oms.db"]["quick_check_cached"] is True

    r3 = fi.run_foundation_integrity_audit(data_root=tmp_path, force_quick_check=True)
    assert r3["checks"]["db_health"]["databases"]["oms.db"]["quick_check_cached"] is False


def test_market_schedule_respects_mcx_morning_only_and_jan2027_sensex_lot() -> None:
    from fastapi.testclient import TestClient

    from web.api import app

    client = TestClient(app)
    r_ny = client.get("/api/market/schedule?as_of=2027-01-01T17:51:00+05:30")
    assert r_ny.status_code == 200
    d_ny = r_ny.json()
    assert d_ny["active_phase"] == "CLOSED"
    assert d_ny["lot_revisions"]["sensex_current"] == 25

    r_rep = client.get("/api/market/schedule?as_of=2027-01-26T11:00:00+05:30")
    assert r_rep.status_code == 200
    assert r_rep.json()["active_phase"] == "CLOSED_HOLIDAY"

    r_pre = client.get("/api/market/schedule?as_of=2026-12-31T17:51:00+05:30")
    assert r_pre.status_code == 200
    assert r_pre.json()["lot_revisions"]["sensex_current"] == 20


def test_eod_quality_separates_gap_drift_and_warehouse_rejects_bare_digit(tmp_path) -> None:
    import sqlite3

    import pytest

    from engine.eod_quality import audit_eod_quality
    from engine.historical_warehouse import HistoricalWarehouse

    # 1. Bare ambiguous digit interval must be rejected before creating illegal dir.
    wh = HistoricalWarehouse(base_dir=tmp_path / "wh")
    with pytest.raises(ValueError, match="Ambiguous numeric bar interval"):
        wh._interval_key("3")
    assert wh._interval_key("3m") == "3m"
    assert wh._interval_key("5") == "5m"

    # 2. Multi-week gap (>10 days) buckets into EQUITY_GAP_DRIFT, 1-day jump stays EQUITY_SPLIT_OR_ANOMALY.
    db_p = tmp_path / "eod.db"
    conn = sqlite3.connect(str(db_p))
    conn.execute(
        "CREATE TABLE ohlcv_daily (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)"
    )
    conn.executemany(
        "INSERT INTO ohlcv_daily VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("GAPPEDCO", "2026-10-15", 100.0, 102.0, 99.0, 100.0, 1000.0),
            ("GAPPEDCO", "2026-12-23", 150.0, 152.0, 148.0, 150.0, 1000.0),
            ("SPLITCO", "2026-12-23", 900.0, 910.0, 890.0, 900.0, 1000.0),
            ("SPLITCO", "2026-12-24", 300.0, 305.0, 295.0, 300.0, 3000.0),
        ],
    )
    conn.commit()
    conn.close()

    rep = audit_eod_quality(since_date="2026-01-01", expected_date="2026-12-24", db_path=db_p)
    assert rep["jump_buckets"]["EQUITY_GAP_DRIFT"] == 1
    assert rep["jump_buckets"]["EQUITY_SPLIT_OR_ANOMALY"] == 1
    assert rep["equity_jump_samples"][0]["symbol"] == "SPLITCO"
    assert rep["equity_jump_samples"][0]["gap_days"] == 1


def test_data_health_contract_surfaces_ncl_staleness_digest() -> None:
    from engine.data_health_contract import format_data_health_alert_digest

    digest = format_data_health_alert_digest(
        {
            "diagnostics": {
                "upcoming_deadlines": [],
                "scheduled_fno_changes": {
                    "exclusions": [],
                    "additions": [
                        {"symbol": "GESHIP", "effective_date": "2027-01-27", "days_remaining": 3}
                    ],
                },
                "ncl_exposure_margin": {
                    "status": "REFRESH_DUE",
                    "effective_date": "2027-01-01",
                    "age_days": 33,
                },
            }
        },
        max_days=7,
    )
    assert digest is not None
    assert "NCL_MARGIN" in digest
    assert "REFRESH_DUE" in digest
    assert "F&O ADD GESHIP" in digest


def test_quarantine_zero_volume_spike_bars_archives_only_zero_vol(tmp_path) -> None:
    import sqlite3

    from engine.eod_quarantine import quarantine_zero_volume_spike_bars

    db_p = tmp_path / "eod_q.db"
    conn = sqlite3.connect(str(db_p))
    conn.execute(
        "CREATE TABLE ohlcv_daily (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, source TEXT)"
    )
    conn.execute(
        "CREATE TABLE symbol_meta (symbol TEXT PRIMARY KEY, last_date TEXT, bar_count INT, last_close REAL, updated_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO ohlcv_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("BLSE", "2026-09-11", 156.0, 158.0, 154.0, 156.4, 500000, "YF"),
            ("BLSE", "2026-09-14", 312.8, 312.8, 312.8, 312.8, 0, "YF"),
            ("BLSE", "2026-09-15", 156.0, 157.0, 154.0, 155.1, 600000, "YF"),
            # Real traded spike must NOT be removed
            ("REALCO", "2026-09-11", 100.0, 101.0, 99.0, 100.0, 100000, "NSE"),
            ("REALCO", "2026-09-14", 200.0, 205.0, 195.0, 200.0, 50000, "NSE"),
            ("REALCO", "2026-09-15", 100.0, 101.0, 99.0, 100.0, 100000, "NSE"),
        ],
    )
    conn.commit()
    conn.close()

    res = quarantine_zero_volume_spike_bars(db_path=db_p)
    assert res["status"] == "OK"
    assert res["removed_count"] == 1
    assert res["bars"][0]["symbol"] == "BLSE"

    conn2 = sqlite3.connect(str(db_p))
    left = conn2.execute("SELECT symbol, date FROM ohlcv_daily ORDER BY symbol, date").fetchall()
    q_rows = conn2.execute(
        "SELECT symbol, trade_date, reason FROM eod_data_quality_quarantine"
    ).fetchall()
    conn2.close()
    assert ("BLSE", "2026-09-14") not in left
    assert ("REALCO", "2026-09-14") in left
    assert q_rows == [("BLSE", "2026-09-14", "ZERO_VOL_ISOLATED_SPIKE")]


def test_flattrade_transient_searchscrip_error_does_not_poison_future_cache(monkeypatch) -> None:
    from brokers.flattrade import _CACHE_LOCK, _FLATTRADE_FUT_TSYM_CACHE, FlattradeAPI

    brk = FlattradeAPI.__new__(FlattradeAPI)
    brk.user_id = "U1"
    brk._token = "TOK"
    calls = 0

    def _fake_post(endpoint, payload, authenticated=True):
        nonlocal calls
        if endpoint == "SearchScrip":
            calls += 1
            if calls == 1:
                raise ConnectionResetError("[WinError 10054] remote host closed")
            return {"stat": "Ok", "values": [{"tsym": "NIFTY27JANFUT"}]}
        if endpoint == "GetOptionChain":
            return {"stat": "Ok", "values": []}
        return {"stat": "Ok"}

    monkeypatch.setattr(brk, "_post", _fake_post)
    monkeypatch.setattr(brk, "get_quote", lambda syms: {})

    with _CACHE_LOCK:
        _FLATTRADE_FUT_TSYM_CACHE.clear()
    try:
        assert brk.get_options_chain("NIFTY") == []
        # First transient failure must NOT poison the 1h cache
        brk.get_options_chain("NIFTY")
        assert calls == 2
        with _CACHE_LOCK:
            cached = [v[0] for k, v in _FLATTRADE_FUT_TSYM_CACHE.items() if k[1] == "NIFTY"]
        assert cached == ["NIFTY27JANFUT"]
    finally:
        with _CACHE_LOCK:
            _FLATTRADE_FUT_TSYM_CACHE.clear()


def test_level_state_machine_option_tape_uses_options_segment_and_log_label(caplog) -> None:
    import logging

    import numpy as np
    import pandas as pd

    from engine.level_state_machine import (
        evaluate_symbol_stage,
        evaluate_unified_obstruction_gate,
    )

    idx = pd.date_range("2027-01-01 09:15", periods=40, freq="5min")
    base = np.linspace(1400.0, 1445.0, 40)
    df = pd.DataFrame(
        {
            "open": base - 1.0,
            "high": base + 3.0,
            "low": base - 3.0,
            "close": base,
            "volume": np.full(40, 2000.0),
        },
        index=idx,
    )
    st = evaluate_symbol_stage(
        "MIDCPNIFTY",
        df,
        segment="OPTIONS",
        lot_size=120,
        log_label="MIDCPNIFTY27JAN14000CE",
    )
    assert st is not None
    assert st.asset_class == "OPTION"

    with caplog.at_level(logging.INFO, logger="engine.level_state_machine"):
        gate = evaluate_unified_obstruction_gate(
            symbol="MIDCPNIFTY",
            direction="BULLISH",
            entry_price=1440.9,
            stop_loss=1420.0,
            target_price=1490.0,
            explicit_barriers=[1445.0],
            lot_size=120,
            segment="OPTIONS",
            min_net_rr=1.8,
            log_label="MIDCPNIFTY27JAN14000CE",
        )
    assert gate["vetoed"] is True
    assert any("MIDCPNIFTY27JAN14000CE" in rec.message for rec in caplog.records)
    assert not any("[LevelStateMachine] MIDCPNIFTY " in rec.message for rec in caplog.records)
