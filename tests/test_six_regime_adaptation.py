"""Tests for Phase P1 6-state directional regime engine, unified cutoffs, and symmetric adaptation."""

from __future__ import annotations

from datetime import date, datetime, time as dtime

import pytest

from analysis.regime_governor import (
    classify_market_regime,
    compute_directional_regime_posteriors,
    evaluate_regime_adaptation,
)
from config.constants import IST
from engine.alert_model import AutoAlert
from engine.market_regime_gate import IndexTideGateResult
from engine.pipeline.coherence_gate import coherence_gate
from engine.pipeline.gate_evaluator import evaluate_unified_candidate_gates
from engine.session_runway import evaluate_session_runway, resolve_effective_entry_cutoffs
from engine.signal_policy import evaluate_candidate_policy


SIX_STATES = {
    "BULL_TREND",
    "BULL_REVERSAL",
    "CHOP_MEAN_REV",
    "BEAR_TREND",
    "BEAR_REVERSAL",
    "VOL_SHOCK_EXPIRY",
}


def test_directional_posteriors_cover_all_six_regimes_and_fail_closed_without_vix() -> None:
    """All 6 directional regimes must be reachable, normalized to 1.0, and unavailable without VIX."""
    assert compute_directional_regime_posteriors(vix=None) == {}
    assert compute_directional_regime_posteriors(vix=0.0) == {}

    cases = [
        (
            "BULL_TREND",
            dict(
                vix=14.2,
                adx_14=31.0,
                chop_14=37.0,
                nifty_chg_pct=1.05,
                ema_slope_atr=0.25,
                obi_cvd_divergence=0.2,
                rsi_14=66.0,
            ),
        ),
        (
            "BULL_REVERSAL",
            dict(
                vix=16.0,
                adx_14=21.0,
                chop_14=47.0,
                nifty_chg_pct=-0.55,
                ema_slope_atr=-0.05,
                obi_cvd_divergence=0.55,
                rsi_14=28.0,
            ),
        ),
        (
            "CHOP_MEAN_REV",
            dict(
                vix=11.8,
                adx_14=13.5,
                chop_14=62.0,
                nifty_chg_pct=0.05,
                ema_slope_atr=0.0,
                obi_cvd_divergence=0.0,
                rsi_14=50.0,
                is_orb_trapped=True,
            ),
        ),
        (
            "BEAR_TREND",
            dict(
                vix=16.8,
                adx_14=31.0,
                chop_14=37.0,
                nifty_chg_pct=-1.05,
                ema_slope_atr=-0.25,
                obi_cvd_divergence=-0.2,
                rsi_14=34.0,
            ),
        ),
        (
            "BEAR_REVERSAL",
            dict(
                vix=16.0,
                adx_14=21.0,
                chop_14=47.0,
                nifty_chg_pct=0.55,
                ema_slope_atr=0.05,
                obi_cvd_divergence=-0.55,
                rsi_14=72.0,
            ),
        ),
        (
            "VOL_SHOCK_EXPIRY",
            dict(
                vix=23.5,
                adx_14=25.0,
                chop_14=46.0,
                realized_vol_pct=24.0,
                nifty_chg_pct=-0.9,
                is_expiry_afternoon=True,
            ),
        ),
    ]

    for expected_dom, kwargs in cases:
        post = compute_directional_regime_posteriors(**kwargs)
        assert set(post.keys()) == SIX_STATES
        assert abs(sum(post.values()) - 1.0) <= 1e-3
        assert max(post, key=post.get) == expected_dom  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "direction,atype,nifty_chg,rsi_val,obi_div,expected_dir_regime",
    [
        ("BULLISH", "BOTTOM_REVERSAL", -0.60, 28.0, 0.50, "BULL_REVERSAL"),
        ("BEARISH", "TOP_REVERSAL", 0.60, 72.0, -0.50, "BEAR_REVERSAL"),
    ],
)
def test_symmetric_bull_and_bear_reversals_adapt_instead_of_vetoing(
    monkeypatch,
    direction: str,
    atype: str,
    nifty_chg: float,
    rsi_val: float,
    obi_div: float,
    expected_dir_regime: str,
) -> None:
    """Bullish V-bottoms and Bearish V-tops must symmetrically receive ADAPT 0.75x + DEBIT_SPREAD."""
    reg = classify_market_regime(
        vix=16.0,
        adx_14=21.0,
        chop_14=47.0,
        nifty_chg_pct=nifty_chg,
        obi_cvd_divergence=obi_div,
        rsi_14=rsi_val,
        ref_dt=datetime(2026, 12, 8, 10, 30, tzinfo=IST),
    )
    assert reg.directional_regime == expected_dir_regime

    ok, reason, size_mult, veh = evaluate_regime_adaptation(
        alert_type=atype,
        regime=reg,
        rvol=1.3,
        has_structural_sweep=True,
        direction=direction,
    )
    assert ok is True, reason
    assert size_mult == 0.75
    assert veh == "DEBIT_SPREAD"

    # Also verify SignalPolicy + GateEvaluator adapt rather than blocking counter-tide structural reversals
    monkeypatch.setattr(
        "engine.market_regime_gate.evaluate_index_tide_gate",
        lambda **kw: IndexTideGateResult(
            is_vetoed=True,
            veto_reason="Lagging benchmark tide",
            benchmark_symbol="NIFTY",
            benchmark_ltp=24500.0,
            benchmark_vwap=24450.0,
            benchmark_change_pct=nifty_chg,
        ),
    )
    monkeypatch.setattr(
        "engine.learning_engine.pattern_learning_engine.is_symbol_locked_out",
        lambda *a, **k: (False, ""),
    )
    alert = AutoAlert(
        alert_id=f"aa-{atype.lower()}-nifty-20261208",
        alert_type=atype,
        stage="IGNITED",
        symbol="NIFTY",
        contract_symbol="NFO:NIFTY26DEC24500CE"
        if direction == "BULLISH"
        else "NFO:NIFTY26DEC24500PE",
        exchange="NFO",
        segment="FNO_INDEX",
        option_type="CE" if direction == "BULLISH" else "PE",
        direction=direction,
        headline=f"NIFTY Structural {atype}",
        summary="Symmetric structural reversal sweep",
        ltp=150.0,
        underlying_spot=24500.0,
        trigger_level=150.0,
        stop_loss=110.0,
        target_level=240.0,
        confidence=84,
        lot_size=65,
        metrics={
            "vix": 16.0,
            "adx_14": 21.0,
            "chop_14": 47.0,
            "nifty_change_pct": nifty_chg,
            "obi_50": obi_div,
            "rsi_14": rsi_val,
            "has_structural_sweep": True,
            "rvol": 1.3,
            "structural_location": ["PDL_SWEEP" if direction == "BULLISH" else "PDH_SWEEP"],
            "signals": [
                "INTRADAY_CAPITULATION_REVERSAL"
                if direction == "BULLISH"
                else "INTRADAY_CAPITULATION_TOP"
            ],
        },
        created_at="2026-12-08 10:30:00 IST",
    )
    pol_res = evaluate_candidate_policy(alert=alert)
    tide_verdicts = [v for v in pol_res.gate_verdicts if v.gate_name == "INDEX_TIDE_GATE"]
    assert tide_verdicts and tide_verdicts[0].status == "ADAPT"

    dec = evaluate_unified_candidate_gates(
        alert, budget_lots=4, enforce_tournament_quarantine=False
    )
    assert dec.accepted is True
    assert dec.regime_size_multiplier == 0.75
    assert dec.recommended_lots == 3
    assert dec.recommended_vehicle == "DEBIT_SPREAD"


