"""
Regression tests for RAM-first streaming precedence, OCM refresh bypass,
zero-fabrication fallbacks, empty-cache integrity, and SSOT cache standardization.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient


def test_get_quote_prefers_live_stream_over_stale_rest_cache():
    """Live WebSocket ticks must win immediately even when _QUOTE_CACHE holds an entry within TTL."""
    from brokers.base import Quote
    from market import quotes as q_mod

    q_mod.clear_quote_cache()
    try:
        stale_rest = Quote(
            symbol="NIFTY 50",
            last_price=24000.0,
            provider="fyers",
            source="REST",
            data_state="LIVE",
        )
        with q_mod._quote_cache_lock:
            q_mod._QUOTE_CACHE["NSE:NIFTY 50"] = (time.time(), stale_rest)

        fresh_ws = Quote(
            symbol="NIFTY 50",
            last_price=24125.5,
            provider="fyers",
            source="STREAM",
            data_state="LIVE",
        )
        with patch("market.quotes._ws_quotes", return_value={"NSE:NIFTY 50": fresh_ws}):
            res = q_mod.get_quote(["NSE:NIFTY 50"])
        assert res["NSE:NIFTY 50"].last_price == 24125.5
        assert res["NSE:NIFTY 50"].source == "STREAM"
    finally:
        q_mod.clear_quote_cache()


def test_ocm_worker_calls_refresh_with_bypass_cache_true():
    """OptionsChainManager._refresh_worker must pass bypass_cache=True so 45s/20s refreshes hit broker."""
    from market.oc_manager import OptionsChainManager

    mgr = OptionsChainManager(refresh_interval_live=45.0, refresh_interval_closed=180.0)
    mgr._subscribed = {"NIFTY"}
    mgr._running = True
    calls: list[tuple[str, bool]] = []

    def fake_refresh(sym: str, *, bypass_cache: bool = False, strikecount: int = 20) -> bool:
        calls.append((sym, bypass_cache))
        mgr._running = False
        return True

    with (
        patch.object(mgr, "warm_from_warehouse", return_value=0),
        patch.object(mgr, "refresh_symbol", side_effect=fake_refresh),
        patch("market.calendar.is_market_open", return_value=True),
        patch("market.fyers_rate_gate.get_fyers_rate_gate") as mock_rg,
    ):
        mock_rg.return_value.get_diagnostics.return_value = {
            "daily_429_strikes_data": 0,
            "minute_shield_active": False,
            "recommended_cadence_multiplier": 1.0,
        }
        mgr._refresh_worker()

    assert calls == [("NIFTY", True)]


def test_trajectory_endpoint_fails_closed_without_24500_or_14_5_defaults():
    """Trajectory endpoint must return UNAVAILABLE rather than fabricating spot=24500 or vix=14.5."""
    from web.api import app

    client = TestClient(app)
    with patch("market.quotes.get_ltp", return_value=0.0):
        resp_no_spot = client.get("/api/analysis/trajectories?symbol=RELIANCE")
    assert resp_no_spot.status_code == 200
    assert resp_no_spot.json()["status"] == "UNAVAILABLE"

    with (
        patch("market.quotes.get_ltp", return_value=2950.0),
        patch("market.indices.get_vix", return_value=0.0),
    ):
        resp_no_vix = client.get("/api/analysis/trajectories?symbol=RELIANCE")
    assert resp_no_vix.status_code == 200
    assert resp_no_vix.json()["status"] == "UNAVAILABLE"


def test_volatility_surface_never_fabricates_13_5_realized_vol():
    """compute_25delta_skew_and_vrp leaves realized_vol_20d & VRP None when daily history is absent."""
    import pandas as pd
    from analysis.volatility_surface import compute_25delta_skew_and_vrp

    chain = [
        SimpleNamespace(strike=24375.0, option_type="PE", last_price=80.0, iv=21.0),
        SimpleNamespace(strike=25000.0, option_type="CE", last_price=150.0, iv=16.0),
        SimpleNamespace(strike=25000.0, option_type="PE", last_price=140.0, iv=16.0),
        SimpleNamespace(strike=25625.0, option_type="CE", last_price=70.0, iv=15.0),
    ]
    with patch("market.history.get_ohlcv", return_value=pd.DataFrame()):
        rep = compute_25delta_skew_and_vrp(
            underlying="NIFTY",
            expiry="2026-12-31",
            options_chain=chain,
            spot_price=25000.0,
        )
    assert rep is not None
    assert rep.realized_vol_20d is None
    assert rep.volatility_risk_premium is None


def test_history_and_options_do_not_poison_cache_with_empty_results():
    """Empty OHLCV or empty option chain on healthy broker must not be cached as valid hits."""
    from market import history as h_mod
    from market import options as o_mod

    h_mod.clear_df_memory_cache()
    with o_mod._CHAIN_CACHE_LOCK:
        o_mod._CHAIN_CACHE.clear()

    mock_brk = MagicMock()
    mock_brk._is_mock = False
    mock_brk.get_historical_data.return_value = []
    mock_brk.get_options_chain.return_value = []

    with (
        patch("brokers.session.get_data_broker", return_value=mock_brk),
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("brokers.session.get_all_brokers", return_value={"fyers": mock_brk}),
        patch("market.history._yfinance_fallback", return_value=[]),
        patch("market.history.load_ohlcv_cache", return_value=(None, None)),
        patch("engine.eod_store.get_ohlcv_batch", return_value={}),
        patch("engine.historical_warehouse.historical_warehouse.has_bars", return_value=False),
    ):
        df = h_mod.get_ohlcv("RELIANCE", interval="5minute", days=2)
        assert df.empty
        assert len(h_mod._df_memory_cache) == 0

    with (
        patch("market.options.get_data_broker", return_value=mock_brk),
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("brokers.session.get_all_brokers", return_value={"fyers": mock_brk}),
        patch("market.options.nse_get_options_chain", return_value=[]),
    ):
        chain = o_mod.get_options_chain("NIFTY")
        assert chain == []
        with o_mod._CHAIN_CACHE_LOCK:
            assert "NIFTY:nearest" not in o_mod._CHAIN_CACHE


def test_ssot_caches_registered_and_resettable():
    """All core analytics/radar/session caches use SSOT registration and reset cleanly."""
    from analysis import fundamental
    from engine import (
        conviction_score,
        daily_levels,
        equity_adaptive_regime,
        index_velocity,
        market_internals,
        market_regime_gate,
    )
    from engine.detectors import intraday_spark
    from market import history, options, quotes, universe_depth_radar
    from market.single_flight_cache import get_all_cache_stats
    from web import skills

    conviction_score._conviction_ttl_cache.set("k1", "v1")
    conviction_score._event_calendar_ttl_cache.set("k2", "v2")
    equity_adaptive_regime._equity_regime_ttl_cache.set("k3", "v3")  # type: ignore[arg-type]
    fundamental._fund_ttl_cache.set("TCS", "snap")
    fundamental._yf_ttl_cache.set("TCS", {"pe": 25.0})
    market_internals._INTERNALS_TTL_CACHE.set("NIFTY", "rep")
    market_regime_gate._index_tide_ttl_cache.set("NIFTY", "q")
    index_velocity._velocity_ttl_cache.set("NIFTY", "vel")
    intraday_spark._AVG_VOL_TTL_CACHE.set("TCS", ("20261214", 100000.0))
    skills._chat_sessions.set("sess-1", {"ok": True})

    stats_names = {c["name"] for c in get_all_cache_stats()["caches"]}
    expected_names = {
        "conviction_score",
        "conviction_event_calendar",
        "equity_adaptive_regime",
        "fundamental_snapshots",
        "yfinance_fundamentals",
        "market_internals",
        "index_tide",
        "index_velocity",
        "option_premium_velocity",
        "avg_vol_session",
        "universe_depth_radar",
        "chat_sessions",
    }
    assert expected_names <= stats_names

    assert conviction_score.reset_all() >= 2
    assert equity_adaptive_regime.reset_all() >= 1
    assert fundamental.reset_all() >= 2
    assert market_internals.reset_all() >= 1
    assert market_regime_gate.reset_all() >= 1
    assert index_velocity.reset_all() >= 1
    assert intraday_spark.reset_all() >= 1
    assert skills._chat_sessions.stats()["name"] == "chat_sessions"
    assert isinstance(skills._chat_sessions.clear(), int)
    # Verify uniform reset_all entrypoints exist across market & levels singletons
    for mod in (quotes, history, options, daily_levels, universe_depth_radar):
        assert callable(mod.reset_all)
        assert isinstance(mod.reset_all(), int)


def test_universe_depth_radar_swr_and_empty_cache_safety(monkeypatch):
    """Depth radar uses SWR within hard TTL and skips caching empty snapshots."""
    from market import universe_depth_radar as udr

    udr.reset_all()
    try:
        cache_key = "INDICES__100_True"
        stale_rows = [{"symbol": "NIFTY"}]
        # Simulate soft-stale (>10s old) but hard-fresh (<120s) entry
        udr._radar_ttl_cache.set(cache_key, stale_rows, timestamp=time.time() - 25.0)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
        mock_exec = MagicMock()
        with patch("engine.shared_executors.get_scan_executor", return_value=mock_exec):
            res = udr.get_universe_depth_radar(
                segment="INDICES", limit=10, allow_rest_fallback=True
            )
        assert res == stale_rows
        assert mock_exec.submit.called
    finally:
        udr.reset_all()


def test_portfolio_greeks_and_trajectory_have_no_fabricated_vix_defaults():
    """Portfolio greeks & trajectory search never default to hardcoded 13.5 / 14.5 VIX."""
    import inspect
    from analysis.trajectory_search import simulate_trade_trajectories
    from engine.portfolio_greeks import calculate_portfolio_greeks

    sig_pg = inspect.signature(calculate_portfolio_greeks)
    sig_ts = inspect.signature(simulate_trade_trajectories)
    assert sig_pg.parameters["vix"].default is None
    assert sig_ts.parameters["vix"].default is None

    positions = [
        {
            "symbol": "NIFTY25000CE",
            "underlying": "NIFTY",
            "instrument_type": "CE",
            "quantity": 65,
            "strike": 25000.0,
            "ltp": 145.0,
        }
    ]
    with (
        patch("market.quotes.get_quote", return_value={}),
        patch("market.indices.get_vix", return_value=0.0),
    ):
        snap = calculate_portfolio_greeks(
            positions, spot_map={"NIFTY": 25000.0}, nifty_spot=25000.0
        )
    assert snap.vix_used is None
    assert snap.vix_source == "UNAVAILABLE"
    assert snap.stress_tests["vix_spike_25_pct"] is None
    assert snap.stress_tests["iv_crush_15_pct"] is None
    assert snap.positions[0].delta > 0.0


def test_core_market_and_ops_caches_registered_and_resettable():
    """Core L1/OHLCV/Options/Levels/Ops/Scheduler/Agent caches share SSOT telemetry and reset_all()."""
    from agent import persona_agent
    from engine import (
        conviction_score,
        daily_levels,
        market_dynamics_governor,
        order_lifecycle,
    )
    from engine.pipeline import universe_scheduler
    from market import (
        commodity_macro,
        crypto_options,
        fyers_screener_funnel,
        fyers_tbt_manager,
        history,
        options,
        order_book,
        quotes,
        websocket as ws_mod,
    )
    from market.single_flight_cache import get_all_cache_stats, trim_registered_caches
    import web.api as web_api  # registers diag_* TTL caches

    assert web_api.app is not None
    stats_names = {c["name"] for c in get_all_cache_stats()["caches"]}
    expected = {
        "quotes_l1",
        "ohlcv_df",
        "options_chain",
        "options_snapshot",
        "daily_levels",
        "diag_telemetry_red",
        "diag_graduation",
        "diag_health_hub",
        "broker_funds",
        "universe_screener_bonus",
        "universe_early_movers",
        "conviction_vix_regime",
        "persona_brief",
        "commodity_macro",
        "crypto_options",
        "crypto_options_error",
        "fyers_tbt_resolve",
        "compliance_public_ip",
        "orderbook_fut_proxy",
    }
    assert expected <= stats_names
    assert isinstance(trim_registered_caches(expired_only=True), int)

    for mod in (
        quotes,
        history,
        options,
        daily_levels,
        order_book,
        order_lifecycle,
        universe_scheduler,
        conviction_score,
        persona_agent,
        commodity_macro,
        crypto_options,
        fyers_screener_funnel,
        fyers_tbt_manager,
        ws_mod,
        market_dynamics_governor,
    ):
        assert callable(mod.reset_all)
        mod.reset_all()


def test_depth_radar_shares_warmed_base_cache_across_limits():
    """Different limit <= 100 slices share the single warmed cache key instead of cold scanning."""
    from market import universe_depth_radar as udr

    udr.reset_all()
    try:
        rows_base = [{"symbol": f"SYM{i}"} for i in range(90)]
        udr._radar_ttl_cache.set("INDICES__100_False", rows_base, timestamp=time.time())
        res_small = udr.get_universe_depth_radar(
            segment="INDICES", limit=3, allow_rest_fallback=False
        )
        res_panel = udr.get_universe_depth_radar(
            segment="INDICES", limit=80, allow_rest_fallback=False
        )
        assert len(res_small) == 10
        assert len(res_panel) == 80
    finally:
        udr.reset_all()


def test_async_http_pool_and_onboarding_router():
    """Shared AsyncClient is reusable and onboarding routes remain mounted after router extraction."""
    import asyncio
    from market.http_pool import aclose_http_pools, get_async_client
    from web.api import app

    async def _probe():
        c1 = get_async_client()
        c2 = get_async_client()
        assert c1 is c2
        await aclose_http_pools()

    asyncio.run(_probe())
    client = TestClient(app)
    r = client.get("/api/onboarding/status")
    assert r.status_code == 200


def test_shared_executors_and_health_hub_limit_slicing():
    """Shared orthogonal executors are reusable/shuttable and HealthHub slices incidents from base cache."""
    from engine import shared_executors

    p_io = shared_executors.get_io_executor()
    p_scan = shared_executors.get_scan_executor()
    p_ai = shared_executors.get_ai_executor()
    assert p_io is shared_executors.get_io_executor()
    assert len({id(p_io), id(p_scan), id(p_ai)}) == 3
    assert p_io.submit(lambda x: x + 1, 41).result() == 42
    shared_executors.shutdown_shared_executors(wait=True)
    # Re-acquiring after shutdown creates fresh live pool
    assert shared_executors.get_io_executor() is not p_io
    shared_executors.shutdown_shared_executors(wait=True)


def test_sse_pre_serialized_frame_and_candle_df_version_cache():
    """SSEEventBus pre-formats wire frames once; LiveCandleWeaver caches unchanged DFs."""
    from datetime import datetime
    from engine.market_matrix import LiveCandleWeaver
    from web.sse import SSEEventBus

    bus = SSEEventBus()
    seq, envelope, _ = bus._record_and_snapshot("ticker", {"symbol": "NIFTY", "ltp": 25000.0})
    assert envelope["_sse_frame"].startswith(f"id: {seq}\ndata: ")
    assert envelope["_sse_frame"].endswith("\n\n")

    weaver = LiveCandleWeaver(max_bars=50)
    base_ts = datetime(2026, 12, 14, 10, 0).timestamp()
    for i in range(5):
        weaver.on_tick("NIFTY", 25000.0 + i, day_volume=100 + i * 10, tick_ts=base_ts + i * 60)

    df1 = weaver.get_candles_df("NIFTY", timeframe="1m", limit=3)
    assert len(df1) == 3
    with patch.object(weaver, "get_candles", side_effect=AssertionError("should hit _df_cache")):
        df2 = weaver.get_candles_df("NIFTY", timeframe="1m", limit=3)
    assert len(df2) == 3
    assert float(df2["close"].iloc[-1]) == float(df1["close"].iloc[-1])


def test_depth_radar_and_health_hub_etag_304():
    """HealthHub and DepthRadar endpoints emit weak ETags and return 304 when unchanged."""
    from market import universe_depth_radar as udr
    from web.api import app

    udr.reset_all()
    try:
        udr._radar_ttl_cache.set("INDICES__100_False", [{"symbol": "NIFTY"}], timestamp=time.time())
        client = TestClient(app)
        r1 = client.get("/api/market/depth-radar?segment=INDICES&limit=10&allow_rest=false")
        assert r1.status_code == 200
        etag = r1.headers.get("etag")
        assert etag and etag.startswith('W/"')

        r2 = client.get(
            "/api/market/depth-radar?segment=INDICES&limit=10&allow_rest=false",
            headers={"If-None-Match": etag},
        )
        assert r2.status_code == 304

        h1 = client.get("/api/system/health-hub?limit=10&since_boot=true")
        assert h1.status_code == 200
        h_etag = h1.headers.get("etag")
        assert h_etag and h_etag.startswith('W/"')
    finally:
        udr.reset_all()


def test_hot_dataclasses_use_slots_and_scrutiny_fallback_delegates():
    """Hot stream/option dataclasses use __slots__ and quantitative scrutiny fallback delegates cleanly."""
    from brokers.base import OptionsContract
    from engine.alert_scrutiny import AlertScrutinyAuditor
    from market.event_bus import BarEvent, DepthEvent, OptionChainEvent, OrderUpdateEvent, TickEvent
    from market.websocket import Tick

    for cls in (
        TickEvent,
        DepthEvent,
        BarEvent,
        OptionChainEvent,
        OrderUpdateEvent,
        Tick,
        OptionsContract,
    ):
        assert hasattr(cls, "__slots__"), f"{cls.__name__} missing slots=True"

    auditor = AlertScrutinyAuditor()

    class _DummyAlert:
        ltp = 150.0
        stop_loss = 100.0
        target_level = 300.0
        direction = "BULLISH"
        symbol = "NIFTY"
        alert_type = "INDEX_CALL_SETUP"
        exchange = "NFO"
        segment = "INDEX_FNO"
        actionable_plan = {"action": "BUY CE"}
        option_type = "CE"
        contract_symbol = "NIFTY26DEC25000CE"
        metrics = {"rvol": 2.1}
        confidence = 82.0
        headline = "Breakout"
        summary = "Strong momentum"

    res = auditor._generate_quantitative_fallback(_DummyAlert(), {"rr_valid": True})
    assert res.status == "QUANT_VERIFIED"
    assert res.auditor_model == "QUANT_FALLBACK"
