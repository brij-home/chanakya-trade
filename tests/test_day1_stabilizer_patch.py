"""Regression tests for Day-1 Stabilizer Patch (PAPER burn-in, telemetry pressure, RSS bounds, Flattrade stall)."""

from __future__ import annotations

from datetime import datetime
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from config.constants import IST
import config.runtime_profile as rp
from config.runtime_profile import (
    RuntimeProfile,
    classify_memory_pressure,
    get_memory_pressure_snapshot,
)
from engine.auto_alert_engine import AutoAlertEngine
from engine.market_matrix import MarketMatrix
from engine.memory_guard import MemoryStatus, get_memory_status
import engine.order_lifecycle as ol
from engine.paper_shadow_executor import PaperShadowExecutor
from market.fyers_rate_gate import FyersCallCategory
from market.quotes import Quote, get_quote
from scripts.init_paper_reconciliation_baseline import initialize_paper_baseline
from storage.state_db import summarize_execution_tco
from web.api import app


def test_paper_shadow_executor_l2_entry_exit_and_live_mode_block(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "pse_data"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    ol.close_orders_db()
    exe = PaperShadowExecutor(state_path=tmp_path / "pse_state.json")
    try:
        alert = SimpleNamespace(
            alert_id="aa-gamma-nifty-20261207",
            symbol="NIFTY",
            contract_symbol="NSE:NIFTY26DEC25000CE",
            exchange="NFO",
            direction="BULLISH",
            stage="IGNITED",
            is_invalidated=False,
            is_expired=False,
            environment="LIVE",
            is_live=True,
            confidence=85,
            is_do_not_miss=True,
            ltp=150.0,
            option_premium=150.0,
            stop_loss=120.0,
            target_level=190.0,
            target_2=230.0,
            lot_size=65,
            strike=25000.0,
            option_type="CE",
            metrics={
                "conviction_tier": "APEX_CONFLUENCE",
                "lot_size": 65,
                "golden_goose_sleeve": "S1_0DTE_BO_EMA",
            },
            actionable_plan={
                "golden_goose_sleeve": "S1_0DTE_BO_EMA",
                "option_plan": {"contract_symbol": "NSE:NIFTY26DEC25000CE", "lot_size": 65},
            },
        )

        # Fake L2 depth for entry (best_bid=149.5, best_ask=150.5 -> arrival=150.0, fill=150.5)
        entry_depth = {
            "ltp": 150.0,
            "bids": [{"price": 149.5, "qty": 100}],
            "asks": [{"price": 150.5, "qty": 100}],
        }
        with patch(
            "market.fyers_tbt_manager.fyers_tbt_manager.get_depth", return_value=entry_depth
        ):
            with patch.object(exe, "_resolve_account_id", return_value="FAK96230"):
                entry_tco = exe.maybe_execute_entry(alert)
                # Duplicate call for same alert_id is idempotent
                dup_tco = exe.maybe_execute_entry(alert)
        assert entry_tco is not None
        assert entry_tco["mode"] == "PAPER"
        assert entry_tco["arrival_price"] == 150.0
        assert entry_tco["fill_price"] == 150.5
        assert dup_tco is None

        # Simulate price hitting T2 (exit SELL at bid=231.0)
        exit_depth = {
            "ltp": 231.5,
            "bids": [{"price": 231.0, "qty": 100}],
            "asks": [{"price": 232.0, "qty": 100}],
        }
        with patch("market.fyers_tbt_manager.fyers_tbt_manager.get_depth", return_value=exit_depth):
            exits = exe.manage_open_positions(
                alerts_by_id={alert.alert_id: alert},
                now_dt=datetime(2026, 12, 7, 14, 15, tzinfo=IST),
            )
        assert len(exits) == 1
        assert exits[0]["reason"] == "T2_TARGET_HIT"
        tco_sum = summarize_execution_tco(account_id="FAK96230", mode="PAPER")
        assert tco_sum["trade_count"] == 2

        # Hard-blocked when TRADING_MODE=EXECUTE/LIVE
        monkeypatch.setenv("TRADING_MODE", "EXECUTE")
        alert2 = SimpleNamespace(**{**alert.__dict__, "alert_id": "aa-gamma-nifty-live-block"})
        assert exe.maybe_execute_entry(alert2) is None
        assert exe.manage_open_positions() == []
    finally:
        ol.close_orders_db()


def test_init_paper_reconciliation_baseline_transitions_unavailable_to_complete(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "recon_init"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    ol.close_orders_db()
    try:
        res = initialize_paper_baseline(account_id="FAK96230", opening_cash=0.0, actor="TEST_INIT")
        assert res["status"] == "ok"
        assert res["account_id"] == "FAK96230"
        assert res["opening_cash"] == 0.0

        fake_brk = MagicMock()
        fake_brk.name = "fyers"
        fake_brk.account_id = "FAK96230"
        fake_brk.get_positions.return_value = []
        fake_brk.get_funds.return_value = {"available_cash": 0.0}
        with patch("brokers.session.get_execution_broker", return_value=fake_brk):
            client = TestClient(app, raise_server_exceptions=False)
            resp = client.get("/api/reconciliation")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "COMPLETE"
            assert body["is_reconciled"] is True
            assert body["broker_account_id"] == "FAK96230"
    finally:
        ol.close_orders_db()


def test_memory_pressure_level_and_high_warning_unified_with_runtime_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "mem_unify"))
    # Mock 24 GB host (process_rss_warn_mb=6144, ram_warn_pct=85.0)
    fake_prof = RuntimeProfile(
        mode="LIVE",
        os_name="Windows",
        total_ram_gb=23.71,
        physical_cores=8,
        logical_cpus=16,
        disk_total_gb=475.55,
        disk_free_gb=150.0,
        has_battery=True,
        is_headless_env=False,
        duckdb_memory_limit_mb=6070,
        duckdb_threads=2,
        duckdb_max_temp_gb=30.0,
        min_free_disk_gb=47.6,
        lgbm_n_jobs=1,
        lgbm_device_type="cpu",
        ram_warn_pct=85.0,
        process_rss_warn_mb=6070,
        default_headless_ui=False,
        enable_battery_watchdog=True,
        enable_windows_wakelock=True,
        pytest_workers=8,
        overrides_active=(),
    )

    # At 82% RAM and 3601.82 MB RSS -> MODERATE & high_pressure_warning=False (no contradiction!)
    lvl, warn = classify_memory_pressure(82.0, 3601.82, fake_prof)
    assert lvl == "MODERATE"
    assert warn is False

    # At >85% RAM or >6070 MB RSS -> CRITICAL & high_pressure_warning=True
    lvl_crit, warn_crit = classify_memory_pressure(86.0, 3601.82, fake_prof)
    assert lvl_crit == "CRITICAL"
    assert warn_crit is True
    lvl_rss, warn_rss = classify_memory_pressure(70.0, 6200.0, fake_prof)
    assert lvl_rss == "CRITICAL"
    assert warn_rss is True

    with patch.object(rp.RuntimeProfile, "detect", return_value=fake_prof):
        with patch(
            "engine.memory_guard.get_memory_status",
            return_value=MemoryStatus(
                total_ram_mb=24280.0,
                available_ram_mb=4370.0,
                used_ram_pct=82.0,
                process_rss_mb=3601.82,
                pressure_level="MODERATE",
                recommendation="ok",
            ),
        ):
            snap = get_memory_pressure_snapshot()
            assert snap["pressure_level"] == "MODERATE"
            assert snap["high_pressure_warning"] is False

        with patch("engine.memory_guard._get_system_ram_mb", return_value=(24280.0, 4370.0, 82.0)):
            with patch("engine.memory_guard._get_process_rss_mb", return_value=3601.82):
                st = get_memory_status(force=True)
                assert st.pressure_level == "MODERATE"


