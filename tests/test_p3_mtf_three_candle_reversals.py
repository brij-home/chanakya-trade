"""
tests/test_p3_mtf_three_candle_reversals.py — Phase P3 Regression & Symmetry Tests
==================================================================================
Validates:
  1. Top-Down MTF Hierarchy (HTF -> MTF -> LTF + anti-chase) in mtf_context_engine.
  2. Symmetric Bullish & Bearish Institutional Three-Candle Theory (C1 -> C2 Sweep -> C3 CISD).
  3. Hardened Bar Patterns / Strat (close confirmation + location + follow-through flow).
  4. Hardened Reversal Engine (IFVG flip + structural location + flow telemetry).
  5. Typed 4-Pillar Confluence Policy (shadow audit on legacy alerts + strict enforce_four_pillar).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import pandas as pd

from analysis.bar_patterns import analyze_bar_patterns
from analysis.reversal_engine import analyse_reversal
from engine.detectors.strat_scalper import detect_strat_scalp_setups
from engine.mtf_context_engine import evaluate_mtf_hierarchy, evaluate_three_candle_setup
from engine.signal_policy import SignalPolicyEvaluationContext, evaluate_three_pillar_confluence


def _make_df(
    rows: list[tuple[float, float, float, float, float]],
    start: str = "2026-11-10 09:15",
    freq: str = "15min",
) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(rows), freq=freq)
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"], index=idx)


def test_p3_mtf_hierarchy_and_three_candle_symmetry():
    # Uptrend HTF frame (discount pullback then strength)
    htf_rows = [
        (100 + i * 1.2, 102 + i * 1.2, 99 + i * 1.2, 101.2 + i * 1.2, 50_000) for i in range(25)
    ]
    htf_df = _make_df(htf_rows, freq="1D")

    # LTF with Demand OB / Sweep + C1->C2(Sweep)->C3(CISD) on last 3 bars
    ltf_rows = [
        (129.0, 130.0, 127.0, 128.0, 10_000),  # swing low ~127
        (128.0, 129.5, 127.5, 129.0, 10_000),
        (129.0, 130.2, 128.2, 129.8, 11_000),
        (129.8, 130.5, 128.8, 129.2, 10_500),
        (129.2, 129.8, 128.0, 128.4, 11_000),
        (128.4, 129.0, 127.4, 127.8, 12_000),
        # C1 (-3): down candle setting draw/low around 127.2
        (128.0, 128.2, 127.2, 127.3, 14_000),
        # C2 (-2): raids below C1 low (127.2 -> 126.4), reclaims & closes back >= 127.2 with lower wick
        (127.5, 127.8, 126.4, 127.4, 20_000),
        # C3 (-1): CISD close decisively above C2 body/open (127.5) with volume surge
        (127.4, 129.0, 127.3, 128.8, 30_000),
    ]
    ltf_df = _make_df(ltf_rows)
    ltf_df["delta"] = [100, 150, 200, -100, -150, -100, -200, 400, 1200]

    mtf = evaluate_mtf_hierarchy(
        htf_df, ltf_df, ltf_df, symbol="NIFTY", direction="BULLISH", ltp=128.8
    )
    assert mtf.htf_bias == "BULLISH"
    assert mtf.context_aligned is True
    assert mtf.follow_through_verified is True
    assert mtf.cvd_aligned is True
    assert "CONTEXT" in mtf.pillars
    assert "FOLLOW_THROUGH_FLOW" in mtf.pillars

    tc_bull = evaluate_three_candle_setup(
        htf_df, ltf_df, ltf_df, symbol="NIFTY", direction="BULLISH", ltp=128.8
    )
    assert tc_bull.valid is True
    assert tc_bull.direction == "BULLISH"
    assert tc_bull.c2_reclaimed is True
    assert tc_bull.c3_cisd_confirmed is True
    assert tc_bull.follow_through_verified is True
    assert tc_bull.risk_reward_ratio >= 1.5
    assert tc_bull.stop_loss < 126.4

    # Mirror around 260 -> Bearish Three-Candle should work identically
    htf_bear = _make_df(
        [(260 - o, 260 - l, 260 - h, 260 - c, v) for o, h, l, c, v in htf_rows], freq="1D"
    )
    ltf_bear = _make_df([(260 - o, 260 - l, 260 - h, 260 - c, v) for o, h, l, c, v in ltf_rows])
    ltf_bear["delta"] = -ltf_df["delta"]
    tc_bear = evaluate_three_candle_setup(
        htf_bear, ltf_bear, ltf_bear, symbol="NIFTY", direction="BEARISH", ltp=260 - 128.8
    )
    assert tc_bear.valid is True
    assert tc_bear.direction == "BEARISH"
    assert tc_bear.c3_cisd_confirmed is True
    assert tc_bear.follow_through_verified is True


def test_p3_bar_patterns_and_strat_rejects_unconfirmed_shape_only():
    # Sequence forming 2U -> 1 -> 2U where bar -1 wicked above inside bar high (105) but closed BACK inside at 104.0!
    weak_rows = [
        (98.0, 100.0, 97.5, 99.5, 10_000),
        (99.5, 103.0, 99.0, 102.5, 12_000),
        (102.5, 105.0, 101.0, 104.5, 14_000),  # 2U (prev2)
        (104.0, 104.8, 102.0, 103.5, 9_000),  # 1 Inside (prev1, mother=104.8/102.0)
        (
            103.6,
            105.4,
            103.2,
            104.0,
            5_000,
        ),  # 2U tick above 104.8, BUT closes 104.0 <= 104.8 & low vol
    ]
    df_weak = _make_df(weak_rows)
    sig_weak = analyze_bar_patterns(df_weak, symbol="RELIANCE")
    assert sig_weak is not None
    assert sig_weak.trigger_confirmed is False
    assert sig_weak.follow_through_verified is False
    # Strat live detector rejects unclosed shape-only wick trap
    alerts = detect_strat_scalp_setups("RELIANCE", df=df_weak, ltp=104.0)
    assert alerts == []


def test_p3_reversal_engine_ifvg_and_location_telemetry():
    # Build extended downtrend -> Bearish FVG -> Sweep + Invert above Bearish FVG -> BULLISH_IFVG Bottom Reversal
    rows = [
        (120.0 - i * 0.7, 121.0 - i * 0.7, 119.0 - i * 0.7, 119.4 - i * 0.7, 12_000)
        for i in range(25)
    ]
    # Bar 25: Bearish FVG ceiling high at 103.0 -> low at 101.5 -> Bar 27 closes above 103.0
    rows[-4] = (103.5, 103.8, 102.0, 102.2, 14_000)  # i=n-4 low=102.0
    rows[-3] = (102.2, 102.5, 100.0, 100.2, 18_000)
    rows[-2] = (
        100.2,
        101.2,
        98.8,
        99.6,
        25_000,
    )  # i=n-2 high=101.2 (<102.0 Bearish FVG [101.2, 102.0]), sweeps low 98.8
    rows[-1] = (
        99.8,
        103.5,
        99.6,
        103.2,
        32_000,
    )  # Bullish Engulfing closing > 102.0 -> BULLISH_IFVG
    df = _make_df(rows)
    rev = analyse_reversal(df, symbol="NIFTY")
    assert rev.reversal_type == "BOTTOM_REVERSAL"
    assert rev.ifvg_confirmed is True
    assert rev.follow_through_verified is True


def test_p3_four_pillar_policy_shadow_audit_and_strict_enforcement():
    @dataclass
    class _DummyAlert:
        symbol: str = "NIFTY"
        direction: str = "BULLISH"
        alert_type: str = "ORDER_FLOW_BULLISH"
        stage: str = "CONFIRMED"
        headline: str = "Bullish Setup"
        summary: str = "Test summary"
        vol_oi_ratio: float = 0.0
        metrics: dict = field(default_factory=dict)

    ctx = SignalPolicyEvaluationContext(
        session_id="2026-11-30",
        symbol="NIFTY",
        canonical_symbol="NIFTY",
        direction="BULLISH",
        feature_snapshot={"rvol": 1.6},
    )

    # 1. Incomplete telemetry under strict 4-pillar mode fails cleanly with missing list
    incomplete = _DummyAlert(
        metrics={
            "enforce_four_pillar": True,
            "trigger_confirmed": True,
            "signals": ["BREAKOUT"],
            "structural_location": [],
        }
    )
    ok, pillars, reason = evaluate_three_pillar_confluence(incomplete, ctx)
    assert ok is False
    assert "LOCATION" in incomplete.metrics["_pillar_audit"]["shadow_missing"]
    assert "CONTEXT" in incomplete.metrics["_pillar_audit"]["shadow_missing"]
    assert "4-Pillar gate failed" in reason

    # 2. Full 4-pillar typed evidence passes cleanly
    complete = _DummyAlert(
        metrics={
            "enforce_four_pillar": True,
            "context_aligned": True,
            "structural_location": ["IFVG_BULL_FLIP", "HTF_VAL_BOUNCE"],
            "trigger_confirmed": True,
            "follow_through_verified": True,
            "cvd_aligned": True,
        }
    )
    ok2, pillars2, _ = evaluate_three_pillar_confluence(complete, ctx)
    assert ok2 is True
    assert set(pillars2) == {"CONTEXT", "LOCATION", "TRIGGER", "FOLLOW_THROUGH_FLOW"}