def test_choppy_mean_reversion_admits_fades_and_swings_while_filtering_low_rvol_chasers() -> None:
    """Choppy regime must welcome neutral/fades/swings while filtering unconfirmed breakouts."""
    chop_reg = classify_market_regime(
        vix=11.9,
        nifty_spot=24500.0,
        orb_high=24530.0,
        orb_low=24470.0,
        adx_14=14.0,
        chop_14=61.0,
        ref_dt=datetime(2026, 12, 8, 12, 0, tzinfo=IST),
    )
    assert chop_reg.regime == "BALANCED_CHOP"
    assert chop_reg.directional_regime == "CHOP_MEAN_REV"

    ok_fade, _, mult_fade, veh_fade = evaluate_regime_adaptation(
        "INITIAL_BALANCE_FADE", chop_reg, rvol=1.0, direction="BEARISH"
    )
    assert ok_fade is True and mult_fade == 0.75 and veh_fade == "DEFINED_RISK_SPREAD"

    ok_neut, _, _, _ = evaluate_regime_adaptation(
        "DEFINED_RISK_NEUTRAL", chop_reg, rvol=0.9, direction="NEUTRAL"
    )
    assert ok_neut is True

    ok_swing, _, mult_swing, _ = evaluate_regime_adaptation(
        "SWING_INFLECTION", chop_reg, rvol=1.1, direction="BULLISH", time_horizon="SWING_SHORT"
    )
    assert ok_swing is True and mult_swing == 1.0

    ok_chase, reason_chase, _, _ = evaluate_regime_adaptation(
        "ORB_BREAKOUT", chop_reg, rvol=1.1, has_structural_sweep=False, has_flow_confirmation=False
    )
    assert ok_chase is False and "BALANCED_CHOP" in reason_chase