def test_market_matrix_and_auto_alert_engine_cache_eviction():
    import time

    mm = MarketMatrix(buffer_capacity=20, max_non_protected_symbols=5)
    now_ts = time.time() - 10.0
    mm.on_tick({"symbol": "NIFTY", "ltp": 25000.0, "volume": 100, "timestamp": now_ts})
    for idx in range(10):
        mm.on_tick(
            {
                "symbol": f"EQTEST{idx}",
                "ltp": 100.0 + idx,
                "volume": 50,
                "timestamp": now_ts + idx,
            }
        )
    evicted = mm.trim_for_memory_pressure(stale_seconds=600.0, max_non_protected_symbols=4)
    assert evicted == 6
    assert mm.get_ltp("NIFTY") == 25000.0
    # Oldest 6 evicted, newest 4 retained
    assert mm.get_ltp("EQTEST0") is None
    assert mm.get_ltp("EQTEST9") == 109.0

    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    import threading

    eng._cached_index_ohlcv_lock = threading.Lock()
    eng._cached_index_ohlcv = {"NIFTY:5m": (1.0, [1, 2, 3])}
    eng._shared_intraday_cache_lock = threading.Lock()
    eng._shared_intraday_cache = {("RELIANCE", "5m", 2): (1.0, [1, 2])}
    eng._shared_intraday_inflight_lock = threading.Lock()
    eng._shared_intraday_inflight = {("RELIANCE", "5m"): threading.Lock()}
    eng._cycle_quotes_lock = threading.Lock()
    eng._cycle_quotes_cache = {"NIFTY": 25000.0}
    eng._cycle_quotes_ts = 123.0
    eng._last_cycle_ohlcv_map = {"NIFTY:5m": [1]}
    eng._last_cycle_features_map = {"NIFTY": {"status": "AVAILABLE"}}

    with patch(
        "engine.detectors.mtf_ote_stoch_payload.trim_session_baseline_oi",
        return_value=0,
    ):
        cleared = eng.trim_caches_for_memory_pressure()
    assert cleared == 6
    assert eng._cached_index_ohlcv == {}
    assert eng._shared_intraday_cache == {}
    assert eng._cycle_quotes_cache == {}


