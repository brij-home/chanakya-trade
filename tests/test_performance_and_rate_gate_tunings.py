"""
tests/test_performance_and_rate_gate_tunings.py
─────────────────────────────────────────────────
Deterministic regression tests verifying:
1. Pre-warming chains_map in AutoAlertEngine to eliminate parallel detector REST races.
2. quotes_map and targets passthrough to asymmetric_radar.
3. AsymmetricRadar Stage 0 RAM pre-filter and 16.0s internal SLA timeout guard.
4. MarketMatrix in-RAM synthesized intraday bars resolution in market.history.get_ohlcv.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock
import pandas as pd

from engine.asymmetric_radar import AsymmetricOpportunityRadar
from engine.auto_alert_engine import AutoAlertEngine
from market.history import get_ohlcv


class TestAutoAlertEngineChainsPrewarming:
    """Pre-warming chains_map eliminates 12-thread parallel REST races on options chains."""

    def test_chains_map_prewarmed_for_core_indices(self, monkeypatch):
        mock_chain = [MagicMock(symbol="NSE:NIFTY26N0923500CE", last_price=150.0)]
        mock_get_chain = MagicMock(return_value=mock_chain)
        monkeypatch.setattr("market.options.get_options_chain", mock_get_chain)

        engine = AutoAlertEngine()
        # Mock session to active
        monkeypatch.setattr(
            "engine.auto_alert_engine.get_current_ist_session",
            lambda: {"equity_nfo": True, "commodity": False, "currency": False},
        )
        monkeypatch.setattr(engine, "_get_cycle_quotes", lambda: {})
        monkeypatch.setattr(engine, "_should_run_detector", lambda name, cadence: False)

        # Run scan
        engine.scan_equity_nfo_now()

        # Both NIFTY and BANKNIFTY should be pre-warmed
        called_symbols = [c.args[0] for c in mock_get_chain.call_args_list]
        assert "NIFTY" in called_symbols
        assert "BANKNIFTY" in called_symbols


class TestAsymmetricRadarTunings:
    """Asymmetric radar accepts quotes_map, scoped universe, and enforces Stage 0 RAM pre-filter."""

    def test_asymmetric_radar_uses_passed_quotes_map(self, monkeypatch):
        radar = AsymmetricOpportunityRadar()
        mock_quote = MagicMock(last_price=2500.0, ltp=2500.0, volume=1000000, change_pct=1.5)
        quotes_map = {"NSE:RELIANCE": mock_quote, "RELIANCE": mock_quote}

        mock_get_quote = MagicMock(
            side_effect=RuntimeError("Must not call get_quote when quotes_map is passed")
        )
        monkeypatch.setattr("market.quotes.get_quote", mock_get_quote)

        # Should execute using passed quotes_map without batch-fetching RELIANCE from get_quote
        res = radar.scan_asymmetric_opportunities(
            quotes_map=quotes_map,
            universe=["RELIANCE"],
            top_n=2,
        )
        assert isinstance(res, list)
        for c in mock_get_quote.call_args_list:
            arg = c.args[0]
            if isinstance(arg, list):
                assert "RELIANCE" not in arg and "NSE:RELIANCE" not in arg
            else:
                assert arg not in ("RELIANCE", "NSE:RELIANCE")

    def test_asymmetric_radar_stage_0_prefilter_drops_zero_ltp(self, monkeypatch):
        radar = AsymmetricOpportunityRadar()
        # Zero LTP quote
        mock_zero = MagicMock(last_price=0.0, ltp=0.0, volume=0)
        quotes_map = {"NSE:DEADSTOCK": mock_zero}

        mock_get_ohlcv = MagicMock(side_effect=RuntimeError("Must not fetch OHLCV for dead stock"))
        monkeypatch.setattr("market.history.get_ohlcv", mock_get_ohlcv)

        res = radar.scan_asymmetric_opportunities(
            quotes_map=quotes_map,
            universe=["DEADSTOCK"],
            top_n=2,
        )
        assert res == []
        mock_get_ohlcv.assert_not_called()

    def test_asymmetric_radar_sla_timeout_and_non_blocking_shutdown(self, monkeypatch):
        radar = AsymmetricOpportunityRadar()
        mock_quote = MagicMock(last_price=100.0, ltp=100.0, volume=50000)
        quotes_map = {"NSE:SLOW": mock_quote}

        def _slow_ohlcv(*args, **kwargs):
            time.sleep(0.3)
            return pd.DataFrame()

        monkeypatch.setattr("market.history.get_ohlcv", _slow_ohlcv)

        t0 = time.time()
        res = radar.scan_asymmetric_opportunities(
            quotes_map=quotes_map,
            universe=["SLOW"],
            top_n=2,
        )
        elapsed = time.time() - t0
        # Must finish gracefully without blocking
        assert elapsed < 5.0
        assert isinstance(res, list)


class TestMarketMatrixIntradayResolution:
    """get_ohlcv returns synthesized bars from MarketMatrix in RAM without broker /history REST calls."""

    def test_get_ohlcv_resolves_from_market_matrix(self, monkeypatch):
        df_synthesized = pd.DataFrame(
            [
                {"open": 100.0, "high": 105.0, "low": 99.0, "close": 104.0, "volume": 5000},
                {"open": 104.0, "high": 106.0, "low": 103.0, "close": 105.5, "volume": 6000},
                {"open": 105.5, "high": 107.0, "low": 105.0, "close": 106.0, "volume": 7000},
            ],
            index=pd.date_range("2026-11-04 09:15:00", periods=3, freq="5min"),
        )

        mock_mm = MagicMock()
        mock_mm.get_candles_df.return_value = df_synthesized
        monkeypatch.setattr("engine.market_matrix.get_market_matrix", lambda: mock_mm)

        # Mock broker to verify it is NOT called
        mock_broker = MagicMock()
        mock_broker.get_historical_data.side_effect = RuntimeError(
            "Broker REST /history must not be called"
        )
        monkeypatch.setattr("brokers.session.get_data_broker", lambda: mock_broker)
        monkeypatch.setattr(
            "engine.historical_warehouse.historical_warehouse.has_bars", lambda *a, **k: False
        )

        # Clear cache to guarantee hermetic test isolation under parallel xdist workers
        from market.history import clear_df_memory_cache

        clear_df_memory_cache()

        # Query 5m intraday bars for 1 day
        res = get_ohlcv("SBIN", exchange="NSE", interval="5m", days=1)
        clear_df_memory_cache()
        assert not res.empty
        assert len(res) == 3
        assert list(res.columns) == ["open", "high", "low", "close", "volume"]
        mock_broker.get_historical_data.assert_not_called()


class TestScanPipelineStallPrevention:
    """Holistic regression tests preventing 298s scan stalls and 19-detector timeouts."""

    def test_precompute_cycle_features_scopes_to_active_targets_only(self):
        import numpy as np
        from engine.pipeline.universe_scheduler import precompute_cycle_features

        dates = pd.date_range("2026-12-08 09:15", periods=20, freq="5min")
        df = pd.DataFrame(
            {
                "open": np.linspace(100, 102, 20),
                "high": np.linspace(101, 103, 20),
                "low": np.linspace(99, 101, 20),
                "close": np.linspace(100.5, 102.5, 20),
                "volume": np.full(20, 1000.0),
            },
            index=dates,
        )
        ohlcv_map = {f"SYM{i}:5m": df for i in range(120)}
        called_syms: list[str] = []

        def _fake_compute(sym, frame, *, use_cache=True):
            called_syms.append(sym)
            return {"status": "AVAILABLE", "symbol": sym}

        res = precompute_cycle_features(
            ohlcv_map,
            active_symbols=["NSE:SYM0", "SYM3", "SYM99"],
            compute_fn=_fake_compute,
        )
        assert called_syms == ["SYM0", "SYM3", "SYM99"]
        assert set(res.keys()) == {"SYM0", "SYM3", "SYM99"}

    def test_compute_causal_bar_microstructure_numpy_parity(self):
        import numpy as np
        from engine.feature_bus import compute_causal_bar_microstructure

        rng = np.random.default_rng(12)
        n = 80
        close = 500.0 + np.cumsum(rng.normal(0.0, 1.2, n))
        high = close + np.abs(rng.normal(0.8, 0.3, n)) + 0.1
        low = close - np.abs(rng.normal(0.8, 0.3, n)) - 0.1
        df = pd.DataFrame(
            {
                "open": close - 0.2,
                "high": high,
                "low": low,
                "close": close,
                "volume": rng.integers(500, 5000, n).astype(float),
            },
            index=pd.date_range("2026-12-08 09:15", periods=n, freq="5min"),
        )
        out = compute_causal_bar_microstructure(df)

        # Reference pandas checks for exact parity
        s_close = df["close"]
        s_high = df["high"]
        s_low = df["low"]
        er_ref = (
            (
                (s_close - s_close.shift(12)).abs()
                / s_close.diff().abs().rolling(12, min_periods=1).sum().clip(lower=1e-6)
            )
            .clip(0.0, 1.0)
            .fillna(0.4)
            .to_numpy()
        )
        rv_ref = (
            np.log(s_close / s_close.shift(1).clip(lower=1e-6))
            .rolling(20, min_periods=5)
            .std()
            .mul(np.sqrt(78.0 * 252.0) * 100.0)
            .fillna(15.0)
            .to_numpy()
        )
        hl_ref = (s_high - s_low).clip(lower=1e-6)
        clv_ref = ((2.0 * s_close - s_high - s_low) / hl_ref).clip(-1.0, 1.0).fillna(0.0)
        ofi_ref = clv_ref.rolling(3, min_periods=1).mean().to_numpy()
        vpin_ref = clv_ref.abs().rolling(10, min_periods=1).mean().to_numpy()

        assert np.allclose(out["er_12"], er_ref, atol=1e-9)
        assert np.allclose(out["rv_20"], rv_ref, atol=1e-8)
        assert np.allclose(out["ofi_bar"], ofi_ref, atol=1e-9)
        assert np.allclose(out["vpin_bar"], vpin_ref, atol=1e-9)

    def test_sector_rotation_non_blocking_skips_cold_fetch(self, monkeypatch):
        from analysis import sector_rotation

        monkeypatch.setattr(sector_rotation, "_RRG_STALE_CACHE", (0.0, []))
        monkeypatch.setattr(sector_rotation, "_RRG_BG_INFLIGHT", True)
        monkeypatch.setattr("engine.analysis_cache.analysis_cache.get_macro", lambda *a, **k: None)

        def _fail_history(*a, **k):
            raise AssertionError("get_ohlcv must not run synchronously when non_blocking=True")

        monkeypatch.setattr("market.history.get_ohlcv", _fail_history)
        res = sector_rotation.get_directional_sector_constituents(non_blocking=True)
        assert res == {"BULLISH": set(), "BEARISH": set()}

    def test_warm_cycle_target_chains_honors_wall_budget(self):
        from engine.pipeline.universe_scheduler import warm_cycle_target_chains

        def _slow_chain(sym):
            if sym == "NIFTY":
                return [MagicMock(symbol="NIFTYCE")]
            time.sleep(1.5)
            return [MagicMock(symbol=f"{sym}CE")]

        chains_map: dict[str, list] = {}
        t0 = time.perf_counter()
        warm_cycle_target_chains(
            ["NIFTY", "SBIN", "INFY", "TCS", "LT"],
            chains_map=chains_map,
            fetch_chain_fn=_slow_chain,
            watched_indices=("NIFTY",),
            wall_budget_sec=0.5,
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.2
        assert "NIFTY" in chains_map

    def test_warm_armed_radar_daily_levels_uses_local_eod_without_rest(self, monkeypatch):
        import numpy as np
        from engine.daily_levels import daily_levels_store
        from engine.pipeline.universe_scheduler import (
            background_task_runner,
            warm_armed_radar_daily_levels,
        )

        s_date = daily_levels_store._get_today_session_date()
        with daily_levels_store._lock:
            daily_levels_store._memory_cache.pop(f"{s_date}:RELIANCE", None)
        monkeypatch.setattr(daily_levels_store, "load_from_disk", lambda *a, **k: 0)
        monkeypatch.setattr(background_task_runner, "submit", lambda *a, **k: False)
        monkeypatch.setattr(
            "market.history.get_ohlcv",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("No REST history in armed warm")),
        )
        monkeypatch.setattr(
            "market.quotes.get_quote",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("No REST quote in armed warm")),
        )

        df_day = pd.DataFrame(
            {
                "open": np.array([1290.0, 1300.0]),
                "high": np.array([1315.0, 1320.0]),
                "low": np.array([1285.0, 1295.0]),
                "close": np.array([1305.0, 1310.0]),
                "volume": np.array([100000.0, 110000.0]),
            },
            index=pd.date_range("2026-12-06", periods=2, freq="B"),
        )
        res = warm_armed_radar_daily_levels(
            ["RELIANCE"],
            quotes_map={"NSE:RELIANCE": MagicMock(last_price=1312.0, ltp=1312.0, close=1305.0)},
            ohlcv_map={"RELIANCE:day": df_day},
            wall_budget_sec=1.5,
        )
        assert "RELIANCE" in res
        assert res["RELIANCE"].pdh == 1315.0 or res["RELIANCE"].pdh == 1320.0

    def test_alert_scrutiny_fast_llm_timeout_cooldown(self, monkeypatch):
        from engine.alert_scrutiny import AlertScrutinyAuditor
        from engine.llm_deadline import reset_label_cooldown

        reset_label_cooldown("alert-scrutiny")
        auditor = AlertScrutinyAuditor()
        auditor._fast_provider = MagicMock()
        call_count = 0

        def _timeout_deadline(*a, **k):
            nonlocal call_count
            call_count += 1
            raise TimeoutError("LLM call exceeded 7.500s deadline (alert-scrutiny)")

        monkeypatch.setattr("engine.llm_deadline.run_with_deadline", _timeout_deadline)
        dummy_alert = MagicMock(
            alert_id="aa-test-nifty-20261208",
            symbol="NIFTY",
            alert_type="MTF_OTE_STOCH_SCALP",
            direction="BULLISH",
            ltp=24500.0,
            trigger_level=24495.0,
            stop_loss=24470.0,
            target_level=24570.0,
            no_chase_boundary=24510.0,
            metrics={},
        )
        assert (
            auditor._execute_fast_llm_scrutiny(dummy_alert, {}, timeout=0.1, min_score=70) is None
        )
        assert (
            auditor._execute_fast_llm_scrutiny(dummy_alert, {}, timeout=0.1, min_score=70) is None
        )
        # 3rd call must short-circuit immediately without invoking run_with_deadline again
        assert (
            auditor._execute_fast_llm_scrutiny(dummy_alert, {}, timeout=0.1, min_score=70) is None
        )
        assert call_count == 2
        reset_label_cooldown("alert-scrutiny")
