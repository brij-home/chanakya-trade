"""Regression tests for today's (2027-01-01) operational incidents and RCA fixes."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from config.constants import IST
from engine.alert_scrutiny import AlertScrutinyAuditor
from engine.auto_alert_engine import AutoAlert
from engine.foundation_integrity import run_foundation_integrity_audit
from engine.iv_surface_core import (
    calculate_25delta_skew,
    extract_surface_inputs_from_chain,
)
from engine.iv_surface_store import record_iv_observation
from engine.market_dynamics_governor import MarketDynamicsGovernor
from market import yfinance_provider
from market.fyers_circuit_breaker import FyersCircuitBreaker
from market.oc_manager import OptionsChainManager


def test_yfinance_transient_network_error_never_blacklists_indices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_file = tmp_path / "delisted_symbols.json"
    monkeypatch.setattr(yfinance_provider, "_dead_ticker_persist_path", lambda: cache_file)
    monkeypatch.setattr(yfinance_provider, "_DEAD_TICKER_CACHE", {})

    assert yfinance_provider._is_transient_network_error(
        "Failed to perform, curl: (6) Could not resolve host: query2.finance.yahoo.com"
    )
    assert yfinance_provider._is_transient_network_error(
        "[Errno 11001] getaddrinfo failed - host not found"
    )
    assert yfinance_provider._is_never_delisted_index_ticker("^INDIAVIX")
    assert yfinance_provider._is_never_delisted_index_ticker("^NSEI")

    with (
        patch.object(
            yfinance_provider,
            "_yf_get_raw_quote",
            side_effect=ConnectionError("getaddrinfo failed - name not found"),
        )
        if hasattr(yfinance_provider, "_yf_get_raw_quote")
        else patch("yfinance.Ticker", side_effect=KeyError("host not found")),
    ):
        with pytest.raises(RuntimeError):
            yfinance_provider.yf_get_quote("INDIA VIX", exchange="NSE")
        with pytest.raises(RuntimeError):
            yfinance_provider.yf_get_quote("NIFTY", exchange="NSE")
        assert "^INDIAVIX" not in yfinance_provider._DEAD_TICKER_CACHE
        assert "^NSEI" not in yfinance_provider._DEAD_TICKER_CACHE

    # Pre-poisoned index tickers on disk must be filtered out on load
    cache_file.write_text(
        '{"^INDIAVIX": 9999999999.0, "^BSESN": 9999999999.0, "^NSEI": 9999999999.0, "^NSEBANK": 9999999999.0}',
        encoding="utf-8",
    )
    monkeypatch.setattr(yfinance_provider, "_DEAD_TICKER_CACHE", {})
    yfinance_provider._load_dead_ticker_cache_from_disk()
    assert yfinance_provider._DEAD_TICKER_CACHE == {}


def test_defined_risk_neutral_condor_uses_wing_width_risk_not_spot_ratio() -> None:
    auditor = AlertScrutinyAuditor(min_rr_ratio=1.3)
    spread_dict = {
        "strategy_name": "IRON_CONDOR",
        "legs": [
            {"option_type": "PE", "side": "SELL", "strike": 62700, "premium": 120.0},
            {"option_type": "PE", "side": "BUY", "strike": 62500, "premium": 40.0},
            {"option_type": "CE", "side": "SELL", "strike": 63100, "premium": 130.0},
            {"option_type": "CE", "side": "BUY", "strike": 63300, "premium": 31.55},
        ],
        "net_debit_or_credit": -5353.5,
        "max_profit": 5353.5,
        "max_loss": 646.5,
        "risk_reward_ratio": 8.28,
        "capital_required": 646.5,
    }
    alert = AutoAlert(
        alert_id="aa-defined-risk-neutral-banknifty-condor-20270101",
        alert_type="DEFINED_RISK_NEUTRAL",
        stage="ACTIONABLE",
        symbol="BANKNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="NEUTRAL",
        derivative_type="SPREAD",
        preferred_vehicle="DEFINED_RISK_SPREAD",
        time_horizon="INTRADAY",
        headline="BANKNIFTY Condor",
        summary="Defined risk condor",
        ltp=62933.45,
        underlying_spot=62933.45,
        trigger_level=62933.45,
        stop_loss=21.55,
        target_level=89.22,
        lot_size=30,
        is_live=True,
        environment="LIVE",
        metrics={
            "strategy": "IRON_CONDOR",
            "net_credit": 5353.5,
            "max_profit": 5353.5,
            "max_loss": 646.5,
            "risk_reward_ratio": 8.28,
            "margin_estimate": 646.5,
            "hedged_spread": spread_dict,
        },
        actionable_plan={
            "preferred_vehicle": "DEFINED_RISK_SPREAD",
            "hedged_spread": spread_dict,
        },
    )
    alert.hedged_spread = spread_dict
    passed, reason, _ = auditor.verify_tier1_sanity(alert)
    assert "tick noise threshold" not in reason
    assert passed is True, f"Expected condor to pass Tier-1 sanity, got: {reason}"


def test_iv_surface_guards_reject_expired_0dte_and_extreme_skew_slope(tmp_path: Path) -> None:
    assert calculate_25delta_skew(1.2, 0.05, 0.12) is None  # 9.58 -> rejected
    assert calculate_25delta_skew(0.18, 0.16, 0.15) == pytest.approx(0.1333, abs=1e-4)

    chain = [
        {"expiry": "2026-12-31", "strike": 82000, "option_type": "CE", "iv": 12.0, "delta": 0.5},
        {"expiry": "2026-12-31", "strike": 82000, "option_type": "PE", "iv": 12.0, "delta": -0.5},
        {"expiry": "2027-01-07", "strike": 82000, "option_type": "CE", "iv": 14.0, "delta": 0.5},
    ]
    post_close = datetime(2026, 12, 31, 20, 20, tzinfo=IST)
    res = extract_surface_inputs_from_chain(
        chain, 82000.0, as_of_date=post_close, underlying="SENSEX"
    )
    assert res["near_expiry"] == "2027-01-07"

    db_file = tmp_path / "iv_guard.db"
    snap = SimpleNamespace(
        symbol="SENSEX",
        status="AVAILABLE",
        atm_iv_30d=12.74,
        atm_iv_7d=12.74,
        skew_25d=8.5118,
        term_structure_slope=-62.12,
        near_dte=0,
        next_dte=7,
        realized_vol_20d=13.65,
        vrp=-0.91,
        near_expiry="2026-12-31",
        next_expiry="2027-01-07",
        source_provenance="LIVE_CHAIN",
        as_of="2026-12-31T14:00:00+05:30",
    )
    with (
        patch("engine.iv_surface_store._get_iv_db_path", return_value=db_file),
        patch("engine.iv_surface._get_iv_db_path", return_value=db_file),
        patch("engine.iv_surface_store._sync_iv_row_to_parquet") as mock_pq,
    ):
        assert record_iv_observation(snap, session_date="2026-12-31") is True
        pq_row = mock_pq.call_args[0][0]
        assert pq_row["skew_25d"] is None
        assert pq_row["term_structure_slope"] is None

    c = sqlite3.connect(db_file)
    skew_db, slope_db = c.execute(
        "SELECT skew_25d, term_structure_slope FROM iv_daily_surface"
    ).fetchone()
    c.close()
    assert skew_db is None
    assert slope_db is None

    # Post-close OC refresh must skip IV persistence
    ocm = OptionsChainManager()
    with (
        patch("market.calendar.is_market_open", return_value=False),
        patch("engine.iv_surface.record_iv_observation") as mock_rec,
    ):
        ocm._record_chain_iv_observation("SENSEX", chain)
        mock_rec.assert_not_called()


def test_fyers_circuit_breaker_logs_trip_only_on_transition(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cb = FyersCircuitBreaker(failure_threshold=2, cooldown_sec=60.0)
    with caplog.at_level(logging.ERROR, logger="market.fyers_circuit_breaker"):
        cb.record_failure(status_code=-99, error_message="err1", plane="DATA_QUOTES")
        cb.record_failure(status_code=-99, error_message="err2", plane="DATA_QUOTES")
        cb.record_failure(status_code=-99, error_message="err3", plane="DATA_QUOTES")
        cb.record_failure(status_code=-99, error_message="err4", plane="DATA_QUOTES")
    trip_logs = [r for r in caplog.records if "TRIPPED!" in r.message]
    assert len(trip_logs) == 1


def test_sqlite_alert_store_skips_unchanged_updated_at_rewrite(tmp_path: Path) -> None:
    from engine.sqlite_store import SQLiteAlertStore

    store = SQLiteAlertStore(db_path=tmp_path / "alerts.db")
    base = {
        "alert_id": "aa-index-call-setup-nifty-ce-25000-0915-20261216",
        "symbol": "NIFTY",
        "exchange": "NFO",
        "segment": "FNO_INDEX",
        "alert_type": "INDEX_CALL_SETUP",
        "stage": "EXPIRED",
        "direction": "BULLISH",
        "ltp": 100.0,
        "trigger_level": 100.0,
        "target_level": 150.0,
        "stop_loss": 80.0,
        "confidence": 85.0,
        "is_invalidated": True,
        "created_at": "2026-12-16 09:20:00 IST",
    }
    store.save_alerts_batch([base])
    c = sqlite3.connect(tmp_path / "alerts.db")
    c.execute("UPDATE alerts SET updated_at = '2026-12-16 15:45:00 IST'")
    c.commit()
    c.close()

    # Identical payload must NOT rewrite updated_at
    store.save_alerts_batch([base])
    c = sqlite3.connect(tmp_path / "alerts.db")
    ts_same = c.execute("SELECT updated_at FROM alerts").fetchone()[0]
    c.close()
    assert ts_same == "2026-12-16 15:45:00 IST"

    # Genuine state change MUST advance updated_at
    changed = {**base, "ltp": 105.0}
    store.save_alerts_batch([changed])
    c = sqlite3.connect(tmp_path / "alerts.db")
    ts_new = c.execute("SELECT updated_at FROM alerts").fetchone()[0]
    c.close()
    assert ts_new != "2026-12-16 15:45:00 IST"


def test_market_dynamics_diagnostics_reports_live_vix_provenance() -> None:
    gov = MarketDynamicsGovernor()
    import time as _t

    with gov._lock:
        gov._vix_cache = (_t.time(), 13.34)
        gov._reset_seeded = False
    diag = gov.get_diagnostics()
    assert diag["sample_index_calibration"]["vix_provenance"] == "LIVE"
    assert diag["sample_index_calibration"]["vix_value"] == 13.34


def test_foundation_integrity_checks_ok_and_extreme_iv_flag(tmp_path: Path) -> None:
    from tests.test_foundation_integrity import _mk_clean_data_root

    root = _mk_clean_data_root(tmp_path)
    rep = run_foundation_integrity_audit(root)
    assert rep["checks_ok"] == 7 and rep["checks_total"] == 8  # warehouse dir absent -> MISSING
    (root / "warehouse").mkdir()
    rep_full = run_foundation_integrity_audit(root)
    assert rep_full["checks_ok"] == rep_full["checks_total"] == 8

    # Inject extreme skew outlier -> P2 IV_EXTREME_SKEW_OR_SLOPE
    c = sqlite3.connect(root / "iv_history.db")
    c.execute(
        "INSERT INTO iv_daily_surface VALUES "
        "('SENSEX','2026-12-31',12.74,8.5118,0,7,12.74,-62.12,13.6,-0.9,'2026-12-31','2027-01-07','LIVE_CHAIN','2026-12-31T20:20:00+05:30')"
    )
    c.commit()
    c.close()
    rep2 = run_foundation_integrity_audit(root)
    assert "IV_EXTREME_SKEW_OR_SLOPE" in {i["code"] for i in rep2["issues"]}


def test_credit_condor_ssot_payoff_across_router_dossier_fallback_and_arbitrator() -> None:
    from engine.alert_scrutiny import ScrutinyResult
    from engine.council_arbitrator import _score_alert
    from engine.free_index_router import FreeIndexRouter
    from engine.options_hedging import resolve_credit_spread_payoff
    from engine.pipeline.scrutiny_dossier import (
        build_scrutiny_prompt,
        compile_predatory_pipeline_dossier,
    )
    from engine.pipeline.scrutiny_fallbacks import generate_quantitative_fallback

    spread_dict = {
        "strategy_name": "IRON_CONDOR",
        "net_debit_or_credit": -5353.5,
        "max_profit": 5353.5,
        "max_loss": 646.5,
        "risk_reward_ratio": 8.28,
        "capital_required": 646.5,
    }
    alert = AutoAlert(
        alert_id="aa-defined-risk-neutral-nifty-condor-20270101",
        alert_type="DEFINED_RISK_NEUTRAL",
        stage="ACTIONABLE",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="NEUTRAL",
        derivative_type="SPREAD",
        preferred_vehicle="DEFINED_RISK_SPREAD",
        time_horizon="INTRADAY",
        headline="NIFTY Condor",
        summary="Defined risk condor",
        ltp=25232.0,
        underlying_spot=25232.0,
        trigger_level=25232.0,
        stop_loss=21.55,
        target_level=89.22,
        lot_size=65,
        confidence=85,
        is_live=True,
        environment="LIVE",
        metrics={
            "strategy": "IRON_CONDOR",
            "net_credit": 5353.5,
            "max_profit": 5353.5,
            "max_loss": 646.5,
            "risk_reward_ratio": 8.28,
            "hedged_spread": spread_dict,
        },
        actionable_plan={"preferred_vehicle": "DEFINED_RISK_SPREAD", "hedged_spread": spread_dict},
    )
    alert.hedged_spread = spread_dict

    payoff = resolve_credit_spread_payoff(alert)
    assert payoff is not None
    assert payoff["wing_risk_pct"] == pytest.approx(10.78, abs=0.05)
    assert payoff["rr_ratio"] == pytest.approx(8.28, abs=0.01)

    router = FreeIndexRouter()
    with (
        patch.object(router, "is_enabled", return_value=True),
        patch.object(router, "get_chat_id", return_value="-100123456"),
    ):
        assert router.is_candidate(alert) is True

    auditor = AlertScrutinyAuditor(min_rr_ratio=1.3)
    dossier = compile_predatory_pipeline_dossier(alert, {})
    assert dossier is not None
    prompt = build_scrutiny_prompt(auditor, alert)
    assert "25210" not in prompt
    assert "1:8.28" in prompt

    fb = generate_quantitative_fallback(alert, {}, result_cls=ScrutinyResult)
    assert fb.score >= 85

    # Arbitrator must credit the spread's real capped R:R (6.0 -> +8 bonus) rather than fake spot R:R (~1.0 -> -8 penalty)
    import copy

    spot_only = copy.copy(alert)
    spot_only.metrics = {}
    spot_only.actionable_plan = {}
    spot_only.derivative_type = "EQ"
    spot_only.alert_type = "RANGE"
    spot_only.hedged_spread = None
    assert _score_alert(alert) > _score_alert(spot_only) + 15.0


def test_ws_subscription_demotes_stale_exposure_when_explicitly_reconciled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from market import ws_subscription_manager as mod

    cache_p = tmp_path / "ws_subs.json"
    monkeypatch.setattr(mod, "_get_cache_path", lambda: cache_p)
    monkeypatch.setattr(mod, "CORE_BASE_SYMBOLS", ["NSE:NIFTY50-INDEX"])
    monkeypatch.setattr(mod, "is_contract_expired", lambda *a, **kw: False)
    cache_p.write_text(
        '{"core":["NSE:SYRMA-EQ","NSE:TCS-EQ"],"dynamic":[],'
        '"purposes":{"NSE:SYRMA-EQ":"EXPOSURE","NSE:TCS-EQ":"EXPOSURE"}}',
        encoding="utf-8",
    )
    mgr = mod.WsSubscriptionManager()
    # Explicit reconciled exposure list has only TCS -> SYRMA must demote off EXPOSURE
    purposes = mgr.reconcile_subscription_purposes(active_exposure_symbols=["NSE:TCS-EQ"])
    assert purposes["NSE:TCS-EQ"] == "EXPOSURE"
    assert purposes["NSE:SYRMA-EQ"] != "EXPOSURE"


def test_foundation_remediation_nulls_extreme_iv_skew_non_destructively(tmp_path: Path) -> None:
    from engine.foundation_remediation import apply_foundation_remediation
    from tests.test_foundation_integrity import _mk_clean_data_root

    root = _mk_clean_data_root(tmp_path)
    c = sqlite3.connect(root / "iv_history.db")
    c.execute(
        "INSERT INTO iv_daily_surface VALUES "
        "('SENSEX','2026-12-31',12.74,8.5118,0,7,12.74,-62.12,13.6,-0.9,'2026-12-31','2027-01-07','LIVE_CHAIN','2026-12-31T20:20:00+05:30')"
    )
    c.commit()
    c.close()

    res = apply_foundation_remediation(root, offline_confirmed=True, create_backup=False)
    assert res["nulled_iv_extreme_rows"] == 1

    c = sqlite3.connect(root / "iv_history.db")
    row = c.execute(
        "SELECT atm_iv_30d, skew_25d, term_structure_slope FROM iv_daily_surface WHERE symbol='SENSEX'"
    ).fetchone()
    q_cnt = c.execute(
        "SELECT COUNT(*) FROM iv_daily_surface_quarantine WHERE quarantine_reason='EXTREME_SKEW_OR_SLOPE_NULLED'"
    ).fetchone()[0]
    c.close()
    assert row == (12.74, None, None)
    assert q_cnt == 1


def test_compact_lake_respects_active_compact_lock(tmp_path: Path) -> None:
    import duckdb
    from scripts.compact_lake import _release_dir_lock, _try_acquire_dir_lock, compact_parquet_dir

    d = tmp_path / "NIFTY"
    d.mkdir()
    con = duckdb.connect(":memory:")
    con.execute(f"COPY (SELECT 1 AS a) TO '{(d / 'p1.parquet').as_posix()}' (FORMAT PARQUET)")
    con.execute(f"COPY (SELECT 2 AS a) TO '{(d / 'p2.parquet').as_posix()}' (FORMAT PARQUET)")
    con.close()

    held = _try_acquire_dir_lock(d)
    assert held is not None
    try:
        skipped = compact_parquet_dir(d, execute=True)
        assert skipped["action"] == "skip_locked"
    finally:
        _release_dir_lock(held, d)

    done = compact_parquet_dir(d, execute=True)
    assert done["files_before"] == 2 and done["files_after"] == 1 and done["rows_verified"] == 2