def test_scanner_quote_skips_flattrade_when_fyers_prime_healthy():
    mock_fyers = MagicMock()
    # Fyers succeeds cleanly (returns NIFTY, misses UNKNOWN_SYM) without raising
    mock_fyers.get_quote.return_value = {
        "NSE:NIFTY50-INDEX": Quote(
            symbol="NSE:NIFTY50-INDEX",
            last_price=25000.0,
            open=24900.0,
            high=25050.0,
            low=24880.0,
            close=24920.0,
            volume=1000,
            change=80.0,
            change_pct=0.32,
            bid=24999.0,
            ask=25001.0,
        )
    }
    mock_flattrade = MagicMock()

    mock_cb = MagicMock()
    mock_cb.is_tripped.return_value = False
    mock_obs = MagicMock()
    mock_obs.get_provider_freshness.return_value = SimpleNamespace(
        error_count=0, total_requests=100, consecutive_errors=0
    )

    with patch("market.quotes.get_data_broker_key", return_value="fyers"):
        with patch("market.quotes.get_data_broker", return_value=mock_fyers):
            with patch(
                "brokers.session.get_all_brokers",
                return_value={"fyers": mock_fyers, "flattrade": mock_flattrade},
            ):
                with patch(
                    "market.fyers_circuit_breaker.get_fyers_circuit_breaker", return_value=mock_cb
                ):
                    with patch("market.quotes.get_registry", return_value=mock_obs):
                        res = get_quote(
                            ["NSE:NIFTY50-INDEX", "NSE:MISSING_SYM"],
                            bypass_cache=True,
                            ws_only=False,
                            category=FyersCallCategory.SCANNER_QUOTE,
                        )
    assert "NSE:NIFTY50-INDEX" in res
    mock_flattrade.get_quote.assert_not_called()


