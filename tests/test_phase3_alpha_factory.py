"""
tests/test_phase3_alpha_factory.py
──────────────────────────────────
Phase 3 Multi-Sleeve Alpha Factory verification suite:
- CausalMarkovRegimeModel (scipy/sklearn forward HMM filter, zero hmmlearn, prefix invariance)
- VRPSleeve (honest UNAVAILABLE, Iron Condor vs Debit Spread, MACRO_SHOCK suppression, NFO:OPT only)
- DispersionSleeve (SEBI 15:30-15:40 CAS_FROZEN guard, low vs high correlation dispersion)
- KalmanPairsSleeve (causal filter invariance, Engle-Granger ADF, ZERO_FUTURES_POLICY gate)
- LGBMPurgedMetaModel & Coordinator (UNCALIBRATED 0-lot, purged OOS Brier, Fyers Prime 0-lot cost gate)
"""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from config.constants import IST_ZONE as IST


def test_phase3_causal_regime_hmm_prefix_invariance():
    from alpha.regime_hmm import CANONICAL_REGIME_LABELS, CausalMarkovRegimeModel

    rng = np.random.default_rng(11)
    n = 120
    # Mix quiet chop segment and high-volatility expansion segment
    rets = np.concatenate(
        [
            rng.normal(0.0, 0.004, size=60),
            rng.normal(0.002, 0.022, size=60),
        ]
    )
    close = 24000.0 * np.cumprod(1.0 + rets)
    df = pd.DataFrame(
        {
            "open": close * (1.0 - rng.uniform(0, 0.002, size=n)),
            "high": close * (1.0 + rng.uniform(0.001, 0.006, size=n)),
            "low": close * (1.0 - rng.uniform(0.001, 0.006, size=n)),
            "close": close,
        },
        index=pd.date_range("2026-06-01", periods=n, freq="B"),
    )

    model = CausalMarkovRegimeModel(n_states=4).fit(df)
    full_filtered = model.predict_filter_series(df)
    prefix_filtered = model.predict_filter_series(df.iloc[:85])

    assert len(prefix_filtered) < len(full_filtered)
    # Causal forward filter must produce identical state posteriors on df[:85]
    assert list(prefix_filtered["regime"]) == list(
        full_filtered.iloc[: len(prefix_filtered)]["regime"]
    )
    assert list(prefix_filtered["confidence"]) == pytest.approx(
        list(full_filtered.iloc[: len(prefix_filtered)]["confidence"])
    )

    snap = model.classify_latest(df)
    assert snap.regime in CANONICAL_REGIME_LABELS
    assert abs(sum(snap.posteriors.values()) - 1.0) < 1e-2


def test_phase3_vrp_and_dispersion_sleeves_cas_frozen_and_honest():
    from alpha.dispersion import evaluate_dispersion_sleeve
    from alpha.vrp import evaluate_vrp_sleeve

    rng = np.random.default_rng(22)
    n = 40
    # Quiet stock (~10% annualized vol) -> rich positive VRP when IV = 22%
    quiet_close = 25000.0 * np.cumprod(1.0 + rng.normal(0.0, 0.006, size=n))
    bars = pd.DataFrame(
        {"close": quiet_close}, index=pd.date_range("2026-10-01", periods=n, freq="B")
    )

    # Missing IV stays honestly UNAVAILABLE
    unavail = evaluate_vrp_sleeve(symbol="NIFTY", bars_df=bars, iv_atm_30d=None)
    assert unavail.status == "UNAVAILABLE" and unavail.structure == "NO_TRADE"

    # Rich VRP -> Iron Condor via NFO:OPT
    ic = evaluate_vrp_sleeve(symbol="NIFTY", bars_df=bars, iv_atm_30d=22.0, regime="BALANCED_CHOP")
    assert ic.status == "ACTIVE" and ic.structure == "IRON_CONDOR"
    assert ic.vehicle == "NFO:OPT"

    # Macro shock suppresses short-vol IC
    shock = evaluate_vrp_sleeve(symbol="NIFTY", bars_df=bars, iv_atm_30d=22.0, regime="MACRO_SHOCK")
    assert shock.structure != "IRON_CONDOR"

    # Dispersion: during CAS (15:35 IST Dec 8 2026) cash constituents must freeze!
    const_closes = {
        "HDFCBANK": pd.Series(1600.0 * np.cumprod(1.0 + rng.normal(0, 0.015, 30))),
        "ICICIBANK": pd.Series(1200.0 * np.cumprod(1.0 + rng.normal(0, 0.015, 30))),
        "INFY": pd.Series(1800.0 * np.cumprod(1.0 + rng.normal(0, 0.015, 30))),
    }
    cas_sig = evaluate_dispersion_sleeve(
        index_symbol="NIFTY",
        index_iv=24.0,
        constituent_closes=const_closes,
        as_of=datetime(2026, 12, 8, 15, 35, tzinfo=IST),
    )
    assert cas_sig.status == "CAS_FROZEN"
    assert cas_sig.in_cas_window is True
    assert cas_sig.structure == "NO_TRADE"

    # Outside CAS (11:00 IST Dec 8 2026): low-corr high index IV emits SHORT_INDEX_DISPERSION
    live_sig = evaluate_dispersion_sleeve(
        index_symbol="NIFTY",
        index_iv=26.0,
        constituent_closes=const_closes,
        as_of=datetime(2026, 12, 8, 11, 0, tzinfo=IST),
    )
    assert live_sig.in_cas_window is False
    assert live_sig.status in ("ACTIVE", "NEUTRAL")


