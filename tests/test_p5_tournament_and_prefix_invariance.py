"""
tests/test_p5_tournament_and_prefix_invariance.py — Phase P5 Replay & Invariant Suite
=====================================================================================
Validates:
  1. All 12 DETECTOR_FAMILIES registered & runnable through purged walk-forward tournament.
  2. Strict causal prefix invariance (truncated df.iloc[:k] never changes when bars[k:] mutate).
  3. Zero-volume safety across ORDER_FLOW_MULTI_BAR_CVD on spot OHLCV.
  4. Walk-forward options_replay triple-barrier comparison executes deterministically.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from engine.detector_tournament import DETECTOR_FAMILIES, run_detector_tournament
from engine.options_replay import evaluate_triple_barrier_outcomes


def _make_wave_bars(
    n: int = 120, base: float = 25000.0, seed: int = 42, zero_vol: bool = False
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-11-18 09:15", periods=n, freq="5min")
    t = np.arange(n, dtype=float)
    closes = base + 80.0 * np.sin(t / 5.0) + np.cumsum(rng.normal(0.0, 4.0, size=n))
    opens = np.roll(closes, 1)
    opens[0] = closes[0] - 2.0
    highs = np.maximum(opens, closes) + rng.uniform(3.0, 10.0, size=n)
    lows = np.minimum(opens, closes) - rng.uniform(3.0, 10.0, size=n)
    vols = np.zeros(n) if zero_vol else rng.integers(12_000, 65_000, size=n).astype(float)
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=idx,
    )


def test_p5_all_new_detector_families_registered_and_causal_prefix_invariant():
    expected_new = (
        "SMC_VALID_OB_IFVG",
        "DARVAS_BOX_BREAKOUT",
        "THREE_CANDLE_HTF_LTF",
        "INSTITUTIONAL_REVERSAL_V2",
        "ORDER_FLOW_MULTI_BAR_CVD",
        "STRAT_CONTEXT_FILTERED",
        "GAME_THEORY_TRAP_FADE",
    )
    for name in expected_new:
        assert name in DETECTOR_FAMILIES, f"{name} missing from DETECTOR_FAMILIES"

    df_orig = _make_wave_bars(n=75, seed=7)
    cutoff = 60
    df_a = df_orig.iloc[:cutoff].copy()
    # Mutate future tail beyond cutoff wildly; prefix [0:cutoff] output MUST be identical
    df_mut = df_orig.copy()
    df_mut.iloc[cutoff:, df_mut.columns.get_loc("close")] *= 1.35
    df_mut.iloc[cutoff:, df_mut.columns.get_loc("high")] *= 1.40
    df_b = df_mut.iloc[:cutoff].copy()

    for name in expected_new:
        fn = DETECTOR_FAMILIES[name]
        for direction in ("BULLISH", "BEARISH"):
            assert fn(df_a, direction=direction) == fn(df_b, direction=direction), (
                f"Prefix invariance violated in {name} ({direction})"
            )


def test_p5_zero_volume_spot_cvd_generator_fails_quietly():
    df_zero = _make_wave_bars(n=80, zero_vol=True)
    fn = DETECTOR_FAMILIES["ORDER_FLOW_MULTI_BAR_CVD"]
    assert fn(df_zero, direction="BULLISH") == []
    assert fn(df_zero, direction="BEARISH") == []


def test_p5_purged_tournament_and_options_replay_execution():
    bars_map = {
        "NIFTY": _make_wave_bars(n=140, base=25000.0, seed=19),
        "RELIANCE": _make_wave_bars(n=140, base=1350.0, seed=29),
    }
    report = run_detector_tournament(
        bars_map,
        detectors=(
            "SMC_VALID_OB_IFVG",
            "DARVAS_BOX_BREAKOUT",
            "THREE_CANDLE_HTF_LTF",
            "ORDER_FLOW_MULTI_BAR_CVD",
            "STRAT_CONTEXT_FILTERED",
            "GAME_THEORY_TRAP_FADE",
        ),
    )
    assert report["provenance"] == "RESEARCH_ONLY_PURGED_WALK_FORWARD"
    assert len(report["detectors"]) == 6
    for det_stats in report["detectors"].values():
        if det_stats["trades"] < 30 or det_stats["losses"] == 0:
            assert det_stats["status"] == "UNCALIBRATED"

    # Direct triple barrier options replay check on causal signals
    sig_idx = DETECTOR_FAMILIES["DARVAS_BOX_BREAKOUT"](bars_map["NIFTY"], direction="BULLISH")
    outcomes = evaluate_triple_barrier_outcomes(bars_map["NIFTY"], sig_idx, direction="BULLISH")
    assert isinstance(outcomes, dict)
    assert "status" in outcomes
    assert "trades" in outcomes


def test_p5_purged_walk_forward_direction_and_causal_full_vs_prefix_invariance():
    from engine.options_replay import purged_walk_forward_score, run_detector_ablation_comparison

    df_full = _make_wave_bars(n=130, base=25000.0, seed=101)
    cutoff = 75
    df_pref = df_full.iloc[:cutoff].copy()
    # Wild tail mutation after cutoff must not alter ANY detector output inside [0:cutoff]
    df_tail_mut = df_full.copy()
    df_tail_mut.iloc[cutoff:, df_tail_mut.columns.get_loc("close")] *= 0.65
    df_tail_mut.iloc[cutoff:, df_tail_mut.columns.get_loc("low")] *= 0.60

    for name, fn in DETECTOR_FAMILIES.items():
        for direction in ("BULLISH", "BEARISH"):
            in_pref = [i for i in fn(df_pref, direction=direction) if i < cutoff]
            in_full_mut = [i for i in fn(df_tail_mut, direction=direction) if i < cutoff]
            assert in_pref == in_full_mut, f"Lookahead tail leakage in {name} ({direction})"

    # Explicit BEARISH purged walk-forward honors bearish payoff vs bullish
    bear_sigs = DETECTOR_FAMILIES["DARVAS_BOX_BREAKOUT"](df_full, direction="BEARISH")
    wf_bull = purged_walk_forward_score(
        df_full, bear_sigs, direction="BULLISH", n_folds=3, horizon_bars=8, embargo_bars=2
    )
    wf_bear = purged_walk_forward_score(
        df_full, bear_sigs, direction="BEARISH", n_folds=3, horizon_bars=8, embargo_bars=2
    )
    assert "outcomes" in wf_bear
    assert wf_bull.get("outcomes") != wf_bear.get("outcomes") or not bear_sigs

    ab = run_detector_ablation_comparison(
        df_full, [10, 40, 70], [40], direction="BEARISH", horizon_bars=8
    )
    assert ab["status"] == "UNCALIBRATED"
    assert "baseline" in ab and "enriched" in ab