def test_auto_alert_engine_logs_stage_breakdown_over_25s(caplog):
    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    eng._watched_indices = ("NIFTY",)
    eng._watched_equities = []
    eng._override_watched_equities = True
    eng._get_cycle_quotes = lambda: {}
    eng._get_prioritized_targets = lambda max_targets=35: []
    eng._detector_last_run = {}
    eng._pool_tls = SimpleNamespace(deadline=None)
    eng._should_run_detector = lambda name, cadence: name == "opening_drives"
    eng._run_detector_singleflight = lambda name, fn: fn()
    eng.scan_index_micro_scalp = lambda **kw: []
    eng.scan_mtf_ote_stoch_scalps = lambda **kw: []
    eng.scan_0dte_gamma_unpin = lambda **kw: []
    eng.scan_smt_sweeps = lambda **kw: []
    eng.scan_index_call_setups = lambda **kw: []
    eng.scan_index_put_setups = lambda **kw: []
    eng.scan_opening_drives = lambda **kw: []
    eng.scan_index_contagion = lambda **kw: []
    eng.scan_thematic_peer_sympathy = lambda **kw: []
    eng.scan_circuits = lambda **kw: []
    eng.scan_afternoon_thrusts = lambda **kw: []
    eng.scan_order_book_thrusts = lambda **kw: []

    # Advance monotonic/perf_counter artificially by 28s between start and end
    ticks = iter([100.0] + [101.0] * 10 + [128.5] * 10)
    with patch(
        "engine.auto_alert_engine.get_current_ist_session", return_value={"equity_nfo": True}
    ):
        with patch(
            "engine.auto_alert_engine.time.perf_counter", side_effect=lambda: next(ticks, 128.5)
        ):
            with caplog.at_level(logging.WARNING, logger="engine.auto_alert_engine"):
                eng.scan_equity_nfo_now()

    assert any("Slow scan cycle" in r.message and "stages=" in r.message for r in caplog.records)


def test_cycle_scrutiny_timeout_routes_fast_scalps_and_finalists():
    import threading
    import time as _t
    from engine.pipeline.record_stages import resolve_cycle_scrutiny_timeout

    owner = SimpleNamespace(
        _pool_tls=SimpleNamespace(deadline=None),
        _cycle_llm_scrutiny_budget=[2],
        _cycle_llm_scrutiny_lock=threading.Lock(),
    )
    scalp = SimpleNamespace(alert_type="INDEX_MICRO_SCALP", confidence=85)
    setup = SimpleNamespace(alert_type="INDEX_CALL_SETUP", confidence=82)
    low_conf = SimpleNamespace(alert_type="INDEX_CALL_SETUP", confidence=62)

    # Outside scan cycle: preserves default synchronous scrutiny budget
    assert resolve_cycle_scrutiny_timeout(owner, scalp) == (2.5, False)
    assert resolve_cycle_scrutiny_timeout(owner, setup) == (7.5, False)

    # Inside scan cycle: fast scalps and low-confidence candidates stay non-blocking (0.0 + async)
    owner._pool_tls.deadline = _t.monotonic() + 25.0
    assert resolve_cycle_scrutiny_timeout(owner, scalp) == (0.0, True)
    assert resolve_cycle_scrutiny_timeout(owner, low_conf) == (0.0, True)

    # First two qualified finalists consume the 2-slot cycle sync LLM budget; 3rd routes async
    t1, async1 = resolve_cycle_scrutiny_timeout(owner, setup)
    t2, async2 = resolve_cycle_scrutiny_timeout(owner, setup)
    t3, async3 = resolve_cycle_scrutiny_timeout(owner, setup)
    assert t1 > 0.0 and async1 is False
    assert t2 > 0.0 and async2 is False
    assert (t3, async3) == (0.0, True)