def test_phase3_kalman_pairs_causal_and_zero_futures_policy():
    from alpha.pairs_kalman import evaluate_kalman_pair, run_kalman_hedge_filter

    rng = np.random.default_rng(77)
    n = 120
    b = 100.0 + np.cumsum(rng.normal(0.0, 1.0, size=n))
    eps = np.zeros(n)
    for t in range(1, n):
        eps[t] = 0.45 * eps[t - 1] + rng.normal(0.0, 0.25)
    a = 1.8 * b + 10.0 + eps
    # Inject terminal negative spread dislocation at bar -1 for entry
    a_dis = a.copy()
    a_dis[-1] -= 3.5

    kf1 = run_kalman_hedge_filter(a, b)
    kf2 = run_kalman_hedge_filter(a_dis, b)
    # Causality: changing terminal price leaves rows [0..n-2] untouched
    assert np.allclose(kf1["beta"].iloc[:-1], kf2["beta"].iloc[:-1])
    assert np.allclose(kf1["zscore"].iloc[:-1], kf2["zscore"].iloc[:-1])

    # ZERO_FUTURES_POLICY blocks NFO:FUT / BFO:FUT
    blocked = evaluate_kalman_pair(
        symbol_a="HDFCBANK",
        symbol_b="ICICIBANK",
        prices_a=a_dis,
        prices_b=b,
        instrument_segment="NFO:FUT",
    )
    assert blocked.status == "BLOCKED_FUTURES_POLICY"
    assert blocked.signal == "NO_SIGNAL"

    res = evaluate_kalman_pair(
        symbol_a="HDFCBANK",
        symbol_b="ICICIBANK",
        prices_a=a_dis,
        prices_b=b,
        instrument_segment="NSE:EQ",
        z_entry=2.0,
    )
    assert res.is_cointegrated is True
    assert res.signal == "LONG_A_SHORT_B"


