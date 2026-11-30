"""Regression tests for Phase P0 Signal Integrity, Anti-FOMO & Zero-Fabrication fixes."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pandas as pd

from config.constants import IST
from analysis.vsa import analyse_vsa
from engine.alert_model import AutoAlert
from engine.alert_scrutiny import AlertScrutinyAuditor
from engine.detection_context import build_detection_context
from engine.detectors.gamma_unpin_squeezer import detect_0dte_gamma_unpin
from engine.detectors.liquidity_inversion import detect_liquidity_inversion
from engine.fractal_entry_coordinator import coordinate_fractal_entry
from engine.mtscm import evaluate_mtscm
from engine.pipeline.coherence_gate import CoherenceGate
from engine.pipeline.hierarchical_engine import HierarchicalSignalPipeline


def test_hierarchical_chased_entry_cannot_be_overwritten_by_rr_grace():
    """CHASED_ENTRY veto must remain rejected even when structural_rr >= 1.8 and exec_rr >= 1.55."""
    pipeline = HierarchicalSignalPipeline()
    alert = AutoAlert(
        alert_id="TEST-CHASE-GUARD-01",
        symbol="NIFTY",
        exchange="NSE",
        segment="FNO_INDEX",
        alert_type="INTRADAY_BREAKOUT_SPARK",
        stage="IGNITED",
        direction="BULLISH",
        headline="Chased NIFTY breakout",
        summary="Price extended past no-chase boundary",
        ltp=25150.0,
        trigger_level=25000.0,
        stop_loss=24940.0,  # risk 60
        target_level=25120.0,  # reward 120 -> structural 2.0, indicative ~1.81 (> 1.55)
        no_chase_boundary=25040.0,  # chased!
        confidence=90,
        metrics={"rvol": 1.8, "vwap": 25010.0},
    )
    ctx = pipeline.evaluate_market_context_3cs(symbol="NIFTY", alert=alert)
    setup = pipeline.validate_signal_setup_5ws(alert=alert, context=ctx)
    exec_matrix = pipeline.build_execution_matrix_how(alert=alert, context=ctx, setup=setup)
    assert exec_matrix.is_chased is True
    assert exec_matrix.passed is False
    assert exec_matrix.status == "CHASED_ENTRY"


def test_mtscm_empty_metrics_gets_zero_free_points_not_57():
    """evaluate_mtscm with empty metrics must fail closed as INSUFFICIENT_TELEMETRY (score=0)."""
    res = evaluate_mtscm(symbol="NIFTY", ltp=25000.0, direction="BULLISH", metrics={})
    assert res.total_score == 0.0
    assert res.tier == "INSUFFICIENT_TELEMETRY"
    assert res.status == "UNAVAILABLE"
    assert res.lot_multiplier == 0.65


def test_vsa_zero_volume_spot_index_returns_unavailable_not_no_demand():
    """Spot index bars with zero volume must return VSA_UNAVAILABLE, never fake NO_DEMAND."""
    df_spot = pd.DataFrame(
        {
            "open": [25000.0 + i * 2.0 for i in range(25)],
            "high": [25010.0 + i * 2.0 for i in range(25)],
            "low": [24998.0 + i * 2.0 for i in range(25)],
            "close": [25005.0 + i * 2.0 for i in range(25)],
            "volume": [0.0] * 25,
        }
    )
    snap = analyse_vsa(df_spot, symbol="NIFTY")
    assert snap.vsa_signal == "VSA_UNAVAILABLE"
    assert snap.bias == "NEUTRAL"
    assert snap.conviction_modifier == 0
    assert snap.is_fake_breakout_risk is False


def test_alert_scrutiny_trap_invalidator_invokes_with_correct_field_and_spot_units():
    """Trap invalidator must catch CRITICAL RESISTANCE_COLLISION on spot levels without AttributeError."""
    auditor = AlertScrutinyAuditor()
    alert = AutoAlert(
        alert_id="TRAP-SCRUTINY-01",
        symbol="RELIANCE",
        exchange="NSE",
        segment="EQUITY",
        alert_type="PULLBACK_RETEST",
        stage="IGNITED",
        direction="BULLISH",
        headline="Reliance Pullback",
        summary="Retest near VWAP",
        ltp=3000.0,
        trigger_level=3000.0,
        stop_loss=2940.0,  # 60 pts risk
        target_level=3180.0,  # 180 pts reward
        confidence=88,
        metrics={"rvol": 1.1, "vwap": 2995.0, "is_pullback": True},
    )

    class _FakeDL:
        pdh = 3015.0  # only 15 pts headroom -> 0.25R < 0.50R CRITICAL RESISTANCE_COLLISION
        pdl = 2900.0
        cpr = {"tc": 3010.0, "bc": 2980.0, "pivot": 2995.0}
        camarilla = {}

    with patch("engine.daily_levels.daily_levels_store.get_levels", return_value=_FakeDL()):
        passed, reason, flags = auditor.verify_tier1_sanity(alert)
    assert passed is False
    assert "Adversarial Trap Invalidator Veto" in reason
    assert flags.get("trap_invalidation_clean") is False


def test_gamma_unpin_fails_closed_when_option_premium_zero():
    """Zero-LTP option chain candidate must never fabricate 25.0 premium."""
    chain = [
        {
            "strike": 25100.0,
            "option_type": "CE",
            "oi": 200000,
            "ltp": 0.0,
            "iv": 0.12,
            "gamma": 0.003,
        },
        {
            "strike": 25200.0,
            "option_type": "CE",
            "oi": 80000,
            "ltp": 0.0,
            "iv": 0.11,
            "gamma": 0.002,
        },
        {
            "strike": 25000.0,
            "option_type": "PE",
            "oi": 180000,
            "ltp": 0.0,
            "iv": 0.12,
            "gamma": 0.003,
        },
        {
            "strike": 24900.0,
            "option_type": "PE",
            "oi": 80000,
            "ltp": 0.0,
            "iv": 0.13,
            "gamma": 0.001,
        },
    ]
    ctx = build_detection_context(
        symbol="NSE:NIFTY",
        ltp=25160.0,
        vwap=25120.0,
        option_chain=chain,
        extra_metrics={"depth_50": {"obi_50": 0.4, "micro_price_skew_bps": 0.8}},
    )
    assert detect_0dte_gamma_unpin(ctx) == []


def test_fractal_coordinator_no_volume_fails_unconfirmed_without_fake_1000():
    """Fractal coordinator without volume and without sweep/CHoCH stays UNCONFIRMED_STALK."""
    df_flat = pd.DataFrame(
        {
            "open": [100.0] * 6,
            "high": [102.0] * 6,
            "low": [99.0] * 6,
            "close": [100.5] * 6,
        }
    )
    bp = coordinate_fractal_entry(
        symbol="RELIANCE",
        direction="BULLISH",
        htf_zone=(103.0, 98.0),
        htf_target=115.0,
        df_ltf=df_flat,
        ltp=100.5,
    )
    assert bp.is_confirmed is False
    assert bp.entry_type == "UNCONFIRMED_STALK"


def test_liquidity_inversion_requires_real_rvol():
    """Liquidity inversion must not invent rvol=1.20 when bars lack volume and rvol=None."""
    df_novol = pd.DataFrame(
        {
            "open": [535.0, 538.0, 539.0],
            "high": [539.0, 542.0, 541.5],
            "low": [534.5, 537.0, 538.5],
            "close": [538.0, 539.5, 541.0],
        }
    )
    assert (
        detect_liquidity_inversion(
            symbol="KALYANKJIL",
            df=df_novol,
            ltp=541.0,
            vwap=537.0,
            change_pct=2.5,
            rvol=None,
            failed_sweep_type="BEARISH_UPTHRUST",
        )
        is None
    )


def test_coherence_gate_post_dec7_cas_cutoff():
    """Post-Dec 7, 2026 non-0DTE options inherit 14:15 runway cutoff (closing at 15:45 IST)."""
    gate = CoherenceGate()
    alert = AutoAlert(
        alert_id="CAS-COH-01",
        symbol="NIFTY",
        exchange="NSE",
        segment="FNO_INDEX",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        direction="BULLISH",
        headline="NIFTY Call Setup",
        summary="NIFTY Call Setup runway validation",
        ltp=100.0,
        trigger_level=100.0,
        stop_loss=80.0,
        target_level=140.0,
        metrics={"is_0dte": False},
        actionable_plan={"action": "BUY_CALL", "option_type": "CE"},
    )
    ok_1405, _ = gate.validate_session_entry_window(
        alert, ref_dt=datetime(2026, 12, 10, 14, 5, tzinfo=IST)
    )
    bad_1420, reason_1420 = gate.validate_session_entry_window(
        alert, ref_dt=datetime(2026, 12, 10, 14, 20, tzinfo=IST)
    )
    assert ok_1405 is True
    assert bad_1420 is False
    assert "14:15 IST" in reason_1420