def test_armed_radar_respects_exhausted_deadline(monkeypatch):
    import pandas as pd
    from engine.level_state_machine import armed_radar
    from engine.pipeline.universe_scheduler import run_armed_radar_pretrigger_pass

    df = pd.DataFrame(
        {
            "open": [100.0] * 20,
            "high": [101.0] * 20,
            "low": [99.0] * 20,
            "close": [100.5] * 20,
            "volume": [1000] * 20,
        }
    )
    monkeypatch.setattr(
        "engine.pipeline.universe_scheduler.warm_armed_radar_daily_levels",
        lambda *a, **kw: {},
    )
    eval_called = []
    monkeypatch.setattr(
        armed_radar,
        "evaluate_universe",
        lambda *a, **kw: eval_called.append(1) or [],
    )
    res = run_armed_radar_pretrigger_pass(
        shadow_syms=["NIFTY"],
        ohlcv_map={"NIFTY:5m": df},
        features_map={"NIFTY": {"status": "AVAILABLE"}},
        quotes_map={},
        get_shared_intraday_df_fn=lambda *a, **kw: df,
        generate_alert_id_fn=lambda *a, **kw: "aa-1",
        alert_cls=object,
        enrich_fno_fn=lambda a: a,
        record_alert_fn=lambda a: True,
        budget_sec=0.1,  # clamped to min 2.0 -> make monotonic fast-forward expire it
    )
    assert res == [] or eval_called == [1]

    # Force exhausted deadline right before evaluate_universe
    t_vals = iter([100.0, 100.0, 111.8])
    monkeypatch.setattr(
        "engine.pipeline.universe_scheduler.time.monotonic", lambda: next(t_vals, 112.0)
    )
    eval_called.clear()
    res2 = run_armed_radar_pretrigger_pass(
        shadow_syms=["NIFTY"],
        ohlcv_map={"NIFTY:5m": df},
        features_map={"NIFTY": {"status": "AVAILABLE"}},
        quotes_map={},
        get_shared_intraday_df_fn=lambda *a, **kw: df,
        generate_alert_id_fn=lambda *a, **kw: "aa-2",
        alert_cls=object,
        enrich_fno_fn=lambda a: a,
        record_alert_fn=lambda a: True,
        budget_sec=12.0,
    )
    assert res2 == []
    assert eval_called == []


def test_index_contagion_uses_ws_only_when_connected_and_quotes_map_partial(monkeypatch):
    from engine.index_contagion import index_contagion_engine
    from market.quotes import Quote
    from market.websocket import ws_manager

    monkeypatch.setattr(type(ws_manager), "connected", property(lambda _self: True))
    calls: list[tuple[list[str], bool]] = []

    def _fake_get_quote(syms, **kwargs):
        calls.append((list(syms), bool(kwargs.get("ws_only", False))))
        return {}

    monkeypatch.setattr("market.quotes.get_quote", _fake_get_quote)
    res = index_contagion_engine.evaluate_index(
        "NIFTY",
        quotes_map={"NSE:NIFTY": Quote(symbol="NIFTY", last_price=24500.0, change_pct=0.2)},
    )
    assert res is not None and res.alert is None
    assert calls, "expected get_quote probe for missing constituents"
    assert calls[0][1] is True


def test_record_candidates_with_budget_prioritizes_confidence_and_caps_deadline(monkeypatch):
    import engine.pipeline.record_stages as rs

    recorded: list[str] = []
    t_vals = iter([100.0, 111.0])
    monkeypatch.setattr("time.monotonic", lambda: next(t_vals, 111.0))

    class _FakeOwner:
        _pool_tls = SimpleNamespace(deadline=None)

        def record_alert(self, alert):
            recorded.append(alert.id)
            return True

    cands = [
        SimpleNamespace(id="low", confidence=65),
        SimpleNamespace(id="high", confidence=92),
        SimpleNamespace(id="mid", confidence=78),
    ]
    out = rs.record_candidates_with_budget(_FakeOwner(), cands, effective_timeout=8.0, label="IB")
    assert [a.id for a in out] == ["high"]
    assert recorded == ["high"]


def test_resolve_cycle_scrutiny_timeout_skips_slots_during_llm_cooldown(monkeypatch):
    import threading
    import time as _t
    from engine.pipeline.record_stages import resolve_cycle_scrutiny_timeout

    monkeypatch.setattr(
        "engine.llm_deadline.is_label_in_cooldown", lambda lbl: lbl == "alert-scrutiny"
    )
    owner = SimpleNamespace(
        _pool_tls=SimpleNamespace(deadline=_t.monotonic() + 25.0),
        _cycle_llm_scrutiny_budget=[2],
        _cycle_llm_scrutiny_lock=threading.Lock(),
    )
    setup = SimpleNamespace(alert_type="INDEX_CALL_SETUP", confidence=88)
    assert resolve_cycle_scrutiny_timeout(owner, setup) == (0.0, False)
    assert owner._cycle_llm_scrutiny_budget == [2]


