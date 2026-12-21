"""Wave 28 tests: Unified VIX SSOT, soft regime state, contextual CB shrinkage, DD/TCO allocator & router."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_signal_ensemble_uses_quant_policy_vix_ssot():
    import engine.signal_ensemble as se

    se._last_vix_regime = "NORMAL"
    w_calm = se.get_regime_weights(11.5)  # < VIX_COMPRESSED_MAX (12.5)
    assert w_calm["trend"] >= w_calm["mean_rev"]
    assert se._last_vix_regime == "CALM_TRENDING"

    w_norm = se.get_regime_weights(15.0)  # [12.5, 17.5]
    assert se._last_vix_regime == "NORMAL"
    assert abs(sum(w_norm.values()) - 1.0) < 1e-3

    w_elev = se.get_regime_weights(20.0)  # (17.5, 24.0]
    assert se._last_vix_regime == "ELEVATED_VOLATILITY"
    assert w_elev["volatility"] == 0.25

    w_ext = se.get_regime_weights(26.0)  # > VIX_ELEVATED_MAX (24.0)
    assert se._last_vix_regime == "EXTREME_TAIL_RISK"
    assert w_ext["volatility"] == 0.30


def test_unified_regime_soft_probs_and_gb_carry_routing():
    from engine.unified_regime_state import (
        canonical_regime_bucket,
        reset_all,
        update_unified_regime_state,
    )

    reset_all()
    assert canonical_regime_bucket("TREND_EXPANSION") == "TREND"
    assert canonical_regime_bucket("WIDE_CPR_CHOP") == "BALANCE"
    assert canonical_regime_bucket("MACRO_SHOCK") == "SHOCK"
    assert canonical_regime_bucket("UNAVAILABLE") == "UNKNOWN"

    s1 = update_unified_regime_state(
        "NIFTY",
        cpr_type="NARROW",
        adx_14=30.0,
        chop_index=32.0,
        net_gex_regime="NEGATIVE",
        live_vix=14.0,
    )
    assert s1.state == "TREND"
    assert "GAMMA_BLAST_30M_CARRY" in s1.allowed_sleeves
    assert abs(sum(s1.regime_probs.values()) - 1.0) < 0.01
    assert s1.regime_probs["TREND"] > s1.regime_probs["BALANCE"]

    s_unavail = update_unified_regime_state("BANKEX")
    assert s_unavail.state == "UNAVAILABLE"
    assert s_unavail.regime_probs == {}
    reset_all()


def test_contextual_cb_shrinkage_auto_recovery_and_bocpd_forgetting(tmp_path: Path):
    from engine.contextual_cb import (
        apply_bocpd_forgetting,
        evaluate_contextual_confidence,
        record_counterfactual_outcome,
        reset_all,
    )

    reset_all()
    ledger = tmp_path / "ctx_cb.json"

    # Sparse cell shrinks heavily toward global mean
    d0 = evaluate_contextual_confidence(
        alert_type="GAMMA_BLAST", regime="TREND", dte=2, global_mean_r=-0.20, path=ledger
    )
    assert d0.local_weight == 0.0
    assert d0.shrunk_mean_r == pytest.approx(-0.20, abs=1e-4)
    assert d0.status == "PROBATION"

    # Record 7 winning counterfactual outcomes in TREND while global mean stays negative
    for _ in range(7):
        record_counterfactual_outcome(
            alert_type="GAMMA_BLAST",
            regime="TREND",
            dte=2,
            realized_r=0.80,
            decay=0.95,
            path=ledger,
        )
    d_rec = evaluate_contextual_confidence(
        alert_type="GAMMA_BLAST", regime="TREND", dte=2, global_mean_r=-0.20, path=ledger
    )
    assert d_rec.local_mean_r is not None and d_rec.local_mean_r > 0.50
    assert d_rec.status in ("RECOVERING", "HEALTHY")
    assert d_rec.multiplier >= 0.90

    # BOCPD forgetting cuts effective sample count sharply without touching other regimes
    n_before = d_rec.local_effective_n
    updated = apply_bocpd_forgetting(regime="TREND", reset_decay=0.50, path=ledger)
    assert updated >= 1
    d_after = evaluate_contextual_confidence(
        alert_type="GAMMA_BLAST", regime="TREND", dte=2, global_mean_r=-0.20, path=ledger
    )
    assert d_after.local_effective_n == pytest.approx(n_before * 0.50, abs=0.1)
    reset_all()


def test_orthogonal_router_credit_edge_cost_and_skew_bias():
    from engine.orthogonal_scoring import compute_skew_aware_wing_bias, route_optimal_structure

    # Edge-to-cost gate below 4.0x forces NO_TRADE
    st_low, reason_low = route_optimal_structure(
        direction="BULLISH", spot=25500.0, edge_to_cost_ratio=2.5, min_edge_to_cost_ratio=4.0
    )
    assert st_low == "NO_TRADE"
    assert "EDGE_TO_COST" in reason_low

    # Rich VRP directional pullback routes to CREDIT_VERTICAL
    st_cr, _ = route_optimal_structure(
        direction="BULLISH", spot=25500.0, is_pullback=True, vrp=3.5, edge_to_cost_ratio=5.0
    )
    assert st_cr == "CREDIT_VERTICAL"

    # Steep put skew shifts short call slightly safer & harvests rich puts
    sk_rich = compute_skew_aware_wing_bias(4.5)
    assert sk_rich["skew_regime"] == "RICH_PUT_SKEW"
    assert sk_rich["call_delta_adj"] < 0 and sk_rich["put_delta_adj"] > 0
    assert compute_skew_aware_wing_bias(None)["skew_regime"] == "UNAVAILABLE"


def test_allocator_dd_throttle_and_online_tco_ratio():
    from alpha.portfolio_allocator import (
        build_live_portfolio_allocation_snapshot,
        compute_drawdown_heat_scalar,
        compute_effective_edge_to_cost_ratio,
    )

    assert compute_drawdown_heat_scalar(1.5) == 1.0
    assert compute_drawdown_heat_scalar(3.5) == 0.50
    assert compute_drawdown_heat_scalar(6.0) == 0.25
    assert compute_drawdown_heat_scalar(8.5) == 0.0

    # Realized slippage 2x baseline halves effective edge-to-cost ratio
    r_base = compute_effective_edge_to_cost_ratio(2000.0, 400.0, realized_slippage_bps=12.0)
    r_slip = compute_effective_edge_to_cost_ratio(2000.0, 400.0, realized_slippage_bps=24.0)
    assert r_base == 5.0
    assert r_slip == 2.5

    snap = build_live_portfolio_allocation_snapshot(total_capital_inr=500_000.0)
    ids = {s["sleeve_id"] for s in snap["sleeves"]}
    assert "S1_0DTE_BO_EMA" in ids
    assert "GAMMA_BLAST_30M_CARRY" in ids
