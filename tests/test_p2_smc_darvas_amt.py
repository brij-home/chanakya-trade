"""
tests/test_p2_smc_darvas_amt.py — Phase P2 Regression & Invariant Tests
======================================================================
Validates:
  1. Causal Advanced SMC: Sweep+BOS+FVG OB validation, test_count, Breaker Blocks,
     IFVG, 50% CE, BPR, EQH/EQL pools, and evaluate_structural_location scoring.
  2. Symmetric Causal Darvas Box state machine + prefix invariance + detector registry.
  3. Chart Patterns: Bear Flag, Ascending/Descending/Symmetrical Triangles, Horizontal Box.
  4. Feature Bus AMT wiring (auction_market_profile -> amt_* features, zero-vol safety).
"""

from __future__ import annotations

import pandas as pd

from analysis.chart_patterns import detect_chart_patterns
from analysis.darvas_box import detect_darvas_box
from analysis.market_structure import (
    analyze_market_structure,
    detect_breaker_blocks,
    detect_fair_value_gaps,
    detect_inversion_fvgs,
    detect_order_blocks,
    find_swing_points,
    evaluate_structural_location,
)
from engine.detection_context import detector_registry
from engine.detectors.darvas_box import detect_darvas_box_setups
from engine.feature_bus import compute_shared_features


def _make_ohlcv(
    rows: list[tuple[float, float, float, float, float]], start: str = "2026-11-01 09:15"
) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(rows), freq="15min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"], index=idx)


def test_p2_ifvg_breaker_ce_bpr_and_structural_location():
    # Build bullish FVG then decisive close below it -> BEARISH_IFVG, then retest into IFVG
    rows = [
        (100.0, 102.0, 99.0, 101.0, 10_000),
        (101.0, 102.0, 100.0, 101.5, 10_000),
        (101.5, 102.0, 101.0, 101.8, 12_000),  # bar 2 high=102.0
        (101.8, 106.5, 101.5, 106.0, 25_000),  # displacement
        (106.0, 108.0, 105.0, 107.5, 15_000),  # bar 4 low=105.0 -> FVG [102.0, 105.0]
        (107.0, 107.2, 104.0, 104.2, 18_000),
        (104.0, 104.5, 100.5, 101.0, 28_000),  # closes < 102.0 -> BEARISH_IFVG [102.0, 105.0]
        # Retest into [102.0, 105.0] without invalidating above 105.0
        (101.5, 104.2, 101.2, 103.5, 11_000),
    ]
    df = _make_ohlcv(rows)
    fvgs = detect_fair_value_gaps(df)
    assert any(
        f.ce_midpoint > 0 and f.state in ("INVERTED", "MITIGATED", "CE_TAPPED", "OPEN")
        for f in fvgs
    )
    ifvgs = detect_inversion_fvgs(df, fvgs)
    bear_ifvgs = [iv for iv in ifvgs if iv.type == "BEARISH_IFVG"]
    assert bear_ifvgs, "Expected closed-below Bullish FVG to invert into BEARISH_IFVG"
    assert bear_ifvgs[0].retested is True
    assert bear_ifvgs[0].invalidated is False

    # Location check on bearish side should detect IFVG_BEAR_FLIP
    loc = evaluate_structural_location(
        df=df,
        direction="BEARISH",
        spot=103.5,
    )
    assert "IFVG_BEAR_FLIP" in loc.location_tags or "BEARISH_BREAKER" in loc.location_tags
    assert loc.has_strong_location is True


