"""Wave 26 regression tests: DSR-LS / N_eff / MinTRL, triple-barrier fixes, and Vanna-Charm/OFI exits."""

from __future__ import annotations

import numpy as np
import pandas as pd


def test_dsr_ls_effective_trials_and_min_trl():
    from engine.statistical_governance import (
        compute_deflated_sharpe_ratio,
        compute_effective_num_trials,
        estimate_min_track_record_length,
    )

    rng = np.random.default_rng(7)
    r = rng.normal(0.005, 0.012, 120)
    res_1 = compute_deflated_sharpe_ratio(r, n_trials=1)
    res_10 = compute_deflated_sharpe_ratio(r, n_trials=10)

    assert res_1.status == "OK"
    assert res_10.status == "OK"
    assert res_1.dsr_ls_probability is not None
    assert res_10.dsr_ls_probability is not None
    # DSR-LS incorporates dispersion of the max order statistic (tighter/different than DSR-L when M > 1)
    assert 0.0 <= res_10.dsr_ls_probability <= 1.0
    assert res_1.dsr_ls_probability == res_1.dsr_probability  # M=1 -> zero max dispersion
    assert res_10.dsr_ls_probability < res_1.dsr_ls_probability
    assert res_10.min_trl is not None and res_10.min_trl > 0
    assert estimate_min_track_record_length(-0.1, n_trials=5) is None

    # Identical correlated series -> N_eff ≈ 1.0; orthogonal series -> N_eff ≈ K
    base = rng.normal(0, 1, 200)
    corr_mat = np.vstack([base, base * 1.01 + 1e-6, base * 0.99])
    assert 1.0 <= compute_effective_num_trials(corr_mat) < 1.2

    orth_mat = rng.normal(0, 1, (4, 500))
    assert compute_effective_num_trials(orth_mat, method="participation_ratio") > 3.5
    assert compute_effective_num_trials(orth_mat, method="entropy") > 3.5


def test_triple_barrier_skips_dead_bars_and_applies_min_risk_floor():
    from engine.replay.options_triple_barrier import (
        evaluate_triple_barrier_outcomes,
        purged_walk_forward_score,
    )

    idx = pd.date_range("2026-12-01 09:15", periods=80, freq="5min")
    closes = np.linspace(25000.0, 25150.0, 80)
    df = pd.DataFrame(
        {
            "open": closes - 1.0,
            "high": closes + 2.0,
            "low": closes - 2.0,
            "close": closes,
            "volume": np.full(80, 1000.0),
        },
        index=idx,
    )
    # Inject a dead flat zero-volume bar at index 10
    df.iloc[10] = [25020.0, 25020.0, 25020.0, 25020.0, 0.0]

    res = evaluate_triple_barrier_outcomes(
        df,
        [10, 20, 40],
        direction="BULLISH",
        horizon_bars=8,
        segment="FUTURES",
        slippage_bps=1.5,
        quantity=65,
        exchange="BFO",
        skip_dead_bars=True,
        min_risk_pct=0.0020,
    )
    entry_ids = [o["entry_idx"] for o in res["outcomes"]]
    assert 10 not in entry_ids
    assert 20 in entry_ids
    for oc in res["outcomes"]:
        assert "gross_r" in oc and "cost_r" in oc and "net_r" in oc
        assert abs((oc["gross_r"] - oc["cost_r"]) - oc["net_r"]) < 1e-3

    # Ensure purged_walk_forward_score forwards cost_aware_be/exchange/skip_dead_bars cleanly
    pwf = purged_walk_forward_score(
        df,
        [10, 20, 45, 65],
        direction="BULLISH",
        n_folds=2,
        horizon_bars=5,
        embargo_bars=2,
        segment="OPTIONS",
        breakeven_trigger_r=1.0,
        cost_aware_be=True,
        exchange="BFO",
        skip_dead_bars=True,
        min_risk_pct=0.0020,
    )
    assert all(int(o["entry_idx"]) != 10 for o in pwf["outcomes"])


def test_smart_exit_vanna_charm_and_microstructure_contraction():
    from engine.smart_exit_policy import (
        evaluate_microstructure_stop_contraction,
        evaluate_vanna_charm_exit_adjustment,
    )

    vc = evaluate_vanna_charm_exit_adjustment(
        spot=25500.0,
        strike=25600.0,
        dte_days=2.0,
        iv_pct=15.0,
        option_type="CE",
        direction="BULLISH",
        iv_change_pct=-1.0,
    )
    assert vc["provenance"] == "MODEL_SCENARIO_ASSUMPTION"
    assert vc["vanna"] is not None and vc["charm_daily"] is not None

    vc_miss = evaluate_vanna_charm_exit_adjustment(
        spot=0.0, strike=25600.0, dte_days=2.0, iv_pct=15.0, option_type="CE", direction="BULLISH"
    )
    assert vc_miss["bias"] == "UNAVAILABLE"

    tox_flip = evaluate_microstructure_stop_contraction(
        direction="BULLISH", ofi_imbalance=-0.40, vpin_toxicity=0.75, in_profit=False
    )
    assert tox_flip["action"] == "FLATTEN_TOXIC_REVERSAL"
    assert tox_flip["tighten_factor"] == 0.25

    lock = evaluate_microstructure_stop_contraction(
        direction="BULLISH", ofi_imbalance=-0.40, vpin_toxicity=0.75, in_profit=True
    )
    assert lock["action"] == "LOCK_PROFIT_TIGHT"

    ok = evaluate_microstructure_stop_contraction(
        direction="BULLISH", ofi_imbalance=0.15, vpin_toxicity=0.35
    )
    assert ok["action"] == "HOLD"


def test_ablation_audit_filter_liquid_bars():
    from scripts.run_quant_ablation_audit import _filter_liquid_bars

    idx = pd.to_datetime(["2026-12-09 09:20", "2026-12-09 15:40", "2026-12-09 10:00"])
    df = pd.DataFrame(
        {
            "open": [100.0, 100.0, 100.0],
            "high": [105.0, 100.0, 100.0],
            "low": [99.0, 100.0, 100.0],
            "close": [102.0, 100.0, 100.0],
            "volume": [500.0, 0.0, 200.0],
        },
        index=idx,
    )
    clean = _filter_liquid_bars(df, require_volume=True)
    assert len(clean) == 1
    assert clean.index[0] == pd.Timestamp("2026-12-09 09:20")
