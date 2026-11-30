"""
tests/test_p7_iv_futures_and_mwpl.py — Phase P7 Regression & Honesty Tests
==========================================================================
Validates:
  1. Unified IV Surface VRP strategy classification + honest UNAVAILABLE IV Rank (<20 samples).
  2. Futures Basis Z-Score, 4-Quadrant OI+CVD regime, rollover %, and zero-spot safety.
  3. Proactive Pre-Ban MWPL risk tiers (>=75% Watch, >=85% Imminent half-size, >=95% Banned).
"""

from __future__ import annotations

from engine.futures_intel import compute_futures_basis_intel
from engine.iv_surface import build_iv_surface_snapshot, classify_vrp_strategy_envelope
from engine.pretrade import _gate_fno_ban_period
from market.fno_ban import evaluate_mwpl_risk_tier, record_fno_ban_update


def test_p7_iv_surface_vrp_and_unavailable_iv_rank():
    snap_rich = build_iv_surface_snapshot(
        "NIFTY",
        near_atm_iv=21.5,
        near_dte=5,
        next_atm_iv=18.2,
        next_dte=30,
        realized_vol_20d=14.0,
        historical_30d_ivs=[15.0, 16.0, 17.0],  # < 20 -> IV Rank must remain None!
    )
    env = classify_vrp_strategy_envelope(snap_rich)
    assert env["status"] == "AVAILABLE"
    assert env["vrp_regime"] == "HIGH_VRP_RICH"
    assert env["term_structure_state"] == "BACKWARDATION"
    assert env["prefer_spread"] is True
    assert env["iv_rank"] is None
    assert env["iv_rank_status"] == "UNAVAILABLE"


def test_p7_futures_basis_zscore_4q_oi_cvd_and_unavailable():
    unavail = compute_futures_basis_intel("NIFTY", spot=0.0, futures_ltp=25050.0)
    assert unavail.status == "UNAVAILABLE"
    assert unavail.basis_zscore is None

    # Speculative long basis stretch: price up, OI up, basis z >= 2.0, negative CVD -> bull trap flag
    hist = [25.0 + (i % 3) * 2.0 for i in range(20)]
    intel = compute_futures_basis_intel(
        "NIFTY",
        spot=25000.0,
        futures_ltp=25150.0,  # +60 bps vs ~27 bps hist
        dte_days=14,
        historical_basis_bps=hist,
        fut_oi_curr=1_200_000,
        fut_oi_prev=1_100_000,
        price_change_pct=0.55,
        cvd_delta=-8500.0,
        next_month_oi=1_600_000,
    )
    assert intel.status == "AVAILABLE"
    assert intel.basis_bps == 60.0
    assert intel.basis_zscore is not None and intel.basis_zscore >= 2.0
    assert intel.oi_regime_4q == "LONG_BUILDUP"
    assert intel.cvd_aligned is False
    assert intel.crowding_flag == "SPECULATIVE_LONG_BASIS_TRAP"
    assert intel.rollover_share_pct is not None and intel.rollover_share_pct >= 55.0


def test_p7_mwpl_preban_tiers_and_pretrade_gate():
    record_fno_ban_update(
        banned_symbols=["SAIL"],
        mwpl_map={"SAIL": 98.2, "HAL": 88.5, "TCS": 52.0},
        as_of_date="2026-11-30",
        source="TEST",
    )
    assert evaluate_mwpl_risk_tier("SAIL")["tier"] == "BANNED"
    hal = evaluate_mwpl_risk_tier("HAL")
    assert hal["tier"] == "IMMINENT_BAN_RISK"
    assert hal["lot_scale"] == 0.50
    assert hal["allow_fresh_entry"] is True

    g_hal = _gate_fno_ban_period("HAL", "OPT", side="BUY")
    assert g_hal.passed is True
    assert "IMMINENT_BAN_RISK" in (g_hal.reason or "")

    g_sail = _gate_fno_ban_period("SAIL", "OPT", side="BUY")
    assert g_sail.passed is False