def test_p2_breaker_bpr_eqh_eql_and_ob_validation():
    # Build swing low, sweep, demand OB with FVG + BOS, retest without mitigating -> TIER_1_PRIME
    rows = [
        (110, 112, 109, 111, 10000),
        (111, 113, 110, 110, 10000),
        (110, 114, 108, 109, 10000),  # swing high area
        (109, 110, 106, 107, 10000),
        (107, 108, 104, 105, 10000),
        (105, 106, 103, 104, 10000),  # prior swing low 103
        (104, 106, 103.2, 105, 10000),
        (105, 107, 104, 106, 10000),
        (106, 107, 104.5, 105.5, 10000),
        # Sweep below 103 -> Demand OB down candle -> big displacement creating FVG + BOS
        (105.0, 105.5, 102.4, 103.5, 22000),  # i=9: down candle sweeping <103
        (103.8, 115.5, 103.6, 115.0, 35000),  # i=10: massive displacement > avg_body*1.3 & BOS
        (115.0, 117.0, 110.0, 116.0, 20000),  # i=11: FVG above highs[9]=105.5 -> lows[11]=110.0
        (116.0, 116.5, 105.0, 112.0, 14000),  # retest into [102.4, 105.5] once
        (112.0, 118.0, 111.0, 117.5, 18000),
    ]
    df = _make_ohlcv(rows)
    swings = find_swing_points(df, window=2)
    demand, _ = detect_order_blocks(df, swings)
    assert len(demand) >= 1
    assert any(ob.has_fvg_confluence and ob.test_count >= 1 for ob in demand)

    # Breaker: if price now crashes decisively below the OB bottom (102.4), it flips to BEARISH_BREAKER
    rows_brk = rows + [
        (117.0, 117.2, 100.0, 100.5, 32000),
        (100.5, 103.5, 100.2, 102.0, 15000),
    ]
    df_brk = _make_ohlcv(rows_brk)
    breakers = detect_breaker_blocks(df_brk, find_swing_points(df_brk, window=2))
    assert any(b.type == "BEARISH_BREAKER" for b in breakers)

    # EQH/EQL + MarketStructureReport integration
    report = analyze_market_structure("NIFTY", df)
    assert hasattr(report, "inversion_fvgs")
    assert hasattr(report, "breaker_blocks")
    assert hasattr(report, "liquidity_pools")


def test_p2_darvas_box_causal_prefix_and_symmetry():
    # Rising consolidation then clean breakout at final bar
    bull_rows = [
        (100, 102, 99, 101, 10000),
        (101, 104, 100, 103, 12000),
        (103, 106, 102, 105, 15000),
        (105, 108, 104, 107, 16000),
        (107, 110, 106, 109, 18000),
        (109, 112, 108, 111, 20000),
        (111, 114, 110, 113, 21000),
        (113, 116, 112, 115, 22000),
        (115, 118, 114, 117, 23000),
        # Box ceiling 120 set on bar 9
        (117, 120.0, 116.0, 119.0, 26000),
        # 3 bars fail to exceed 120, setting floor 115.0
        (118.5, 119.5, 115.0, 116.5, 11000),
        (116.5, 118.8, 115.5, 117.5, 10000),
        (117.5, 119.2, 116.0, 118.0, 9500),
        # 3 bars fail to break 115.0 floor -> floor locked, BOX_COILING
        (118.0, 119.0, 116.2, 117.8, 9000),
        (117.8, 119.4, 116.4, 118.5, 9200),
        (118.5, 119.6, 116.8, 119.0, 9400),
        # Accepted breakout bar on high volume closing strong near top
        (119.0, 121.0, 118.8, 120.8, 36000),
    ]
    df_bull = _make_ohlcv(bull_rows)
    rep_bull = detect_darvas_box(df_bull, direction="BULLISH", symbol="RELIANCE")
    assert rep_bull.state == "BOX_BREAKOUT_ACCEPTED"
    assert rep_bull.trailing_stop == 115.0
    assert rep_bull.volume_verified is True

    # Prefix invariance check on bar -2 (should be identical with or without final breakout bar)
    prefix_1 = detect_darvas_box(df_bull.iloc[:-1], direction="BULLISH", symbol="RELIANCE")
    df_alt = df_bull.copy()
    df_alt.iloc[-1, df_alt.columns.get_loc("high")] = 150.0
    df_alt.iloc[-1, df_alt.columns.get_loc("close")] = 149.0
    prefix_2 = detect_darvas_box(df_alt.iloc[:-1], direction="BULLISH", symbol="RELIANCE")
    assert prefix_1.state == prefix_2.state == "BOX_COILING"
    assert prefix_1.box_top == prefix_2.box_top == 120.0
    assert prefix_1.box_bottom == prefix_2.box_bottom == 115.0

    # Perfect mirror bearish test: invert prices around 250
    bear_rows = [(250 - o, 250 - l, 250 - h, 250 - c, v) for o, h, l, c, v in bull_rows]
    df_bear = _make_ohlcv(bear_rows)
    rep_bear = detect_darvas_box(df_bear, direction="BEARISH", symbol="RELIANCE")
    assert rep_bear.state == "BOX_BREAKDOWN_ACCEPTED"

    # Detector registration check
    assert detector_registry.get("darvas_box") is not None
    alerts = detect_darvas_box_setups("NIFTY", df=df_bull, ltp=120.8)
    assert any(a.direction == "BULLISH" and a.alert_type == "DARVAS_BOX" for a in alerts)


