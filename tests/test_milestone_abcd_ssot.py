"""Regression & invariant tests for Milestones A–D (SSOT storage, caching, CycleContext & Anti-FOMO)."""

from __future__ import annotations

import inspect
from collections import OrderedDict
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest


def _sample_bars(n: int = 40, base: float = 100.0, slope: float = 0.25) -> pd.DataFrame:
    start = datetime(2026, 12, 3, 9, 15)
    rows = []
    for i in range(n):
        c = base + slope * i
        rows.append(
            {
                "timestamp": start + timedelta(minutes=5 * i),
                "open": c - 0.3,
                "high": c + 0.6,
                "low": c - 0.6,
                "close": c,
                "volume": 10000 + i * 250,
            }
        )
    df = pd.DataFrame(rows).set_index("timestamp")
    return df


# ── Milestone A: Storage & Symbol Master SSOT ────────────────────────────────


def test_eod_db_path_uses_canonical_app_data_not_cwd(tmp_path, monkeypatch):
    from engine import eod_store

    monkeypatch.delenv("CHANAKYA_EOD_DB_PATH", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.chdir(tmp_path)
    resolved = eod_store._get_db_path()
    # Must resolve deterministically inside canonical app data or repo legacy, never tmp CWD
    assert resolved.parent.resolve() != tmp_path.resolve()
    assert resolved.name == "eod_bars.db"


def test_symbol_master_sqlite_index_and_o1_future_resolution(tmp_path, monkeypatch):
    from market import instrument_master, symbol_master

    db_file = tmp_path / "inst_master.db"
    monkeypatch.setattr(instrument_master, "_db_path", lambda: db_file)
    monkeypatch.setattr(instrument_master, "_POOL", None)

    from datetime import datetime, timedelta, timezone

    today_utc = datetime.now(timezone.utc).date()
    exp1 = today_utc + timedelta(days=15)
    exp2 = today_utc + timedelta(days=45)
    exp1_ts = str(int(datetime(exp1.year, exp1.month, exp1.day, tzinfo=timezone.utc).timestamp()))
    exp2_ts = str(int(datetime(exp2.year, exp2.month, exp2.day, tzinfo=timezone.utc).timestamp()))

    records = {
        "NFO:NIFTYNEARFUT": {
            "symTicker": "NFO:NIFTYNEARFUT",
            "underSym": "NIFTY",
            "optType": "XX",
            "strikePrice": -1.0,
            "expiryDate": exp1_ts,
            "minLotSize": 65,
            "tickSize": 0.05,
            "fyToken": "10101",
            "exSymName": "NIFTY NEAR FUT",
            "instrument_type": "FUTIDX",
            "expiry": exp1.isoformat(),
            "exchange": "NFO",
            "symbol": "NFO:NIFTYNEARFUT",
        },
        "NFO:NIFTYNEXTFUT": {
            "symTicker": "NFO:NIFTYNEXTFUT",
            "underSym": "NIFTY",
            "optType": "XX",
            "strikePrice": -1.0,
            "expiryDate": exp2_ts,
            "minLotSize": 65,
            "tickSize": 0.05,
            "fyToken": "10102",
            "exSymName": "NIFTY NEXT FUT",
            "instrument_type": "FUTIDX",
            "expiry": exp2.isoformat(),
            "exchange": "NFO",
            "symbol": "NFO:NIFTYNEXTFUT",
        },
        "NFO:RELIANCENEARFUT": {
            "symTicker": "NFO:RELIANCENEARFUT",
            "underSym": "RELIANCE",
            "optType": "XX",
            "strikePrice": -1.0,
            "expiryDate": exp1_ts,
            "minLotSize": 500,
            "tick_size": 0.05,
            "fyToken": "20202",
            "exSymName": "RELIANCE NEAR FUT",
            "instrument_type": "FUTSTK",
            "expiry": exp1.isoformat(),
            "exchange": "NFO",
            "symbol": "NFO:RELIANCENEARFUT",
        },
    }

    inserted = instrument_master.upsert_master_contracts("NFO", records)
    assert inserted == 3
    queried = instrument_master.query_master_contracts("NFO", underlying="NIFTY")
    assert len(queried) == 2

    symbol_master._UNDERLYING_ROWS_INDEX.clear()
    with patch("market.symbol_master.load_master", return_value=records):
        near_fut = symbol_master.resolve_active_future("NIFTY", exch="NFO")
        assert near_fut == "NFO:NIFTYNEARFUT"
        expiries = symbol_master.get_active_expiries("NIFTY", exch="NFO")
        assert [str(d) for d in expiries] == [exp1.isoformat(), exp2.isoformat()]


# ── Milestone B: Cache Standardization & Async Quote VWAP ───────────────────


def test_quotes_enrich_schedules_async_vwap_without_blocking():
    from brokers.base import Quote
    from market import quotes

    q = Quote(
        symbol="NSE:INFY-EQ",
        last_price=1500.0,
        open=1490.0,
        high=1510.0,
        low=1488.0,
        close=1485.0,
        vwap=None,
        volume=100000,
    )
    scheduled: list[str] = []
    with (
        patch.object(
            quotes, "_schedule_bg_vwap_fill", side_effect=lambda *a, **kw: scheduled.append(a[0])
        ),
        patch(
            "market.quotes._compute_raw_vwap",
            side_effect=AssertionError("must not block synchronously"),
        ),
        patch(
            "market.vwap_session_cache.get_vwap_session_cache",
            return_value=SimpleNamespace(get=lambda *a, **kw: None),
        ),
        patch(
            "engine.market_matrix.get_market_matrix",
            return_value=SimpleNamespace(get_vwap=lambda *a, **kw: None),
        ),
    ):
        quotes._enrich_quote(
            q,
            instrument="NSE:INFY-EQ",
            provider="fyers",
            source="REST",
            correlation_id="test-1",
        )
    assert scheduled == ["INFY-EQ"]


def test_caches_are_bounded_lru_or_single_flight():
    from analysis import feature_pipeline, fundamental, relative_strength
    from engine import trade_plan
    from market import indices

    assert isinstance(feature_pipeline._cache._store, OrderedDict)
    assert feature_pipeline._FEATURE_SINGLE_FLIGHT.max_size <= 512
    assert isinstance(fundamental._fund_cache, OrderedDict)
    assert isinstance(fundamental._yf_data_cache, OrderedDict)
    assert isinstance(trade_plan._TRADE_PLAN_CACHE, OrderedDict)
    assert relative_strength._RSRW_SINGLE_FLIGHT.max_size <= 128
    assert indices._FUTURES_SNAPSHOT_SINGLE_FLIGHT.max_size <= 64


def test_indices_futures_snapshot_coalesces_batch_quote_once():
    from market import indices

    indices._FUTURES_SNAPSHOT_SINGLE_FLIGHT.invalidate()
    seen_batches: list[list[str]] = []

    def _fake_get_quote(syms):
        seen_batches.append(list(syms))
        return {
            "NFO:NIFTY26DECFUT": SimpleNamespace(
                last_price=24550.0, volume=12000, oi=500000, provider="fyers_ws"
            ),
            "NSE:NIFTY 50": SimpleNamespace(last_price=24500.0, provider="fyers_ws"),
        }

    with (
        patch("market.symbol_master.resolve_active_future", return_value="NFO:NIFTY26DECFUT"),
        patch("market.quotes.get_quote", side_effect=_fake_get_quote),
    ):
        snap = indices.get_index_futures_snapshot("NIFTY")

    assert snap["status"] == "REAL_LIVE"
    assert snap["basis"] == 50.0
    assert len(seen_batches) == 1
    assert set(seen_batches[0]) == {"NFO:NIFTY26DECFUT", "NSE:NIFTY 50"}


# ── Milestone C: Pre-Open Warmup & CycleContext Reuse ────────────────────────


def test_preopen_parquet_to_market_matrix_warmup_zero_rest(tmp_path):
    from engine.data_sync_scheduler import DataSyncScheduler
    from engine.historical_warehouse import HistoricalWarehouse
    from engine.market_matrix import MarketMatrix

    wh = HistoricalWarehouse(base_dir=tmp_path / "wh")
    df = _sample_bars(30, base=24000.0, slope=5.0)
    wh.save_bars("NIFTY", "5minute", df)

    mm = MarketMatrix()
    sched = DataSyncScheduler()

    with (
        patch("engine.historical_warehouse.HistoricalWarehouse", return_value=wh),
        patch("engine.market_matrix.get_market_matrix", return_value=mm),
        patch("market.history.get_ohlcv", side_effect=AssertionError("REST get_ohlcv forbidden")),
    ):
        res = sched.warm_market_matrix_from_warehouse(symbols=["NIFTY"], days=3, force=True)

    assert res["status"] == "SUCCESS"
    assert res["seeded_symbols"] == 1
    assert res["seeded_bars"] >= 20
    warmed_df = mm.get_candles_df("NIFTY", timeframe="5m", limit=50, fallback_to_warehouse=False)
    assert warmed_df is not None and len(warmed_df) >= 20


def test_detectors_reuse_cycle_ohlcv_and_quotes_map():
    from engine.detectors import orb, trend_day_continuation

    df_5m = _sample_bars(35, base=500.0, slope=0.8)
    df_5m.iloc[-1, df_5m.columns.get_loc("close")] = float(df_5m["high"].iloc[:3].max()) + 4.0
    df_5m.iloc[-1, df_5m.columns.get_loc("volume")] = 90000

    quotes_map = {
        "NSE:NIFTY 50": SimpleNamespace(last_price=24500.0, vwap=24450.0, change_pct=0.45),
        "NSE:INFY": SimpleNamespace(
            last_price=float(df_5m["close"].iloc[-1]), vwap=510.0, change_pct=1.8
        ),
    }

    with patch("market.quotes.get_quote", side_effect=AssertionError("must reuse quotes_map")):
        orb_alert = orb.detect_opening_range_breakout(
            "INFY",
            df=df_5m,
            ltp=float(df_5m["close"].iloc[-1]),
            vwap=510.0,
            rvol=2.1,
            ref_time=datetime(2026, 12, 3, 10, 0),
            ignore_time_gate=True,
            quotes_map=quotes_map,
        )
        assert orb_alert is None or orb_alert.symbol == "INFY"

        pb_alert = trend_day_continuation.detect_trend_day_pullback(
            symbol="INFY",
            df_5m=df_5m,
            ltp=float(df_5m["close"].iloc[-1]),
            now_dt=datetime(2026, 12, 3, 11, 0),
            rvol_val=1.6,
            quotes_map=quotes_map,
        )
        assert pb_alert is None or pb_alert.symbol == "INFY"


# ── Milestone D: Pre-Trigger Staging Ordering & Horizon Anti-FOMO ────────────


def test_scan_equity_nfo_now_stages_armed_radar_before_tasks():
    from engine.auto_alert_engine import AutoAlertEngine
    from engine.pipeline.universe_scheduler import run_armed_radar_pretrigger_pass

    src = (
        inspect.getsource(AutoAlertEngine._scan_equity_nfo_prepare)
        + "\n"
        + inspect.getsource(AutoAlertEngine._scan_equity_nfo_execute)
    )
    pos_armed = src.index("run_armed_radar_pretrigger_pass(")
    pos_executor = src.index("_get_persistent_engine_pool(")
    assert pos_armed < pos_executor, "Pre-trigger armed_radar must run BEFORE detector pool launch"
    helper_src = inspect.getsource(run_armed_radar_pretrigger_pass)
    assert "armed_radar.evaluate_universe(" in helper_src


def test_horizon_aware_anti_fomo_routes_extended_entries_to_pullback():
    from analysis.pullback_engine import evaluate_anti_fomo_entry
    from engine.level_state_machine import resolve_horizon_no_chase_atr

    assert resolve_horizon_no_chase_atr("5m") == 0.45
    assert resolve_horizon_no_chase_atr("15m") == 0.85
    assert resolve_horizon_no_chase_atr("day") == 1.50

    df_5m = _sample_bars(30, base=100.0, slope=0.1)
    # Pivot 103.0, LTP 106.0 -> ~3 pts extended vs small 5m ATR -> WAIT_FOR_PULLBACK
    res_5m = evaluate_anti_fomo_entry(
        df_5m,
        106.0,
        pivot_price=103.0,
        direction="BULLISH",
        timeframe="5m",
    )
    assert res_5m.is_extended is True
    assert res_5m.action_directive == "WAIT_FOR_PULLBACK"
    assert res_5m.no_chase_atr == pytest.approx(0.45)
    assert res_5m.recommended_entry == res_5m.pullback_limit_entry
    assert res_5m.no_chase_boundary < 106.0


def test_wave_e_nse_scraper_gamma_quotes_and_secondary_ohlcv_map():
    from engine.auto_alert_engine import AutoAlertEngine
    from engine.detectors.gamma_blast import _resolve_option_ltp
    from market import nse_scraper
    from market.single_flight_cache import SingleFlightCache

    assert isinstance(nse_scraper._NSE_SNAPSHOT_CACHE, SingleFlightCache)
    assert nse_scraper._NSE_SNAPSHOT_CACHE.max_size <= 64

    with patch("market.quotes.get_ltp", side_effect=AssertionError("must reuse quotes_map")):
        ltp = _resolve_option_ltp(
            "NFO:NIFTY26DEC24500CE",
            quotes_map={"NFO:NIFTY26DEC24500CE": SimpleNamespace(last_price=142.5)},
        )
    assert ltp == pytest.approx(142.5)

    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    df_day = _sample_bars(30, base=200.0, slope=0.5)
    with patch("market.history.get_ohlcv", side_effect=AssertionError("must reuse ohlcv_map")):
        picked = eng._resolve_daily_fallback_df(
            "INFY",
            "INFY",
            "NSE",
            ohlcv_map={"INFY:day": df_day},
            days=60,
            min_bars=20,
            is_test_env=False,
        )
    assert picked is df_day

    for method_name in (
        "scan_smc_orderblock_retests",
        "scan_breakout_retests",
        "scan_institutional_reversals",
        "scan_chart_pattern_setups",
        "scan_strat_scalps",
        "scan_darvas_boxes",
        "scan_predator_liquidity_sweeps",
        "scan_initial_balance_setups",
        "scan_turtle_soup_sweeps",
    ):
        sig = inspect.signature(getattr(AutoAlertEngine, method_name))
        assert "ohlcv_map" in sig.parameters, f"{method_name} missing ohlcv_map parameter"


def test_wave_f_events_baseline_oi_orb_persistence_and_bounded_caches(tmp_path, monkeypatch):
    from engine import index_velocity, market_internals, market_regime_gate
    from engine.auto_alert_engine import AutoAlertEngine
    from market import events, options, universe_depth_radar
    from market.single_flight_cache import SingleFlightCache

    # 1. Events SingleFlight + Disk snapshot roundtrip
    assert isinstance(events._EVENTS_CACHE, SingleFlightCache)
    assert events._EVENTS_CACHE.max_size <= 128
    monkeypatch.setattr(
        events, "_event_cache_file", lambda kind, d=None: tmp_path / f"events_{kind}.json"
    )
    sample_ev = events.EarningsEvent(
        symbol="INFY",
        company="Infosys",
        date="2026-12-10",
        purpose="Financial Results",
    )
    events._write_disk_event_cache("earnings", [sample_ev])
    loaded_ev = events._read_disk_event_cache("earnings", max_age_sec=3600.0)
    assert loaded_ev is not None and loaded_ev[0]["symbol"] == "INFY"

    # 2. Option chain baseline OI persistence roundtrip
    monkeypatch.setattr(options, "_is_test_runner", lambda: False)
    monkeypatch.setattr(
        options, "_baseline_oi_cache_path", lambda d: tmp_path / f"baseline_{d}.json"
    )
    with options._BASELINE_LOCK:
        options._STRIKE_BASELINE_OI.clear()
        options._STRIKE_BASELINE_OI["NIFTY_2026-12-31_24500_CE"] = 123456
        options._flush_baseline_oi_locked("2026-12-03", force=True)
        options._STRIKE_BASELINE_OI.clear()
        options._load_baseline_oi_locked("2026-12-03")
        assert options._STRIKE_BASELINE_OI.get("NIFTY_2026-12-31_24500_CE") == 123456
        options._STRIKE_BASELINE_OI.clear()

    # 3. AutoAlertEngine ORB-15 disk persistence roundtrip
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    eng._cached_orb_levels = {"NSE:RELIANCE": ("20261203", 1305.0, 1290.0, 15.0, 1297.5)}
    monkeypatch.setattr(eng, "_orb_levels_cache_path", lambda s: tmp_path / f"orb_{s}.json")
    eng._save_orb_levels_to_disk("20261203")
    eng._cached_orb_levels.clear()
    with patch("engine.auto_alert_engine.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 12, 3, 10, 0)
        eng._load_orb_levels_from_disk()
    assert eng._cached_orb_levels["NSE:RELIANCE"][1] == pytest.approx(1305.0)

    # 4. Bounded OrderedDict LRUs
    assert isinstance(index_velocity._velocity_cache, OrderedDict)
    assert isinstance(index_velocity._PREMIUM_VELOCITY_CACHE, OrderedDict)
    assert isinstance(market_internals._INTERNALS_CACHE, OrderedDict)
    assert isinstance(market_regime_gate._index_tide_cache, OrderedDict)
    assert isinstance(universe_depth_radar._RADAR_CACHE, OrderedDict)


def test_rca_blended_outcome_provenance_and_tick_warehouse_path_ssot(tmp_path, monkeypatch):
    from engine.detector_circuit_breaker import DetectorCircuitBreaker
    from engine.tick_warehouse import _default_tick_warehouse_dir

    breaker = DetectorCircuitBreaker(ledger_file=tmp_path / "det_perf.json", min_samples=4)
    breaker.record_outcome(
        "blend-loss-1",
        "NIFTY",
        "ORB_BREAKOUT",
        "LOSS",
        -1.0,
        provenance="ALERT_FORWARD_PATH_BLENDED",
    )
    for i in range(4):
        breaker.record_outcome(
            f"blend-win-{i}",
            "NIFTY",
            "ORB_BREAKOUT",
            "WIN",
            1.6,
            provenance="ALERT_FORWARD_PATH_BLENDED",
        )
    metrics = breaker.get_metrics("ORB_BREAKOUT")
    assert metrics.sample_count == 5
    # Blended forward paths are accepted safely without claiming verified kelly edge
    assert metrics.status == "NORMAL"
    assert metrics.kelly_fraction == 0.0

    monkeypatch.chdir(tmp_path)
    resolved_tw = _default_tick_warehouse_dir()
    assert resolved_tw.is_absolute()
    assert resolved_tw.resolve() != (tmp_path / "data" / "warehouse").resolve()
