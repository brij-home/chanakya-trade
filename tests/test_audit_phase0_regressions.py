"""Regression tests for Phase 0 surgical fixes from the Dec 24, 2026 live system audit."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import MagicMock

from config.constants import IST
from engine.alert_model import AutoAlert
from engine.market_dynamics_governor import MarketDynamicsGovernor
from engine.observability import ObservabilityRegistry
from engine.reconciliation import reconcile_ledger


def _make_alert(**overrides) -> AutoAlert:
    defaults = dict(
        alert_id="aa-phase0-test-01",
        symbol="BANKNIFTY",
        exchange="NSE",
        direction="NEUTRAL",
        alert_type="DEFINED_RISK_NEUTRAL",
        stage="IGNITED",
        headline="Neutral Iron Fly",
        summary="Test defined-risk neutral spread",
        ltp=100.0,
        trigger_level=100.0,
        stop_loss=150.0,
        target_level=0.1,
        confidence=75,
        time_horizon="INTRADAY",
        is_live=True,
        environment="LIVE",
    )
    defaults.update(overrides)
    return AutoAlert(**defaults)


def test_f01_defined_risk_neutral_index_not_vetoed_as_cash_equity(monkeypatch):
    """DEFINED_RISK_NEUTRAL index options must never hit the cash-equity 20% circuit veto."""
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    alert = _make_alert(symbol="BANKNIFTY", alert_type="DEFINED_RISK_NEUTRAL", direction="NEUTRAL")
    is_valid, reason = alert.validate_data_integrity()
    assert "Circuit Limit Violation" not in reason
    assert is_valid is True

    nifty_alert = _make_alert(
        alert_id="aa-phase0-test-02",
        symbol="NIFTY",
        alert_type="IRON_CONDOR",
        direction="NEUTRAL",
    )
    ok_nifty, reason_nifty = nifty_alert.validate_data_integrity()
    assert "Circuit Limit Violation" not in reason_nifty
    assert ok_nifty is True


def test_f01_real_cash_equity_still_vetoed_over_25pct(monkeypatch):
    """Genuine intraday cash equity setups >25% must remain blocked."""
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    eq_alert = _make_alert(
        alert_id="aa-phase0-test-03",
        symbol="TATASTEEL",
        alert_type="ORB_BREAKOUT",
        direction="BULLISH",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=147.0,
        target_level=200.0,
    )
    ok, reason = eq_alert.validate_data_integrity()
    assert ok is False
    assert "Circuit Limit Violation" in reason


def test_f02_api_reconciliation_missing_cash_fails_closed(monkeypatch):
    """Missing broker cash keys must return UNAVAILABLE rather than coercing to 0.0."""
    from web.routers import orders_api

    fake_broker = MagicMock()
    fake_broker.account_id = "TEST_ACC"
    fake_broker.name = "fyers"
    fake_broker.get_positions.return_value = []
    fake_broker.get_funds.return_value = {}  # Missing available_cash & net!

    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: fake_broker)
    monkeypatch.setattr("engine.order_lifecycle.sync_execution_orders", lambda: None)
    monkeypatch.setattr(
        "engine.order_lifecycle.get_internal_ledger_snapshot",
        lambda acc: {"positions": [], "cash": 0.0, "data_quality_status": "AVAILABLE"},
    )

    resp = asyncio.run(orders_api.api_reconciliation())
    import json

    body = json.loads(resp.body.decode("utf-8"))
    assert body["status"] == "UNAVAILABLE"
    assert body["allow_trading"] is False
    assert body["is_reconciled"] is False


def test_f05_ws_ticks_do_not_dilute_rest_error_rate():
    """Streaming ticks must update liveness without inflating REST total_requests or clearing REST errors."""
    reg = ObservabilityRegistry()
    reg.record_provider_error("flattrade")
    reg.record_provider_error("flattrade")
    for _ in range(100):
        reg.record_provider_tick("flattrade")

    health = reg.get_provider_health()["providers"]["flattrade"]
    assert health["total_ticks"] == 100
    assert health["total_requests"] == 2
    assert health["error_count"] == 2
    assert health["error_rate_pct"] == 100.0
    assert health["consecutive_errors"] == 2
    assert health["is_stale"] is False


def test_f06_governor_resolves_real_expiry_and_fails_closed_when_vix_missing():
    """Governor must activate EXPIRY_0DTE_GAMMA_UNPIN on real Thursday SENSEX expiry only, and fail closed without VIX."""
    gov = MarketDynamicsGovernor()
    gov.reset_for_testing(clear_vix=True)

    thu_sensex_exp = datetime(2026, 12, 24, 15, 0, tzinfo=IST)
    ctx_sensex = gov.get_calibration("SENSEX", as_of_time=thu_sensex_exp, vix_override=13.5)
    assert ctx_sensex.phase == "EXPIRY_0DTE_GAMMA_UNPIN"

    ctx_nifty_non_exp = gov.get_calibration("NIFTY", as_of_time=thu_sensex_exp, vix_override=13.5)
    assert ctx_nifty_non_exp.phase == "LATE_SESSION_EXTENSION"

    ctx_no_vix = gov.get_calibration("NIFTY", as_of_time=thu_sensex_exp, vix_override=0.0)
    assert ctx_no_vix.vix_unavailable is True
    assert ctx_no_vix.is_breakout_allowed is False
    assert ctx_no_vix.preferred_vehicle == "NO_TRADE_VIX_UNAVAILABLE"
    assert ctx_no_vix.atr_sl_multiplier == 1.0  # Never tightened to 0.8x floor


def test_f13_reconciliation_verdict_is_plain_text_no_emoji():
    """Machine JSON summary_verdict must use clean ASCII status tags (no mojibake emojis)."""
    rep_ok = reconcile_ledger([], [], internal_cash=50000.0, broker_cash=50000.0, broker_name="T")
    assert rep_ok.status == "COMPLETE"
    assert rep_ok.summary_verdict.startswith("[RECONCILED]")
    assert rep_ok.summary_verdict.isascii()

    rep_disp = reconcile_ledger([], [], internal_cash=50000.0, broker_cash=40000.0, broker_name="T")
    assert rep_disp.status == "DISPUTED"
    assert rep_disp.summary_verdict.startswith("[DISPUTED]")
    assert rep_disp.summary_verdict.isascii()
