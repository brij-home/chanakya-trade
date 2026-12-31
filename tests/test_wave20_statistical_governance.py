"""Wave 20 statistical governance, true DSR, Platt/Isotonic calibration & tournament wiring tests."""

from __future__ import annotations

import numpy as np


def test_deflated_sharpe_ratio_penalizes_trials_and_non_normality():
    """DSR drops as trial count M grows and returns explicit status on insufficient/zero-var samples."""
    from engine.statistical_governance import compute_deflated_sharpe_ratio

    assert compute_deflated_sharpe_ratio([0.01] * 5).status == "INSUFFICIENT_SAMPLE"
    assert compute_deflated_sharpe_ratio([0.01] * 30).status == "ZERO_VARIANCE"

    rng = np.random.default_rng(123)
    returns = rng.normal(0.004, 0.012, 80).tolist()
    dsr_1 = compute_deflated_sharpe_ratio(returns, n_trials=1)
    dsr_50 = compute_deflated_sharpe_ratio(returns, n_trials=50)

    assert dsr_1.status == "OK"
    assert dsr_50.status == "OK"
    assert dsr_50.sr_benchmark > dsr_1.sr_benchmark
    assert dsr_50.dsr_probability < dsr_1.dsr_probability


def test_fit_monotone_calibrator_switches_platt_vs_isotonic():
    """Uses Platt logistic scaling when N < 250 and IsotonicRegression when N >= 250."""
    from engine.statistical_governance import fit_monotone_calibrator

    rng = np.random.default_rng(9)
    p_small = rng.uniform(0.1, 0.9, 60)
    y_small = (rng.uniform(0.0, 1.0, 60) < p_small).astype(int)
    x_s, y_s, meth_s = fit_monotone_calibrator(p_small, y_small, isotonic_min_samples=250)
    assert meth_s == "PLATT"
    assert len(x_s) == len(y_s) >= 2
    assert all(y_s[i] <= y_s[i + 1] + 1e-9 for i in range(len(y_s) - 1))

    p_big = rng.uniform(0.1, 0.9, 300)
    y_big = (rng.uniform(0.0, 1.0, 300) < p_big).astype(int)
    x_b, y_b, meth_b = fit_monotone_calibrator(p_big, y_big, isotonic_min_samples=250)
    assert meth_b == "ISOTONIC"
    assert len(x_b) == len(y_b) >= 2

    # Single-class degenerate labels fall back safely to IDENTITY
    _, _, meth_id = fit_monotone_calibrator([0.4, 0.6] * 10, [1] * 20)
    assert meth_id == "IDENTITY"


def test_tournament_bandit_uses_bailey_ldp_dsr_when_returns_present():
    """compute_bandit_allocation_weights uses BAILEY_LDP_DSR when per-trade returns are supplied."""
    from engine.detector_tournament import compute_bandit_allocation_weights

    rng = np.random.default_rng(21)
    rets = rng.normal(0.005, 0.015, 40).tolist()
    res = compute_bandit_allocation_weights(
        {
            "DET_WITH_RETURNS": {
                "governance": "NEUTRAL_HOLD",
                "trades": 40,
                "wins": 26,
                "losses": 14,
                "net_expectancy_r": 0.45,
                "returns": rets,
            },
            "DET_SUMMARY_ONLY": {
                "governance": "NEUTRAL_HOLD",
                "trades": 40,
                "wins": 26,
                "losses": 14,
                "net_expectancy_r": 0.45,
            },
        }
    )
    assert res["DET_WITH_RETURNS"]["dsr_method"] == "BAILEY_LDP_DSR"
    assert 0.0 <= res["DET_WITH_RETURNS"]["dsr_probability"] <= 1.0
    assert isinstance(res["DET_WITH_RETURNS"]["deflated_sharpe_z"], float)
    assert res["DET_SUMMARY_ONLY"]["dsr_method"] == "APPROX_TSTAT_HURDLE"
    assert res["DET_SUMMARY_ONLY"]["dsr_probability"] is None
