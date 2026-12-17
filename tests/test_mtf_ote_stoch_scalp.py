"""
Tests for causal StochRSI, 1m/3m/5m (+15m HTF) MTF OTE + StochRSI + Free-Runaway
evaluation, tri-directional regime handling (BULLISH / BEARISH / NEUTRAL),
option net-after-cost R:R gating, prefix invariance, and AutoAlertEngine wiring.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from analysis.mtf_ote_stoch import evaluate_mtf_ote_stoch_setup
from analysis.mtf_ote_stoch_zones import resample_causal_bars
from analysis.technical import stoch_rsi
from config.constants import IST
from engine.alert_scrutiny import AlertScrutinyAuditor
from engine.backtest import MTFOTEStochStrategy
from engine.detection_context import build_detection_context, detector_registry
from engine.detectors.mtf_ote_stoch_scalp import (
    detect_mtf_ote_stoch_scalps,
    evaluate_mtf_ote_stoch_with_neutral_diagnostic,
)


def _bars_from_closes(
    closes: list[float],
    *,
    start: str = "2026-11-04 09:15:00",
    freq: str = "1min",
    spread: float = 0.6,
    volumes: list[float] | None = None,
    last_bar_overrides: dict[str, float] | None = None,
) -> pd.DataFrame:
    idx = pd.date_range(start=start, periods=len(closes), freq=freq)
    opens = [closes[0]] + closes[:-1]
    highs = [max(o, c) + spread for o, c in zip(opens, closes)]
    lows = [min(o, c) - spread for o, c in zip(opens, closes)]
    vols = volumes if volumes is not None else [1000.0] * len(closes)
    df = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=idx,
    )
    if last_bar_overrides:
        for k, v in last_bar_overrides.items():
            df.iloc[-1, df.columns.get_loc(k)] = v
    return df


def _build_bull_5m_df() -> pd.DataFrame:
    # Causal bullish structure: swing low (1000) -> swing high (1016) -> HL (1006) -> HH (1030) -> pullback into ~1013 (OTE ~0.70 of 1006->1030)
    closes = [
        1004,
        1002,
        1000,
        1003,
        1006,
        1010,
        1014,
        1016,
        1012,
        1009,
        1006,
        1009,
        1014,
        1020,
        1026,
        1030,
        1026,
        1021,
        1016,
        1013,
    ]
    vols = [1200] * 16 + [700, 650, 600, 580]
    df = _bars_from_closes([float(x) for x in closes], freq="5min", spread=0.8, volumes=vols)
    # Give a clear Demand OB / low-volume retracement on bar -5 before displacement
    df.iloc[10, df.columns.get_loc("open")] = 1008.0
    df.iloc[10, df.columns.get_loc("close")] = 1006.0
    df.iloc[10, df.columns.get_loc("low")] = 1005.5
    df.iloc[10, df.columns.get_loc("high")] = 1009.0
    return df


def _build_bear_5m_df() -> pd.DataFrame:
    # Exact mirror bearish structure: swing high (1030) -> swing low (1014) -> LH (1024) -> LL (1000) -> bounce into ~1017 (OTE ~0.70 of 1024->1000)
    closes = [
        1026,
        1028,
        1030,
        1027,
        1024,
        1020,
        1016,
        1014,
        1018,
        1021,
        1024,
        1020,
        1015,
        1009,
        1003,
        1000,
        1004,
        1009,
        1014,
        1017,
    ]
    vols = [1200] * 16 + [700, 650, 600, 580]
    df = _bars_from_closes([float(x) for x in closes], freq="5min", spread=0.8, volumes=vols)
    df.iloc[10, df.columns.get_loc("open")] = 1022.0
    df.iloc[10, df.columns.get_loc("close")] = 1024.0
    df.iloc[10, df.columns.get_loc("high")] = 1024.5
    df.iloc[10, df.columns.get_loc("low")] = 1021.0
    return df


def _build_bull_1m_trigger_df(target_ltp: float = 1013.2) -> pd.DataFrame:
    # 35 bars: initial rally then pullback driving StochRSI oversold (<20), final bar bullish reclaim close > prior high
    closes = [
        1022.0,
        1023.0,
        1024.5,
        1026.0,
        1027.0,
        1028.0,
        1029.5,
        1029.0,
        1028.0,
        1027.0,
        1026.0,
        1025.0,
        1024.0,
        1023.0,
        1022.0,
        1021.0,
        1020.0,
        1019.0,
        1018.0,
        1017.2,
        1016.5,
        1015.8,
        1015.0,
        1014.4,
        1013.8,
        1013.3,
        1012.9,
        1012.6,
        1012.3,
        1012.0,
        1011.8,
        1011.6,
        1011.9,
        1012.3,
        target_ltp,
    ]
    df = _bars_from_closes(closes, start="2026-11-04 10:00:00", freq="1min", spread=0.35)
    # Last bar closes strongly bullish above prev bar high after sweeping low
    prev_h = float(df.iloc[-2]["high"])
    df.iloc[-1, df.columns.get_loc("open")] = 1012.1
    df.iloc[-1, df.columns.get_loc("low")] = 1011.5
    df.iloc[-1, df.columns.get_loc("high")] = max(prev_h + 0.6, target_ltp + 0.2)
    df.iloc[-1, df.columns.get_loc("close")] = max(prev_h + 0.4, target_ltp)
    return df


def _build_bear_1m_trigger_df(target_ltp: float = 1016.8) -> pd.DataFrame:
    # Exact mirror 1m series: dip then rally driving StochRSI overbought (>80), final bar bearish break < prior low
    closes = [
        1008.0,
        1007.0,
        1005.5,
        1004.0,
        1003.0,
        1002.0,
        1000.5,
        1001.0,
        1002.0,
        1003.0,
        1004.0,
        1005.0,
        1006.0,
        1007.0,
        1008.0,
        1009.0,
        1010.0,
        1011.0,
        1012.0,
        1012.8,
        1013.5,
        1014.2,
        1015.0,
        1015.6,
        1016.2,
        1016.7,
        1017.1,
        1017.4,
        1017.7,
        1018.0,
        1018.2,
        1018.4,
        1018.1,
        1017.7,
        target_ltp,
    ]
    df = _bars_from_closes(closes, start="2026-11-04 10:00:00", freq="1min", spread=0.35)
    prev_l = float(df.iloc[-2]["low"])
    df.iloc[-1, df.columns.get_loc("open")] = 1017.9
    df.iloc[-1, df.columns.get_loc("high")] = 1018.5
    df.iloc[-1, df.columns.get_loc("low")] = min(prev_l - 0.6, target_ltp - 0.2)
    df.iloc[-1, df.columns.get_loc("close")] = min(prev_l - 0.4, target_ltp)
    return df


def _build_neutral_5m_df() -> pd.DataFrame:
    # Tight horizontal oscillation around 1000..1020 with flat EMA20 and low ADX
    closes = [
        1010,
        1015,
        1019,
        1014,
        1008,
        1003,
        1007,
        1013,
        1018,
        1012,
        1006,
        1002,
        1008,
        1015,
        1019,
        1013,
        1007,
        1003,
        1009,
        1011,
    ]
    return _bars_from_closes([float(x) for x in closes], freq="5min", spread=0.7)


def test_stoch_rsi_is_causal_and_flat_safe():
    s = pd.Series([100.0 + np.sin(i / 3.0) * 4.0 + i * 0.1 for i in range(60)])
    k_full, d_full = stoch_rsi(s)
    assert k_full.dropna().between(0.0, 100.0).all()
    assert d_full.dropna().between(0.0, 100.0).all()

    # Prefix invariance check
    k_sub, d_sub = stoch_rsi(s.iloc[:42])
    pd.testing.assert_series_equal(k_full.iloc[:42], k_sub)
    pd.testing.assert_series_equal(d_full.iloc[:42], d_sub)

    # Constant flat series must never produce NaN/inf after warmup
    flat = pd.Series([500.0] * 40)
    k_flat, d_flat = stoch_rsi(flat)
    assert np.isfinite(k_flat.iloc[-1]) and 0.0 <= float(k_flat.iloc[-1]) <= 100.0
    assert np.isfinite(d_flat.iloc[-1]) and 0.0 <= float(d_flat.iloc[-1]) <= 100.0


def test_causal_resampling_drops_incomplete_trailing_bucket():
    closes = [100.0 + i * 0.2 for i in range(33)]
    df_1m = _bars_from_closes(closes, start="2026-11-04 09:15:00", freq="1min")
    # 09:15..09:47 ends at 09:47 -> minute 47 % 5 = 2 != 4 (incomplete 09:45..09:49 bucket dropped)
    res_5m = resample_causal_bars(df_1m, 5)
    assert res_5m is not None
    assert res_5m.index[-1] == pd.Timestamp("2026-11-04 09:40:00")

    # Adding future 09:48 bar must not alter any prior 09:40 bar
    df_1m_plus = _bars_from_closes(closes + [999.0], start="2026-11-04 09:15:00", freq="1min")
    res_5m_plus = resample_causal_bars(df_1m_plus, 5)
    assert res_5m_plus is not None
    pd.testing.assert_frame_equal(res_5m, res_5m_plus)


def test_bullish_and_bearish_mtf_ote_stoch_signals_symmetric():
    df_5m_bull = _build_bull_5m_df()
    df_1m_bull = _build_bull_1m_trigger_df()
    ev_bull = evaluate_mtf_ote_stoch_setup(
        "RELIANCE",
        ohlcv_1m=df_1m_bull,
        ohlcv_5m=df_5m_bull,
        ltp=float(df_1m_bull["close"].iloc[-1]),
        vwap=1010.0,
    )
    assert ev_bull.status == "SIGNAL"
    assert ev_bull.direction == "BULLISH"
    assert ev_bull.setup_mode == "OTE_DEMAND_RETEST"
    assert ev_bull.stop_loss < ev_bull.entry_price < ev_bull.target_1 < ev_bull.target_2
    assert ev_bull.rr_t1 >= 2.0

    df_5m_bear = _build_bear_5m_df()
    df_1m_bear = _build_bear_1m_trigger_df()
    ev_bear = evaluate_mtf_ote_stoch_setup(
        "RELIANCE",
        ohlcv_1m=df_1m_bear,
        ohlcv_5m=df_5m_bear,
        ltp=float(df_1m_bear["close"].iloc[-1]),
        vwap=1020.0,
    )
    assert ev_bear.status == "SIGNAL"
    assert ev_bear.direction == "BEARISH"
    assert ev_bear.setup_mode == "OTE_SUPPLY_RETEST"
    assert ev_bear.stop_loss > ev_bear.entry_price > ev_bear.target_1 > ev_bear.target_2
    assert ev_bear.rr_t1 >= 2.0


def test_free_runaway_blocks_obstructed_bull_and_bear_setups():
    df_5m_bull = _build_bull_5m_df()
    df_1m_bull = _build_bull_1m_trigger_df()
    spot_bull = float(df_1m_bull["close"].iloc[-1])

    # Overhead PDH barrier only +1.5 pts away (< 2.0R runway) must block the trade
    ev_blocked_bull = evaluate_mtf_ote_stoch_setup(
        "RELIANCE",
        ohlcv_1m=df_1m_bull,
        ohlcv_5m=df_5m_bull,
        ltp=spot_bull,
        daily_levels={"pdh": spot_bull + 1.5},
    )
    assert ev_blocked_bull.status == "BLOCKED_NO_FREE_RUNAWAY"
    assert ev_blocked_bull.nearest_barrier_label == "PDH"

    df_5m_bear = _build_bear_5m_df()
    df_1m_bear = _build_bear_1m_trigger_df()
    spot_bear = float(df_1m_bear["close"].iloc[-1])

    # Underlying PDL floor only -1.5 pts below (< 2.0R runway) must block short
    ev_blocked_bear = evaluate_mtf_ote_stoch_setup(
        "RELIANCE",
        ohlcv_1m=df_1m_bear,
        ohlcv_5m=df_5m_bear,
        ltp=spot_bear,
        daily_levels={"pdl": spot_bear - 1.5},
    )
    assert ev_blocked_bear.status == "BLOCKED_NO_FREE_RUNAWAY"
    assert ev_blocked_bear.nearest_barrier_label == "PDL"


def test_neutral_market_handles_chop_handoff_and_range_extremes():
    df_5m_neutral = _build_neutral_5m_df()

    # 1. Mid-range (around 1011 inside 1002..1019) -> clean stand-down & handoff to DEFINED_RISK_NEUTRAL
    df_1m_mid = _build_bull_1m_trigger_df(target_ltp=1011.2)
    alerts_mid, ev_mid = evaluate_mtf_ote_stoch_with_neutral_diagnostic(
        "NIFTY",
        df_1m=df_1m_mid,
        df_5m=df_5m_neutral,
        ltp=1011.2,
        ignore_time_gate=True,
    )
    assert alerts_mid == []
    assert ev_mid.market_regime == "NEUTRAL"
    assert ev_mid.setup_mode == "NEUTRAL_CHOP_HANDOFF"
    assert ev_mid.handoff_strategy == "DEFINED_RISK_NEUTRAL"

    # 2. Range extreme support bounce (spot near range floor ~1003.5 with range high ~1019.7 giving >= 2R room)
    closes_extreme = [
        1014.0,
        1015.0,
        1016.0,
        1017.0,
        1018.0,
        1018.5,
        1017.5,
        1016.0,
        1015.0,
        1014.0,
        1013.0,
        1012.0,
        1011.0,
        1010.0,
        1009.0,
        1008.5,
        1008.0,
        1007.5,
        1007.0,
        1006.5,
        1006.0,
        1005.5,
        1005.0,
        1004.6,
        1004.2,
        1003.9,
        1003.6,
        1003.3,
        1003.0,
        1002.8,
        1002.6,
        1002.5,
        1002.7,
        1003.0,
        1003.8,
    ]
    df_1m_ext = _bars_from_closes(
        closes_extreme, start="2026-11-04 11:00:00", freq="1min", spread=0.25
    )
    prev_h = float(df_1m_ext.iloc[-2]["high"])
    df_1m_ext.iloc[-1, df_1m_ext.columns.get_loc("open")] = 1002.9
    df_1m_ext.iloc[-1, df_1m_ext.columns.get_loc("low")] = 1002.4
    df_1m_ext.iloc[-1, df_1m_ext.columns.get_loc("high")] = max(prev_h + 0.4, 1004.0)
    df_1m_ext.iloc[-1, df_1m_ext.columns.get_loc("close")] = max(prev_h + 0.3, 1003.8)

    ev_ext = evaluate_mtf_ote_stoch_setup(
        "RELIANCE",
        ohlcv_1m=df_1m_ext,
        ohlcv_5m=df_5m_neutral,
        ltp=float(df_1m_ext["close"].iloc[-1]),
    )
    assert ev_ext.market_regime == "NEUTRAL"
    assert ev_ext.status == "SIGNAL"
    assert ev_ext.setup_mode == "NEUTRAL_RANGE_EXTREME"
    assert ev_ext.capture_profile == "SCALP_RANGE_BOUND"
    assert ev_ext.target_2 <= 1019.7  # Capped inside range boundary


def test_htf_15m_alignment_scales_target_capture_and_opposing_htf_vetoes():
    df_5m_bull = _build_bull_5m_df()
    df_1m_bull = _build_bull_1m_trigger_df()

    # Aligned 15m uptrend (with 15m swing highs well above entry so runway isn't capped)
    closes_15m_bull = [940 + i * 3.5 for i in range(20)]
    df_15m_bull = _bars_from_closes(
        closes_15m_bull, start="2026-11-03 09:15:00", freq="15min", spread=1.0
    )
    ev_mtf = evaluate_mtf_ote_stoch_setup(
        "RELIANCE",
        ohlcv_1m=df_1m_bull,
        ohlcv_5m=df_5m_bull,
        ohlcv_15m=df_15m_bull,
        ltp=float(df_1m_bull["close"].iloc[-1]),
    )
    ev_5m_only = evaluate_mtf_ote_stoch_setup(
        "RELIANCE",
        ohlcv_1m=df_1m_bull,
        ohlcv_5m=df_5m_bull,
        ohlcv_15m=None,
        ltp=float(df_1m_bull["close"].iloc[-1]),
    )
    assert ev_mtf.status == "SIGNAL" and ev_5m_only.status == "SIGNAL"
    assert ev_mtf.capture_profile == "MTF_TREND_EXPANSION"
    assert ev_5m_only.capture_profile == "INTRADAY_5M_SWING"
    assert ev_mtf.target_2 > ev_5m_only.target_2

    # Strongly opposing 15m downtrend vetoes bullish bounce
    closes_15m_bear = [1100 - i * 4.0 for i in range(20)]
    df_15m_bear = _bars_from_closes(
        closes_15m_bear, start="2026-11-03 09:15:00", freq="15min", spread=1.0
    )
    ev_opposed = evaluate_mtf_ote_stoch_setup(
        "RELIANCE",
        ohlcv_1m=df_1m_bull,
        ohlcv_5m=df_5m_bull,
        ohlcv_15m=df_15m_bear,
        ltp=float(df_1m_bull["close"].iloc[-1]),
    )
    assert ev_opposed.status == "NO_TRADE"
    assert "Counter-15m HTF" in ev_opposed.reject_reasons[0]


def test_detector_option_chain_net_rr_and_tier1_scrutiny_integration():
    # Scale realistic NIFTY bars (~25000) so spot and option scales stay clearly separated
    scale = 24.7
    df_5m = _build_bull_5m_df() * scale
    df_1m = _build_bull_1m_trigger_df() * scale
    # Restore volume column unscaled
    df_5m["volume"] = _build_bull_5m_df()["volume"]
    df_1m["volume"] = _build_bull_1m_trigger_df()["volume"]
    spot = float(df_1m["close"].iloc[-1])

    good_chain = [
        SimpleNamespace(
            symbol="NFO:NIFTY26N0425000CE",
            strike=round(spot / 50.0) * 50.0,
            option_type="CE",
            last_price=160.0,
            best_bid=159.5,
            best_ask=160.5,
            volume=50000,
            oi=200000,
            delta=0.58,
            expiry="2026-11-10",
        )
    ]
    alerts = detect_mtf_ote_stoch_scalps(
        "NIFTY",
        df_1m=df_1m,
        df_5m=df_5m,
        ltp=spot,
        chain=good_chain,
        vix=14.2,
        ref_time=datetime(2026, 11, 4, 10, 35, tzinfo=IST),
        ignore_time_gate=True,
    )
    assert len(alerts) == 1
    al = alerts[0]
    assert al.alert_type == "MTF_OTE_STOCH_SCALP"
    assert al.direction == "BULLISH"
    assert al.contract_symbol == "NFO:NIFTY26N0425000CE"
    assert al.ltp == 160.5
    assert al.underlying_spot == pytest.approx(spot, rel=1e-4)
    assert al.stop_loss < al.ltp < al.target_level
    assert al.metrics["net_executable_rr"] >= 1.50

    ok, reason, _ = AlertScrutinyAuditor().verify_tier1_sanity(al)
    assert ok, f"Tier-1 scrutiny unexpectedly rejected valid alert: {reason}"

    # Wide bid-ask spread (>2.2%) must fail closed
    wide_spread_chain = [
        SimpleNamespace(
            symbol="NFO:NIFTY26N0425000CE",
            strike=round(spot / 50.0) * 50.0,
            option_type="CE",
            last_price=160.0,
            best_bid=150.0,
            best_ask=165.0,
            volume=50000,
            oi=200000,
            delta=0.58,
            expiry="2026-11-10",
        )
    ]
    alerts_wide = detect_mtf_ote_stoch_scalps(
        "NIFTY",
        df_1m=df_1m,
        df_5m=df_5m,
        ltp=spot,
        chain=wide_spread_chain,
        vix=14.2,
        ref_time=datetime(2026, 11, 4, 10, 35, tzinfo=IST),
        ignore_time_gate=True,
    )
    assert alerts_wide == []


def test_discovery_policy_and_registry_integration(monkeypatch):
    # Cash-only equity under strict FNO_ONLY scope must be filtered cleanly
    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_ONLY")
    df_5m = _build_bull_5m_df()
    df_1m = _build_bull_1m_trigger_df()
    ctx_cash = build_detection_context(
        "NSE:UNLISTEDCASHONLY",
        exchange="NSE",
        segment="EQUITY",
        ltp=float(df_1m["close"].iloc[-1]),
        candles_1m=df_1m,
        candles_5m=df_5m,
    )
    assert detect_mtf_ote_stoch_scalps(ctx_cash, ignore_time_gate=True) == []

    # Registered in global detector_registry
    det = detector_registry.get("mtf_ote_stoch_scalp")
    assert det is not None
    ctx_fno = build_detection_context(
        "NSE:RELIANCE",
        exchange="NSE",
        segment="FNO_STOCK",
        ltp=float(df_1m["close"].iloc[-1]),
        candles_1m=df_1m,
        candles_5m=df_5m,
    )
    found = det.detect(ctx_fno)
    assert len(found) == 1
    assert found[0].symbol == "RELIANCE"


def test_backtest_strategy_prefix_invariance_and_reachability():
    # Combine a bullish segment followed later by a bearish segment on continuous 1m bars
    # Each 5m bar in _build_bull_5m_df expanded cleanly to 1m bars, ending on _build_bull_1m_trigger_df
    bull_5m = _build_bull_5m_df()
    seg1_1m = []
    for _, row in bull_5m.iloc[:15].iterrows():
        for step in range(5):
            px = row["open"] + (row["close"] - row["open"]) * ((step + 1) / 5.0)
            seg1_1m.append(float(px))
    bull_1m_tail = [float(x) for x in _build_bull_1m_trigger_df()["close"].tolist()]
    df_bull = _bars_from_closes(
        seg1_1m + bull_1m_tail, start="2026-11-04 09:15:00", freq="1min", spread=0.35
    )

    strat = MTFOTEStochStrategy()
    sig_full = strat.generate_signals(df_bull)
    # Verify prefix invariance down to the bar
    prefix_len = len(df_bull) - 3
    sig_prefix = strat.generate_signals(df_bull.iloc[:prefix_len])
    pd.testing.assert_series_equal(sig_full.iloc[:prefix_len], sig_prefix)
    # Baseline ablation mode is also causal & reachable across both bull and bear regimes
    base_strat = MTFOTEStochStrategy(
        use_ote_zone=False, use_stoch_rsi=False, use_free_runaway=False
    )
    sig_base = base_strat.generate_signals(df_bull)
    assert 1 in sig_base.values

    bear_5m = _build_bear_5m_df()
    seg_bear_1m = []
    for _, row in bear_5m.iloc[:15].iterrows():
        for step in range(5):
            px = row["open"] + (row["close"] - row["open"]) * ((step + 1) / 5.0)
            seg_bear_1m.append(float(px))
    bear_1m_tail = [float(x) for x in _build_bear_1m_trigger_df()["close"].tolist()]
    df_bear = _bars_from_closes(
        seg_bear_1m + bear_1m_tail, start="2026-11-04 09:15:00", freq="1min", spread=0.35
    )
    sig_bear_base = base_strat.generate_signals(df_bear)
    assert -1 in sig_bear_base.values


def test_auto_alert_engine_scan_mtf_ote_stoch_scalps_wiring(monkeypatch):
    from engine.auto_alert_engine import AutoAlertEngine

    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_ONLY")
    eng = AutoAlertEngine()
    df_5m = _build_bull_5m_df()
    df_1m = _build_bull_1m_trigger_df()
    spot = float(df_1m["close"].iloc[-1])

    quotes = {
        "NSE:RELIANCE": SimpleNamespace(last_price=spot, vwap=1010.0, high=1030.0, low=1000.0)
    }
    ohlcv_map = {
        "RELIANCE:1m": df_1m,
        "RELIANCE:5m": df_5m,
    }
    recorded: list[object] = []
    monkeypatch.setattr(eng, "record_alert", lambda a: recorded.append(a) or True)
    alerts = eng.scan_mtf_ote_stoch_scalps(
        quotes_map=quotes,
        ohlcv_map=ohlcv_map,
        targets=["RELIANCE"],
    )
    assert len(alerts) == 1
    assert alerts[0].alert_type == "MTF_OTE_STOCH_SCALP"
    assert alerts[0].direction == "BULLISH"
    assert recorded


def test_shallow_trend_continuation_strong_trend_vwap_ema_pullback():
    # Strong steep uptrend on 5m (1000 -> 1040) with shallow 0.40 retracement to ~1027 near EMA/VWAP
    closes_5m = [
        1002,
        1000,
        1004,
        1008,
        1006,
        1005,
        1009,
        1014,
        1019,
        1024,
        1029,
        1033,
        1036,
        1040,
        1037,
        1034,
        1031,
        1029,
        1028,
        1027,
    ]
    vols_5m = [1400] * 14 + [700] * 6
    df_5m = _bars_from_closes(
        [float(x) for x in closes_5m], freq="5min", spread=0.7, volumes=vols_5m
    )

    # 1m shallow dip into ~1026 -> reclaim 1027.2 while StochRSI turns up out of oversold
    df_1m = _build_bull_1m_trigger_df(target_ltp=1013.2)
    for col in ("open", "high", "low", "close"):
        df_1m[col] = df_1m[col] + 14.0

    ev = evaluate_mtf_ote_stoch_setup(
        "RELIANCE",
        ohlcv_1m=df_1m,
        ohlcv_5m=df_5m,
        ltp=float(df_1m["close"].iloc[-1]),
        vwap=1027.0,
        daily_levels={"pdh": 1055.0},
    )
    assert ev.status == "SIGNAL"
    assert ev.direction == "BULLISH"
    assert ev.setup_mode == "SHALLOW_TREND_CONTINUATION"
    assert ev.nearest_barrier_label in ("PDH", "INTRADAY_HOD")
    assert ev.runway_rr is not None and ev.runway_rr >= 2.0
    assert any(t in ev.anchor_tags for t in ("EMA_SUPPORT", "VWAP_ANCHOR"))


def test_option_baseline_oi_change_and_walls_session_tracking():
    from engine.detectors.mtf_ote_stoch_payload import extract_option_walls

    # Requires >= 3 OTM strikes to form an OI wall distribution
    chain_small = [
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825800CE", strike=25800.0, option_type="CE", oi=500000
        ),
    ]
    w_small = extract_option_walls(chain_small, 25720.0, session_date="20261204")
    assert w_small is not None and "max_call_oi_strike" not in w_small

    # First snapshot seeds session baseline OI (oi_chg=0), second snapshot derives positive & negative ΔOI
    chain_1 = [
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825750CE", strike=25750.0, option_type="CE", oi=100000
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825800CE", strike=25800.0, option_type="CE", oi=300000
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825850CE", strike=25850.0, option_type="CE", oi=200000
        ),
    ]
    w1 = extract_option_walls(chain_1, 25720.0, session_date="20261204")
    assert w1["max_call_oi_strike"] == 25800.0
    assert w1["max_ce_oi_change"] == 0

    chain_2 = [
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825750CE", strike=25750.0, option_type="CE", oi=110000
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825800CE", strike=25800.0, option_type="CE", oi=345000
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825850CE", strike=25850.0, option_type="CE", oi=205000
        ),
    ]
    w2 = extract_option_walls(chain_2, 25720.0, session_date="20261204")
    assert w2["max_call_oi_strike"] == 25800.0
    assert w2["max_ce_oi_change"] == 45000

    # Active short covering unwind yields negative ΔOI
    chain_3 = [
        SimpleNamespace(symbol="NFO:NIFTY26D0825750CE", strike=25750.0, option_type="CE", oi=95000),
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825800CE", strike=25800.0, option_type="CE", oi=275000
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825850CE", strike=25850.0, option_type="CE", oi=180000
        ),
    ]
    w3 = extract_option_walls(chain_3, 25720.0, session_date="20261204")
    assert w3["max_ce_oi_change"] == -25000


def test_index_scalp_1445_cutoff_and_cross_index_smt(monkeypatch):
    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_ONLY")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("CHANAKYA_TESTING", "0")
    monkeypatch.setenv("DEPLOY_MODE", "self_hosted")

    df_5m = _build_bull_5m_df()
    df_1m = _build_bull_1m_trigger_df()
    # Re-index timestamps tightly to 14:48 IST -> must be blocked by 14:45 Index cutoff
    df_5m.index = pd.date_range(end="2026-12-04 14:45:00", periods=len(df_5m), freq="5min")
    df_1m.index = pd.date_range(end="2026-12-04 14:48:00", periods=len(df_1m), freq="1min")
    spot = float(df_1m["close"].iloc[-1])

    alerts_late, ev_late = evaluate_mtf_ote_stoch_with_neutral_diagnostic(
        "NIFTY",
        df_1m=df_1m,
        df_5m=df_5m,
        ltp=spot,
        ref_time=datetime(2026, 12, 4, 14, 48, tzinfo=IST),
        ignore_time_gate=False,
    )
    assert alerts_late == []
    assert "14:45" in ev_late.reject_reasons[0]

    # At 10:35 IST with >=2 aligned peer indices -> boosts confidence + tags CROSS_INDEX_SMT_ALIGNED
    df_5m.index = pd.date_range(end="2026-12-04 10:30:00", periods=len(df_5m), freq="5min")
    df_1m.index = pd.date_range(end="2026-12-04 10:35:00", periods=len(df_1m), freq="1min")
    aligned_peers = {
        "NSE:BANKNIFTY": SimpleNamespace(change_pct=0.65),
        "NSE:FINNIFTY": SimpleNamespace(change_pct=0.45),
        "NSE:MIDCPNIFTY": SimpleNamespace(change_pct=0.35),
    }
    alerts_ok, ev_ok = evaluate_mtf_ote_stoch_with_neutral_diagnostic(
        "NIFTY",
        df_1m=df_1m,
        df_5m=df_5m,
        ltp=spot,
        quotes_map=aligned_peers,
        vix=14.2,
        ref_time=datetime(2026, 12, 4, 10, 35, tzinfo=IST),
        ignore_time_gate=True,
    )
    assert len(alerts_ok) == 1
    assert "CROSS_INDEX_SMT_ALIGNED" in ev_ok.anchor_tags


def test_auto_alert_engine_futures_vwap_enrichment(monkeypatch):
    from engine.auto_alert_engine import AutoAlertEngine

    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_ONLY")
    monkeypatch.setattr(
        "engine.index_flow_proxy.resolve_front_month_index_future",
        lambda sym: "NFO:NIFTY26DECFUT",
    )
    eng = AutoAlertEngine()
    df_5m = _build_bull_5m_df() * 24.7
    df_1m = _build_bull_1m_trigger_df() * 24.7
    df_5m["volume"] = _build_bull_5m_df()["volume"]
    df_1m["volume"] = _build_bull_1m_trigger_df()["volume"]
    spot = float(df_1m["close"].iloc[-1])

    # Spot quote has zero VWAP (real NSE Index behavior); futures quote carries VWAP shifted by +120 basis
    quotes = {
        "NSE:NIFTY": SimpleNamespace(last_price=spot, vwap=0.0, high=spot + 80.0, low=spot - 80.0),
        "NFO:NIFTY26DECFUT": SimpleNamespace(last_price=spot + 120.0, vwap=spot + 95.0),
    }
    ohlcv_map = {"NIFTY:1m": df_1m, "NIFTY:5m": df_5m}
    recorded: list[object] = []
    monkeypatch.setattr(eng, "record_alert", lambda a: recorded.append(a) or True)

    alerts = eng.scan_mtf_ote_stoch_scalps(
        quotes_map=quotes,
        ohlcv_map=ohlcv_map,
        targets=["NIFTY"],
    )
    assert len(alerts) == 1
    assert alerts[0].metrics["vwap"] == pytest.approx(spot - 25.0, abs=0.5)


def test_alert_scrutiny_rejects_inverted_cmp_vs_sl_or_target_on_long_options():
    from engine.alert_model import AutoAlert

    auditor = AlertScrutinyAuditor()
    # Reproduces 10:23 BANKNIFTY bug: trigger_level=1291.5 > SL=1223.5, yet live CMP=1200.65 < SL
    bad_sl = AutoAlert(
        alert_id="test-incoherent-opt-sl",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        derivative_type="OPTION",
        headline="BANKNIFTY 63800 CE",
        summary="Test SL > CMP",
        ltp=1200.65,
        trigger_level=1291.5,
        stop_loss=1223.5,
        target_level=1427.5,
        strike=63800.0,
        option_type="CE",
        contract_symbol="NFO:BANKNIFTY26DEC63800CE",
        entry_type="MOMENTUM_STOP_LIMIT",
        metrics={
            "bid": 1200.0,
            "ask": 1201.0,
            "volume": 50000,
            "oi": 200000,
            "spot": 63850.0,
            "spot_invalidation_anchor": 63700.0,
        },
        underlying_spot=63850.0,
        structural_spot_sl=63700.0,
        is_live=True,
        environment="LIVE",
    )
    ok_sl, reason_sl, _ = auditor.verify_tier1_sanity(bad_sl)
    assert ok_sl is False
    assert "Incoherent Option Stop-Loss" in reason_sl

    # Reproduces 10:04 NIFTY bug: trigger_level=190.8 < T1=225.2, yet live CMP=227.7 >= T1
    bad_tgt = AutoAlert(
        alert_id="test-incoherent-opt-t1",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        derivative_type="OPTION",
        headline="NIFTY 25600 PE",
        summary="Test T1 <= CMP",
        ltp=227.7,
        trigger_level=190.8,
        stop_loss=173.6,
        target_level=225.2,
        strike=25600.0,
        option_type="PE",
        contract_symbol="NFO:NIFTY26D0825600PE",
        entry_type="MOMENTUM_STOP_LIMIT",
        metrics={
            "bid": 227.0,
            "ask": 228.0,
            "volume": 50000,
            "oi": 200000,
            "spot": 25460.0,
            "spot_invalidation_anchor": 25520.0,
        },
        underlying_spot=25460.0,
        structural_spot_sl=25520.0,
        is_live=True,
        environment="LIVE",
    )
    ok_t1, reason_t1, _ = auditor.verify_tier1_sanity(bad_tgt)
    assert ok_t1 is False
    assert "Incoherent Option Target" in reason_t1


def test_mtf_ote_stoch_end_to_end_telegram_apex_gate_and_render(monkeypatch):
    from datetime import timedelta
    from bot.alert_templates import render_auto_alert
    from engine.auto_alert_engine import AutoAlertEngine
    from engine.pipeline.gate_evaluator import evaluate_unified_candidate_gates

    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_ONLY")
    now_ist = datetime.now(IST)
    fut_exp = (now_ist + timedelta(days=5)).strftime("%Y-%m-%d")
    df_5m = _build_bull_5m_df() * 24.7
    df_1m = _build_bull_1m_trigger_df() * 24.7
    df_5m["volume"] = _build_bull_5m_df()["volume"]
    df_1m["volume"] = _build_bull_1m_trigger_df()["volume"]
    df_5m.index = pd.date_range(end=now_ist.replace(tzinfo=None), periods=len(df_5m), freq="5min")
    df_1m.index = pd.date_range(end=now_ist.replace(tzinfo=None), periods=len(df_1m), freq="1min")
    spot = float(df_1m["close"].iloc[-1])

    good_chain = [
        SimpleNamespace(
            symbol="NFO:NIFTY26N0425000CE",
            strike=round(spot / 50.0) * 50.0,
            option_type="CE",
            last_price=160.0,
            best_bid=159.5,
            best_ask=160.5,
            volume=50000,
            oi=200000,
            delta=0.58,
            expiry=fut_exp,
        )
    ]
    alerts = detect_mtf_ote_stoch_scalps(
        "NIFTY",
        df_1m=df_1m,
        df_5m=df_5m,
        ltp=spot,
        chain=good_chain,
        vix=14.2,
        ref_time=now_ist,
        ignore_time_gate=True,
    )
    assert len(alerts) == 1
    al = alerts[0]
    # Simulate production LIVE signal at 76% confidence (e.g. NEUTRAL_RANGE_EXTREME)
    al.is_live = True
    al.environment = "LIVE"
    al.confidence = 76
    al.created_at = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("CHANAKYA_TESTING", "0")
    monkeypatch.setenv("DEPLOY_MODE", "self_hosted")
    monkeypatch.setenv("TELEGRAM_APEX_ONLY", "1")
    monkeypatch.setattr("analysis.regime_governor._fresh_live_vix", lambda **kw: 14.2)
    monkeypatch.setattr(
        "engine.session_runway.is_session_runway_sufficient",
        lambda *a, **kw: (True, "In-session test window"),
    )
    monkeypatch.setattr(
        "engine.quality_gate.is_eod_close_window",
        lambda *a, **kw: False,
    )

    ug = evaluate_unified_candidate_gates(al, enforce_tournament_quarantine=True)
    assert ug.accepted is True, ug.reason
    assert ug.shadow_quarantined is False

    eng = AutoAlertEngine()
    ok_pre, msg_pre = eng.revalidate_pre_dispatch(al)
    assert ok_pre is True, msg_pre

    ok_tg, msg_tg = eng._eval_telegram_apex_gate(al, in_market=True)
    assert ok_tg is True, f"MTF_OTE_STOCH_SCALP unexpectedly held from Telegram: {msg_tg}"

    rendered = render_auto_alert(al, in_market=True)
    assert "MTF OTE STOCH SCALP" in rendered
    assert "NEW SETUP" in rendered
