"""
tests/test_precision_pipeline_upgrades.py
─────────────────────────────────────────
Deterministic regression tests for Phases A–E Precision & Anti-Fabrication Upgrades:
  1. Phase A: Zero-fake RVOL (no 500k default), Futures-volume-weighted Spot Index VWAP,
     zero O+H+L+C/4 streaming VWAP fabrication, honest L1 order book (no 100.0 volume),
     and session-isolated FeatureBus VWAP + true prior-day PDH/PDL auction gating.
  2. Phase B: Confluence Engine Volume Profile 4-tuple unpacking & Volume POC/VAL/VAH activation.
  3. Phase C: Swing-OTE + FVG + Liquidity Sweep + GEX Wall precision resolver (Bullish & Bearish symmetry).
  4. Phase D & E: Option GEX wall spread mandate, unified Bid-Ask (ask-bid)/mid spread,
     and Tier-1 Sanity verification deduplication across pipeline stages.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd

from brokers.base import Quote
from engine.alert_model import AutoAlert
from engine.pullback_level_resolver import resolve_pullback_entry

IST = ZoneInfo("Asia/Kolkata")


def test_compute_raw_vwap_index_uses_futures_volume_without_basis_distortion(monkeypatch):
    """Spot Index VWAP weights spot typical price by aligned Futures volume (never Futures price basis or fake TWAP)."""
    from market.quotes import _compute_raw_vwap

    idx = pd.date_range(datetime.now(IST).strftime("%Y-%m-%d") + " 09:15", periods=4, freq="5min")
    spot_df = pd.DataFrame(
        {
            "open": [25000.0, 25010.0, 25020.0, 25100.0],
            "high": [25000.0, 25010.0, 25020.0, 25100.0],
            "low": [25000.0, 25010.0, 25020.0, 25100.0],
            "close": [25000.0, 25010.0, 25020.0, 25100.0],
            "volume": [0.0, 0.0, 0.0, 0.0],  # Zero spot volume
        },
        index=idx,
    )
    fut_weighted = spot_df.copy()
    fut_weighted["volume"] = [100.0, 100.0, 100.0, 10000.0]  # Heavy volume on bar 4 (25100)

    monkeypatch.setattr(
        "engine.market_matrix.get_market_matrix",
        lambda: SimpleNamespace(get_candles_df=lambda *a, **kw: None),
    )
    monkeypatch.setattr("market.history.get_ohlcv", lambda *a, **kw: spot_df)
    monkeypatch.setattr(
        "engine.index_flow_proxy.resolve_index_flow_dataframe",
        lambda *a, **kw: (fut_weighted, "FUTURES_REAL_TICK_CVD", {}),
    )

    vw = _compute_raw_vwap("NIFTY", exchange="NSE")
    assert vw is not None
    # Equal-weight TWAP would be (25000+25010+25020+25100)/4 = 25032.5.
    # Futures-volume weighted spot VWAP concentrates near 25100 (> 25090).
    assert vw > 25090.0

    # If neither spot nor Futures has volume, return None cleanly (no fake TWAP)
    zero_fut = spot_df.copy()
    monkeypatch.setattr(
        "engine.index_flow_proxy.resolve_index_flow_dataframe",
        lambda *a, **kw: (zero_fut, "UNAVAILABLE", {}),
    )
    assert _compute_raw_vwap("NIFTY", exchange="NSE") is None


def test_quote_enrichment_does_not_fabricate_ohlc_average_or_fake_rvol():
    """_enrich_quote must leave vwap=None when unavailable; get_cached_avg_volume_20 never returns fake 500k."""
    from engine.detectors.intraday_spark import (
        _AVG_VOL_CACHE_LOCK,
        _AVG_VOL_SESSION_CACHE,
        get_cached_avg_volume_20,
    )
    from market.quotes import _enrich_quote
    from market.vwap_session_cache import get_vwap_session_cache

    get_vwap_session_cache().clear()
    raw_q = Quote(
        symbol="SILVER",
        last_price=150201.0,
        open=150000.0,
        high=150500.0,
        low=149800.0,
        close=150100.0,
        volume=0,
        vwap=None,
    )
    with patch(
        "engine.market_matrix.get_market_matrix",
        return_value=SimpleNamespace(get_vwap=lambda *a, **kw: None),
    ):
        enriched = _enrich_quote(
            raw_q,
            instrument="MCX:SILVER",
            provider="fyers",
            source="STREAM",
            correlation_id="corr-test-silver",
        )
    assert enriched.vwap is None

    with _AVG_VOL_CACHE_LOCK:
        _AVG_VOL_SESSION_CACHE.clear()
    with (
        patch("engine.daily_levels.get_daily_levels", return_value=None),
        patch("market.history.get_ohlcv", return_value=None),
    ):
        avg_v = get_cached_avg_volume_20("NONEXISTENT_TEST_SYM")
    assert avg_v == 0.0


def test_order_flow_l1_does_not_fabricate_100_volume():
    """L1 quote without bid/ask sizes must report 0 qty, never fake 100.0 volume."""
    from analysis.order_flow import analyze_order_flow

    fake_l1_q = SimpleNamespace(bid=100.0, ask=101.0, bid_qty=0.0, ask_qty=0.0, last_price=100.5)
    with (
        patch("market.order_book.get_depth_book", return_value=None),
        patch("market.quotes.get_quote", return_value={"NSE:TESTSYM": fake_l1_q}),
        patch(
            "engine.market_matrix.get_market_matrix",
            return_value=SimpleNamespace(get_candles_cvd_df=lambda *a, **kw: None),
        ),
        patch("market.history.get_ohlcv", return_value=None),
        patch("market.history.get_historical_data", return_value=None, create=True),
    ):
        snap = analyze_order_flow("TESTSYM", allow_rest_depth=False)
    assert snap.total_buy_qty == 0
    assert snap.total_sell_qty == 0
    assert snap.top_bids[0]["volume"] is None


def test_feature_bus_isolates_session_vwap_and_confluence_unpacks_vp_tuple():
    """FeatureBus VWAP isolates last session; ConfluenceEngine unpacks 4-tuple Volume Profile."""
    from analysis.confluence_engine import find_confluence_clusters
    from engine.feature_bus import clear_feature_bus_cache, compute_shared_features

    clear_feature_bus_cache()
    day1 = pd.date_range("2026-12-01 09:15", periods=15, freq="5min")
    day2 = pd.date_range("2026-12-02 09:15", periods=10, freq="5min")
    idx = day1.append(day2)
    closes = [24000.0] * 15 + [25000.0] * 10
    df = pd.DataFrame(
        {
            "open": [c - 2.0 for c in closes],
            "high": [c + 5.0 for c in closes],
            "low": [c - 5.0 for c in closes],
            "close": closes,
            "volume": [10000.0] * 25,
        },
        index=idx,
    )
    feats = compute_shared_features("TCS", df, use_cache=False)
    # Day-2 session VWAP must reflect ~25,000, NOT blended with Day-1 24,000
    assert feats["vwap"] is not None
    assert feats["vwap"] > 24990.0

    clusters = find_confluence_clusters(symbol="TCS", ltp=25000.0, direction="BULLISH", df=df)
    assert any(
        getattr(c, "has_volume_poc", False)
        or any(
            "POC" in str(f) or "VAL" in str(f) for f in (getattr(c, "confluence_factors", []) or [])
        )
        for c in clusters
    )


def test_precision_pullback_resolver_structural_fvg_symmetry_and_gex():
    """Structural FVG/VP anchors pull entry zone onto FVG with tight SL and GEX wall headroom checks symmetrically."""
    # 1. Bullish structural displacement leaving clear Bullish FVG (bars 12-14)
    rows_bull = []
    t0 = datetime(2026, 12, 1, 9, 15, tzinfo=IST)
    for i in range(12):
        c = 25000.0 + (i % 3) * 4.0
        rows_bull.append(
            {"open": c - 2, "high": c + 5, "low": c - 5, "close": c, "volume": 12000.0}
        )
    # Bar 12 low=25010, high=25020; Bar 13 strong impulse close=25075; Bar 14 low=25055 -> Bullish FVG [25020, 25055]
    rows_bull.append(
        {"open": 25012.0, "high": 25020.0, "low": 25010.0, "close": 25018.0, "volume": 20000.0}
    )
    rows_bull.append(
        {"open": 25018.0, "high": 25080.0, "low": 25016.0, "close": 25075.0, "volume": 65000.0}
    )
    rows_bull.append(
        {"open": 25075.0, "high": 25095.0, "low": 25055.0, "close": 25085.0, "volume": 40000.0}
    )
    df_bull = pd.DataFrame(
        rows_bull, index=[t0 + timedelta(minutes=5 * i) for i in range(len(rows_bull))]
    )

    plan_bull = resolve_pullback_entry(
        symbol="NIFTY",
        direction="BULLISH",
        spot=25085.0,
        vwap=25040.0,
        day_high=25095.0,
        day_low=24995.0,
        atr_5m=18.0,
        df_5m=df_bull,
        gex_context={"call_wall": 25150.0, "put_wall": 24900.0},
    )
    assert plan_bull.metadata.get("structural_quality") == "STRUCTURAL_SMC_VP"
    assert "FVG" in plan_bull.metadata.get("anchor_tags", [])
    assert plan_bull.entry_zone_mid < 25085.0
    assert plan_bull.stop_loss < plan_bull.entry_zone_mid
    assert plan_bull.rr_t1 >= 1.8

    # 2. Symmetric Bearish mirror: displacement down leaving Bearish FVG
    rows_bear = []
    for i in range(12):
        c = 25000.0 - (i % 3) * 4.0
        rows_bear.append(
            {"open": c + 2, "high": c + 5, "low": c - 5, "close": c, "volume": 12000.0}
        )
    rows_bear.append(
        {"open": 24988.0, "high": 24990.0, "low": 24980.0, "close": 24982.0, "volume": 20000.0}
    )
    rows_bear.append(
        {"open": 24982.0, "high": 24984.0, "low": 24920.0, "close": 24925.0, "volume": 65000.0}
    )
    rows_bear.append(
        {"open": 24925.0, "high": 24945.0, "low": 24905.0, "close": 24915.0, "volume": 40000.0}
    )
    df_bear = pd.DataFrame(
        rows_bear, index=[t0 + timedelta(minutes=5 * i) for i in range(len(rows_bear))]
    )

    plan_bear = resolve_pullback_entry(
        symbol="NIFTY",
        direction="BEARISH",
        spot=24915.0,
        vwap=24960.0,
        day_high=25005.0,
        day_low=24905.0,
        atr_5m=18.0,
        df_5m=df_bear,
        gex_context={"call_wall": 25100.0, "put_wall": 24850.0},
    )
    assert plan_bear.metadata.get("structural_quality") == "STRUCTURAL_SMC_VP"
    assert "FVG" in plan_bear.metadata.get("anchor_tags", [])
    assert plan_bear.entry_zone_mid > 24915.0
    assert plan_bear.stop_loss > plan_bear.entry_zone_mid
    assert plan_bear.rr_t1 >= 1.8


def test_tier1_sanity_memo_deduplicates_identical_alert_state(monkeypatch):
    """_verify_tier1_cached executes verify_tier1_sanity once until alert coordinates mutate."""
    from engine.auto_alert_engine import AutoAlertEngine

    engine = AutoAlertEngine.__new__(AutoAlertEngine)
    calls = {"n": 0}

    def _fake_verify(alert):
        calls["n"] += 1
        return True, "", {"spread_valid": True}

    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor.verify_tier1_sanity", _fake_verify
    )

    alert = AutoAlert(
        alert_id="aa-test-dedup-20261202",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Test",
        summary="Test",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=132.0,
        target_level=190.0,
        contract_symbol="NFO:NIFTY26DEC25000CE",
        strike=25000.0,
    )
    r1 = engine._verify_tier1_cached(alert)
    r2 = engine._verify_tier1_cached(alert)
    r3 = engine._verify_tier1_cached(alert)
    assert calls["n"] == 1
    assert r1 == r2 == r3

    # Mutating stop_loss invalidates memo cleanly
    alert.stop_loss = 135.0
    engine._verify_tier1_cached(alert)
    assert calls["n"] == 2


def test_option_resolver_gex_wall_headroom_mandates_spread(monkeypatch):
    """Opposing Call/Put GEX Wall inside 1.15x spot risk headroom forces HEDGED_SPREAD_MANDATORY."""
    from engine.option_resolver import resolve_option_contract

    future_exp = (datetime.now(IST) + timedelta(days=5)).strftime("%Y-%m-%d")
    contracts = [
        SimpleNamespace(
            symbol="NFO:NIFTY26DEC25000CE",
            option_type="CE",
            strike=25000.0,
            last_price=180.0,
            bid=179.0,
            ask=181.0,
            delta=0.52,
            iv=14.0,
            oi=500000,
            expiry=future_exp,
            lot_size=75,
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26DEC25100CE",
            option_type="CE",
            strike=25100.0,
            last_price=110.0,
            bid=109.0,
            ask=111.0,
            delta=0.38,
            iv=14.0,
            oi=900000,
            expiry=future_exp,
            lot_size=75,
        ),
    ]
    monkeypatch.setattr(
        "market.options.get_options_chain", lambda *a, **kw: SimpleNamespace(contracts=contracts)
    )
    monkeypatch.setattr("market.indices.get_vix", lambda: 13.5)
    monkeypatch.setattr(
        "market.options.compute_chain_gex",
        lambda *a, **kw: {"status": "AVAILABLE", "call_wall": 25040.0, "put_wall": 24800.0},
    )

    plan = resolve_option_contract(
        symbol="NIFTY",
        spot=25010.0,
        direction="BULLISH",
        underlying_sl=24960.0,  # 50 pt risk vs 30 pt room to call_wall=25040 -> wall constrained!
        underlying_target=25110.0,
        prefer_options=True,
    )
    assert plan is not None
    assert plan.execution_style_mandate == "HEDGED_SPREAD_MANDATORY"
    assert "GEX Wall" in (plan.execution_notes or "")


def test_scrutiny_quant_fallback_does_not_rubber_stamp_weak_setups():
    """Weak setups scoring < 70 must stay REJECTED on Tier-2 fallback (no max(75, score) auto-pass)."""
    from engine.alert_scrutiny import AlertScrutinyAuditor

    auditor = AlertScrutinyAuditor()
    weak_alert = AutoAlert(
        alert_id="aa-weak-fallback-20261202",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="NSE:RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="Weak low-conv breakout",
        summary="Low RR and low confidence",
        ltp=2500.0,
        trigger_level=2500.0,
        stop_loss=2450.0,  # 50 risk (2%)
        target_level=2575.0,  # 75 reward -> 1.5R (< 2.5R)
        confidence=60,  # Weak confidence -> < 70 after fallback
        metrics={"rvol": 0.9},
        is_live=True,
        environment="LIVE",
    )
    with patch.object(auditor, "_execute_fast_llm_scrutiny", return_value=None):
        res = auditor.scrutinize_alert(weak_alert)
    assert res.status == "REJECTED"
    assert res.score < 70


def test_scrutiny_gate22_does_not_bypass_downstream_gates_for_non_equity():
    """Non-equity alerts skip Dalal Street breadth but must NOT early-return past ROC/Trap/Friction checks."""
    from engine.alert_scrutiny import AlertScrutinyAuditor

    auditor = AlertScrutinyAuditor()
    comm_alert = AutoAlert(
        alert_id="aa-comm-gate22-20261202",
        alert_type="COMMODITY_MOMENTUM",
        stage="IGNITED",
        symbol="MCX:GOLD",
        exchange="MCX",
        segment="COMMODITY",
        direction="BULLISH",
        headline="Gold Breakout",
        summary="Macro flow",
        ltp=75000.0,
        trigger_level=75000.0,
        stop_loss=74600.0,
        target_level=76200.0,
        confidence=85,
        metrics={"rvol": 2.0, "change_pct": 1.2},
        is_live=True,
        environment="LIVE",
    )
    _, _, flags = auditor.verify_tier1_sanity(comm_alert)
    assert flags.get("market_breadth_valid") is True
    # Downstream gates after Gate 22 must also execute and populate their flags
    assert (
        "sector_rrg_valid" in flags
        or "trap_invalidator_valid" in flags
        or "option_spread_friction_valid" in flags
    )


def test_index_micro_scalp_enriches_vpin_poc_obi_and_rejects_wide_spread():
    """index_micro_scalp enriches VPIN/POC/OBI metrics and filters illiquid wide spreads (> 2.2%)."""
    from engine.detectors.index_micro_scalp import detect_index_micro_scalp
    from market.order_book import BisectDepthBook

    dates = pd.date_range("2026-12-02 09:20", periods=10, freq="5min")
    closes = [25000.0 + i * 8.0 for i in range(10)]
    df_5m = pd.DataFrame(
        {
            "open": [c - 3.0 for c in closes],
            "high": [c + 5.0 for c in closes],
            "low": [c - 5.0 for c in closes],
            "close": closes,
            "volume": [45000.0] * 10,
        },
        index=dates,
    )
    future_exp = (datetime.now(IST) + timedelta(days=5)).strftime("%Y-%m-%d")
    liquid_ce = SimpleNamespace(
        symbol="NFO:NIFTY26DEC25050CE",
        option_type="CE",
        strike=25050.0,
        last_price=160.0,
        bid=159.5,
        ask=160.5,  # 0.62% spread <= 2.2%
        volume=80000,
        oi=20000,
        pchange=18.0,
        expiry=future_exp,
    )
    wide_spread_ce = SimpleNamespace(
        symbol="NFO:NIFTY26DEC25100CE",
        option_type="CE",
        strike=25100.0,
        last_price=120.0,
        bid=115.0,
        ask=125.0,  # ~8.3% spread > 2.2% -> rejected
        volume=90000,
        oi=20000,
        pchange=20.0,
        expiry=future_exp,
    )
    fake_book = BisectDepthBook(max_depth=50)
    fake_book.update_level("BUY", 159.5, 5000)
    fake_book.update_level("SELL", 160.5, 2000)

    with patch(
        "market.order_book.get_depth_book",
        side_effect=lambda s: fake_book if "25050CE" in str(s) else None,
    ):
        alerts = detect_index_micro_scalp(
            underlying="NIFTY",
            spot=25072.0,
            chain=[liquid_ce, wide_spread_ce],
            ohlcv_5m=df_5m,
            vwap=25020.0,
            day_high=25075.0,
            day_low=24990.0,
            ignore_time_gate=True,
        )
    assert len(alerts) == 1
    assert alerts[0].contract_symbol == "NFO:NIFTY26DEC25050CE"
    assert alerts[0].metrics.get("obi_at_ignition") is not None
    assert alerts[0].metrics.get("vpin") is not None
    assert alerts[0].metrics.get("developing_poc_migration") is not None


def test_mcx_options_chain_blocks_synthetic_black76_in_live_paper_mode(monkeypatch):
    """Live/PAPER MCX chain lookup must fail closed ([]) rather than fabricating black_76_synthetic."""
    from market.options import _CHAIN_CACHE, get_options_chain

    _CHAIN_CACHE.clear()
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
    monkeypatch.setattr(
        "brokers.session.get_data_broker",
        lambda: SimpleNamespace(get_options_chain=lambda *a, **kw: None),
    )
    monkeypatch.setattr("brokers.session.list_connected_brokers", lambda: [])
    chain = get_options_chain("CRUDEOIL", bypass_cache=True)
    assert chain == []