def test_unified_runway_and_coherence_cutoffs_align_with_cas_schedule(monkeypatch) -> None:
    """CoherenceGate and SessionRunway must derive matching effective-dated cutoffs from rule_schedule."""
    monkeypatch.setenv("FORCE_RUNWAY_CHECK", "1")
    pre_cas = date(2026, 12, 4)
    post_cas = date(2026, 12, 8)

    c_pre = resolve_effective_entry_cutoffs(pre_cas, is_derivative=True, is_0dte=False)
    c_post = resolve_effective_entry_cutoffs(post_cas, is_derivative=True, is_0dte=False)
    c_0dte = resolve_effective_entry_cutoffs(post_cas, is_derivative=True, is_0dte=True)

    assert c_pre["option_cutoff"] == dtime(14, 0)
    assert c_post["option_cutoff"] == dtime(14, 15)
    assert c_0dte["option_cutoff"] == dtime(13, 45)
    assert c_post["fno_index_runway"] == dtime(14, 55)
    assert c_post["fno_stock_runway"] == dtime(15, 0)

    opt_alert = AutoAlert(
        alert_id="aa-index-call-setup-nifty-20261208",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY26DEC24500CE",
        exchange="NFO",
        segment="FNO_INDEX",
        option_type="CE",
        direction="BULLISH",
        headline="NIFTY Call Setup",
        summary="Runway alignment check",
        ltp=150.0,
        underlying_spot=24500.0,
        trigger_level=150.0,
        stop_loss=110.0,
        target_level=240.0,
        confidence=84,
        metrics={"is_0dte": False},
    )

    ok_post_1410, _ = coherence_gate.validate_session_entry_window(
        opt_alert, ref_dt=datetime(2026, 12, 8, 14, 10, tzinfo=IST)
    )
    ok_pre_1410, _ = coherence_gate.validate_session_entry_window(
        opt_alert, ref_dt=datetime(2026, 12, 4, 14, 10, tzinfo=IST)
    )
    assert ok_post_1410 is True
    assert ok_pre_1410 is False

    rw_post = evaluate_session_runway(
        "NIFTY26DEC24500CE",
        "INDEX_CALL_SETUP",
        "BULLISH",
        segment="FNO_INDEX",
        rvol=1.6,
        now_dt=datetime(2026, 12, 8, 14, 48, tzinfo=IST),
    )
    assert rw_post.is_allowed is True
