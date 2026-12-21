"""Wave 29 tests: 5 live-detector causal tournament adapters, prefix invariance & alias parity."""

from __future__ import annotations

import numpy as np
import pandas as pd

from engine.detector_tournament import DETECTOR_FAMILIES, resolve_tournament_detector_family


def _synth_bars(n: int = 80) -> pd.DataFrame:
    idx = pd.date_range("2026-12-01 09:15", periods=n, freq="30min")
    base = 25000.0 + np.cumsum(np.sin(np.linspace(0, 8, n)) * 25.0 + 4.0)
    return pd.DataFrame(
        {
            "open": base - 5.0,
            "high": base + 22.0,
            "low": base - 18.0,
            "close": base + 8.0,
            "volume": np.linspace(5000.0, 9000.0, n),
        },
        index=idx,
    )


def test_five_new_live_adapters_registered_and_aliased():
    expected = (
        "OPTIONS_MOMENTUM",
        "INDEX_CALL_PUT_SETUP",
        "GAMMA_UNPIN_SQUEEZER",
        "MTF_OTE_STOCH_SCALP",
        "PREOPEN_BIAS",
    )
    for name in expected:
        assert name in DETECTOR_FAMILIES
        assert callable(DETECTOR_FAMILIES[name])

    assert resolve_tournament_detector_family("INDEX_CALL_SETUP") == "LEVEL_ARMED_TRIGGER"
    assert resolve_tournament_detector_family("INDEX_PUT_SETUP") == "LEVEL_ARMED_TRIGGER"
    assert resolve_tournament_detector_family("INDEX_CALL_PUT_SETUP") == "INDEX_CALL_PUT_SETUP"
    assert resolve_tournament_detector_family("PREOPEN_CALL_BIAS") == "PREOPEN_BIAS"
    assert resolve_tournament_detector_family("PREOPEN_PUT_BIAS") == "PREOPEN_BIAS"


def test_live_adapters_are_strictly_causal_prefix_invariant():
    """Appending future bars must never alter signals emitted on the earlier prefix."""
    full_df = _synth_bars(90)
    cut = 65
    prefix_df = full_df.iloc[:cut].copy()
    for name in (
        "OPTIONS_MOMENTUM",
        "INDEX_CALL_PUT_SETUP",
        "GAMMA_UNPIN_SQUEEZER",
        "MTF_OTE_STOCH_SCALP",
        "PREOPEN_BIAS",
    ):
        fn = DETECTOR_FAMILIES[name]
        for direction in ("BULLISH", "BEARISH"):
            p_sigs = [i for i in fn(prefix_df, direction=direction) if i < cut]
            f_sigs = [i for i in fn(full_df, direction=direction) if i < cut]
            assert p_sigs == f_sigs, f"{name} ({direction}) violated prefix invariance"
