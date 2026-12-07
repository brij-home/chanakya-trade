"""
Regression tests for live telemetry/incident fixes (2026-12-07):
  1. `market.quotes.get_quote(..., ws_only=True)` cache probe misses do not breach `quote_fetch` SLO.
  2. `engine.alert_outcomes.record_terminal_forward_outcome` skips duplicate terminal replays idempotently.
  3. `engine.pullback_level_resolver.resolve_pullback_entry` bounds option pullback discount (>= 70% of premium).
  4. `engine.outbox_worker.OutboxWorker` logs intentional pre-dispatch revalidation holds at WARNING, not ERROR.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from engine.alert_model import AutoAlert
from engine.detector_circuit_breaker import DetectorCircuitBreaker


def test_ws_only_quote_miss_does_not_record_slo_failure(monkeypatch):
    from engine.observability import get_registry
    from market import quotes as q_mod

    reg = get_registry()
    reg.clear_metrics()

    monkeypatch.setattr(q_mod, "_ws_quotes", lambda *a, **kw: {})
    monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **kw: True)
    with q_mod._quote_cache_lock:
        q_mod._QUOTE_CACHE.clear()

    res = q_mod.get_quote("NSE:RELIANCE", ws_only=True)
    assert res == {}
    rep = reg.get_slo_report(journey_id="quote_fetch")
    assert "quote_fetch" not in rep.get("journeys", {})

    # Non-ws_only miss still records QUOTE_UNAVAILABLE failure
    fake_broker = MagicMock()
    fake_broker._is_mock = False
    fake_broker.get_quote.return_value = {}
    monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
    monkeypatch.setattr("brokers.session.get_data_broker", lambda: fake_broker)
    monkeypatch.setattr("brokers.session.get_all_brokers", lambda: {"fyers": fake_broker})
    monkeypatch.setattr(q_mod, "_yf_fallback_quotes", lambda *a, **kw: {})
    res2 = q_mod.get_quote("NSE:RELIANCE", ws_only=False)
    assert res2 == {}
    rep2 = reg.get_slo_report(journey_id="quote_fetch")
    assert rep2["journeys"]["quote_fetch"]["availability_pct"] == 0.0


def test_record_terminal_forward_outcome_idempotent_on_duplicate_invalidation(
    tmp_path, monkeypatch
):
    from engine.alert_outcomes import TerminalForwardOutcome, record_terminal_forward_outcome

    breaker = DetectorCircuitBreaker(
        ledger_file=tmp_path / "breaker.json", rolling_window=10, min_samples=4
    )
    monkeypatch.setattr("engine.detector_circuit_breaker.detector_circuit_breaker", breaker)

    alert = AutoAlert(
        alert_id="aa-smt-sweep-nifty-pe-20261207",
        alert_type="SMT_SWEEP",
        stage="INVALIDATED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="Test",
        summary="Test",
        ltp=100.0,
        trigger_level=100.0,
        stop_loss=90.0,
        target_level=130.0,
        is_live=True,
        environment="LIVE",
    )

    out1 = TerminalForwardOutcome(
        entry_price=100.0,
        initial_stop_loss=90.0,
        exit_price=97.8,
        pnl_points=-2.2,
        pnl_pct=-2.2,
        realized_r=0.1234,
        outcome_mode="BLENDED_TRANCHE",
    )
    out2 = TerminalForwardOutcome(
        entry_price=100.0,
        initial_stop_loss=90.0,
        exit_price=97.7,
        pnl_points=-2.3,
        pnl_pct=-2.3,
        realized_r=0.1183,
        outcome_mode="BLENDED_TRANCHE",
    )

    record_terminal_forward_outcome(alert, out1, event="INVALIDATED")
    # Second concurrent invalidation with slightly different tick price must not raise/conflict
    record_terminal_forward_outcome(alert, out2, event="INVALIDATED")
    assert breaker.has_recorded_outcome(alert.alert_id, "SMT_SWEEP") is True
    assert breaker.get_metrics("SMT_SWEEP").sample_count == 1


def test_pullback_level_resolver_caps_option_discount(monkeypatch):
    from engine.pullback_level_resolver import resolve_pullback_entry

    fake_opt = SimpleNamespace(
        contract_symbol="NSE:KPITTECH26DEC540CE",
        entry_premium=29.8,
        sl_premium=22.0,
        t1_premium=45.0,
        t2_premium=60.0,
        delta=0.5,
        is_estimated=False,
    )
    monkeypatch.setattr(
        "engine.pullback_level_resolver.resolve_option_contract", lambda *a, **kw: fake_opt
    )

    # Spot far above VWAP (large spot_discount) must not collapse opt_entry_limit below 70% of 29.8
    plan = resolve_pullback_entry(
        symbol="KPITTECH",
        direction="BULLISH",
        spot=600.0,
        vwap=540.0,
        prefer_options=True,
        require_listed_contract=True,
    )
    assert plan.opt_entry_limit is not None
    assert plan.opt_entry_limit >= round(29.8 * 0.70, 2)


def test_outbox_worker_logs_pre_dispatch_hold_as_warning_not_error(monkeypatch, caplog):
    from engine.outbox_worker import OutboxWorker

    chased_alert = AutoAlert(
        alert_id="aa-outbox-hold-log-test",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        contract_symbol="NIFTY26DEC24500CE",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="Chased test",
        summary="Chased test",
        ltp=150.0,
        trigger_level=150.0,
        target_level=220.0,
        stop_loss=120.0,
        no_chase_boundary=155.0,
        is_live=True,
        environment="LIVE",
    )
    monkeypatch.setattr(
        "engine.auto_alert_engine.auto_alert_engine.get_alert_by_id", lambda aid: chased_alert
    )
    monkeypatch.setattr("market.quotes.get_quote", lambda *a, **kw: {"ltp": 170.0})

    worker = OutboxWorker(store=MagicMock())
    with caplog.at_level(logging.WARNING, logger="engine.outbox_worker"):
        with pytest.raises(RuntimeError, match="Pre-dispatch revalidation held"):
            worker.dispatch_channel_entry(
                {"channel": "TELEGRAM", "payload": {"alert_id": chased_alert.alert_id}}
            )

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert errors == []
    assert any("Pre-dispatch revalidation held" in r.message for r in warnings)
