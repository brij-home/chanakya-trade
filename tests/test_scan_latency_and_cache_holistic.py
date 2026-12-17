"""
tests/test_scan_latency_and_cache_holistic.py
─────────────────────────────────────────────
Regression invariants verifying:
1. BarFeatureStore O(1) incremental forming updates work for index FUTURES_PROXY flows.
2. ws_only=True L1 quote probes do not inflate quotes_l1 miss telemetry.
3. get_options_chain(allow_rest_fallback=False) never triggers synchronous broker REST.
4. UnifiedFyersRateGate isolates DEPTH_CHAIN RTT from lightweight quote/order congestion.
5. IndexContagionEngine honors allow_rest_fallback=False during hot scan cycles.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pandas as pd


def test_feature_store_incremental_supports_futures_proxy():
    from engine.feature_bus import _FEATURE_CACHE, clear_feature_bus_cache, compute_shared_features
    from engine.feature_store import ClosedBarState, get_feature_store

    clear_feature_bus_cache()
    dates = pd.date_range("2026-12-16 09:15", periods=25, freq="5min")
    close = np.array([25000.0 + i * 2.0 for i in range(25)])
    df = pd.DataFrame(
        {
            "open": close - 1.0,
            "high": close + 4.0,
            "low": close - 4.0,
            "close": close,
            "volume": [0.0] * 25,
        },
        index=dates,
    )

    store = get_feature_store()
    high_s = df["high"].astype(float)
    low_s = df["low"].astype(float)
    close_s = df["close"].astype(float)
    vol_s = df["volume"].astype(float)
    prefix_key = store.build_prefix_key("NIFTY", "5m", df, high_s, low_s, close_s, vol_s)
    exact_key_0 = (
        prefix_key,
        round(float(close_s.iloc[-1]), 4),
        round(float(high_s.iloc[-1]), 4),
        round(float(low_s.iloc[-1]), 4),
        0.0,
    )

    state = ClosedBarState(
        prefix_key=prefix_key,
        symbol="NIFTY",
        timeframe="5m",
        last_bar_idx=str(dates[-1]),
        last_sess_date=dates[-1].date(),
        vwap_source="FUTURES_PROXY",
        prev_close=float(close_s.iloc[-2]),
        ema9_prev=float(close_s.iloc[-2]),
        ema20_prev=float(close_s.iloc[-2]),
        ema50_prev=float(close_s.iloc[-2]),
        tr13_sum=130.0,
        tr_window_count=13,
        close19_sum=float(close_s.iloc[-20:-1].sum()),
        close19_sq_sum=float((close_s.iloc[-20:-1] ** 2).sum()),
        close_window_count=19,
        range6_min=8.0,
        range_window_count=6,
        vol19_sum=190_000.0,
        vol19_count=19,
        tod_median=10_000.0,
        sess_tp_vol_prev=25000.0 * 100_000.0,
        sess_vol_prev=100_000.0,
        session_bar_count=20,
        sess_vwap_minus3=25010.0,
        sess_ema20_minus3=25015.0,
        sess_close_minus3=25040.0,
        sess_close_0=25000.0,
        base_features={"symbol": "NIFTY", "status": "AVAILABLE", "vwap_source": "FUTURES_PROXY"},
        last_forming_vol=12_500.0,
    )
    store.store(exact_key=exact_key_0, closed_state=state, features=dict(state.base_features))

    # Next intra-bar tick updates close & high while spot volume stays 0.0
    df2 = df.copy()
    df2.iloc[-1, df2.columns.get_loc("close")] = float(close_s.iloc[-1]) + 7.5
    df2.iloc[-1, df2.columns.get_loc("high")] = float(high_s.iloc[-1]) + 8.0
    out = compute_shared_features("NIFTY", df2, use_cache=True, timeframe="5m")
    assert out["status"] == "AVAILABLE"
    assert out["vwap_source"] == "FUTURES_PROXY"
    assert out["vwap"] is not None
    assert (
        _FEATURE_CACHE.get(
            (
                prefix_key,
                round(float(df2["close"].iloc[-1]), 4),
                round(float(df2["high"].iloc[-1]), 4),
                round(float(df2["low"].iloc[-1]), 4),
                0.0,
            )
        )
        is not None
    )


def test_ws_only_quote_probe_does_not_inflate_cache_misses(monkeypatch):
    from market.quotes import _QUOTE_CACHE_ADAPTER, _quote_cache_lock, _QUOTE_CACHE, get_quote

    with _quote_cache_lock:
        _QUOTE_CACHE.clear()
    before_misses = _QUOTE_CACHE_ADAPTER.stats().get("misses", 0)
    monkeypatch.setattr("market.quotes._ws_quotes", lambda *a, **kw: {})
    res = get_quote(
        ["NFO:NIFTY26DEC25000CE", "NFO:NIFTY26DEC25100PE"], ws_only=True, auto_subscribe=False
    )
    assert res == {}
    after_misses = _QUOTE_CACHE_ADAPTER.stats().get("misses", 0)
    assert after_misses == before_misses


def test_options_chain_allow_rest_fallback_false_skips_broker(monkeypatch):
    from market.options import _CHAIN_CACHE, _CHAIN_CACHE_LOCK, get_options_chain

    with _CHAIN_CACHE_LOCK:
        _CHAIN_CACHE.clear()

    mock_broker = MagicMock()
    monkeypatch.setattr("brokers.session.get_data_broker", lambda: mock_broker)
    monkeypatch.setattr(
        "market.nse_scraper.nse_get_options_chain",
        MagicMock(side_effect=AssertionError("REST/scraper disallowed")),
    )
    out = get_options_chain("NIFTY", allow_rest_fallback=False)
    assert out == []
    mock_broker.get_options_chain.assert_not_called()


def test_fyers_rate_gate_isolates_depth_chain_rtt(tmp_path, monkeypatch):
    from market.fyers_rate_gate import FyersCallCategory, UnifiedFyersRateGate

    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", tmp_path / "quota_iso.json")
    gate = UnifiedFyersRateGate(plan="PRIME", max_per_sec=8.0, max_per_min=360.0)
    gate.reset_state()

    for _ in range(5):
        gate.record_completion(FyersCallCategory.SCANNER_QUOTE, rtt_ms=60.0, success=True)
    for _ in range(8):
        gate.record_completion(FyersCallCategory.DEPTH_CHAIN, rtt_ms=520.0, success=True)

    diag = gate.get_diagnostics()
    assert diag["congestion_tier"] == "GREEN"
    assert diag["max_in_flight_data"] == 6
    assert diag["chain_rtt_ewma_ms"] > 300.0


def test_index_contagion_allow_rest_fallback_false(monkeypatch):
    from engine.index_contagion import IndexContagionEngine

    eng = IndexContagionEngine()
    mock_get_quote = MagicMock(return_value={})
    mock_get_ltp = MagicMock(side_effect=AssertionError("Must not call get_ltp REST"))
    monkeypatch.setattr("market.quotes.get_quote", mock_get_quote)
    monkeypatch.setattr("market.quotes.get_ltp", mock_get_ltp)
    res = eng.evaluate_index("NIFTY", quotes_map={}, allow_rest_fallback=False)
    assert res is None
    mock_get_ltp.assert_not_called()


def test_compute_telemetry_bridge_merges_split_stats(tmp_path, monkeypatch):
    from engine.compute_telemetry import (
        merge_cache_registry_stats,
        merge_rate_gate_diagnostics,
        publish_compute_telemetry_snapshot,
        read_fresh_compute_telemetry,
    )

    tpath = tmp_path / "compute_telemetry.json"
    monkeypatch.setattr("engine.compute_telemetry.compute_telemetry_path", lambda: tpath)
    snap = publish_compute_telemetry_snapshot()
    assert isinstance(snap, dict)
    loaded = read_fresh_compute_telemetry(max_age_sec=30.0)
    assert loaded is not None and loaded["pid"] == snap["pid"]

    merged_caches = merge_cache_registry_stats(
        {
            "caches": [
                {"name": "quotes_l1", "size": 10, "hits": 100, "swr_hits": 0, "misses": 5},
                {"name": "options_chain", "size": 0, "hits": 0, "swr_hits": 0, "misses": 0},
            ]
        },
        {
            "caches": [
                {"name": "quotes_l1", "size": 25, "hits": 50, "swr_hits": 0, "misses": 2},
                {"name": "options_chain", "size": 4, "hits": 80, "swr_hits": 5, "misses": 3},
            ]
        },
    )
    by_name = {c["name"]: c for c in merged_caches["caches"]}
    assert by_name["options_chain"]["hits"] == 80
    assert by_name["quotes_l1"]["hits"] == 150
    assert merged_caches["telemetry_source"] == "SPLIT_CONTROL_PLUS_COMPUTE"

    merged_rg = merge_rate_gate_diagnostics(
        {"congestion_tier": "GREEN", "max_in_flight_data": 6, "chain_rtt_ewma_ms": 0.0},
        {"congestion_tier": "GREEN", "max_in_flight_data": 6, "chain_rtt_ewma_ms": 480.0},
    )
    assert merged_rg["chain_rtt_ewma_ms"] == 480.0
    assert merged_rg["telemetry_source"] == "SPLIT_CONTROL_PLUS_COMPUTE"


def test_compute_telemetry_bridges_tbt_and_commands(tmp_path, monkeypatch):
    from engine.compute_telemetry import (
        drain_and_execute_compute_commands,
        enqueue_compute_command,
        get_bridged_tbt_depth,
        get_bridged_tbt_status,
        publish_compute_telemetry_snapshot,
    )

    tpath = tmp_path / "compute_telemetry.json"
    cpath = tmp_path / "compute_commands.json"
    monkeypatch.setattr("engine.compute_telemetry.compute_telemetry_path", lambda: tpath)
    monkeypatch.setattr("engine.compute_telemetry.compute_commands_path", lambda: cpath)

    fake_status = {
        "max_slots": 15,
        "active_total": 3,
        "free_slots": 12,
        "workers_active": 3,
        "workers_total": 3,
        "session_state": "STREAMING_LIVE",
        "slots": [{"slot_number": 1, "symbol": "NSE:NIFTY26DECFUT", "depth_source": "LIVE"}],
    }
    monkeypatch.setattr(
        "market.fyers_tbt_manager.fyers_tbt_manager.get_active_slots_status", lambda: fake_status
    )
    monkeypatch.setattr(
        "market.fyers_tbt_manager.fyers_tbt_manager._depth_cache",
        {
            "NSE:NIFTY26DECFUT": {
                "symbol": "NSE:NIFTY26DECFUT",
                "ltp": 25800.0,
                "bids": [{"price": 25799.0, "quantity": 100}],
                "asks": [{"price": 25801.0, "quantity": 90}],
                "timestamp": 9999999999.0,
            }
        },
    )

    publish_compute_telemetry_snapshot()
    assert get_bridged_tbt_status()["workers_active"] == 3
    assert get_bridged_tbt_status()["active_total"] == 3
    depth = get_bridged_tbt_depth("NSE:NIFTY26DECFUT")
    assert depth is not None and depth["ltp"] == 25800.0

    called = []
    monkeypatch.setattr(
        "market.fyers_tbt_manager.fyers_tbt_manager.set_primary_focus",
        lambda *, index_name=None: called.append(index_name),
    )
    assert enqueue_compute_command("tbt_focus", {"focus": "NIFTY"}) is True
    assert drain_and_execute_compute_commands() == 1
    assert called == ["NIFTY"]


def test_merge_provider_health_prevents_false_stale():
    from engine.compute_telemetry import merge_provider_health

    merged = merge_provider_health(
        {
            "providers": {
                "fyers": {
                    "provider": "fyers",
                    "age_seconds": 140.0,
                    "is_stale": True,
                    "health": "DEGRADED",
                    "total_requests": 1,
                    "error_count": 0,
                }
            }
        },
        {
            "as_of": "2026-12-16T08:15:00+00:00",
            "providers": {
                "fyers": {
                    "provider": "fyers",
                    "age_seconds": 1.2,
                    "is_stale": False,
                    "health": "HEALTHY",
                    "total_requests": 42,
                    "error_count": 0,
                }
            },
        },
    )
    f = merged["providers"]["fyers"]
    assert f["is_stale"] is False
    assert f["health"] == "HEALTHY"
    assert f["total_requests"] == 42


def test_ocm_get_cached_chain_honors_explicit_and_live_max_age(monkeypatch):
    import time as _t
    from types import SimpleNamespace
    from market.oc_manager import get_oc_manager
    from market.options import _CHAIN_CACHE, _CHAIN_CACHE_LOCK

    ocm = get_oc_manager()
    contract = SimpleNamespace(
        symbol="NFO:NIFTY26DEC25700CE",
        underlying="NIFTY",
        strike=25700.0,
        option_type="CE",
        expiry="2026-12-29",
        last_price=120.0,
        oi=50000,
        oi_change=1000,
        volume=100000,
    )
    monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **kw: True)
    monkeypatch.setattr("market.options._overlay_live_quotes_on_chain", lambda *a, **kw: None)

    with _CHAIN_CACHE_LOCK:
        _CHAIN_CACHE["NIFTY:nearest"] = (_t.time() - 45.0, [contract])
    # Caller passing explicit max_age_sec=30.0 must reject 45s-old chain (not inflated by ttl)
    assert ocm.get_cached_chain("NIFTY", max_age_sec=30.0) == []
    # Default live index tolerance (120s) still accepts 45s-old chain
    assert len(ocm.get_cached_chain("NIFTY")) == 1

    # 180s-old live index chain must NOT be served under default live index ceiling (120s)
    with _CHAIN_CACHE_LOCK:
        _CHAIN_CACHE["NIFTY:nearest"] = (_t.time() - 180.0, [contract])
    assert ocm.get_cached_chain("NIFTY") == []
    with _CHAIN_CACHE_LOCK:
        _CHAIN_CACHE.pop("NIFTY:nearest", None)


def test_ohlcv_freshness_fails_closed_on_exception(monkeypatch):
    import pandas as pd
    from market.ohlcv_utils import is_intraday_ohlcv_fresh

    idx = pd.date_range("2026-12-17 09:15", periods=5, freq="5min")
    df = pd.DataFrame({"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10}, index=idx)
    monkeypatch.setattr(
        "market.calendar.is_market_open",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert is_intraday_ohlcv_fresh(df, interval="5m", exchange="NSE") is False


def test_feature_store_rejects_prior_session_futures_vol(monkeypatch):
    from types import SimpleNamespace
    import pandas as pd
    from engine.feature_store import _resolve_ram_forming_futures_vol

    prev_idx = pd.date_range("2026-12-16 15:10", periods=4, freq="5min")
    prev_fut_df = pd.DataFrame({"volume": [1000.0, 1200.0, 1500.0, 2000.0]}, index=prev_idx)
    mock_mm = SimpleNamespace(get_candles_cvd_df=lambda *a, **kw: prev_fut_df)
    monkeypatch.setattr(
        "engine.index_flow_proxy.resolve_front_month_index_future", lambda s: "NSE:NIFTY26DECFUT"
    )
    monkeypatch.setattr("engine.market_matrix.get_market_matrix", lambda: mock_mm)
    assert _resolve_ram_forming_futures_vol("NIFTY", "5m", "2026-12-17 09:15:00") is None


def test_preflight_db_cache_hit_no_unbound_local(monkeypatch):
    from engine.preflight import run_preflight

    run_preflight(verbose=False, stale_ok=False, force_db_check=True)
    r2 = run_preflight(verbose=False, stale_ok=False, force_db_check=False)
    db_checks = [c for c in r2.checks if c.name == "Database Integrity"]
    assert len(db_checks) == 1
    assert "dbs_to_check" not in db_checks[0].message


def test_flattrade_reloads_sibling_token_on_http_401(monkeypatch):
    from brokers.flattrade import FlattradeAPI

    ft = FlattradeAPI.__new__(FlattradeAPI)
    ft.user_id = "FZ59464"
    ft._password = "pw"
    ft._totp_secret = "sec"
    ft._api_key = "ak"
    ft._api_secret = "as"
    ft.api_url = "https://example.test/"
    ft._token = "old_tok"
    ft._token_date = "2026-12-17"
    ft._token_updated_at = None

    monkeypatch.setattr(ft, "is_authenticated", lambda headless_retry=True: True)

    def _reload():
        ft._token = "fresh_sibling_tok"
        return True

    monkeypatch.setattr(ft, "_load_token", _reload)
    monkeypatch.setattr(
        ft,
        "complete_login",
        lambda: (_ for _ in ()).throw(AssertionError("should reuse reloaded token")),
    )

    class _FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._data

    seen_tokens = []

    class _FakeClient:
        def post(self, url, content="", headers=None):
            seen_tokens.append(content)
            if "jKey=old_tok" in content:
                return _FakeResp(401, {"stat": "Not_Ok", "emsg": "Session Expired"})
            return _FakeResp(200, {"stat": "Ok", "lp": "25666.7"})

    ft._client = _FakeClient()
    res = ft._post("GetQuotes", {"exch": "NSE", "token": "26000"})
    assert res["stat"] == "Ok"
    assert len(seen_tokens) == 2
    assert "jKey=fresh_sibling_tok" in seen_tokens[1]


def test_compute_telemetry_collects_provider_health_and_clears_stale_overall(monkeypatch):
    from engine.compute_telemetry import collect_process_telemetry, merge_provider_health

    snap = collect_process_telemetry()
    assert isinstance(snap.get("provider_health"), dict)
    assert isinstance(snap.get("market_dynamics"), dict)

    merged = merge_provider_health(
        {
            "overall_health": "DEGRADED",
            "providers": {
                "fyers": {
                    "provider": "fyers",
                    "age_seconds": 300.0,
                    "is_stale": True,
                    "health": "DEGRADED",
                    "total_requests": 2,
                    "error_count": 0,
                }
            },
        },
        {
            "as_of": "2026-12-17T03:50:00+00:00",
            "overall_health": "HEALTHY",
            "providers": {
                "fyers": {
                    "provider": "fyers",
                    "age_seconds": 1.0,
                    "is_stale": False,
                    "health": "HEALTHY",
                    "total_requests": 25,
                    "error_count": 0,
                }
            },
        },
    )
    assert merged["overall_health"] == "HEALTHY"


def test_order_book_analytics_uses_bridged_tbt_in_control_mode(monkeypatch):
    import time as _t
    from market.order_book import clear_depth_books
    from market.order_book_analytics import analyze_symbol_order_book

    clear_depth_books()
    monkeypatch.setattr("config.runtime_profile.get_process_role", lambda: "control")
    monkeypatch.setattr("market.fyers_tbt_manager.is_fresh_tbt_depth", lambda b: True)
    bridged = {
        "symbol": "NSE:NIFTY26DECFUT",
        "status": "LIVE",
        "ltp": 25580.0,
        "timestamp": _t.time(),
        "bids": [{"price": 25579.0 - i, "qty": 65, "orders": 1} for i in range(10)],
        "asks": [{"price": 25581.0 + i, "qty": 130, "orders": 1} for i in range(10)],
    }
    monkeypatch.setattr(
        "engine.compute_telemetry.get_bridged_tbt_depth",
        lambda sym: bridged if "NIFTY26DECFUT" in str(sym) else None,
    )
    snap = analyze_symbol_order_book("NSE:NIFTY26DECFUT", allow_rest_fallback=False)
    assert snap.provenance == "LIVE_STREAM_TBT_50"
    assert snap.total_bid_qty == 650
    assert snap.total_ask_qty == 1300
    assert snap.spread == 2.0


def test_stream_domestic_prunes_stale_impulse_history(monkeypatch):
    from collections import deque
    from types import SimpleNamespace
    import time as _t
    from engine.pipeline.engine_parts.stream_domestic import EngineStreamDomesticMixin

    dummy = SimpleNamespace(
        _is_running=True,
        _lock=__import__("threading").RLock(),
        _alerts=[],
        _clean_sym=lambda s: str(s).split(":")[-1].upper(),
        _domestic_tick_history={
            "NIFTY26DEC25500CE": deque([(_t.time() - 5000.0, 100.0)], maxlen=25)
        },
        _domestic_last_surge_eval={},
        _watched_indices=("NIFTY",),
        _fast_scan_inflight=set(),
        _fast_scan_inflight_lock=__import__("threading").Lock(),
    )
    EngineStreamDomesticMixin._on_domestic_tick(
        dummy,
        {"symbol": "NSE:NIFTY26DEC25500CE", "ltp": 150.0, "timestamp": _t.time()},
    )
    assert len(dummy._domestic_tick_history["NIFTY26DEC25500CE"]) == 1
    assert "NIFTY" not in dummy._fast_scan_inflight


def test_ocm_warm_ws_atm_strikes_subscribes_atm_band(monkeypatch):
    from types import SimpleNamespace
    from market.oc_manager import OptionsChainManager

    ocm = OptionsChainManager()
    chain = [
        SimpleNamespace(symbol=f"NFO:NIFTY26DEC{25000 + i * 50}{opt}", strike=25000.0 + i * 50)
        for i in range(20)
        for opt in ("CE", "PE")
    ]
    subscribed = []
    mock_ws = SimpleNamespace(connected=True, subscribe=lambda syms: subscribed.append(list(syms)))
    monkeypatch.setattr("market.websocket.ws_manager", mock_ws)

    cnt1 = ocm._warm_ws_atm_strikes("NIFTY", chain, spot=25500.0, wing_count=2)
    # 5 strikes (25400..25600) * 2 (CE+PE) = 10 contracts
    assert cnt1 == 10
    assert len(subscribed) == 1 and len(subscribed[0]) == 10

    # Same strike band on subsequent cycle must not re-subscribe
    cnt2 = ocm._warm_ws_atm_strikes("NIFTY", chain, spot=25505.0, wing_count=2)
    assert cnt2 == 0
    assert len(subscribed) == 1


def test_order_book_analytics_bridges_ch12_depth5_for_bse_futures(monkeypatch):
    import time as _t
    from engine.compute_telemetry import collect_process_telemetry, get_bridged_depth_5
    from market.order_book import clear_depth_books
    from market.order_book_analytics import analyze_symbol_order_book

    clear_depth_books()
    now_t = _t.time()
    d5_book = {
        "symbol": "BSE:SENSEX26DECFUT",
        "status": "ok",
        "market_data_state": "LIVE",
        "depth_level": 5,
        "provider": "fyers_ws_depth_5",
        "bids": [{"price": 83390.0 - i * 5, "qty": 20, "orders": 1} for i in range(5)],
        "asks": [{"price": 83400.0 + i * 5, "qty": 40, "orders": 1} for i in range(5)],
        "ltp": 83395.0,
        "received_at": now_t,
    }
    monkeypatch.setattr("config.runtime_profile.get_process_role", lambda: "control")
    monkeypatch.setattr(
        "market.websocket.ws_manager",
        __import__("types").SimpleNamespace(
            connected=False,
            get_fresh_l2_depth_snapshots=lambda max_age_seconds=30.0: {
                "BSE:SENSEX26DECFUT": d5_book
            },
            get_l2_depth=lambda *a, **kw: None,
            get_tick=lambda *a, **kw: None,
        ),
    )
    snap_ct = collect_process_telemetry()
    assert "BSE:SENSEX26DECFUT" in snap_ct["depth_5_books"]
    monkeypatch.setattr(
        "engine.compute_telemetry.read_fresh_compute_telemetry",
        lambda max_age_sec=30.0: snap_ct,
    )
    assert get_bridged_depth_5("BSE:SENSEX26DECFUT") is not None
    ob = analyze_symbol_order_book("BSE:SENSEX26DECFUT", allow_rest_fallback=False)
    assert ob.provenance == "LIVE_WS_DEPTH_5"
    assert ob.total_bid_qty == 100
    assert ob.total_ask_qty == 200
    assert ob.spread == 10.0


def test_geometry_gate_evaluates_spread_risk_when_hedge_plan_mandated():
    from types import SimpleNamespace
    from engine.pipeline.gates.context import Tier1Context
    from engine.pipeline.gates.geometry_and_sl import run_geometry_and_sl_gates

    alert = SimpleNamespace(
        alert_id="aa-index_call_setup-sensex-20261217",
        alert_type="INDEX_CALL_SETUP",
        symbol="SENSEX",
        exchange="BFO",
        direction="BULLISH",
        derivative_type="OPTION",
        option_type="CE",
        strike=83300.0,
        contract_symbol="BFO:SENSEX26D1783300CE",
        ltp=250.0,
        trigger_level=250.0,
        stop_loss=75.0,  # 70% naked distance, but wrapped in BULL_CALL_SPREAD
        target_level=500.0,
        time_horizon="INTRADAY",
        execution_style_mandate="HEDGED_SPREAD_MANDATORY",
        metrics={
            "india_vix": 14.7,
            "hedge_plan": {
                "preferred_vehicle": "SPREAD_ONLY",
                "net_debit_per_share": 150.0,
                "spread_stop_loss": 80.0,  # 46.7% spread risk <= 55% spread ceiling
                "risk_reward": "1:2.2",
            },
        },
        actionable_plan={
            "instrument_type": "OPTION_SPREAD",
            "preferred_vehicle": "SPREAD_ONLY",
            "risk_reward": "1:2.2",
        },
    )
    auditor = SimpleNamespace(
        max_intraday_risk_pct=8.0,
        min_risk_reward=1.5,
        _resolve_index_exchange=lambda s: "BSE",
        _extract_quote_val=lambda *a, **kw: 0.0,
    )
    ctx = Tier1Context(
        auditor=auditor,
        alert=alert,
        clean_sym="SENSEX",
        direction="BULLISH",
        flags={"level_coherence": False, "risk_within_bounds": False, "min_rr_met": False},
        is_index_sym=True,
        is_test_runner=True,
        ltp=250.0,
        metrics_d=alert.metrics,
        raw_atype="INDEX_CALL_SETUP",
        sl=75.0,
        t1=500.0,
        underlying_idx="SENSEX",
    )
    ok, reason, _ = run_geometry_and_sl_gates(ctx)
    assert ok is True, f"Unexpected rejection for SPREAD_ONLY mandate: {reason}"


def test_flattrade_5depth_task_d_feeds_cache_and_bisect_book(monkeypatch):
    from brokers.flattrade import FlattradeAPI, extract_noren_depth_levels
    from market.order_book import clear_depth_books, get_depth_book
    from market.websocket import WebSocketManager

    clear_depth_books()
    sent: list[tuple[list[str], str]] = []
    api = FlattradeAPI(
        user_id="U1",
        password="P1",
        totp_secret="BASE32SECRET3232",
        api_key="K1",
        api_secret="S1",
    )
    api._ws = object()
    monkeypatch.setattr(
        api,
        "_resolve_instrument",
        lambda sym: {"exch": "BFO", "token": "881234", "tsym": "SENSEX26DECFUT"},
    )
    monkeypatch.setattr(
        api,
        "_send_subscription_batches",
        lambda ws, toks, task="t", batch_size=25: sent.append((list(toks), task)),
    )

    added = api.subscribe_depth(["BSE:SENSEX26DECFUT", "BSE:SENSEX26DECFUT"])
    assert added == ["BSE:SENSEX26DECFUT"]
    assert sent == [(["BFO|881234"], "d")]
    # Re-subscribing already tracked tokens is idempotent (no duplicate send)
    assert api.subscribe_depth(["BSE:SENSEX26DECFUT"]) == []

    bids, asks = extract_noren_depth_levels(
        {
            "t": "dk",
            "bp1": "83400.0",
            "bq1": "40",
            "bo1": "2",
            "bp2": "83395.0",
            "bq2": "80",
            "sp1": "83405.0",
            "sq1": "60",
            "so1": "3",
        }
    )
    assert len(bids) == 2 and len(asks) == 1

    mgr = WebSocketManager()
    assert mgr.ingest_external_l2_depth(
        "BSE:SENSEX26DECFUT",
        bids,
        asks,
        ltp=83402.0,
        volume=1200,
        provider="flattrade_ws_depth_5",
    )
    snap = mgr.get_l2_depth("BSE:SENSEX26DECFUT", max_age_seconds=30.0)
    assert snap is not None
    assert snap["provider"] == "flattrade_ws_depth_5"
    assert snap["total_buy_qty"] == 120
    assert snap["total_sell_qty"] == 60
    book = get_depth_book("SENSEX26DECFUT")
    assert book.best_bid == 83400.0
    assert book.best_ask == 83405.0


def test_dedicated_l2_depth_respects_live_order_socket_policy(monkeypatch):
    from market.websocket import WebSocketManager

    mgr = WebSocketManager()
    mgr._access_token = "tok"
    mgr._app_id = "app"
    monkeypatch.setattr("market.fyers_ws_arbiter.should_run_fyers_order_socket", lambda: True)
    assert mgr._subscribe_dedicated_depth(["BSE:SENSEX26DECFUT"]) is False


def test_live_candle_weaver_negative_memoizes_empty_and_invalidates_on_tick(monkeypatch):
    import pandas as pd
    from engine.market_matrix import LiveCandleWeaver

    weaver = LiveCandleWeaver()
    wh_calls = 0

    class _EmptyWH:
        def load_bars(self, *_a, **_kw):
            nonlocal wh_calls
            wh_calls += 1
            return pd.DataFrame()

    monkeypatch.setattr("engine.historical_warehouse.historical_warehouse", _EmptyWH())
    df1 = weaver.get_candles_df("EMPTYIDX", timeframe="5m", limit=10, fallback_to_warehouse=True)
    df2 = weaver.get_candles_df("EMPTYIDX", timeframe="5m", limit=10, fallback_to_warehouse=True)
    assert df1.empty and df2.empty
    assert wh_calls == 1

    # Once a live tick arrives, bar_ver advances -> memo bypassed cleanly
    weaver.on_tick("EMPTYIDX", ltp=24500.0, day_volume=100, tick_ts=1797480000.0)
    df3 = weaver.get_candles_df("EMPTYIDX", timeframe="1m", limit=10, include_active=True)
    assert not df3.empty
    assert float(df3["close"].iloc[-1]) == 24500.0


def test_session_rehydrator_status_and_preopen_cadence_helpers(monkeypatch):
    import engine.session_rehydrator as sr
    from datetime import datetime
    from config.constants import IST

    now_dt = datetime(2026, 12, 17, 8, 50, tzinfo=IST)
    monkeypatch.setattr(sr, "_LAST_REHYDRATED_DATE", "")
    assert sr.is_session_rehydrated(now_dt=now_dt) is False
    monkeypatch.setattr(sr, "_LAST_REHYDRATED_DATE", "20261217")
    assert sr.is_session_rehydrated(now_dt=now_dt) is True


def test_tbt_manager_allows_context_symbol_with_bse_future_prefix():
    from config.discovery_policy import allows_context_symbol

    # Root cause guard: bare "SENSEX" lacks an exchange prefix and fails allows_context_symbol,
    # whereas resolved futures/index IDs ("BSE:SENSEX26DECFUT", "BSE:SENSEX-INDEX") pass.
    assert allows_context_symbol("BSE:SENSEX26DECFUT") is True
    assert allows_context_symbol("BSE:BANKEX26DECFUT") is True


def test_compute_telemetry_bridges_flattrade_ws_and_filters_code1000(monkeypatch):
    import logging
    from types import SimpleNamespace
    from config.log_hygiene import install_websocket_close_filter
    from engine.compute_telemetry import _collect_flattrade_ws_snapshot

    fake_ft = SimpleNamespace(
        _ws=SimpleNamespace(sock=SimpleNamespace(connected=True)),
        _subscriptions={"BFO|1145756", "BSE|1"},
        _depth_subscriptions={"BFO|1145756", "BFO|822855"},
    )
    monkeypatch.setattr("brokers.session.get_registered_brokers", lambda: {"flattrade": fake_ft})
    snap = _collect_flattrade_ws_snapshot()
    assert snap is not None
    assert snap["connected"] is True
    assert snap["subscriptions_count"] == 2
    assert snap["depth_subscriptions_count"] == 2

    install_websocket_close_filter()
    ws_log = logging.getLogger("websocket")
    rec_normal = logging.LogRecord(
        "websocket",
        logging.ERROR,
        __file__,
        1,
        "Connection closed normally (code 1000) - goodbye",
        (),
        None,
    )
    rec_real = logging.LogRecord(
        "websocket", logging.ERROR, __file__, 1, "Unexpected socket handshake timeout", (), None
    )
    assert all(f.filter(rec_normal) for f in ws_log.filters) is False
    assert all(f.filter(rec_real) for f in ws_log.filters) is True


def test_geometry_spread_without_debit_uses_actual_sl_not_synthetic_100():
    from types import SimpleNamespace
    from engine.pipeline.gates.context import Tier1Context
    from engine.pipeline.gates.geometry_and_sl import run_geometry_and_sl_gates

    # Low premium option (LTP=22.10, SL=16.60 => 24.9% actual risk), wrapped as SPREAD without net_debit_per_share
    alert = SimpleNamespace(
        alert_id="aa-optmom-ce-HDFCBANK-680-ignite",
        alert_type="OPTIONS_MOMENTUM",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        derivative_type="OPTION",
        option_type="CE",
        strike=680.0,
        contract_symbol="HDFCBANK680CE",
        ltp=22.10,
        trigger_level=22.10,
        stop_loss=16.60,
        target_level=33.20,
        time_horizon="INTRADAY",
        metrics={"hedge_plan": {"risk_reward": "1:2.0", "is_poor_rr": False}},
        actionable_plan={"instrument_type": "OPTION_SPREAD", "risk_reward": "1:2.0"},
    )
    auditor = SimpleNamespace(
        max_intraday_risk_pct=8.0,
        min_risk_reward=1.5,
        _resolve_index_exchange=lambda s: "NSE",
        _extract_quote_val=lambda *a, **kw: 0.0,
    )
    ctx = Tier1Context(
        auditor=auditor,
        alert=alert,
        clean_sym="HDFCBANK",
        direction="BULLISH",
        flags={"level_coherence": False, "risk_within_bounds": False, "min_rr_met": False},
        is_index_sym=False,
        is_test_runner=True,
        ltp=22.10,
        metrics_d=alert.metrics,
        raw_atype="OPTIONS_MOMENTUM",
        sl=16.60,
        t1=33.20,
        underlying_idx="",
    )
    ok, reason, _ = run_geometry_and_sl_gates(ctx)
    assert ok is True, f"Synthetic 100.0 risk leaked into spread risk_pct: {reason}"