def test_phase3_lgbm_purged_meta_model_and_sleeve_coordinator():
    from alpha.meta_model import (
        score_sleeve_with_lgbm,
        synthesize_alpha_sleeves,
        train_lgbm_purged_meta_model,
    )

    # < 30 samples stays UNCALIBRATED with 0 lots
    small_art = train_lgbm_purged_meta_model(
        [{"features": {"tod_rvol": 1.5}, "net_r": 1.2, "timestamp": "2026-09-01T10:00:00"}] * 10
    )
    assert small_art.status == "UNCALIBRATED"
    small_score = score_sleeve_with_lgbm({"tod_rvol": 1.5}, artifact=small_art)
    assert small_score.recommended_lots == 0
    assert small_score.half_kelly_fraction == 0.0

    # Synthetic nonlinear regime interaction over 140 chronological observations
    rng = np.random.default_rng(123)
    records = []
    base_ts = pd.date_range("2026-01-01 09:30", periods=140, freq="1D")
    for i in range(140):
        rvol = float(rng.uniform(0.6, 2.8))
        vrp = float(rng.uniform(-4.0, 8.0))
        lead = float(rng.uniform(-1.5, 1.5))
        # Nonlinear edge: high rvol & aligned lead OR rich vrp -> positive net_r
        win_signal = (rvol > 1.6 and lead > 0.2) or (vrp > 4.0 and abs(lead) < 0.8)
        p_win = 0.85 if win_signal else 0.20
        is_win = rng.random() < p_win
        net_r = float(rng.uniform(1.1, 2.4)) if is_win else -float(rng.uniform(0.8, 1.1))
        records.append(
            {
                "timestamp": base_ts[i].isoformat(),
                "features": {
                    "tod_rvol": rvol,
                    "vrp": vrp,
                    "constituent_lead_impulse": lead,
                    "spread_bps": 6.0,
                },
                "net_r": net_r,
            }
        )

    art = train_lgbm_purged_meta_model(records, n_splits=4, purge_bars=5, embargo_bars=5)
    assert art.status == "CALIBRATED"
    assert art.oos_folds_evaluated >= 2
    assert art.oos_brier_lgbm <= 0.30

    # Zero-lot Kelly floor: tiny budget_lots=2 with half_kelly=13.5% floors to 0 whole lots (never ceil-forced)
    small_budget_score = score_sleeve_with_lgbm(
        {"tod_rvol": 2.4, "vrp": 5.5, "constituent_lead_impulse": 0.9, "spread_bps": 5.0},
        artifact=art,
        entry_price=200.0,
        lot_size=65,
        risk_inr_per_lot=3000.0,
        budget_lots=2,
    )
    assert small_budget_score.status == "CALIBRATED"
    assert small_budget_score.recommended_lots == 0
    assert small_budget_score.cost_gate_passed is False

    # Sufficient budget (budget_lots=4) allows >= 1 whole lot under strict floor() Kelly quantization
    strong_score = score_sleeve_with_lgbm(
        {"tod_rvol": 2.4, "vrp": 5.5, "constituent_lead_impulse": 0.9, "spread_bps": 5.0},
        artifact=art,
        entry_price=200.0,
        lot_size=65,
        risk_inr_per_lot=3000.0,
        budget_lots=4,
    )
    assert strong_score.status == "CALIBRATED"
    assert strong_score.cost_gate_passed is True
    assert strong_score.recommended_lots >= 1

    # Zero-lot cost gate rejects trade when transaction costs exceed edge
    tiny_risk_score = score_sleeve_with_lgbm(
        {"tod_rvol": 2.4, "vrp": 5.5, "constituent_lead_impulse": 0.9, "spread_bps": 5.0},
        artifact=art,
        entry_price=500.0,
        lot_size=500,
        risk_inr_per_lot=50.0,  # extreme cost_r > expected edge -> must force 0 lots!
        budget_lots=2,
    )
    assert tiny_risk_score.cost_gate_passed is False
    assert tiny_risk_score.recommended_lots == 0

    # Coordinator synthesizes sleeves honestly under ZERO_FUTURES_POLICY
    bars_df = pd.DataFrame(
        {
            "open": 24000.0 + np.cumsum(rng.normal(0, 40, 80)),
            "high": 24100.0 + np.cumsum(rng.normal(0, 40, 80)),
            "low": 23900.0 + np.cumsum(rng.normal(0, 40, 80)),
            "close": 24000.0 * np.cumprod(1.0 + rng.normal(0.0, 0.006, 80)),
        },
        index=pd.date_range("2026-08-01", periods=80, freq="B"),
    )
    synth = synthesize_alpha_sleeves(
        symbol="NIFTY",
        bars_df=bars_df,
        iv_atm_30d=22.0,
        lgbm_artifact=art,
        meta_features={"tod_rvol": 2.3, "vrp": 6.0, "constituent_lead_impulse": 0.8},
        as_of=datetime(2026, 12, 8, 11, 0, tzinfo=IST),
    )
    assert synth["zero_futures_policy_active"] is True
    assert synth["futures_allowed"] is False
    assert synth["vrp_sleeve"]["vehicle"] == "NFO:OPT"
    assert synth["regime"]["status"] == "CALIBRATED"