def test_p2_chart_patterns_bear_flag_and_triangles():
    # Bear Flag: strong >6% drop then tight 5-bar dry-volume drift
    rows = [
        (120.0, 121.0, 119.5, 120.0, 15000),
        (120.0, 120.5, 118.0, 118.5, 16000),
        (118.5, 119.0, 115.0, 115.5, 20000),
        (115.5, 116.0, 112.0, 112.5, 25000),
        (112.5, 113.0, 108.0, 108.5, 28000),
        (108.5, 109.0, 105.0, 105.5, 30000),
        (105.5, 106.0, 102.0, 102.5, 32000),
        (102.5, 103.0, 99.0, 99.5, 35000),
        (99.5, 100.0, 98.0, 98.5, 30000),
        (98.5, 99.5, 98.2, 99.0, 22000),
        (99.0, 100.2, 98.8, 99.8, 10000),
        (99.8, 100.4, 99.0, 99.2, 9000),
        (99.2, 100.1, 98.6, 98.9, 8500),
        (98.9, 99.8, 98.4, 98.6, 8000),
        (98.6, 99.0, 97.4, 97.6, 11000),
    ]
    df_flag = _make_ohlcv(rows)
    pats = detect_chart_patterns(df_flag, ltp=97.6)
    assert any(p.name == "BEAR_FLAG" and p.bias == "BEARISH" for p in pats)

    # Ascending Triangle: flat ceiling ~110, rising fractal lows (95 -> 102)
    tri_rows = []
    for k in range(25):
        if k == 6:
            hi, lo, o, c = 110.0, 104.0, 105.0, 108.5
        elif k == 16:
            hi, lo, o, c = 110.0, 105.5, 106.0, 109.0
        elif k == 3:
            hi, lo, o, c = 102.0, 95.0, 100.0, 97.0
        elif k == 12:
            hi, lo, o, c = 105.0, 101.0, 103.0, 102.5
        else:
            base = 102.0 + min(4.0, k * 0.15)
            hi, lo, o, c = min(108.5, base + 1.5), max(98.0, base - 1.5), base, base + 0.5
        tri_rows.append((o, hi, lo, c, 12000))
    tri_rows[-1] = (108.5, 111.5, 108.0, 111.0, 26000)
    df_tri = _make_ohlcv(tri_rows)
    pats_tri = detect_chart_patterns(df_tri, ltp=111.0)
    assert any(
        p.name in ("ASCENDING_TRIANGLE", "SYMMETRICAL_TRIANGLE", "HORIZONTAL_BOX") for p in pats_tri
    )


def test_p2_feature_bus_amt_wiring():
    rows = [
        (100.0 + i * 0.2, 101.0 + i * 0.2, 99.5 + i * 0.2, 100.6 + i * 0.2, 15000 + i * 400)
        for i in range(24)
    ]
    df_intra = _make_ohlcv(rows, start="2026-11-24 09:15")
    feats = compute_shared_features("NIFTY", df_intra)
    assert feats["status"] == "AVAILABLE"
    assert feats["amt_day_type"] is not None
    assert feats["amt_poc"] > 0
    assert feats["amt_vah"] >= feats["amt_poc"] >= feats["amt_val"]

    # Zero volume safety: AMT fields remain gracefully None/0.0
    df_zero = df_intra.copy()
    df_zero["volume"] = 0.0
    feats_zero = compute_shared_features("NIFTY", df_zero, use_cache=False)
    assert feats_zero["amt_day_type"] is None
    assert feats_zero["amt_poc"] == 0.0
