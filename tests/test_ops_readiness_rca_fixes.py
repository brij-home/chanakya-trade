"""Regression tests for Dec 31, 2026 operational readiness RCA fixes."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.constants import IST
from market.yfinance_provider import extract_fast_info_prev_close


class _ExplodingPreviousCloseInfo:
    """Mimics yfinance futures fast_info where previous_close triggers period=5d error."""

    def __init__(self, regular_prev: float | None, fallback_prev: float | None = None):
        self.regular_market_previous_close = regular_prev
        self._fallback_prev = fallback_prev
        self.previous_close_accessed = False

    def get(self, key: str, default=None):
        if key == "regularMarketPreviousClose":
            return self.regular_market_previous_close
        if key == "previousClose":
            self.previous_close_accessed = True
            return self._fallback_prev
        return default

    @property
    def previous_close(self):
        self.previous_close_accessed = True
        return self._fallback_prev


def test_extract_fast_info_prev_close_prefers_regular_market_prev_close():
    info = _ExplodingPreviousCloseInfo(regular_prev=3564.20, fallback_prev=None)
    assert extract_fast_info_prev_close(info) == 3564.20
    assert info.previous_close_accessed is False


def test_extract_fast_info_prev_close_falls_back_when_regular_missing():
    info = _ExplodingPreviousCloseInfo(regular_prev=None, fallback_prev=100.5)
    assert extract_fast_info_prev_close(info) == 100.5
    assert info.previous_close_accessed is True


def test_extract_fast_info_prev_close_handles_none_and_zero():
    assert extract_fast_info_prev_close(None) == 0.0
    assert (
        extract_fast_info_prev_close({"regularMarketPreviousClose": 0, "previousClose": None})
        == 0.0
    )


def test_ticker_stream_backs_off_on_macro_failure(monkeypatch):
    from market import ticker_stream as ts_mod

    stream = ts_mod.MarketTickerStream()
    monkeypatch.setattr(stream, "_notify_listeners", lambda: None)
    monkeypatch.setattr(ts_mod, "compute_ribbon_tickers", lambda: [])

    calls = {"n": 0}

    def _boom(**kwargs):
        calls["n"] += 1
        raise RuntimeError("transient yahoo outage")

    import market.global_macro as gm_mod

    monkeypatch.setattr(gm_mod, "fetch_global_macro_report", _boom)

    stream.refresh_indices_sync(force_ribbon=False)
    assert calls["n"] == 1
    assert stream._macro_fail_streak == 1
    assert stream._macro_backoff_until > 0.0

    # Immediate retry must be suppressed by backoff
    stream.refresh_indices_sync(force_ribbon=False)
    assert calls["n"] == 1

    # Once backoff expires and call succeeds, streak resets
    stream._macro_backoff_until = 0.0
    monkeypatch.setattr(gm_mod, "fetch_global_macro_report", lambda **kw: SimpleNamespace(items={}))
    stream.refresh_indices_sync(force_ribbon=False)
    assert stream._macro_fail_streak == 0
    assert stream._macro_backoff_until == 0.0


def test_udiff_sync_records_segment_error_summary(monkeypatch):
    from engine.data_sync_scheduler import DataSyncScheduler
    import data.exchange_udiff_sync as udiff_mod
    import market.calendar as cal_mod

    monkeypatch.setattr(cal_mod, "is_trading_day", lambda d, exchange="NSE": True)

    class _FakeSync:
        def sync_all(self, date_str):
            return {
                "nse_cm": SimpleNamespace(status="OK", rows_written=2500, errors=[]),
                "nse_fo": SimpleNamespace(
                    status="UNAVAILABLE", rows_written=0, errors=["404 Not Found"]
                ),
            }

        def sync_missing_recent_dates(self, **kwargs):
            return {}

    monkeypatch.setattr(udiff_mod, "ExchangeUDiFFSync", _FakeSync)

    recorded = {}
    sched = DataSyncScheduler()
    monkeypatch.setattr(
        sched,
        "_record_run",
        lambda job, dt, st, **kw: recorded.update({"job": job, "status": st, **kw}),
    )

    out = sched.sync_daily_udiff_bhavcopy(force=True)
    assert out["status"] == "PARTIAL"
    assert recorded["status"] == "PARTIAL"
    assert recorded["rows_failed"] == 1
    assert "nse_fo:UNAVAILABLE(404 Not Found)" in recorded["error_summary"]


def test_fyers_budget_merges_split_compute_ws_diagnostics(monkeypatch):
    from web.routers.system_health_router import router
    import config.runtime_profile as rp_mod
    import engine.compute_telemetry as ct_mod
    import market.fyers_circuit_breaker as cb_mod
    import market.fyers_rate_gate as rg_mod
    import market.vwap_session_cache as vw_mod
    import market.ws_subscription_manager as ws_mod

    monkeypatch.setattr(rp_mod, "get_process_role", lambda: "control")
    monkeypatch.setattr(
        rg_mod, "get_fyers_rate_gate", lambda: SimpleNamespace(get_diagnostics=lambda: {})
    )
    monkeypatch.setattr(
        cb_mod,
        "get_fyers_circuit_breaker",
        lambda: SimpleNamespace(get_diagnostics=lambda: {"is_tripped": False}),
    )
    monkeypatch.setattr(
        vw_mod, "get_vwap_session_cache", lambda: SimpleNamespace(get_cached_count=lambda: 0)
    )

    fake_ws = MagicMock()
    fake_ws._max_subscriptions = 4999
    fake_ws.get_all_desired_subscriptions.return_value = ["NSE:NIFTY50-INDEX"]
    fake_ws.get_diagnostics.return_value = {
        "core_count": 1,
        "dynamic_count": 0,
        "utilization_pct": 0.0,
    }
    monkeypatch.setattr(ws_mod, "get_ws_subscription_manager", lambda: fake_ws)

    monkeypatch.setattr(
        ct_mod,
        "read_fresh_compute_telemetry",
        lambda: {
            "pid": 99999,
            "age_sec": 0.4,
            "rate_gate": {},
            "circuit_breaker": {"is_tripped": False},
            "vwap_cached_count": 12,
            "ws_diagnostics": {
                "max_capacity": 4999,
                "total_subscribed": 334,
                "core_count": 321,
                "dynamic_count": 13,
                "utilization_pct": 6.7,
                "by_purpose": {"OPTION_GRID": 300, "INDEX": 16},
                "recent_symbols": ["NSE:NIFTY50-INDEX"],
                "retained_out_of_scope_symbols": [],
            },
        },
    )
    monkeypatch.setattr(ct_mod, "merge_rate_gate_diagnostics", lambda a, b: a)
    monkeypatch.setattr(ct_mod, "merge_circuit_breaker_diagnostics", lambda a, b: a)

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    resp = client.get("/api/diagnostics/fyers-budget")
    assert resp.status_code == 200
    ws_out = resp.json()["websocket_subscriptions"]
    assert ws_out["total_count"] == 334
    assert ws_out["core_count"] == 321
    assert ws_out["dynamic_count"] == 13
    assert ws_out["by_purpose"] == {"OPTION_GRID": 300, "INDEX": 16}
    assert ws_out["telemetry_source"] == "SPLIT_COMPUTE"
    assert resp.json()["vwap_session_cache"]["cached_symbols_count"] == 12
    assert datetime.now(IST).year >= 2026


def test_check_tick_warehouse_distinguishes_active_vs_stale_tmp(tmp_path, monkeypatch):
    import os
    import time
    from engine import data_health_contract as dhc

    wh_dir = tmp_path / "data" / "warehouse"
    wh_dir.mkdir(parents=True)
    # Create a fake file inside tmp_path by monkeypatching __file__
    monkeypatch.setattr(dhc, "__file__", str(tmp_path / "engine" / "data_health_contract.py"))

    active_tmp = wh_dir / "live.parquet.tmp"
    active_tmp.write_bytes(b"writing")
    res_active = dhc._check_tick_warehouse("20261231")
    assert res_active["status"] == "OK"
    assert res_active["active_tmp_files"] == 1
    assert res_active["stale_tmp_files"] == 0
    assert res_active["tmp_files"] == 0

    old_ts = time.time() - 120.0
    os.utime(active_tmp, (old_ts, old_ts))
    res_stale = dhc._check_tick_warehouse("20261231")
    assert res_stale["status"] == "WARN"
    assert res_stale["stale_tmp_files"] == 1
    assert res_stale["tmp_files"] == 1


def test_expired_fno_intraday_uses_30_day_chunks(monkeypatch):
    from datetime import datetime
    from brokers.fyers_parts import history as hist_mod
    from brokers.fyers_parts import transport as tr_mod

    seen_ranges = []

    class _FakeFyers:
        def fno_historical_data(self, payload):
            seen_ranges.append((payload["range_from"], payload["range_to"]))
            return {"s": "no_data"}

    class _Host(hist_mod.FyersHistoryMixin):
        def _get_fyers(self):
            return _FakeFyers()

    monkeypatch.setattr(
        tr_mod,
        "_facade_circuit_breaker",
        lambda: SimpleNamespace(
            is_tripped=lambda *a, **k: False, record_success=lambda *a, **k: None
        ),
    )
    monkeypatch.setattr(
        tr_mod,
        "_facade_rate_limiter",
        lambda: SimpleNamespace(acquire=lambda **k: True),
    )
    monkeypatch.setattr(tr_mod, "_call_sdk_read_with_transient_retry", lambda fn, **k: fn())

    rows = _Host().get_expired_fno_history(
        "NSE:NIFTY26DEC25000CE",
        exchange="NFO",
        interval="5m",
        from_date=datetime(2026, 10, 1, tzinfo=IST),
        to_date=datetime(2026, 12, 20, tzinfo=IST),
        include_oi=True,
        include_greeks=True,
    )
    assert rows == []
    # 81 calendar days with 30-day chunk cap -> 3 chunks (never 1 giant 90-day chunk)
    assert len(seen_ranges) == 3


def test_calibrate_index_option_risk_respects_scalp_max_risk_pct():
    from engine.detectors.index_option_common import calibrate_index_option_risk_and_targets

    # High ATR on 0DTE SENSEX would normally clamp to 30.0%, violating the 25.0% SCALP gate.
    res_scalp = calibrate_index_option_risk_and_targets(
        clean_sym="SENSEX",
        opt_ltp=200.0,
        sl_premium=160.0,
        t0_5_premium=236.0,
        t1_premium=280.0,
        t2_premium=340.0,
        t3_premium=420.0,
        opt_delta=0.60,
        vix_val=15.0,
        atr_5m=180.0,
        lot_sz=20,
        exchange="BFO",
        default_risk_pct=0.085,
        max_risk_pct=0.24,
    )
    risk_pct_scalp = (200.0 - res_scalp["sl_premium"]) / 200.0 * 100.0
    assert risk_pct_scalp <= 25.0

    # Default non-scalp callers keep the 30.0% ceiling unchanged.
    res_default = calibrate_index_option_risk_and_targets(
        clean_sym="SENSEX",
        opt_ltp=200.0,
        sl_premium=160.0,
        t0_5_premium=236.0,
        t1_premium=280.0,
        t2_premium=340.0,
        t3_premium=420.0,
        opt_delta=0.60,
        vix_val=15.0,
        atr_5m=180.0,
        lot_sz=20,
        exchange="BFO",
    )
    risk_pct_default = (200.0 - res_default["sl_premium"]) / 200.0 * 100.0
    assert risk_pct_default > 25.0 and risk_pct_default <= 30.1


def test_ws_reconcile_purposes_classifies_scheduled_fno_addition_as_context_cash(monkeypatch):
    from market import ws_subscription_manager as ws_mod

    monkeypatch.setattr(ws_mod, "allows_context_symbol", lambda s: False)
    mgr = ws_mod.WsSubscriptionManager()
    mgr._core_symbols = {"NSE:TMCV-EQ", "NSE:FAKEUNKNOWNZZZ-EQ"}
    mgr._dynamic_symbols = {}
    mgr._purposes = {}

    purposes = mgr.reconcile_subscription_purposes(active_exposure_symbols=[])
    assert purposes["NSE:TMCV-EQ"] == "CONTEXT_CASH"
    assert purposes["NSE:FAKEUNKNOWNZZZ-EQ"] == "UNKNOWN_LEGACY"


def test_long_put_option_target_3_always_expands_upward():
    from engine.alert_model import AutoAlert

    # Mimics SENSEX INDEX_PUT_SETUP where option_plan lacked t3_premium and
    # entry_price momentarily exceeded t2 premium on a PE buyer alert.
    alert = AutoAlert(
        alert_id="aa-test-pe-t3-20261231",
        symbol="SENSEX",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        exchange="BFO",
        headline="SENSEX PE setup",
        summary="Test PE target 3 monotonicity",
        direction="BEARISH",
        derivative_type="OPTION",
        ltp=240.0,
        trigger_level=240.0,
        stop_loss=180.0,
        target_level=280.0,
        actionable_plan={
            "action": "BUY PE",
            "target_2": "₹310.80",
            "option_plan": {"t1_premium": 280.0, "t2_premium": 310.80},
        },
    )
    # Even if entry_price is forced above t2, option buyer premiums expand upward.
    alert.trigger_level = 400.0
    assert alert.target_3 is not None
    assert alert.target_3 > 310.80


def test_defined_risk_neutral_condor_skips_spot_minus_credit_99pct_bug():
    from engine.alert_model import AutoAlert
    from engine.pipeline.gates.context import Tier1Context
    from engine.pipeline.gates.geometry_and_sl import run_geometry_and_sl_gates

    alert = AutoAlert(
        alert_id="aa-test-drn-bnf-20261231",
        symbol="BANKNIFTY",
        alert_type="DEFINED_RISK_NEUTRAL",
        stage="IGNITED",
        exchange="NFO",
        headline="BANKNIFTY Condor",
        summary="Test credit condor spread risk basis",
        direction="NEUTRAL",
        derivative_type="SPREAD",
        ltp=62536.0,
        trigger_level=62536.0,
        target_level=45.0,
        stop_loss=190.0,
        metrics={
            "net_credit": 1500.0,
            "max_loss": 5700.0,
            "risk_reward_ratio": 0.26,
            "hedged_spread": {"legs": [{"symbol": "A"}, {"symbol": "B"}]},
        },
        actionable_plan={
            "action": "EXECUTE_IRON_CONDOR",
            "preferred_vehicle": "DEFINED_RISK_SPREAD",
            "entry_price": 50.0,
            "stop_loss": 190.0,
            "hedged_spread": {"legs": [{"symbol": "A"}, {"symbol": "B"}]},
        },
    )
    ctx = Tier1Context(
        auditor=SimpleNamespace(max_intraday_risk_pct=8.0),
        alert=alert,
        clean_sym="BANKNIFTY",
        direction="NEUTRAL",
        flags={},
        is_index_sym=True,
        is_test_runner=True,
        ltp=62536.0,
        metrics_d=alert.metrics,
        raw_atype="DEFINED_RISK_NEUTRAL",
        sl=190.0,
        t1=45.0,
        underlying_idx="BANKNIFTY",
    )
    ok, reason, _flags = run_geometry_and_sl_gates(ctx)
    assert "99." not in reason
    assert ok is True or "Excessive stop-loss risk distance" not in reason


def test_promote_stage_accepts_setup_disqualified():
    from engine.alert_model import AutoAlert

    alert = AutoAlert(
        alert_id="aa-test-dq-stage-20261231",
        symbol="SENSEX",
        alert_type="INDEX_CALL_SETUP",
        stage="PRIMED",
        exchange="BFO",
        headline="SENSEX CE",
        summary="Test stage transition",
        direction="BULLISH",
        ltp=255.9,
        trigger_level=276.8,
        stop_loss=135.8,
        target_level=496.1,
    )
    assert alert.promote_stage("SETUP_DISQUALIFIED", reason="no-chase breach", ltp=285.95) is True
    assert alert.stage == "SETUP_DISQUALIFIED"
    assert any(ev.get("event_type") == "STAGE_PROMOTION" for ev in alert.audit_trail)


def test_dispatcher_disqualified_hold_reason_and_telegram_only_mode(tmp_path, monkeypatch):
    from engine.alert_model import AutoAlert
    from engine.alert_preferences import alert_preferences
    from engine.auto_alert_engine import AutoAlertEngine
    from engine.pipeline.alert_dispatcher import dispatch_alert

    monkeypatch.setattr(
        "engine.auto_alert_engine.get_auto_alerts_file", lambda: tmp_path / "auto_alerts.json"
    )
    engine = AutoAlertEngine()
    engine._alerts.clear()
    monkeypatch.setattr(engine, "_save", lambda **kw: None)
    monkeypatch.setattr(alert_preferences, "is_alert_allowed", lambda a, channel="telegram": True)

    sse_calls: list[str] = []
    monkeypatch.setattr(
        "web.sse.event_bus.publish_sync", lambda chan, payload: sse_calls.append(chan)
    )
    monkeypatch.setattr("web.sse.event_bus.publish_domain_event", lambda evt: None)

    dq_alert = AutoAlert(
        alert_id="aa-test-dq-tg-20261231",
        symbol="SENSEX",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        target_status="SETUP_DISQUALIFIED",
        archive_reason="Price ₹285.95 surged past no-chase boundary ₹264.90",
        exchange="BFO",
        headline="SENSEX CE",
        summary="Test",
        direction="BULLISH",
        ltp=285.95,
        trigger_level=276.8,
        stop_loss=135.8,
        target_level=496.1,
        confidence=98,
        is_live=True,
        environment="LIVE",
    )
    dispatch_alert(engine, dq_alert, telegram_only=True)
    # Initial broadcast channels ("alert", "system") are skipped; only metadata "alerts" update is allowed.
    assert "alert" not in sse_calls and "system" not in sse_calls
    assert dq_alert.telegram_dispatched is False
    assert dq_alert.telegram_suppression_reason is not None
    assert "Setup disqualified before Telegram dispatch" in dq_alert.telegram_suppression_reason
    assert "Lifecycle milestone (IGNITED" not in dq_alert.telegram_suppression_reason


def test_maybe_dispatch_upgraded_alert_to_telegram_respects_gates(monkeypatch):
    from engine.alert_model import AutoAlert
    from engine.alert_preferences import alert_preferences
    from engine.pipeline import alert_dispatcher
    from engine.pipeline.engine_parts.admission_dedup_consolidation import (
        maybe_dispatch_upgraded_alert_to_telegram,
    )

    monkeypatch.setattr(alert_preferences, "is_alert_allowed", lambda a, channel="telegram": True)
    dispatched: list[tuple[str, bool]] = []

    def _fake_dispatch(owner, alert, *, datetime_cls=None, telegram_only=False):
        dispatched.append((alert.alert_id, telegram_only))
        alert.telegram_dispatched = True

    monkeypatch.setattr(alert_dispatcher, "dispatch_alert", _fake_dispatch)

    def _make(**overrides):
        base = dict(
            alert_id="aa-test-upg-nifty-20261231",
            symbol="NIFTY",
            alert_type="LEVEL_ARMED_TRIGGER",
            stage="IGNITED",
            exchange="NFO",
            headline="NIFTY CE",
            summary="Test upgrade",
            direction="BULLISH",
            ltp=149.5,
            trigger_level=149.5,
            stop_loss=125.0,
            target_level=239.2,
            confidence=84,
            is_archived=False,
            is_invalidated=False,
            telegram_dispatched=False,
            telegram_delivery_status="HELD",
        )
        base.update(overrides)
        return AutoAlert(**base)

    # Eligible IGNITED alert upgraded 76 -> 84 fires once with telegram_only=True
    a_ok = _make()
    assert maybe_dispatch_upgraded_alert_to_telegram(SimpleNamespace(), a_ok, 76.0, 84.0) is True
    assert dispatched == [("aa-test-upg-nifty-20261231", True)]

    # Signal-Once, PRIMED, archived, disqualified, and hard pre-dispatch veto must NOT fire
    dispatched.clear()
    for kwargs in (
        {"telegram_dispatched": True},
        {"stage": "PRIMED"},
        {"is_archived": True},
        {"target_status": "SETUP_DISQUALIFIED"},
        {"metrics": {"_pre_dispatch_held": "No-chase veto"}},
    ):
        a_block = _make(**kwargs)
        assert (
            maybe_dispatch_upgraded_alert_to_telegram(SimpleNamespace(), a_block, 76.0, 84.0)
            is False
        )
    assert dispatched == []


def test_spread_and_emit_anchors_no_chase_above_breakout_trigger():
    from pathlib import Path

    src = Path("engine/detectors/index_directional_stages/spread_and_emit.py").read_text(
        encoding="utf-8"
    )
    assert (
        "if opt_ltp > 0 and eff_trig_opt > 0 and not is_limit_pb and eff_trig_opt > opt_ltp:" in src
    )
    assert "no_chase_lvl = round(max(opt_ltp, eff_trig_opt) * 1.035, 1)" in src
