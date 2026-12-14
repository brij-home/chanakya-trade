"""Tests for unified cache-first MarketDataBus, midday SessionRehydrator, and policy-aware DailyLevels sync."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

from config.constants import IST


def _sample_5m_df(start: str = "2026-12-11 09:15", periods: int = 18) -> pd.DataFrame:
    idx = pd.date_range(start, periods=periods, freq="5min", tz="Asia/Kolkata").tz_localize(None)
    return pd.DataFrame(
        {
            "open": np.linspace(25600.0, 25680.0, periods),
            "high": np.linspace(25610.0, 25690.0, periods),
            "low": np.linspace(25590.0, 25670.0, periods),
            "close": np.linspace(25605.0, 25685.0, periods),
            "volume": [1000.0] * periods,
        },
        index=idx,
    )


def test_market_data_bus_ohlcv_cache_first_resamples_and_writes_back():
    from engine.market_data_bus import get_ohlcv_cached_first

    df_5m = _sample_5m_df()
    ohlcv_map: dict = {"NIFTY:5m": df_5m}

    # 1. Derive 15m from 5m in ohlcv_map with zero REST calls
    with patch("market.history.get_ohlcv", side_effect=AssertionError("must not call REST")):
        df_15m = get_ohlcv_cached_first("NIFTY", interval="15m", min_bars=6, ohlcv_map=ohlcv_map)
    assert df_15m is not None and len(df_15m) >= 6
    assert "NIFTY:15m" in ohlcv_map

    # 2. On genuine miss, fetch once and write back to ohlcv_map + MarketMatrix
    fresh_map: dict = {}
    mock_mm = MagicMock()
    with (
        patch("engine.market_matrix.get_market_matrix", return_value=mock_mm),
        patch("market.history.get_ohlcv", return_value=df_5m) as mock_hist,
    ):
        mock_mm.get_candles_df.return_value = None
        out = get_ohlcv_cached_first("SENSEX", exchange="BSE", interval="5m", ohlcv_map=fresh_map)
    assert out is df_5m
    assert mock_hist.call_count == 1
    assert fresh_map["SENSEX:5m"] is df_5m
    mock_mm.seed_historical_candles.assert_called_once_with("SENSEX", "5m", df_5m, merge=True)


def test_market_data_bus_chain_checks_ocm_before_rest():
    from engine.market_data_bus import get_chain_cached_first

    ocm_chain = [{"symbol": "NFO:NIFTY26DEC25700CE", "strike": 25700.0}]
    mock_ocm = MagicMock()
    mock_ocm.get_cached_chain.return_value = ocm_chain
    chains_map: dict = {}

    with (
        patch("market.oc_manager.get_oc_manager", return_value=mock_ocm),
        patch("market.options.get_options_chain", side_effect=AssertionError("must not call REST")),
    ):
        res = get_chain_cached_first("NIFTY", chains_map=chains_map)

    assert res == ocm_chain
    assert chains_map["NIFTY"] == ocm_chain


def test_session_rehydrator_replays_tick_warehouse_and_gap_fills_missing_open():
    from engine.market_matrix import MarketMatrix
    from engine.session_rehydrator import rehydrate_intraday_session

    now_dt = datetime(2026, 12, 11, 12, 45, tzinfo=IST)
    # 1. Complete 09:15 -> 12:45 1m bars in TickWarehouse => zero REST gap-fill
    idx_full = pd.date_range("2026-12-11 09:15", "2026-12-11 12:44", freq="1min")
    df_full_1m = pd.DataFrame(
        {
            "open": 25600.0,
            "high": 25610.0,
            "low": 25595.0,
            "close": 25605.0,
            "volume": 100.0,
        },
        index=idx_full,
    )
    mm1 = MarketMatrix()
    wh1 = MagicMock()
    wh1.build_seconds_bars.return_value = df_full_1m

    with (
        patch("engine.market_matrix.get_market_matrix", return_value=mm1),
        patch("engine.tick_warehouse.get_tick_warehouse", return_value=wh1),
        patch("market.history.get_ohlcv", side_effect=AssertionError("no gap-fill needed")),
    ):
        res1 = rehydrate_intraday_session(symbols=["NIFTY"], now_dt=now_dt)

    assert res1["replayed_symbols"] == 1
    assert res1["gap_filled_symbols"] == 0
    assert mm1.get_candles_df("NIFTY", timeframe="5m", limit=100) is not None

    # 2. Missing 09:15 opening bars (TickWarehouse starts at 10:15) => single bounded 5m gap-fill
    idx_late = pd.date_range("2026-12-11 10:15", "2026-12-11 12:44", freq="1min")
    df_late_1m = pd.DataFrame(
        {
            "open": 25600.0,
            "high": 25610.0,
            "low": 25595.0,
            "close": 25605.0,
            "volume": 100.0,
        },
        index=idx_late,
    )
    df_backfill_5m = _sample_5m_df("2026-12-11 09:15", periods=42)
    mm2 = MarketMatrix()
    wh2 = MagicMock()
    wh2.build_seconds_bars.return_value = df_late_1m

    with (
        patch("engine.market_matrix.get_market_matrix", return_value=mm2),
        patch("engine.tick_warehouse.get_tick_warehouse", return_value=wh2),
        patch("market.history.get_ohlcv", return_value=df_backfill_5m) as mock_gf,
    ):
        res2 = rehydrate_intraday_session(symbols=["NIFTY"], now_dt=now_dt)

    assert res2["gap_filled_symbols"] == 1
    assert mock_gf.call_count == 1
    assert len(mm2.get_candles_df("NIFTY", timeframe="5m", limit=100)) >= 30


def test_data_sync_scheduler_respects_index_gg4_desk_daily_levels_threshold():
    import asyncio
    from engine.data_sync_scheduler import DataSyncScheduler

    sched = DataSyncScheduler()
    today_dt = datetime(2026, 12, 11, 12, 30, tzinfo=IST)
    today_str = "2026-12-11"
    sched._last_matrix_warmup_date = today_str
    sched._last_fno_ban_sync_date = today_str
    sched._last_events_sync_date = today_str
    sched._last_premarket_sync_date = today_str

    fake_store = MagicMock()
    fake_store.get_all_for_today.return_value = {
        s: object() for s in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
    }
    fake_policy = MagicMock(index_gg4_desk=True, profile="INDEX_GG4_DESK")

    with (
        patch("config.discovery_policy.get_discovery_policy", return_value=fake_policy),
        patch("engine.daily_levels.get_daily_levels_store", return_value=fake_store),
        patch.object(
            sched, "sync_premarket_levels", side_effect=AssertionError("must not re-prime")
        ),
        patch("engine.data_sync_scheduler.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = today_dt
        asyncio.run(sched._check_cadence())


def test_ensure_session_rehydrated_single_flight_idempotent_and_15m_ram_resample():
    import engine.session_rehydrator as sr
    from engine.market_data_bus import get_ohlcv_cached_first
    from engine.market_matrix import MarketMatrix

    now_dt = datetime(2026, 12, 11, 12, 45, tzinfo=IST)
    sr._LAST_REHYDRATED_DATE = None
    with patch.object(
        sr,
        "rehydrate_intraday_session",
        return_value={"status": "SUCCESS", "replayed_symbols": 5},
    ) as mock_rehyd:
        first = sr.ensure_session_rehydrated(now_dt=now_dt, allow_rest_gap_fill=True)
        second = sr.ensure_session_rehydrated(now_dt=now_dt, allow_rest_gap_fill=True)
    assert first["status"] == "SUCCESS"
    assert second["status"] == "ALREADY_REHYDRATED"
    assert mock_rehyd.call_count == 1
    sr._LAST_REHYDRATED_DATE = None

    # MarketMatrix holds 5m bars but no explicit 15m -> MarketDataBus resamples 5m->15m with 0 REST
    mm = MarketMatrix()
    df_5m = _sample_5m_df("2026-12-11 09:15", periods=42)
    mm.candle_weaver.seed_candles("NIFTY", "5m", df_5m)
    with (
        patch("engine.market_matrix.get_market_matrix", return_value=mm),
        patch("market.ohlcv_utils.is_intraday_ohlcv_fresh", return_value=True),
        patch(
            "market.history.get_ohlcv", side_effect=AssertionError("must resample 5m->15m from RAM")
        ),
    ):
        df_15m = get_ohlcv_cached_first("NIFTY", interval="15m", days=2, min_bars=10)
    assert df_15m is not None
    assert len(df_15m) >= 12


def test_outbox_worker_refreshes_stale_ws_quote_via_rest():
    import time as _time
    from types import SimpleNamespace
    from engine.outbox_worker import OutboxWorker

    stale_ws_q = {"ltp": 120.0, "timestamp": _time.time() - 25.0}
    fresh_rest_q = {"ltp": 122.0, "timestamp": _time.time() - 0.5}
    fake_alert = SimpleNamespace(
        alert_id="aa-test-midcp-14475",
        symbol="MIDCPNIFTY",
        contract_symbol="NFO:MIDCPNIFTY26DEC14475CE",
        exchange="NFO",
        is_test=False,
        environment="LIVE",
        is_live=True,
        option_type="CE",
    )
    fake_engine = MagicMock()
    fake_engine.get_alert_by_id.return_value = fake_alert
    fake_engine.revalidate_pre_dispatch.return_value = (True, "OK")

    def _fake_get_quote(sym, ws_only=True):
        if sym == "MIDCPNIFTY":
            return None
        return stale_ws_q if ws_only else fresh_rest_q

    worker = OutboxWorker(store=SimpleNamespace())
    with (
        patch("engine.auto_alert_engine.auto_alert_engine", fake_engine),
        patch(
            "market.instruments.get_market_session_state",
            return_value=SimpleNamespace(is_open=True),
        ),
        patch("market.quotes.get_quote", side_effect=_fake_get_quote) as mock_gq,
    ):
        worker._revalidate_entry_before_send("aa-test-midcp-14475", "TELEGRAM")

    assert any(call.kwargs.get("ws_only") is False for call in mock_gq.call_args_list)
    passed_quote = fake_engine.revalidate_pre_dispatch.call_args.args[1]
    assert passed_quote["ltp"] == 122.0


def test_extract_atm_iv_ignores_far_otm_wings_and_free_router_policy_skip():
    from types import SimpleNamespace
    import pytest
    from alpha.vrp import extract_atm_iv
    from engine.free_index_router import FreeIndexRouter
    from engine.outbox_worker import OutboxWorker

    chain = [
        SimpleNamespace(strike=24000.0, iv=24.0, expiry="2026-12-15"),
        SimpleNamespace(strike=24500.0, iv=21.0, expiry="2026-12-15"),
        SimpleNamespace(strike=25900.0, iv=13.26, expiry="2026-12-15"),
        SimpleNamespace(strike=25950.0, iv=13.17, expiry="2026-12-15"),
        SimpleNamespace(strike=26000.0, iv=13.05, expiry="2026-12-15"),
        SimpleNamespace(strike=27500.0, iv=22.5, expiry="2026-12-15"),
    ]
    atm_iv = extract_atm_iv(chain, 25940.0, expiry_date="2026-12-15")
    assert atm_iv is not None and 13.0 <= atm_iv <= 13.3

    fake_router = MagicMock(spec=FreeIndexRouter)
    fake_router.dispatch.return_value = False
    fake_router.last_skip_reason = "POLICY_FILTER:COOLDOWN:SENSEX"
    fake_alert = SimpleNamespace(
        alert_id="aa-index-micro-scalp-sensex-ce-83700-20261211",
        dispatched_channels=[],
        symbol="SENSEX",
        exchange="BFO",
        is_test=True,
        environment="TEST",
    )
    fake_engine = MagicMock()
    fake_engine.get_alert_by_id.return_value = fake_alert
    fake_engine.revalidate_pre_dispatch.return_value = (True, "OK")
    worker = OutboxWorker(store=SimpleNamespace())
    entry = {
        "outbox_id": "ob-free-1",
        "alert_id": fake_alert.alert_id,
        "channel": "FREE_TELEGRAM",
        "payload": {"alert_id": fake_alert.alert_id},
    }
    with (
        patch("engine.auto_alert_engine.auto_alert_engine", fake_engine),
        patch("engine.free_index_router.free_index_router", fake_router),
    ):
        assert worker.dispatch_channel_entry(entry) is True
        fake_router.last_skip_reason = ""
        with pytest.raises(RuntimeError, match="FreeIndexRouter dispatch returned False"):
            worker.dispatch_channel_entry(entry)


def test_ocm_precomputed_metrics_and_warehouse_warmup():
    import time as _time
    import market.options as opt_mod
    from market.oc_manager import OptionsChainManager

    mgr = OptionsChainManager()
    sample_chain = [
        opt_mod.OptionsContract(
            symbol="NFO:NIFTY26D1525900CE",
            underlying="NIFTY",
            expiry="2026-12-15",
            strike=25900.0,
            option_type="CE",
            last_price=180.0,
            oi=50000,
            oi_change=1000,
            volume=100000,
            iv=13.2,
        ),
        opt_mod.OptionsContract(
            symbol="NFO:NIFTY26D1525900PE",
            underlying="NIFTY",
            expiry="2026-12-15",
            strike=25900.0,
            option_type="PE",
            last_price=110.0,
            oi=100000,
            oi_change=2000,
            volume=150000,
            iv=13.3,
        ),
        opt_mod.OptionsContract(
            symbol="NFO:NIFTY26D1526000CE",
            underlying="NIFTY",
            expiry="2026-12-15",
            strike=26000.0,
            option_type="CE",
            last_price=125.0,
            oi=120000,
            oi_change=5000,
            volume=200000,
            iv=13.1,
        ),
        opt_mod.OptionsContract(
            symbol="NFO:NIFTY26D1526000PE",
            underlying="NIFTY",
            expiry="2026-12-15",
            strike=26000.0,
            option_type="PE",
            last_price=155.0,
            oi=40000,
            oi_change=500,
            volume=90000,
            iv=13.1,
        ),
    ]
    m = mgr._compute_and_store_chain_metrics("NIFTY", sample_chain, spot=25940.0)
    assert m["max_pain"] in (25900.0, 26000.0)
    assert m["call_wall"] == 26000.0
    assert m["put_wall"] == 25900.0
    assert m["pcr_oi"] == round(140000 / 170000, 3)

    with (
        patch("market.oc_manager.get_oc_manager", return_value=mgr),
        patch(
            "market.options.get_options_chain",
            side_effect=AssertionError("must use cached metrics"),
        ),
    ):
        assert opt_mod.get_max_pain("NIFTY") == m["max_pain"]
        assert opt_mod.get_pcr("NIFTY") == m["pcr_oi"]

    # Warehouse warmup populates _CHAIN_CACHE & metrics from latest parquet snapshot
    now_ms = int(_time.time() * 1000)
    snap_df = pd.DataFrame(
        [
            {
                "timestamp": now_ms,
                "underlying": "NIFTY",
                "symbol": "NFO:NIFTY26D1525900CE",
                "expiry": "2026-12-15",
                "strike": 25900.0,
                "option_type": "CE",
                "ltp": 180.0,
                "bid": 179.0,
                "ask": 181.0,
                "oi": 50000,
                "oi_change": 1000,
                "volume": 100000,
                "iv": 13.2,
                "delta": 0.55,
                "gamma": 0.001,
                "theta": -10.0,
                "vega": 12.0,
                "spot": 25940.0,
                "vix": 14.9,
                "provider": "fyers",
            }
        ]
    )
    fake_wh = MagicMock()
    fake_wh.query_option_chain_snapshots.return_value = snap_df
    mgr2 = OptionsChainManager()
    with (
        patch.dict(opt_mod._CHAIN_CACHE, {}, clear=True),
        patch("engine.tick_warehouse.get_tick_warehouse", return_value=fake_wh),
        patch("market.options._overlay_live_quotes_on_chain"),
    ):
        warmed = mgr2.warm_from_warehouse(symbols=["NIFTY"])
        assert warmed == 1
        assert "NIFTY:nearest" in opt_mod._CHAIN_CACHE
        assert mgr2.get_cached_metrics("NIFTY") is not None


def test_indicator_snapshot_bootstrap_seeds_market_matrix_via_bus():
    import engine.indicator_snapshot as snap_mod
    from engine.market_matrix import MarketMatrix

    snap_mod._BOOTSTRAP_DONE.discard("SENSEX")
    mm = MarketMatrix()
    df_5m = _sample_5m_df("2026-12-11 09:15", periods=25)
    with (
        patch("engine.market_matrix.get_market_matrix", return_value=mm),
        patch("engine.market_data_bus.get_ohlcv_cached_first", return_value=df_5m) as mock_bus,
    ):
        ok = snap_mod.bootstrap_market_matrix_for_symbol("SENSEX", min_bars=20)
    assert ok is True
    assert mock_bus.call_count == 1
    assert len(mm.get_candles_df("SENSEX", timeframe="5m", limit=50)) == 25
    assert "SENSEX" in snap_mod._BOOTSTRAP_DONE
    snap_mod._BOOTSTRAP_DONE.discard("SENSEX")


def test_signal_enrichment_never_blocks_on_sector_rrg_for_indices():
    from types import SimpleNamespace
    from engine.signal_enrichment import enrich_alert_with_feature_bus

    df_5m = _sample_5m_df("2026-12-11 09:15", periods=25)
    nifty_alert = SimpleNamespace(
        alert_id="aa-test-nifty-enr",
        symbol="NIFTY",
        direction="BULLISH",
        ltp=25940.0,
        underlying_spot=25940.0,
        metrics={"atr_5m": 25.0, "day_high": 25950.0, "day_low": 25800.0},
        details={},
        actionable_plan={},
    )
    with patch(
        "analysis.sector_rotation.get_stock_tailwind",
        side_effect=AssertionError("index alerts must skip stock tailwind RRG"),
    ):
        enrich_alert_with_feature_bus(nifty_alert, df_5m=df_5m)

    eq_alert = SimpleNamespace(
        alert_id="aa-test-reliance-enr",
        symbol="RELIANCE",
        direction="BULLISH",
        ltp=1400.0,
        underlying_spot=1400.0,
        metrics={"atr_5m": 4.0, "day_high": 1405.0, "day_low": 1390.0},
        details={},
        actionable_plan={},
    )
    with patch("analysis.sector_rotation.get_stock_tailwind") as mock_tw:
        mock_tw.return_value = SimpleNamespace(quadrant="LEADING")
        enrich_alert_with_feature_bus(eq_alert, df_5m=df_5m)
    mock_tw.assert_called_once_with("RELIANCE", non_blocking=True)


def test_single_flight_cache_negative_ttl_and_registry():
    import time
    from types import SimpleNamespace
    from market.single_flight_cache import (
        BoundedTTLCache,
        SingleFlightCache,
        get_all_cache_stats,
    )

    sfc = SingleFlightCache(
        soft_ttl=60.0,
        hard_ttl=300.0,
        name="test_neg_registry_sfc",
        negative_ttl=0.08,
    )
    bounded = BoundedTTLCache(ttl_seconds=60.0, name="test_neg_registry_bounded")
    bounded.set("k1", 123)
    assert bounded.get("k1") == 123
    assert bounded.get("missing") is None

    calls = {"n": 0}

    def _fetcher():
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(status="UNAVAILABLE", val=None)
        return SimpleNamespace(status="AVAILABLE", val=42)

    r1 = sfc.get_or_fetch_sync("sym", _fetcher)
    assert r1.status == "UNAVAILABLE"
    # Immediate second call hits short negative cache instead of refetching
    r2 = sfc.get_or_fetch_sync("sym", _fetcher)
    assert r2.status == "UNAVAILABLE"
    assert calls["n"] == 1

    time.sleep(0.12)
    r3 = sfc.get_or_fetch_sync("sym", _fetcher)
    assert r3.status == "AVAILABLE"
    assert r3.val == 42
    assert calls["n"] == 2

    reg = get_all_cache_stats()
    by_name = {c["name"]: c for c in reg["caches"]}
    assert "test_neg_registry_sfc" in by_name
    assert by_name["test_neg_registry_sfc"]["negative_hits"] >= 1
    assert "test_neg_registry_bounded" in by_name
    assert by_name["test_neg_registry_bounded"]["hits"] == 1
    assert by_name["test_neg_registry_bounded"]["misses"] == 1


def test_iv_surface_cached_first_uses_ocm_ram_without_parquet_scan():
    from datetime import timedelta
    from types import SimpleNamespace
    import engine.iv_surface as iv_mod
    from config.constants import IST
    from datetime import datetime

    iv_mod.reset_all()
    today = datetime.now(IST).date()
    near_exp = (today + timedelta(days=5)).isoformat()
    next_exp = (today + timedelta(days=19)).isoformat()
    fake_chain = [
        SimpleNamespace(expiry=near_exp, strike=25950.0, option_type="CE", iv=14.0, delta=0.50),
        SimpleNamespace(expiry=near_exp, strike=25950.0, option_type="PE", iv=14.4, delta=-0.50),
        SimpleNamespace(expiry=near_exp, strike=26300.0, option_type="CE", iv=12.8, delta=0.25),
        SimpleNamespace(expiry=near_exp, strike=25600.0, option_type="PE", iv=16.0, delta=-0.25),
        SimpleNamespace(expiry=next_exp, strike=25950.0, option_type="CE", iv=15.0, delta=0.50),
        SimpleNamespace(expiry=next_exp, strike=25950.0, option_type="PE", iv=15.2, delta=-0.50),
    ]
    fake_ocm = SimpleNamespace(
        _last_spot_at_refresh={"NIFTY": 25955.0},
        get_cached_chain=MagicMock(return_value=fake_chain),
    )

    with (
        patch("market.oc_manager.get_oc_manager", return_value=fake_ocm),
        patch.object(iv_mod, "compute_symbol_realized_vol_20d", return_value=12.5),
        patch.object(iv_mod, "load_historical_30d_ivs", return_value=[13.0] * 25),
        patch.object(
            iv_mod,
            "build_iv_surface_from_warehouse",
            side_effect=AssertionError("must not hit warehouse Parquet when OCM RAM is warm"),
        ),
    ):
        snap1 = iv_mod.get_cached_iv_surface("NIFTY", non_blocking=True)
        snap2 = iv_mod.get_cached_iv_surface("NIFTY", non_blocking=True)

    assert snap1.status == "AVAILABLE"
    assert snap1.source_provenance == "OC_MANAGER_RAM"
    assert snap1.atm_iv_30d and snap1.atm_iv_30d > 0
    assert snap1.vrp is not None
    assert snap2 is snap1
    assert fake_ocm.get_cached_chain.call_count == 1
    iv_mod.reset_all()


def test_signal_enrichment_uses_cached_iv_surface_non_blocking():
    from types import SimpleNamespace
    from engine.iv_surface import IVSurfaceSnapshot
    from engine.signal_enrichment import enrich_alert_with_feature_bus

    df_5m = _sample_5m_df("2026-12-11 09:15", periods=25)
    alert = SimpleNamespace(
        alert_id="aa-test-nifty-iv",
        symbol="NIFTY",
        direction="BULLISH",
        ltp=25940.0,
        underlying_spot=25940.0,
        metrics={"atr_5m": 25.0, "day_high": 25950.0, "day_low": 25800.0},
        details={},
        actionable_plan={},
    )
    mock_snap = IVSurfaceSnapshot(
        symbol="NIFTY",
        as_of="2026-12-11T15:00:00+05:30",
        status="AVAILABLE",
        atm_iv_30d=14.2,
        vrp=1.7,
        skew_25d=0.11,
        source_provenance="OC_MANAGER_RAM",
    )
    with (
        patch(
            "engine.iv_surface.build_iv_surface_from_warehouse",
            side_effect=AssertionError("enrichment must use get_cached_iv_surface"),
        ),
        patch("engine.iv_surface.get_cached_iv_surface", return_value=mock_snap) as mock_cached_iv,
    ):
        enrich_alert_with_feature_bus(alert, df_5m=df_5m)

    mock_cached_iv.assert_called_once_with("NIFTY", non_blocking=True, persist=False)
    assert alert.metrics["iv_atm"] == 14.2
    assert alert.metrics["vrp"] == 1.7
    assert alert.metrics["iv_skew_25d"] == 0.11


def test_fno_edge_synthesis_and_cache_trim_wiring():
    import time
    from engine.fno_edge_synthesis import _inspect_iv_vrp
    from engine.iv_surface import IVSurfaceSnapshot
    from market.single_flight_cache import (
        BoundedTTLCache,
        SingleFlightCache,
        trim_registered_caches,
    )

    mock_snap = IVSurfaceSnapshot(
        symbol="NIFTY",
        as_of="2026-12-11T15:00:00+05:30",
        status="AVAILABLE",
        atm_iv_30d=14.8,
        realized_vol_20d=12.0,
        vrp=2.8,
        skew_25d=0.09,
        source_provenance="OC_MANAGER_RAM",
    )
    with (
        patch(
            "engine.iv_surface.build_iv_surface_from_warehouse",
            side_effect=AssertionError("_inspect_iv_vrp must call get_cached_iv_surface"),
        ),
        patch("engine.iv_surface.get_cached_iv_surface", return_value=mock_snap) as mock_iv,
    ):
        res = _inspect_iv_vrp("NIFTY")

    assert res["status"] == "AVAILABLE"
    assert res["vrp"] == 2.8
    mock_iv.assert_called_once_with("NIFTY", non_blocking=True, persist=False)

    # Verify purge_expired keeps live entries intact while trim_lru trims under pressure
    sfc = SingleFlightCache(soft_ttl=0.04, hard_ttl=0.08, name="test_trim_sfc")
    sfc.put("stale_k", 1)
    time.sleep(0.11)
    sfc.put("fresh_k", 2)

    bounded = BoundedTTLCache(ttl_seconds=60.0, max_size=10, name="test_trim_bounded")
    for idx in range(4):
        bounded.set(f"k{idx}", idx)

    evicted_exp = sfc.purge_expired()
    assert evicted_exp == 1
    assert sfc.get("fresh_k") == 2

    evicted_pressure = trim_registered_caches(expired_only=False, keep_fraction=0.5)
    assert evicted_pressure >= 2
    assert len(bounded) <= 2
