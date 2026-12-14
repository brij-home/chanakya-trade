"""
tests/test_incident_rca_20261208_regressions.py
─────────────────────────────────────────────
Deterministic regression tests for the 2026-12-08 runtime incidents:
1. OpsDeck /api/system/telemetry-red, /api/system/graduation, /api/diagnostics timeouts:
   - ObservabilityRegistry.get_readiness() uses get_diagnostics() on UnifiedFyersRateGate
     and releases _lock before computing ProviderFreshnessRecord.to_dict().
   - MetricEvent caches epoch timestamps without regressing explicit past-timestamp filtering.
   - CusumWatchdog.ingest_execution_tco_logs() batches persistence & honors min_interval_sec.
   - run_preflight(stale_ok=True) returns cached PreflightReport cleanly.
2. scan_initial_balance_setups DataFrame truthiness crash:
   - resolve_detector_daily_and_chain() & detect_initial_balance_setups() handle
     pd.DataFrame option chains without ValueError('truth value of a DataFrame is ambiguous').
3. Duplicate terminal exits (HDFCBANK / CHOLAFIN / BHARTIARTL):
   - AutoAlertEngine._handle_alert_exit() atomically claims alert exit in-flight under _lock
     so concurrent sub-second tick and batch threads cannot emit duplicate terminal exits.
4. False dirty-tick clamping on fast live option breakouts (ATHERENERG / INFY):
   - Genuine 2%-3% option premium surges (e.g. 110.0 -> 113.35, 47.1 -> 48.25) are accepted
     while rogue option spikes (+40%+) and >2% spot spikes remain rejected.
5. FyersTbtManager 429 cooldown across force_reconnect() & inter-worker stagger +
   Flattrade SearchScrip no-future caching.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
from fastapi.testclient import TestClient

from engine.alert_model import AutoAlert


class TestTelemetryAndDiagnosticsSpeedups:
    """RCA-1: Readiness rate-gate wiring, batched CUSUM ingest, cached preflight, and HTTP routes."""

    def test_observability_readiness_reads_rate_gate_diagnostics_and_cached_epochs(
        self, monkeypatch
    ):
        from engine.observability import MetricEvent, ObservabilityRegistry

        reg = ObservabilityRegistry()
        fake_gate = SimpleNamespace(get_diagnostics=lambda: {"daily_quota_exhausted": True})
        fake_cb = SimpleNamespace(get_diagnostics=lambda: {"is_tripped": False, "open_planes": []})

        monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: fake_gate)
        monkeypatch.setattr(
            "market.fyers_circuit_breaker.get_fyers_circuit_breaker", lambda: fake_cb
        )
        monkeypatch.setattr(
            "engine.order_lifecycle.is_emergency_lockout_active", lambda: (False, 0.0)
        )

        reg.record_provider_success("fyers")
        ready = reg.get_readiness()
        assert ready["status"] == "not_ready"
        assert ready["checks"]["rate_quota_exhausted"] is True

        # Explicit past timestamp must still filter accurately out of window
        old_ev = MetricEvent(
            journey_id="j_old",
            correlation_id="c1",
            latency_ms=12.0,
            success=True,
            timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc).isoformat(),
        )
        reg._metrics.append(old_ev)
        reg.record_metric("j_fresh", latency_ms=5.0, success=True)

        rep = reg.get_red_metrics_report(window_seconds=60.0)
        assert "j_fresh" in rep["by_journey"]
        assert "j_old" not in rep["by_journey"]
        assert "timestamp_epoch" not in old_ev.to_dict()

        slo = reg.get_slo_report(window_seconds=60.0)
        assert "j_fresh" in slo["journeys"]
        assert "j_old" not in slo["journeys"]

    def test_cusum_tco_ingest_batches_persist_and_honors_min_interval(self, tmp_path, monkeypatch):
        from engine.cusum_watchdog import CusumWatchdog

        wd = CusumWatchdog(persist_path=tmp_path / "cusum.json", auto_persist=True)
        persist_calls = 0

        def _count_persist() -> None:
            nonlocal persist_calls
            persist_calls += 1

        monkeypatch.setattr(wd, "_maybe_persist", _count_persist)
        monkeypatch.setattr(
            "engine.order_lifecycle.summarize_execution_tco",
            lambda limit=200: {
                "records": [
                    {
                        "tco_id": f"tco-{i}",
                        "symbol": "NIFTY",
                        "arrival_price": 100.0,
                        "quantity": 75,
                        "slippage_inr": 15.0,
                    }
                    for i in range(5)
                ]
            },
        )

        n1 = wd.ingest_execution_tco_logs(limit=50, min_interval_sec=30.0)
        assert n1 == 5
        assert persist_calls == 1  # Single batch persist instead of 10 individual disk writes

        # Within min_interval_sec, subsequent telemetry poll skips DB read cleanly
        n2 = wd.ingest_execution_tco_logs(limit=50, min_interval_sec=30.0)
        assert n2 == 0

    def test_preflight_stale_ok_returns_cached_report_without_rescan(self, monkeypatch):
        import engine.preflight as pf

        calls = 0
        orig_assert = pf.is_port_available

        def _counting_port(port: int, host: str = "127.0.0.1") -> bool:
            nonlocal calls
            if port == 8765:
                calls += 1
            return orig_assert(port, host=host)

        monkeypatch.setattr(pf, "is_port_available", _counting_port)
        monkeypatch.setattr(pf, "_last_preflight_cache", None)

        rep1 = pf.run_preflight(verbose=False, stale_ok=True)
        rep2 = pf.run_preflight(verbose=False, stale_ok=True)
        assert rep1 is rep2
        assert calls == 1

    def test_telemetry_red_graduation_and_diagnostics_http_endpoints(self):
        from web.api import app

        client = TestClient(app, raise_server_exceptions=False)
        for url in (
            "/api/system/telemetry-red?window_seconds=900",
            "/api/system/graduation?min_shadow_trades=30",
            "/api/diagnostics",
        ):
            resp = client.get(url)
            assert resp.status_code == 200


class TestInitialBalanceDataFrameSafety:
    """RCA-2: Option chains provided as DataFrames must never raise DataFrame.__bool__ errors."""

    def test_resolve_and_detect_initial_balance_accepts_dataframe_chain(self):
        from engine.detection_context import resolve_detector_daily_and_chain
        from engine.detectors.initial_balance import detect_initial_balance_setups

        idx = pd.date_range("2026-12-08 09:15", periods=15, freq="5min", tz="Asia/Kolkata")
        df_5m = pd.DataFrame(
            {
                "open": [100.0] * 12 + [106.0, 107.0, 108.0],
                "high": [105.0] * 12 + [108.0, 109.0, 110.0],
                "low": [99.0] * 12 + [105.5, 106.5, 107.5],
                "close": [102.0] * 12 + [107.5, 108.5, 109.5],
                "volume": [10_000.0] * 15,
            },
            index=idx,
        )
        chain_df = pd.DataFrame(
            [
                {
                    "symbol": "NFO:DATAPATTNS26DEC2400CE",
                    "strike": 2400.0,
                    "option_type": "CE",
                    "last_price": 45.0,
                    "expiry": "2026-12-31",
                }
            ]
        )

        df_daily, chain = resolve_detector_daily_and_chain(
            "DATAPATTNS",
            "DATAPATTNS",
            "NSE",
            is_idx=False,
            ohlcv_map={},
            chains_map={"DATAPATTNS": chain_df},
        )
        assert df_daily is None
        assert isinstance(chain, pd.DataFrame)

        alerts = detect_initial_balance_setups(
            symbol="DATAPATTNS",
            spot=109.5,
            df_5m=df_5m,
            chain=chain,
            df_daily=df_daily,
            ref_time=idx[-1].to_pydatetime(),
        )
        assert len(alerts) == 1
        assert alerts[0].contract_symbol == "NFO:DATAPATTNS26DEC2400CE"


class TestDuplicateTerminalExitRaceCondition:
    """RCA-3: Concurrent _handle_alert_exit invocations must emit strictly once per alert_id."""

    def test_concurrent_handle_alert_exit_runs_once_and_releases_claim_on_error(self, tmp_path):
        from engine.auto_alert_engine import AutoAlertEngine

        eng = AutoAlertEngine.__new__(AutoAlertEngine)
        eng._lock = threading.RLock()
        eng._exiting_alert_ids = set()
        eng._alerts = []
        eng._dispatch = MagicMock()
        eng._save = MagicMock()
        eng._directional_quarantine = {}
        eng._directional_failure_history = {}
        eng._stopped_strike_quarantine = {}

        alert = AutoAlert(
            alert_id="aa-options-momentum-hdfcbank-ce-860-0915-20261208",
            alert_type="OPTIONS_MOMENTUM",
            stage="IGNITED",
            symbol="HDFCBANK",
            exchange="NFO",
            direction="BULLISH",
            headline="Test HDFCBANK",
            summary="Test",
            ltp=40.0,
            trigger_level=35.0,
            target_level=55.0,
            stop_loss=30.0,
            strike=860.0,
            option_type="CE",
            is_live=False,
            environment="TEST",
        )
        eng._alerts.append(alert)

        entered = threading.Event()
        allow_finish = threading.Event()
        exec_calls = 0

        def _slow_body(a, reason, current_ltp=None, now_iso=None, loop_context="Batch"):
            nonlocal exec_calls
            exec_calls += 1
            entered.set()
            assert allow_finish.wait(timeout=3.0)
            with eng._lock:
                a.is_archived = True
                a.is_invalidated = True
                a.stage = "INVALIDATED"
            return True

        eng._execute_alert_exit_body = _slow_body

        results: list[bool] = []
        t1 = threading.Thread(
            target=lambda: results.append(
                eng._handle_alert_exit(
                    alert,
                    "Stop-loss hit",
                    current_ltp=29.0,
                    loop_context="Sub-Second Domestic Live Tick",
                )
            )
        )
        t1.start()
        assert entered.wait(timeout=2.0)

        # Second concurrent caller must observe in-flight claim and return immediately
        t2_res = eng._handle_alert_exit(
            alert, "Stop-loss hit", current_ltp=29.0, loop_context="Batch"
        )
        allow_finish.set()
        t1.join(timeout=2.0)

        assert exec_calls == 1
        assert len(results) == 1 and results[0] is True
        assert t2_res is False or t2_res is True  # did not trigger second execution
        assert "aa-options-momentum-hdfcbank-ce-860-0915-20261208" not in eng._exiting_alert_ids

        # Claim must also be cleared if body raises an error
        alert2 = AutoAlert(
            alert_id="aa-options-momentum-cholafin-20261208",
            alert_type="OPTIONS_MOMENTUM",
            stage="IGNITED",
            symbol="CHOLAFIN",
            exchange="NFO",
            direction="BULLISH",
            headline="Test CHOLAFIN",
            summary="Test",
            ltp=20.0,
            trigger_level=20.0,
            target_level=28.0,
            stop_loss=16.0,
        )

        def _boom(*a, **kw):
            raise RuntimeError("transient post-mortem failure")

        eng._execute_alert_exit_body = _boom
        try:
            eng._handle_alert_exit(alert2, "SL hit")
        except RuntimeError:
            pass
        assert "aa-options-momentum-cholafin-20261208" not in eng._exiting_alert_ids


class TestOptionDirtyTickToleranceAndTbtBackoff:
    """RCA-4 & RCA-5: Option breakout ticks (+2%-3%) preserved; TBT 429 preserved across reconnect."""

    def test_option_small_breakouts_accepted_while_rogue_and_equity_spikes_clamped(
        self, monkeypatch
    ):
        from engine.alert_evaluator import evaluate_alert_targets_and_trailing

        monkeypatch.setattr("market.quotes.get_quote", lambda *a, **kw: {})
        monkeypatch.setattr("market.quotes.get_ohlc", lambda *a, **kw: {})
        monkeypatch.setattr("market.order_book.get_depth_book", lambda *a, **kw: None)

        opt_alert = AutoAlert(
            alert_id="aa-infy-opt-20261208",
            alert_type="OPTIONS_MOMENTUM",
            stage="T1_ACHIEVED",
            symbol="INFY",
            exchange="NFO",
            direction="BULLISH",
            headline="INFY CE",
            summary="Live opt",
            ltp=42.8,
            trigger_level=38.0,
            target_level=45.0,
            stop_loss=33.0,
            strike=1500.0,
            option_type="CE",
            contract_symbol="NFO:INFY26DEC1500CE",
            option_premium=38.0,
            target_status="PENDING",
            achieved_milestones=[],
            metrics={"high": 47.1, "low": 36.0},
            actionable_plan={
                "action": "BUY",
                "recommended_entry": "₹38.00",
                "stop_loss": "₹33.00",
                "target_1": "₹48.00",
            },
            is_live=True,
            environment="LIVE",
        )
        # +2.44% move on option (48.25 vs cached 47.10) must NOT be clamped
        res_ok = evaluate_alert_targets_and_trailing(opt_alert, current_ltp=48.25)
        assert res_ok is not None
        assert round(res_ok.pnl_pct, 1) == round(((48.25 - 38.0) / 38.0) * 100, 1)

        # +40% rogue option tick (66.0 vs 47.1) still clamped
        opt_alert.metrics["high"] = 47.1
        opt_alert.high = 47.1
        res_rogue = evaluate_alert_targets_and_trailing(opt_alert, current_ltp=66.0)
        assert res_rogue is not None
        assert round(res_rogue.pnl_pct, 1) == round(((47.1 - 38.0) / 38.0) * 100, 1)

        # Equity/Spot alert retains strict >2% guard
        eq_alert = AutoAlert(
            alert_id="aa-eq-spot-20261208",
            alert_type="ORB_BREAKOUT",
            stage="IGNITED",
            symbol="RELIANCE",
            exchange="NSE",
            direction="BULLISH",
            headline="RELIANCE ORB",
            summary="Spot test",
            ltp=100.0,
            trigger_level=100.0,
            target_level=103.0,
            stop_loss=98.0,
            target_status="PENDING",
            achieved_milestones=[],
            metrics={"high": 101.0, "low": 99.0},
            actionable_plan={
                "action": "BUY",
                "recommended_entry": "₹100.00",
                "stop_loss": "₹98.00",
                "target_1": "₹103.00",
            },
            is_live=True,
            environment="LIVE",
        )
        res_eq_rogue = evaluate_alert_targets_and_trailing(eq_alert, current_ltp=105.0)
        assert res_eq_rogue is not None
        assert round(res_eq_rogue.pnl_pct, 1) == 1.0  # clamped back to day_high 101.0

    def test_tbt_manager_preserves_429_cooldown_and_staggers_workers(self):
        from market.fyers_tbt_manager import FyersTbtManager, TbtSocketWorker

        mgr = FyersTbtManager()
        mgr.reset_for_testing()
        try:
            w0 = TbtSocketWorker(0, lambda: "tok", lambda *a: None, lambda *a: None, lambda: None)
            w1 = TbtSocketWorker(1, lambda: "tok", lambda *a: None, lambda *a: None, lambda: None)
            w0._on_error("Handshake status 429 Too Many Requests")
            mgr._workers = [w0, w1]
            mgr._handle_worker_status(0, "DEGRADED_429")

            # Sibling worker must be refused while worker 0 / global 429 cooldown active
            assert mgr._connect_worker_staggered(w1, now=time.time()) is False

            # force_reconnect keeps global 429 strike history
            assert mgr._global_429_strikes >= 1
            assert mgr._global_429_until > time.time()
        finally:
            mgr.reset_for_testing()

    def test_flattrade_option_chain_caches_no_future_searchscrip(self, monkeypatch):
        from brokers.flattrade import _CACHE_LOCK, _FLATTRADE_FUT_TSYM_CACHE, FlattradeAPI

        brk = FlattradeAPI.__new__(FlattradeAPI)
        brk.user_id = "U1"
        brk._token = "TOK"
        search_calls = 0

        def _fake_post(endpoint, payload, authenticated=True):
            nonlocal search_calls
            if endpoint == "SearchScrip":
                search_calls += 1
                return {"stat": "Ok", "values": []}
            if endpoint == "GetOptionChain":
                return {"stat": "Ok", "values": []}
            return {"stat": "Ok"}

        monkeypatch.setattr(brk, "_post", _fake_post)
        monkeypatch.setattr(brk, "get_quote", lambda syms: {})

        with _CACHE_LOCK:
            _FLATTRADE_FUT_TSYM_CACHE.clear()
        try:
            brk.get_options_chain("DATAPATTNS")
            brk.get_options_chain("DATAPATTNS")
            assert (
                search_calls == 1
            )  # Second call uses cached miss instead of hammering DEPTH rate gate
        finally:
            with _CACHE_LOCK:
                _FLATTRADE_FUT_TSYM_CACHE.clear()


class TestOptionsChainSloAndScanPerfRegressions:
    """RCA-6 (2026-12-08): Eliminate false DEGRADED options_chain SLO breaches and latency traps."""

    def test_observability_per_journey_history_prevents_quote_eviction(self):
        from engine.observability import MAX_METRIC_HISTORY, ObservabilityRegistry

        obs = ObservabilityRegistry()
        for _ in range(10):
            obs.record_metric(
                "options_chain", latency_ms=150.0, success=True, metadata={"symbol": "NIFTY"}
            )
        # Flood > MAX_METRIC_HISTORY quote_fetch events; options_chain samples must survive
        for _ in range(MAX_METRIC_HISTORY + 250):
            obs.record_metric("quote_fetch", latency_ms=1.0, success=True)

        slo = obs.get_slo_report(window_seconds=900.0)
        assert slo["journeys"]["options_chain"]["total_measurements"] == 10
        assert slo["journeys"]["options_chain"]["availability_pct"] == 100.0
        assert slo["journeys"]["quote_fetch"]["total_measurements"] == MAX_METRIC_HISTORY

    def test_options_chain_budget_shed_does_not_breach_slo_while_real_failure_does(
        self, monkeypatch
    ):
        from engine.observability import ObservabilityRegistry
        from market import options as m_opt
        from market.fyers_rate_gate import set_thread_rate_deadline

        reg = ObservabilityRegistry()
        monkeypatch.setattr("engine.observability.get_registry", lambda: reg)
        monkeypatch.setattr(m_opt, "_is_test_runner", lambda: False)
        monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **k: True)
        monkeypatch.setattr(m_opt, "nse_get_options_chain", lambda *a, **k: [])

        fake_brk = MagicMock()
        fake_brk.get_options_chain.return_value = []
        monkeypatch.setattr(m_opt, "get_data_broker", lambda: fake_brk)

        with m_opt._CHAIN_CACHE_LOCK:
            m_opt._CHAIN_CACHE.clear()

        # 1. Scanner thread with tight deadline (< 4s) gets budget-shed: must NOT record SLO failure
        prev = set_thread_rate_deadline(time.monotonic() + 1.0)
        try:
            res_shed = m_opt.get_options_chain("NIFTY", bypass_cache=True)
        finally:
            set_thread_rate_deadline(prev)
        assert res_shed == []
        slo_after_shed = reg.get_slo_report(journey_id="options_chain")
        assert "options_chain" not in slo_after_shed.get("journeys", {})

        # 2. Unbudgeted real failure (deadline=None) MUST still record SLO failure honestly
        res_real = m_opt.get_options_chain("NIFTY", bypass_cache=True)
        assert res_real == []
        slo_after_real = reg.get_slo_report(journey_id="options_chain")
        assert slo_after_real["journeys"]["options_chain"]["total_measurements"] == 1
        assert slo_after_real["journeys"]["options_chain"]["availability_pct"] == 0.0

    def test_enrich_options_chain_deltas_skips_nse_scraper_for_bse_indices(self, monkeypatch):
        from brokers.base import OptionsContract
        from market import options as m_opt

        nse_calls = 0

        def _fail_nse(*a, **k):
            nonlocal nse_calls
            nse_calls += 1
            return []

        monkeypatch.setattr("market.nse_scraper.nse_get_options_chain", _fail_nse)
        chain = [
            OptionsContract(
                symbol="BSE:SENSEX26DEC84700CE",
                underlying="SENSEX",
                expiry="2026-12-11",
                strike=84700.0,
                option_type="CE",
                last_price=250.0,
                oi=1000,
                oi_change=0,
                volume=500,
                delta=0.5,
                exchange="BFO",
            )
        ]
        out = m_opt.enrich_options_chain_deltas(chain, "SENSEX", "2026-12-11")
        assert len(out) == 1
        assert nse_calls == 0

    def test_flattrade_options_chain_honors_thread_deadline_on_strike_quotes(self, monkeypatch):
        from brokers.flattrade import _CACHE_LOCK, _FLATTRADE_FUT_TSYM_CACHE, FlattradeAPI
        from market.fyers_rate_gate import set_thread_rate_deadline

        brk = FlattradeAPI.__new__(FlattradeAPI)
        brk.user_id = "U1"
        brk._token = "TOK"

        def _fake_post(endpoint, payload, authenticated=True):
            if endpoint == "SearchScrip":
                return {"stat": "Ok", "values": [{"tsym": "NIFTY26DECFUT"}]}
            if endpoint == "GetOptionChain":
                return {
                    "stat": "Ok",
                    "values": [
                        {
                            "token": str(1000 + i),
                            "tsym": f"NIFTY26DEC{25000 + i * 50}CE",
                            "strprc": str(25000 + i * 50),
                            "optt": "CE",
                            "exd": "2026-12-31",
                            "ls": "75",
                            "lp": "0",
                            "oi": "0",
                        }
                        for i in range(12)
                    ],
                }
            if endpoint == "GetQuotes":
                time.sleep(2.0)
                return {"stat": "Ok", "lp": "100.0", "oi": "5000"}
            return {"stat": "Ok"}

        monkeypatch.setattr(brk, "_post", _fake_post)
        monkeypatch.setattr(
            brk,
            "get_quote",
            lambda syms: {"NSE:NIFTY50-INDEX": SimpleNamespace(last_price=25000.0)},
        )

        with _CACHE_LOCK:
            _FLATTRADE_FUT_TSYM_CACHE.clear()
        prev = set_thread_rate_deadline(time.monotonic() + 1.1)
        t0 = time.perf_counter()
        try:
            contracts = brk.get_options_chain("NIFTY")
        finally:
            set_thread_rate_deadline(prev)
            with _CACHE_LOCK:
                _FLATTRADE_FUT_TSYM_CACHE.clear()
        elapsed = time.perf_counter() - t0
        assert len(contracts) == 12
        assert elapsed < 2.2

    def test_index_velocity_reuses_preloaded_ohlcv_and_quotes_without_rest(self, monkeypatch):
        from engine.index_velocity import (
            _velocity_cache,
            _velocity_cache_lock,
            get_prioritized_index_symbols,
        )

        with _velocity_cache_lock:
            _velocity_cache.clear()
        monkeypatch.setattr(
            "market.history.get_ohlcv",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("Should reuse preloaded ohlcv_map")
            ),
        )
        idx = pd.date_range("2026-12-08 09:15", periods=10, freq="5min")
        df_5m = pd.DataFrame(
            {
                "open": [25000.0 + i * 5 for i in range(10)],
                "high": [25020.0 + i * 5 for i in range(10)],
                "low": [24990.0 + i * 5 for i in range(10)],
                "close": [25015.0 + i * 5 for i in range(10)],
                "volume": [10000.0] * 10,
            },
            index=idx,
        )
        quotes_map = {
            "NSE:NIFTY": SimpleNamespace(
                last_price=25060.0, change_pct=0.45, high=25070.0, low=24990.0
            )
        }
        ohlcv_map = {"NIFTY:5m": df_5m}
        ranked = get_prioritized_index_symbols(
            ["NIFTY"], quotes_map=quotes_map, ohlcv_map=ohlcv_map
        )
        assert ranked == ["NIFTY"]

    def test_silent_fyers_oc_failure_fails_over_to_standby_without_double_call(self, monkeypatch):
        from brokers.base import OptionsContract
        from market import options as m_opt

        with m_opt._CHAIN_CACHE_LOCK:
            m_opt._CHAIN_CACHE.clear()

        fake_fyers = MagicMock()
        fake_fyers._is_mock = False
        fake_fyers._last_oc_failure_by_sym = {"NSE:NIFTY50-INDEX": time.monotonic()}
        fake_fyers.get_options_chain.return_value = []

        valid_contract = OptionsContract(
            symbol="NFO:NIFTY26DEC25000CE",
            underlying="NIFTY",
            expiry="2026-12-31",
            strike=25000.0,
            option_type="CE",
            last_price=180.0,
            oi=50000,
            oi_change=1200,
            volume=15000,
            delta=0.5,
            exchange="NFO",
        )
        fake_flattrade = MagicMock()
        fake_flattrade._is_mock = False
        flattrade_calls = 0

        def _ft_failover(*a, **k):
            nonlocal flattrade_calls
            flattrade_calls += 1
            # Fail on first call when called from Tier 0.9 or succeed when called from Tier 1b
            return [valid_contract]

        fake_flattrade.get_options_chain.side_effect = _ft_failover

        monkeypatch.setattr(m_opt, "_is_test_runner", lambda: False)
        monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **k: True)
        monkeypatch.setattr(m_opt, "get_data_broker", lambda: fake_fyers)
        monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
        monkeypatch.setattr(
            "brokers.session.get_all_brokers",
            lambda: {"fyers": fake_fyers, "flattrade": fake_flattrade},
        )
        monkeypatch.setattr(
            "brokers.session.get_standby_data_brokers",
            lambda: {"flattrade": fake_flattrade},
        )
        monkeypatch.setattr("market.feed_watchdog.is_standby_healthy_for_offload", lambda k: True)
        monkeypatch.setattr(
            "market.fyers_rate_gate.get_fyers_rate_gate",
            lambda: SimpleNamespace(get_diagnostics=lambda: {"congestion_tier": "GREEN"}),
        )
        monkeypatch.setattr(
            m_opt,
            "nse_get_options_chain",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("NSE scraper must not run")),
        )

        res = m_opt.get_options_chain("NIFTY", bypass_cache=True)
        assert len(res) == 1
        assert flattrade_calls == 1

        # Also verify Tier 0.9 -> Tier 1b never double-calls a standby broker that returned []
        with m_opt._CHAIN_CACHE_LOCK:
            m_opt._CHAIN_CACHE.clear()
        fake_flattrade.get_options_chain.reset_mock()
        fake_flattrade.get_options_chain.side_effect = None
        fake_flattrade.get_options_chain.return_value = []
        monkeypatch.setattr(
            "market.fyers_rate_gate.get_fyers_rate_gate",
            lambda: SimpleNamespace(get_diagnostics=lambda: {"congestion_tier": "RED"}),
        )
        monkeypatch.setattr(m_opt, "nse_get_options_chain", lambda *a, **k: [])
        res_empty = m_opt.get_options_chain("NIFTY", bypass_cache=True)
        assert res_empty == []
        assert fake_flattrade.get_options_chain.call_count == 1

    def test_warm_swr_served_before_nse_scraper_and_expired_swr_rejected(self, monkeypatch):
        from brokers.base import OptionsContract
        from market import options as m_opt

        contract = OptionsContract(
            symbol="NFO:NIFTY26DEC25000PE",
            underlying="NIFTY",
            expiry="2026-12-31",
            strike=25000.0,
            option_type="PE",
            last_price=145.0,
            oi=25000,
            oi_change=500,
            volume=9000,
            delta=-0.48,
            exchange="NFO",
        )
        fake_brk = MagicMock()
        fake_brk._is_mock = False
        fake_brk.get_options_chain.side_effect = RuntimeError("429 throttle")

        nse_calls = 0

        def _nse(*a, **k):
            nonlocal nse_calls
            nse_calls += 1
            return []

        monkeypatch.setattr(m_opt, "_is_test_runner", lambda: False)
        monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **k: True)
        monkeypatch.setattr(m_opt, "get_data_broker", lambda: fake_brk)
        monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
        monkeypatch.setattr("brokers.session.get_all_brokers", lambda: {"fyers": fake_brk})
        monkeypatch.setattr(m_opt, "nse_get_options_chain", _nse)

        # Warm cache (5 min old < 1800s): MUST serve SWR immediately without calling slow NSE scraper
        with m_opt._CHAIN_CACHE_LOCK:
            m_opt._CHAIN_CACHE.clear()
            m_opt._CHAIN_CACHE["NIFTY:nearest"] = (time.time() - 300.0, [contract])

        res_warm = m_opt.get_options_chain("NIFTY", bypass_cache=True)
        assert len(res_warm) == 1
        assert nse_calls == 0

        # Ancient cache (> 1800s): MUST NOT be served as stale intraday SWR
        with m_opt._CHAIN_CACHE_LOCK:
            m_opt._CHAIN_CACHE["NIFTY:nearest"] = (time.time() - 3600.0, [contract])

        res_old = m_opt.get_options_chain("NIFTY", bypass_cache=True)
        assert res_old == []
        assert nse_calls == 1

    def test_bse_index_never_calls_nse_scraper_and_depth_chain_bounded(self, monkeypatch):
        import inspect
        from brokers.base import OptionsContract
        from market import options as m_opt
        from market import fyers_rate_gate as frg

        with m_opt._CHAIN_CACHE_LOCK:
            m_opt._CHAIN_CACHE.clear()

        fake_brk = MagicMock()
        fake_brk._is_mock = False
        fake_brk.get_options_chain.side_effect = RuntimeError("broker error")
        monkeypatch.setattr(m_opt, "_is_test_runner", lambda: False)
        monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **k: True)
        monkeypatch.setattr(m_opt, "get_data_broker", lambda: fake_brk)
        monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
        monkeypatch.setattr("brokers.session.get_all_brokers", lambda: {"fyers": fake_brk})
        monkeypatch.setattr(
            m_opt,
            "nse_get_options_chain",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("BSE must never scrape NSE")),
        )

        assert m_opt.get_options_chain("SENSEX", bypass_cache=True) == []
        assert m_opt.get_options_chain("BANKEX", bypass_cache=True) == []

        # Live broker chain with zero oi_change must NOT stall on synchronous nse_get_options_chain
        zero_oi_contract = OptionsContract(
            symbol="NFO:NIFTY26DEC25000CE",
            underlying="NIFTY",
            expiry="2026-12-31",
            strike=25000.0,
            option_type="CE",
            last_price=120.0,
            oi=10000,
            oi_change=0,
            volume=5000,
            delta=0.5,
            exchange="NFO",
        )
        fake_brk.get_options_chain.side_effect = None
        fake_brk.get_options_chain.return_value = [zero_oi_contract]
        live_chain = m_opt.get_options_chain("NIFTY", bypass_cache=True)
        assert len(live_chain) == 1

        # Verify bounded DEPTH_CHAIN rate-gate timeout and singleflight follower wait cap in source
        frg_src = inspect.getsource(type(frg.get_fyers_rate_gate()).acquire)
        assert "timeout = 4.5" in frg_src
        opt_src = inspect.getsource(m_opt.get_options_chain)
        assert "wait_cap = 8.0" in opt_src
