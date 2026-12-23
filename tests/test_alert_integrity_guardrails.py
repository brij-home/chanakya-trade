"""
tests/test_alert_integrity_guardrails.py
────────────────────────────────────────
Regression tests locking in all integrity fixes discovered from the
2026-12-23 09:25 IST BANKNIFTY SMT_SWEEP alert forensic audit.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from analysis.vpoc_speedway import evaluate_liquidity_vacuum_speedway
from config.constants import IST
from engine.alert_model import AutoAlert
from engine.detectors.smt_sweep import detect_smt_sweep
from engine.fractal_entry_coordinator import coordinate_fractal_entry
from engine.index_payoff_router import select_optimal_index_payoff
from engine.pipeline.scrutiny_dossier import build_scrutiny_prompt
from engine.quality_gate import evaluate_institutional_quality_gate


def test_invalidation_spot_not_overwritten_by_045pct_fallback():
    """Explicit metrics['invalidation_spot'] must become structural_spot_sl (never 0.45% fallback)."""
    a = AutoAlert(
        alert_id="aa-smt-sweep-banknifty-ce-20261223",
        alert_type="SMT_SWEEP",
        symbol="BANKNIFTY",
        stage="IGNITED",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="SMT Bullish",
        summary="Spring at Day Low",
        ltp=635.7,
        trigger_level=638.9,
        target_level=864.5,
        stop_loss=521.3,
        underlying_spot=62721.1,
        strike=62600.0,
        option_type="CE",
        option_premium=635.7,
        confidence=84,
        metrics={"invalidation_spot": 62701.1, "day_low": 62721.1},
    )
    assert a.structural_spot_sl == 62701.1
    assert a.underlying_sl == 62701.1
    assert a.metrics["spot_invalidation_anchor"] == 62701.1


def test_spread_risk_reward_and_do_not_miss_hard_guards():
    """1:1.02 hedged spread with DEFINED_RISK_ONLY / veto / abstain flags must NEVER be DO NOT MISS."""
    a = AutoAlert(
        alert_id="aa-smt-sweep-banknifty-ce-20261223",
        alert_type="SMT_SWEEP",
        symbol="BANKNIFTY",
        stage="IGNITED",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="SMT Bullish",
        summary="Spring at Day Low",
        ltp=635.7,
        trigger_level=638.9,
        target_level=864.5,
        stop_loss=521.3,
        underlying_spot=62721.1,
        strike=62600.0,
        option_type="CE",
        option_premium=635.7,
        confidence=89,
        actionable_plan={
            "risk_reward": "1:2.0 to 1:6.5",
            "preferred_vehicle": "BULL_CALL_SPREAD",
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "hedged_spread": {
                "max_loss": 8928.0,
                "max_profit": 9072.0,
                "risk_reward_ratio": 1.02,
            },
        },
        metrics={
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "conviction_tier": "DEFINED_RISK_ONLY",
            "conformal_abstain": True,
            "trap_audit": {
                "is_trap": True,
                "severity": "CRITICAL_INVALIDATION",
                "recommended_action": "HARD_VETO",
            },
            "exhaustion_radar": {
                "is_exhausted": True,
                "severity": "CRITICAL_VETO",
                "recommended_action": "HARD_VETO",
            },
            "quality_gate_verdict": {
                "is_vetoed": False,
                "metrics": {"mtscm": {"tier": "INSUFFICIENT_TELEMETRY"}},
            },
            "circuit_breaker": {"sample_count": 13, "payoff_ratio": 0.70},
        },
    )
    assert a.risk_reward_ratio == 1.02
    assert a.is_do_not_miss is False

    # Even if conviction_tier were upgraded and R:R looked high, conformal_abstain blocks DO NOT MISS
    b = AutoAlert(
        alert_id="aa-smt-test-abstain-20261223",
        alert_type="GAMMA_BLAST",
        symbol="NIFTY",
        stage="IGNITED",
        exchange="NFO",
        direction="BULLISH",
        headline="Test",
        summary="Test",
        ltp=150.0,
        trigger_level=150.0,
        target_level=240.0,
        stop_loss=120.0,
        confidence=92,
        actionable_plan={"risk_reward": "1:3.0"},
        metrics={"conformal_abstain": True},
    )
    assert b.is_do_not_miss is False

    # Reverse-payoff detector (sample_count >= 10 and payoff_ratio < 1.0) blocks DO NOT MISS
    c = AutoAlert(
        alert_id="aa-smt-test-payoff-20261223",
        alert_type="SMT_SWEEP",
        symbol="NIFTY",
        stage="IGNITED",
        exchange="NFO",
        direction="BULLISH",
        headline="Test",
        summary="Test",
        ltp=150.0,
        trigger_level=150.0,
        target_level=240.0,
        stop_loss=120.0,
        confidence=92,
        actionable_plan={"risk_reward": "1:3.0"},
        metrics={"circuit_breaker": {"sample_count": 14, "payoff_ratio": 0.68}},
    )
    assert c.is_do_not_miss is False


def test_quality_gate_near_zero_rvol_not_confirmed_absorption():
    """RVOL 0.01x in early session must NOT be reported as confirmed quiet volume contraction."""
    a = AutoAlert(
        alert_id="aa-smt-rvol-test-20261223",
        alert_type="SMT_SWEEP",
        symbol="BANKNIFTY",
        stage="IGNITED",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="SMT Spring",
        summary="Test",
        ltp=635.7,
        trigger_level=638.9,
        target_level=864.5,
        stop_loss=521.3,
        underlying_spot=62721.1,
        strike=62600.0,
        option_type="CE",
        option_premium=635.7,
        confidence=84,
        metrics={"rvol": 0.01},
    )
    verdict = evaluate_institutional_quality_gate(
        a, ref_dt=datetime(2026, 12, 23, 9, 25, tzinfo=IST)
    )
    assert verdict.metrics.get("rvol_status") == "UNAVAILABLE_OR_EARLY_SESSION"
    assert not any("Quiet volume contraction" in n for n in verdict.coaching_notes)


def test_fractal_scale_out_never_emits_inverted_runner():
    """When HTF target lies below +4.0R, scale_out_plan must NOT emit an inverted Target_Runner."""
    df = pd.DataFrame(
        {
            "open": [62720.0, 62710.0, 62705.0, 62708.0, 62715.0],
            "high": [62730.0, 62725.0, 62720.0, 62722.0, 62735.0],
            "low": [62705.0, 62700.0, 62695.0, 62700.0, 62708.0],
            "close": [62712.0, 62708.0, 62715.0, 62718.0, 62730.0],
            "volume": [100, 110, 120, 130, 140],
        }
    )
    res = coordinate_fractal_entry(
        symbol="BANKNIFTY",
        direction="BULLISH",
        htf_zone=(62721.1, 62701.1),
        htf_target=62761.1,
        df_ltf=df,
        ltp=62721.1,
    )
    assert "Target_Runner" not in res.scale_out_plan
    assert "Target_HTF_Cap" in res.scale_out_plan


def test_vpoc_daily_proxy_disclosed_and_payoff_router_iv_honest():
    """DAILY_PROXY VPOC must disclose (H+L+C)/3 proxy; low-VIX spread mandate must not say Elevated IV."""
    res = evaluate_liquidity_vacuum_speedway(
        symbol="BANKNIFTY",
        ltp=62721.1,
        direction="BULLISH",
        candidate_vpocs=[
            {
                "price": 63446.18,
                "date": "2026-12-21",
                "distance_pct": 1.16,
                "side": "ABOVE",
                "poc_source": "DAILY_PROXY",
            }
        ],
    )
    assert res is not None
    assert "(H+L+C)/3" in res["summary_badge"]
    assert "Virgin POC" not in res["summary_badge"]

    payoff = select_optimal_index_payoff(
        symbol="BANKNIFTY",
        direction="BULLISH",
        alert_type="SMT_SWEEP",
        spot=62721.1,
        vix=13.44,
        vrp=-1.68,
        mandate_spread=True,
        build_spread_preview=False,
    )
    assert "Elevated IV" not in payoff.rationale
    assert "13.4" in payoff.rationale


def test_scrutiny_prompt_normalizes_inverted_cpr_and_injects_facts():
    """Inverted bc > tc must resolve as INSIDE_CPR (never ABOVE_CPR) and include immutable facts."""
    alert = SimpleNamespace(
        symbol="BANKNIFTY",
        contract_symbol="NSE:BANKNIFTY26DEC62600CE",
        option_type="CE",
        direction="BULLISH",
        alert_type="SMT_SWEEP",
        headline="SMT Spring",
        summary="Spring",
        ltp=635.7,
        stop_loss=521.3,
        target_level=864.5,
        underlying_spot=62721.1,
        time_horizon="INTRADAY",
        setup_style="REVERSAL",
        actionable_plan={
            "hedged_spread": {"risk_reward_ratio": 1.02},
            "preferred_vehicle": "BULL_CALL_SPREAD",
        },
        metrics={
            "spot": 62721.1,
            "vwap": 62533.23,
            "rvol": 0.01,
            "htf_bias": "BEARISH",
            "invalidation_spot": 62701.1,
            "conformal_abstain": True,
            "trap_audit": {
                "is_trap": True,
                "recommended_action": "HARD_VETO",
                "trap_type": "RESISTANCE_COLLISION",
            },
            "cpr": {"tc": 62558.57, "bc": 62740.43, "top": 62740.43, "bottom": 62558.57},
        },
    )
    auditor = SimpleNamespace(_regime_cache=(9e12, "CHOP (India VIX 13.4)"))
    prompt = build_scrutiny_prompt(auditor, alert)
    assert "INSIDE_CPR" in prompt
    assert "ABOVE_CPR" not in prompt
    assert "Spot ₹62,721.1 is +187.9 pts ABOVE VWAP ₹62,533.2" in prompt
    assert "UNAVAILABLE/EARLY_SESSION" in prompt
    assert "CONFORMAL_ABSTAIN=TRUE" in prompt
    assert "TRAP_AUDIT=HARD_VETO" in prompt
    assert "SPREAD_RR=1.02:1" in prompt


def test_smt_sweep_sets_reversal_style_and_no_blind_thrust_flag():
    """SMT_SWEEP must tag setup_style='REVERSAL' and must NOT hardcode is_institutional_thrust=True."""
    chain = [
        SimpleNamespace(
            strike=62600.0,
            option_type="CE",
            last_price=635.7,
            symbol="NSE:BANKNIFTY26DEC62600CE",
            oi=50000,
            volume=40000,
        )
    ]
    fake_smt = SimpleNamespace(
        is_trap=True,
        divergence_type="BULLISH_DIVERGENCE_BEAR_TRAP",
        rationale="NIFTY holding VWAP",
        sibling_symbol="NIFTY",
        sibling_spot=25431.8,
        sibling_vwap=25401.6,
    )
    df_5m = pd.DataFrame(
        {
            "open": [62720.0],
            "high": [62745.0],
            "low": [62705.0],
            "close": [62735.0],
        }
    )
    with (
        patch("engine.detectors.smt_sweep.evaluate_smt_divergence", return_value=fake_smt),
        patch("engine.daily_levels.evaluate_cpr_gate") as mock_cpr,
    ):
        mock_cpr.return_value = SimpleNamespace(
            is_vetoed=False,
            has_confluence=False,
            confluence_tag=None,
            cpr_data={},
            cpr_type="AVERAGE",
            is_narrow=False,
            is_wide=False,
        )
        alerts = detect_smt_sweep(
            underlying="BANKNIFTY",
            spot=62728.0,
            chain=chain,
            vwap=62533.0,
            day_high=62850.0,
            day_low=62721.1,
            ohlcv_5m=df_5m,
            ref_time=datetime(2026, 12, 23, 10, 15, tzinfo=IST),
            ignore_time_gate=True,
        )
    assert len(alerts) == 1
    assert alerts[0].setup_style == "REVERSAL"
    assert not alerts[0].metrics.get("is_institutional_thrust")


def test_smt_sweep_resolves_to_tournament_governance_family():
    """SMT_SWEEP must map to FAILED_SWEEP_REVERSAL in tournament aliases (zero UNRATED blind spot)."""
    from engine.detector_tournament import resolve_tournament_detector_family

    assert resolve_tournament_detector_family("SMT_SWEEP") == "FAILED_SWEEP_REVERSAL"


def test_quality_gate_blocks_apex_confluence_on_chop_abstain_or_probation():
    """SENSEX 12:14 IST regression: confidence=92 must NOT receive APEX_CONFLUENCE under chop/abstain/probation."""
    a = AutoAlert(
        alert_id="aa-index-micro-scalp-sensex-pe-82700-20261223",
        alert_type="INDEX_MICRO_SCALP",
        symbol="SENSEX",
        stage="IGNITED",
        exchange="BFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="SENSEX 82700 PE",
        summary="1m Micro Breakout",
        ltp=362.05,
        trigger_level=362.8,
        target_level=462.8,
        stop_loss=312.8,
        underlying_spot=82542.27,
        strike=82700.0,
        option_type="PE",
        option_premium=362.05,
        confidence=92,
        time_horizon="SCALP",
        metrics={
            "adx_14": 14.5,
            "chop_14": 57.55,
            "conformal_abstain": True,
            "tournament_governance": "PROBATION",
        },
    )
    verdict = evaluate_institutional_quality_gate(
        a, ref_dt=datetime(2026, 12, 23, 12, 14, tzinfo=IST)
    )
    assert verdict.conviction_tier != "APEX_CONFLUENCE"
    assert verdict.conviction_tier == "DEFINED_RISK_ONLY"
    assert any("APEX_CONFLUENCE blocked" in n for n in verdict.coaching_notes)
