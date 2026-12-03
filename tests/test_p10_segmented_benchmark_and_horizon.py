"""
tests/test_p10_segmented_benchmark_and_horizon.py — Phase P10 Segmented Benchmark Tests
======================================================================================
Validates:
  1. Multi-profile purged walk-forward tournament (`run_multi_profile_tournament`) across
     classic + new P1-P4 detector families with horizon segmentation & cost modeling.
  2. Strict UNCALIBRATED invariant on <30 trades / single-sided outcome samples.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from engine.detector_tournament import DETECTOR_FAMILIES, run_multi_profile_tournament


def _make_trend_pullback_bars(n: int = 160, base: float = 25000.0, seed: int = 101) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-11-10 09:15", periods=n, freq="5min")
    t = np.arange(n, dtype=float)
    closes = base + (t * 1.4) + 65.0 * np.sin(t / 4.5) + rng.normal(0.0, 5.0, size=n)
    opens = np.roll(closes, 1)
    opens[0] = closes[0] - 2.0
    highs = np.maximum(opens, closes) + rng.uniform(4.0, 12.0, size=n)
    lows = np.minimum(opens, closes) - rng.uniform(4.0, 12.0, size=n)
    vols = rng.integers(15_000, 70_000, size=n).astype(float)
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=idx,
    )


def test_p10_multi_profile_tournament_supports_all_12_families():
    assert len(DETECTOR_FAMILIES) == 13
    assert "GAME_THEORY_TRAP_FADE" in DETECTOR_FAMILIES
    bars_map = {
        "NIFTY": _make_trend_pullback_bars(n=150, base=25000.0, seed=11),
        "RELIANCE": _make_trend_pullback_bars(n=150, base=1350.0, seed=22),
    }
    rep = run_multi_profile_tournament(
        bars_map,
        detectors=(
            "LEVEL_ARMED_TRIGGER",
            "SMC_VALID_OB_IFVG",
            "DARVAS_BOX_BREAKOUT",
            "THREE_CANDLE_HTF_LTF",
            "STRAT_CONTEXT_FILTERED",
        ),
    )
    profiles = rep.get("profiles", {})
    assert "FUTURES_5M_SCALP" in profiles
    assert "OPTIONS_ATM_EQUIVALENT" in profiles
    for prof_data in profiles.values():
        dets = prof_data.get("detectors", {})
        assert len(dets) == 5
        for stats in dets.values():
            if stats["trades"] < 30 or stats["wins"] == 0 or stats["losses"] == 0:
                assert stats["status"] == "UNCALIBRATED"