def test_phase3_stratified_brier_never_degrades_worse_than_constant_floor():
    """Stratified sleeve calibration must beat constant base-rate floor on heterogeneous sleeves."""
    from alpha.meta_model import score_sleeve_with_lgbm, train_lgbm_purged_meta_model

    rng = np.random.default_rng(777)
    base_ts = pd.date_range("2026-01-01 09:30", periods=360, freq="1D")
    sleeve_rates = {
        "S1_0DTE_BO_EMA": 0.45,
        "S2_PM_PB_CR": 0.66,
        "S3_0DTE_GEX_FLY": 0.61,
    }
    sleeve_names = list(sleeve_rates.keys())

    # Case 1: Heterogeneous sleeves + mild informative features
    records_sig = []
    for i in range(360):
        slv = sleeve_names[i % 3]
        rvol = float(rng.uniform(0.5, 2.5))
        vrp = float(rng.uniform(-2.0, 6.0))
        p = float(np.clip(sleeve_rates[slv] + 0.08 * (rvol - 1.5) + 0.02 * vrp, 0.15, 0.90))
        is_win = rng.random() < p
        records_sig.append(
            {
                "timestamp": base_ts[i].isoformat(),
                "sleeve": slv,
                "features": {"tod_rvol": rvol, "vrp": vrp, "spread_bps": 7.0},
                "net_r": 1.4 if is_win else -1.0,
            }
        )

    art_sig = train_lgbm_purged_meta_model(
        records_sig, n_splits=5, purge_bars=5, embargo_bars=5, outcomes_already_net_of_cost=True
    )
    assert art_sig.status == "CALIBRATED"
    assert art_sig.oos_folds_evaluated == 5
    assert art_sig.oos_brier_constant is not None
    assert art_sig.oos_brier_lgbm < art_sig.oos_brier_constant
    assert art_sig.brier_skill_score is not None and art_sig.brier_skill_score > 0.0
    assert art_sig.brier_skill_score_causal is not None and art_sig.brier_skill_score_causal >= 0.0
    assert (
        art_sig.expected_calibration_error is not None
        and 0.0 <= art_sig.expected_calibration_error <= 0.12
    )
    assert art_sig.beats_baseline is True
    assert set(art_sig.sleeve_calibration.keys()) == set(sleeve_names)

    # Larger calibrated cohort (n=1200) achieves tight 10-bin ECE <= 0.05 and non-negative causal BSS even with a noisy 4th sleeve
    rng_big = np.random.default_rng(888)
    ts_big = pd.date_range("2024-01-01 09:30", periods=1200, freq="1D")
    records_big = []
    sleeves_4 = sleeve_names + ["S4_0DTE_CONDOR_COMB"]
    rates_4 = {**sleeve_rates, "S4_0DTE_CONDOR_COMB": 0.58}
    for i in range(1200):
        slv = sleeves_4[i % 4]
        rvol = float(rng_big.uniform(0.5, 2.5))
        vrp = float(rng_big.uniform(-2.0, 6.0))
        if slv == "S4_0DTE_CONDOR_COMB":
            p = rates_4[slv]  # Pure base-rate noise sleeve must not drag causal BSS negative
        else:
            p = float(np.clip(rates_4[slv] + 0.09 * (rvol - 1.5) + 0.025 * vrp, 0.15, 0.90))
        is_win = rng_big.random() < p
        records_big.append(
            {
                "timestamp": ts_big[i].isoformat(),
                "sleeve": slv,
                "features": {"tod_rvol": rvol, "vrp": vrp, "spread_bps": 7.0},
                "net_r": 1.4 if is_win else -1.0,
            }
        )
    art_big = train_lgbm_purged_meta_model(
        records_big, n_splits=5, purge_bars=5, embargo_bars=5, outcomes_already_net_of_cost=True
    )
    assert art_big.status == "CALIBRATED"
    assert art_big.brier_skill_score_causal is not None and art_big.brier_skill_score_causal >= 0.0
    assert (
        art_big.expected_calibration_error is not None
        and art_big.expected_calibration_error <= 0.05
    )

    # Inference probabilities stay strictly within regularized [0.05, 0.95] clip
    s1_res = score_sleeve_with_lgbm(
        {"sleeve": "S1_0DTE_BO_EMA", "tod_rvol": 0.5, "vrp": -2.0}, artifact=art_sig
    )
    s2_res = score_sleeve_with_lgbm(
        {"sleeve": "S2_PM_PB_CR", "tod_rvol": 2.5, "vrp": 6.0}, artifact=art_sig
    )
    assert s1_res.calibrated_win_probability is not None
    assert s2_res.calibrated_win_probability is not None
    assert 0.05 <= s1_res.calibrated_win_probability <= 0.95
    assert 0.05 <= s2_res.calibrated_win_probability <= 0.95
    assert s2_res.calibrated_win_probability > s1_res.calibrated_win_probability

    # Case 2: Heterogeneous sleeves with pure noise features must NOT blow up Brier > constant floor
    rng_noise = np.random.default_rng(999)
    base_ts_noise = pd.date_range("2025-01-01 09:30", periods=540, freq="1D")
    records_noise = []
    for i in range(540):
        slv = sleeve_names[i % 3]
        is_win = rng_noise.random() < sleeve_rates[slv]
        records_noise.append(
            {
                "timestamp": base_ts_noise[i].isoformat(),
                "sleeve": slv,
                "features": {
                    "tod_rvol": float(rng_noise.normal(1.2, 0.5)),
                    "vrp": float(rng_noise.normal(2.0, 1.5)),
                    "constituent_lead_impulse": float(rng_noise.normal(0.0, 1.0)),
                    "spread_bps": float(rng_noise.uniform(5.0, 15.0)),
                },
                "net_r": 1.3 if is_win else -1.0,
            }
        )
    art_noise = train_lgbm_purged_meta_model(
        records_noise, n_splits=5, purge_bars=5, embargo_bars=5, outcomes_already_net_of_cost=True
    )
    assert art_noise.status == "CALIBRATED"
    assert art_noise.oos_brier_constant is not None
    assert art_noise.oos_brier_lgbm <= art_noise.oos_brier_constant
