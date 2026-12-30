"""Regression tests for Phase 4 tick-level exit-ladder replay & 1-lot FIXED_2R_NO_SCALE policy."""

from __future__ import annotations

from datetime import date

from engine.alert_economics import evaluate_option_vehicle_economics
from scripts.replay_exit_ladders import _sim_exit_variant


def test_fixed_2r_no_scale_beats_early_be_choke_on_retest_then_target():
    """Path: +1.25R -> pullback to +0.02R -> rally to +2.10R.
    A (T0.5 scale + BE @ +0.05R) gets choked out; C (FIXED_2R_NO_SCALE) captures full +2.10R.
    """
    entry = 100.0
    risk = 10.0
    # Ticks: 112.5 (+1.25R) -> 100.2 (+0.02R) -> 121.0 (+2.10R)
    ts = [1000, 2000, 3000]
    bids = [112.5, 100.2, 121.0]
    cutoff = 99999

    r_a, _tag_a, _ = _sim_exit_variant("A_BASELINE_T05_BE", entry, risk, ts, bids, bids, cutoff)
    r_c, tag_c, _ = _sim_exit_variant("C_FIXED_2R_NO_SCALE", entry, risk, ts, bids, bids, cutoff)
    assert round(r_a, 3) == round(0.35 * 1.25 + 0.65 * 0.02, 3)  # ~0.45R choked
    assert round(r_c, 3) == 2.10
    assert tag_c == "TARGET_2R"
    assert r_c > r_a + 1.5


def test_single_lot_economics_defaults_to_fixed_2r_no_scale():
    verdict = evaluate_option_vehicle_economics(
        "NIFTY",
        option_premium=150.0,
        option_sl_pts=25.0,
        horizon="INTRADAY",
        expiry_date=date(2026, 12, 29),
        trade_date=date(2026, 12, 24),
        vix=13.5,
        capital_inr=200_000.0,
        broker_tariff="STANDARD",
        estimated_slippage_pts_rt=2.0,
    )
    assert verdict.viable is True
    assert verdict.exit_policy == "FIXED_2R_NO_SCALE"
    assert verdict.exit_target_r == 2.0
