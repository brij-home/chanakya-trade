"""Tests for Phase P1: Multi-Bar Lee-Ready CVD, LiveCandleWeaver delta tracking, and Spot-Index flow proxy."""

from __future__ import annotations

import pandas as pd

from engine.cvd_engine import classify_tick_aggressor
from engine.detectors.order_flow import (
    OrderFlowDivergenceDetector,
    compute_order_flow_cvd_divergence,
)
from engine.index_flow_proxy import resolve_index_flow_dataframe
from engine.market_matrix import LiveCandleWeaver, MarketMatrix


def test_classify_tick_aggressor_lee_ready_and_zero_volume():
    bv, sv, d, method = classify_tick_aggressor(
        price=25105.0, volume=150.0, best_bid=25100.0, best_ask=25105.0
    )
    assert bv == 150.0 and sv == 0.0 and d == 150.0
    assert method == "LEE_READY_QUOTE"

    bv_s, sv_s, d_s, method_s = classify_tick_aggressor(
        price=25100.0, volume=200.0, best_bid=25100.0, best_ask=25105.0
    )
    assert bv_s == 0.0 and sv_s == 200.0 and d_s == -200.0
    assert method_s == "LEE_READY_QUOTE"

    bv0, sv0, d0, m0 = classify_tick_aggressor(price=25100.0, volume=0.0)
    assert bv0 == 0.0 and sv0 == 0.0 and d0 == 0.0 and m0 == "ZERO_VOLUME"


def test_live_candle_weaver_emits_real_tick_multi_bar_cvd():
    """LiveCandleWeaver preserves default 5-col df and emits real Lee-Ready bar delta/CVD with include_delta."""
    weaver = LiveCandleWeaver(max_bars=50)
    t0 = 1776249600.0  # minute boundary

    # Bar 1: heavy aggressive selling at bid
    weaver.on_tick(
        "RELIANCE", ltp=3000.0, day_volume=100, tick_ts=t0 + 5, best_bid=3000.0, best_ask=3002.0
    )
    weaver.on_tick(
        "RELIANCE", ltp=2998.0, day_volume=500, tick_ts=t0 + 20, best_bid=2998.0, best_ask=3000.0
    )
    # Bar 2: aggressive buyer reclaim at ask
    weaver.on_tick(
        "RELIANCE", ltp=3004.0, day_volume=900, tick_ts=t0 + 65, best_bid=3002.0, best_ask=3004.0
    )
    weaver.on_tick(
        "RELIANCE", ltp=3006.0, day_volume=1400, tick_ts=t0 + 80, best_bid=3004.0, best_ask=3006.0
    )

    df_std = weaver.get_candles_df("RELIANCE", timeframe="1m", include_active=True)
    assert list(df_std.columns) == ["open", "high", "low", "close", "volume"]

    df_cvd = weaver.get_candles_cvd_df("RELIANCE", timeframe="1m", include_active=True)
    assert len(df_cvd) == 2
    assert "delta" in df_cvd.columns
    assert "cvd" in df_cvd.columns
    assert df_cvd["delta"].iloc[0] == -400.0
    assert df_cvd["delta"].iloc[1] == +900.0
    assert df_cvd["cvd"].iloc[0] == -400.0
    assert df_cvd["cvd"].iloc[1] == +500.0
    assert df_cvd["delta_provenance"].iloc[1] == "REAL_TICK_CVD"


def test_order_flow_fails_closed_on_zero_volume_and_resolves_proxy():
    """Zero-volume spot index bars return NONE unless futures/constituent proxy supplies volume."""
    idx = pd.date_range("2026-11-27 09:15", periods=15, freq="5min")
    spot_zero = pd.DataFrame(
        {
            "open": [25000.0 - i * 3.0 for i in range(15)],
            "high": [25005.0 - i * 3.0 for i in range(15)],
            "low": [24995.0 - i * 3.0 for i in range(15)],
            "close": [24998.0 - i * 3.0 for i in range(15)],
            "volume": [0.0] * 15,
        },
        index=idx,
    )
    res_zero = compute_order_flow_cvd_divergence(spot_zero, curr_p=24956.0)
    assert res_zero["delta_source"] == "NONE"
    assert res_zero["is_bullish_absorption"] is False
    assert res_zero["is_bearish_exhaustion"] is False

    # Build real futures bars in MarketMatrix RAM and verify spot-index proxy resolution
    mm = MarketMatrix()
    fut_bars = pd.DataFrame(
        {
            "open": spot_zero["open"].values + 25.0,
            "high": spot_zero["high"].values + 25.0,
            "low": spot_zero["low"].values + 25.0,
            "close": spot_zero["close"].values + 25.0,
            "volume": [10000.0] * 15,
            "delta": [-2500.0] * 5 + [1200.0] * 10,
            "buy_volume": [3750.0] * 5 + [5600.0] * 10,
            "sell_volume": [6250.0] * 5 + [4400.0] * 10,
            "delta_provenance": ["REAL_TICK_CVD"] * 15,
        },
        index=idx,
    )
    mm.seed_historical_candles("NIFTY26DECFUT", "5m", fut_bars)

    from unittest.mock import patch

    with (
        patch(
            "engine.index_flow_proxy.resolve_front_month_index_future",
            return_value="NSE:NIFTY26DECFUT",
        ),
        patch("engine.market_matrix.get_market_matrix", return_value=mm),
    ):
        merged, prov, meta = resolve_index_flow_dataframe("NIFTY", spot_zero, timeframe="5m")
    assert prov == "FUTURES_REAL_TICK_CVD"
    assert meta["futures_symbol"] == "NSE:NIFTY26DECFUT"
    assert float(merged["volume"].sum()) > 0
    assert "FNO_INDEX" in OrderFlowDivergenceDetector.supported_segments