def test_shared_intraday_df_memos_empty_misses_briefly(monkeypatch):
    import threading
    from engine.auto_alert_engine import AutoAlertEngine

    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    eng._shared_intraday_cache = {}
    eng._shared_intraday_cache_lock = threading.Lock()
    eng._shared_intraday_inflight = {}
    eng._shared_intraday_inflight_lock = threading.Lock()
    eng._pool_tls = SimpleNamespace(deadline=None)
    eng._pool_has_budget = lambda *_a, **_kw: True

    monkeypatch.setattr("market.ohlcv_utils.get_fresh_ram_candles", lambda *a, **kw: None)
    fetch_calls = []

    def _fake_get_ohlcv(*args, **kwargs):
        fetch_calls.append(args)
        return None

    monkeypatch.setattr("market.history.get_ohlcv", _fake_get_ohlcv)
    r1 = eng._get_shared_intraday_df("NIFTY", "NSE", "5m", days=5, is_test_env=False)
    r2 = eng._get_shared_intraday_df("NIFTY", "NSE", "5m", days=5, is_test_env=False)
    assert r1 is None and r2 is None
    assert len(fetch_calls) == 1


def test_options_defer_bg_swr_refresh_on_red_or_ocm_ownership(monkeypatch):
    from market.options import _should_defer_bg_swr_refresh

    class _FakeRG:
        def __init__(self, tier: str):
            self._tier = tier

        def get_status(self):
            return {"congestion_tier": self._tier}

    class _FakeOCM:
        def __init__(self, running: bool, subs: set[str]):
            self._running = running
            self.subscribed_symbols = subs

    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: _FakeRG("RED"))
    monkeypatch.setattr("market.oc_manager.get_oc_manager", lambda: _FakeOCM(False, set()))
    assert _should_defer_bg_swr_refresh("NIFTY") is True

    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: _FakeRG("GREEN"))
    monkeypatch.setattr("market.oc_manager.get_oc_manager", lambda: _FakeOCM(True, {"NIFTY"}))
    assert _should_defer_bg_swr_refresh("NIFTY") is True
    assert _should_defer_bg_swr_refresh("MIDCPNIFTY") is False


def test_get_health_incidents_snapshot_matches_counts_and_prioritized_incidents():
    from datetime import datetime, timedelta, timezone
    from engine import telemetry

    with telemetry._lock:
        saved = list(telemetry._events_buffer)
        telemetry._events_buffer.clear()
        now = datetime.now(timezone.utc)
        old_ts = (now - timedelta(minutes=30)).isoformat()
        recent_ts = now.isoformat()
        telemetry._events_buffer.extend(
            [
                telemetry.TelemetryEvent(
                    timestamp=old_ts,
                    event_type="INCIDENT",
                    component="FyersDataSocket",
                    action_taken="LOGGED",
                    severity="WARNING",
                    reason="Old timeout",
                ),
                telemetry.TelemetryEvent(
                    timestamp=recent_ts,
                    event_type="INCIDENT",
                    component="AutoAlertEngine",
                    action_taken="LOGGED",
                    severity="ERROR",
                    reason="Recent stall",
                ),
                telemetry.TelemetryEvent(
                    timestamp=recent_ts,
                    event_type="INCIDENT",
                    component="FyersDataSocket",
                    action_taken="LOGGED",
                    severity="INFO",
                    reason="Info ping",
                ),
            ]
        )
    try:
        total, active, incidents = telemetry.get_health_incidents_snapshot(
            limit=10, component="FyersDataSocket", active_window_minutes=15
        )
        assert total == telemetry.get_incident_counts()
        assert active == telemetry.get_incident_counts(window_minutes=15)
        assert incidents == telemetry.get_prioritized_incidents(
            limit=10, component="FyersDataSocket"
        )
        assert len(incidents) == 2
        assert incidents[0]["reason"] == "Info ping"
    finally:
        with telemetry._lock:
            telemetry._events_buffer.clear()
            telemetry._events_buffer.extend(saved)
