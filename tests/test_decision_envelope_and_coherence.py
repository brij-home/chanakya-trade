"""
tests/test_decision_envelope_and_coherence.py
─────────────────────────────────────────────
Unit tests for the canonical DecisionEnvelope contract + permanent static
anti-regression ratchets preventing split-brain fallbacks from re-entering the repo.
"""

from __future__ import annotations

import re
from pathlib import Path

from engine.contracts.decision_envelope import (
    DecisionEnvelope,
    GovernanceVerdict,
    MarketStateSnapshot,
    MetricValue,
    VehicleSpec,
    build_envelope_from_alert,
    validate_decision_envelope,
)

ROOT = Path(__file__).resolve().parent.parent


def test_build_envelope_detects_all_banknifty_20261223_contradictions():
    """Projecting the pre-fix 2026-12-23 BANKNIFTY alert flags every known contradiction."""
    legacy_payload = {
        "alert_id": "aa-smt-sweep-banknifty-ce-20261223",
        "symbol": "BANKNIFTY",
        "alert_type": "SMT_SWEEP",
        "stage": "IGNITED",
        "status": "ACTIVE",
        "direction": "BULLISH",
        "confidence": 89,
        "conviction_tier": "DEFINED_RISK_ONLY",
        "is_do_not_miss": True,
        "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
        "underlying_spot": 62721.1,
        "structural_spot_sl": 62438.86,
        "stop_loss": 521.3,
        "target_level": 864.5,
        "option_type": "CE",
        "strike": 62600.0,
        "actionable_plan": {
            "risk_reward": "1:2.0 to 1:6.5",
            "hedged_spread": {
                "strategy_name": "BULL_CALL_SPREAD",
                "flow_type": "NET_DEBIT",
                "max_loss": 8928.0,
                "max_profit": 9072.0,
                "risk_reward_ratio": 1.02,
                "legs": [{"symbol": "L1"}, {"symbol": "L2"}],
            },
            "scale_out_plan": {
                "Target_2 (+4.0R)": "₹63297.41 (Scale 30%)",
                "Target_Runner": "₹62761.10 (Trail remaining)",
            },
        },
        "metrics": {
            "invalidation_spot": 62701.1,
            "rvol": 0.01,
            "conformal_abstain": True,
            "coaching_notes": [
                "Controlled Retest Absorption (RVOL 0.01x): Quiet volume contraction into structural support confirmed."
            ],
            "trap_audit": {
                "is_trap": True,
                "recommended_action": "HARD_VETO",
                "trap_type": "RESISTANCE_COLLISION",
            },
            "exhaustion_radar": {
                "is_exhausted": True,
                "recommended_action": "HARD_VETO",
                "trap_type": "CHOKED_HEADROOM",
            },
            "quality_gate_verdict": {
                "is_vetoed": False,
                "metrics": {"mtscm": {"tier": "INSUFFICIENT_TELEMETRY"}},
            },
            "circuit_breaker": {"sample_count": 13, "payoff_ratio": 0.70},
            "vpoc_speedway": {
                "poc_source": "DAILY_PROXY",
                "summary_badge": "Untested Virgin POC at ₹63,446.2",
            },
            "cpr": {"tc": 62558.57, "bc": 62740.43, "top": 62740.43, "bottom": 62558.57},
        },
    }
    env = build_envelope_from_alert(legacy_payload)
    codes = {v.code for v in env.validate()}

    assert env.market.cpr_position == "INSIDE_CPR"
    assert env.market.rvol.status == "UNAVAILABLE"
    assert env.vehicle.reported_rr == 1.02
    assert env.governance.verdict == "BLOCKED"
    assert {
        "SPOT_SL_MISMATCH",
        "DNM_ON_DOWNGRADED_TIER",
        "DNM_WITH_CONFORMAL_ABSTAIN",
        "DNM_WITH_HARD_VETO",
        "DNM_WITH_BAD_MTSCM",
        "DNM_WITH_REVERSE_PAYOFF",
        "DNM_WITH_LOW_SPREAD_RR",
        "INVERTED_TARGET_RUNNER",
        "ZERO_RVOL_FAKE_ABSORPTION",
        "VPOC_PROXY_MISLABELED",
    }.issubset(codes)


def test_clean_envelope_passes_with_zero_violations():
    """A coherent, positive-EV trade envelope emits zero violations."""
    env = DecisionEnvelope(
        envelope_id="aa-clean-nifty-20261223",
        symbol="NIFTY",
        detector_type="ORB_BREAKOUT",
        stage="IGNITED",
        status="ACTIVE",
        market=MarketStateSnapshot(
            spot=25500.0,
            prev_close=25400.0,
            spot_change=100.0,
            spot_change_pct=0.39,
            vwap=25450.0,
            cpr_top=25420.0,
            cpr_bottom=25380.0,
            cpr_position="ABOVE_CPR",
            rvol=MetricValue(value=2.1, status="LIVE", source="front_month_future"),
            regime="TREND",
        ),
        vehicle=VehicleSpec(
            kind="DEBIT_SPREAD",
            direction="BULLISH",
            spot_invalidation=25420.0,
            raw_invalidation_spot=25420.0,
            vehicle_sl=45.0,
            target_1=120.0,
            target_2=180.0,
            target_runner=240.0,
            max_profit=9750.0,
            max_loss=3250.0,
            reported_rr=3.0,
            spread_rr=3.0,
            ev_r=0.85,
            execution_mode="SEQUENTIAL_MANUAL_LIMIT",
            has_spread_legs=True,
        ),
        governance=GovernanceVerdict(
            verdict="TRADE",
            confidence=91.0,
            conviction_tier="APEX_CONFLUENCE",
            is_do_not_miss=True,
            cb_sample_count=25,
            cb_payoff_ratio=1.8,
            data_provenance="REAL_LIVE_WS",
        ),
    )
    assert validate_decision_envelope(env) == ()


def test_ratchet_frontend_decision_matrix_has_no_positive_gamma_default():
    """Static ratchet: decisionMatrixUtils.js must NEVER restore the hardcoded Positive Gamma Bull Call Spread default."""
    js_path = (
        ROOT
        / "macos-app"
        / "src"
        / "renderer"
        / "src"
        / "components"
        / "Views"
        / "optionsDesk"
        / "decisionMatrixUtils.js"
    )
    txt = js_path.read_text(encoding="utf-8")
    assert "Positive Gamma regime with strong Put OI writing cushion" not in txt
    assert "NO TRADE / STAND DOWN" in txt
    assert "isTransitionZone" in txt


def test_ratchet_smt_sweep_no_blind_institutional_thrust_or_continuation():
    """Static ratchet: SMT_SWEEP must stay REVERSAL and must not blindly set is_institutional_thrust=True."""
    smt_path = ROOT / "engine" / "detectors" / "smt_sweep.py"
    txt = smt_path.read_text(encoding="utf-8")
    assert '"is_institutional_thrust": True' not in txt
    assert 'setup_style="REVERSAL"' in txt


def test_ratchet_no_atomic_combo_or_zero_theta_claims_in_bot_cards():
    """Static ratchet: Telegram card templates must never claim native Atomic combo or Zero Theta Bleed."""
    for rel in (
        "bot/cards/auto_alert_plan_options_b.py",
        "bot/cards/auto_alert_badges.py",
        "bot/cards/asymmetric_card.py",
    ):
        txt = (ROOT / rel).read_text(encoding="utf-8")
        assert "Atomic combo limit" not in txt, rel
        assert "Zero Theta Bleed" not in txt, rel
        assert "Zero Theta & Gamma Pin Defense" not in txt, rel


def test_ratchet_no_synthetic_vix_fallback_literals():
    """Static ratchet: core engines must never substitute bare `or 13.5` / `or 14.5` VIX defaults."""
    rx = re.compile(r"\bvix\b[^\n]{0,40}\bor\s+(13\.5|14\.5)\b", re.IGNORECASE)
    violations: list[str] = []
    for folder in ("engine", "analysis", "market", "web"):
        for py in (ROOT / folder).rglob("*.py"):
            if "__pycache__" in str(py):
                continue
            txt = py.read_text(encoding="utf-8", errors="ignore")
            for m in rx.finditer(txt):
                violations.append(f"{py.relative_to(ROOT)}: {m.group(0)}")
    assert not violations, f"Synthetic VIX defaults found: {violations}"


def test_ratchet_no_fake_iv_15_or_rvol_1_defaults_in_fixed_modules():
    """Static ratchet: fixed modules must not silently fabricate iv_atm=15.0 or rvol=1.0 / rr=2.0."""
    assert "(iv_arr[atm_idx] or 15.0)" not in (ROOT / "analysis" / "vol_surface.py").read_text(
        encoding="utf-8"
    )
    assert 'req.get("iv_atm", 15.0) or 15.0' not in (
        ROOT / "web" / "routers" / "market_options_router.py"
    ).read_text(encoding="utf-8")
    assert 'metrics.get("rvol", 1.0) or 1.0' not in (
        ROOT / "engine" / "pipeline" / "scrutiny_fallbacks.py"
    ).read_text(encoding="utf-8")
    pdg_txt = (ROOT / "engine" / "pipeline" / "engine_parts" / "pre_dispatch_gates.py").read_text(
        encoding="utf-8"
    )
    assert 'report.get("risk_reward_ratio") or 2.0' not in pdg_txt
    assert 'report.get("rvol") or 1.0' not in pdg_txt


def test_sabr_calibration_fails_closed_on_zero_ivs():
    """calibrate_sabr must return converged=False when no positive IV quotes exist."""
    from analysis.vol_surface import calibrate_sabr

    params = calibrate_sabr(
        strikes=[25000.0, 25200.0, 25400.0],
        market_ivs=[0.0, 0.0, 0.0],
        forward_price=25200.0,
        t_years=0.05,
    )
    assert params.converged is False
    assert params.alpha == 0.0


def test_statistical_negative_ev_quarantine_override():
    """High-sample statistically negative detectors (n>=200, exp<=-0.05R, DSR<=-2.5) must quarantine."""
    from engine.detector_tournament import get_tournament_governance_status

    rep = {
        "detectors": {
            "GAMMA_BLAST": {
                "governance": "PROBATION",
                "trades": 857,
                "win_rate_pct": 39.4,
                "net_expectancy_r": -0.1171,
                "deflated_sharpe_z": -4.68,
                "bandit_weight": 0.333,
                "bandit_stage": "PROBATION",
            },
            "VWAP_PULLBACK": {
                "governance": "NEUTRAL_HOLD",
                "trades": 167,
                "win_rate_pct": 50.9,
                "net_expectancy_r": 0.0428,
                "deflated_sharpe_z": -0.70,
                "bandit_weight": 1.0,
                "bandit_stage": "ACTIVE",
            },
        }
    }
    gb = get_tournament_governance_status("GAMMA_BLAST", report=rep)
    assert gb["governance"] == "SHADOW_QUARANTINE"
    assert gb["bandit_weight"] == 0.0

    vp = get_tournament_governance_status("VWAP_PULLBACK", report=rep)
    assert vp["governance"] == "NEUTRAL_HOLD"


def test_ratchet_no_remaining_rvol_1_defaults_in_cleaned_sites():
    """Static ratchet: cleaned gate/evaluator modules must not substitute rvol=1.0 when missing."""
    for rel in (
        "engine/pipeline/gate_evaluator.py",
        "engine/pipeline/hierarchical_engine.py",
        "engine/pipeline/record_stages.py",
        "engine/pipeline/engine_parts/early_warning_triggers.py",
        "engine/pipeline/engine_parts/admission_dedup_lockout.py",
        "engine/alert_evaluator.py",
        "engine/pipeline/gates/options_and_zones.py",
    ):
        txt = (ROOT / rel).read_text(encoding="utf-8")
        assert 'get("rvol", 1.0) or 1.0' not in txt, rel
        assert 'get("rvol") or 1.0' not in txt, rel
        assert 'get("tod_rvol") or 1.0' not in txt, rel


def test_paired_smt_walkforward_causal_execution():
    """Paired sibling-bar SMT walk-forward triggers strictly on divergence and deducts friction."""
    import pandas as pd

    from engine.smt_paired_benchmark import evaluate_paired_smt_walkforward

    idx = pd.date_range("2026-12-01 09:15", periods=60, freq="5min")
    p = pd.DataFrame(
        {
            "open": [25400.0] * 60,
            "high": [25420.0] * 60,
            "low": [25380.0] * 60,
            "close": [25405.0] * 60,
        },
        index=idx,
    )
    s = pd.DataFrame(
        {
            "open": [62700.0] * 60,
            "high": [62740.0] * 60,
            "low": [62660.0] * 60,
            "close": [62710.0] * 60,
        },
        index=idx,
    )
    # Bar 25: primary sweeps below 25380 with strong lower wick & reclaims; sibling holds above 62660
    p.iloc[25] = [25400.0, 25410.0, 25350.0, 25395.0]
    s.iloc[25] = [62710.0, 62750.0, 62690.0, 62730.0]
    # Bar 26+: rallies cleanly to hit +2R target
    for j in range(26, 35):
        p.iloc[j] = [
            25400.0 + (j - 26) * 20,
            25430.0 + (j - 26) * 20,
            25395.0 + (j - 26) * 20,
            25420.0 + (j - 26) * 20,
        ]

    res = evaluate_paired_smt_walkforward(p, s, lookback=20, delay_bars=1, max_hold_bars=12)
    assert res.status == "OK"
    assert res.provenance == "RESEARCH_ONLY_PAIRED_WALK_FORWARD"
    assert res.trades == 1
    assert res.wins == 1
    assert res.net_expectancy_r < res.gross_expectancy_r


def test_bot_cards_envelope_guard_blocks_dnm_on_p0_or_abstain():
    """Shared card envelope_guard must block DO NOT MISS on P0 violations, abstain, or hard veto."""
    from bot.cards.envelope_guard import build_card_envelope, resolve_card_dnm_allowed

    bad_payload = {
        "alert_id": "aa-dnm-bad-1",
        "symbol": "BANKNIFTY",
        "alert_type": "SMT_SWEEP",
        "stage": "IGNITED",
        "status": "ACTIVE",
        "direction": "BULLISH",
        "underlying_spot": 62700.0,
        "structural_spot_sl": 62400.0,
        "confidence": 90,
        "is_do_not_miss": True,
        "metrics": {
            "invalidation_spot": 62680.0,  # diverges > 1 pt -> P0 SPOT_SL_MISMATCH
            "conformal_abstain": True,
        },
    }
    env, violations = build_card_envelope(bad_payload)
    assert env is not None
    assert any(v.severity == "P0" for v in violations)
    assert (
        resolve_card_dnm_allowed(bad_payload, env=env, violations=violations, fallback_flag=True)
        is False
    )

    clean_payload = {
        "alert_id": "aa-dnm-clean-1",
        "symbol": "NIFTY",
        "alert_type": "VWAP_PULLBACK",
        "stage": "IGNITED",
        "status": "ACTIVE",
        "direction": "BULLISH",
        "underlying_spot": 25400.0,
        "structural_spot_sl": 25360.0,
        "confidence": 90,
        "conviction_tier": "APEX_CONFLUENCE",
        "is_do_not_miss": True,
        "metrics": {
            "invalidation_spot": 25360.0,
            "rvol": 1.8,
        },
    }
    env_ok, v_ok = build_card_envelope(clean_payload)
    assert env_ok is not None
    assert not any(v.severity == "P0" for v in v_ok)
    assert resolve_card_dnm_allowed(clean_payload, env=env_ok, violations=v_ok) is True


def test_asymmetric_card_blocks_local_dnm_bypass_on_abstain():
    """render_asymmetric_alert must NOT emit DO NOT MISS when conformal_abstain=True."""
    from bot.cards.asymmetric_card import render_asymmetric_alert

    payload = {
        "alert_id": "aa-asym-abstain",
        "symbol": "RELIANCE",
        "segment": "FNO",
        "alert_type": "ASYMMETRIC_OPPORTUNITY",
        "stage": "IGNITED",
        "status": "ACTIVE",
        "direction": "BULLISH",
        "ltp": 1300.0,
        "underlying_spot": 1300.0,
        "stop_loss": 1280.0,
        "target_1": 1360.0,
        "target_2": 1400.0,
        "risk_reward": "1:3.0",
        "confidence": 92,
        "conviction_score": 92,
        "is_do_not_miss": True,
        "metrics": {"conformal_abstain": True, "target_1": 1360.0, "stop_loss": 1280.0},
        "actionable_plan": {"action": "BUY", "stop_loss": 1280.0, "target_1": 1360.0},
    }
    rendered = render_asymmetric_alert(payload, in_market=True)
    assert "DO NOT MISS SETUP" not in rendered


def test_auto_alert_render_blocks_dnm_banner_on_spot_sl_mismatch():
    """render_auto_alert must suppress DO NOT MISS banner when DecisionEnvelope has P0 violation."""
    from bot.alert_templates import render_auto_alert
    from engine.alert_model import AutoAlert

    alert = AutoAlert(
        alert_id="aa-dnm-mismatch-render",
        symbol="BANKNIFTY",
        exchange="NFO",
        alert_type="SMT_SWEEP",
        stage="IGNITED",
        direction="BULLISH",
        option_type="CE",
        strike=62600.0,
        headline="BANKNIFTY 62600 CE",
        summary="Test",
        ltp=635.7,
        trigger_level=635.7,
        stop_loss=520.0,
        target_level=800.0,
        underlying_spot=62728.0,
        structural_spot_sl=62438.9,
        confidence=90,
        metrics={"invalidation_spot": 62701.1},
    )
    alert.do_not_miss_label = "APEX ASYMMETRY"
    rendered = render_auto_alert(alert, in_market=True)
    assert "DO NOT MISS SETUP" not in rendered

    dict_payload = {
        "alert_id": "aa-dnm-mismatch-dict",
        "symbol": "BANKNIFTY",
        "exchange": "NFO",
        "alert_type": "SMT_SWEEP",
        "stage": "IGNITED",
        "status": "ACTIVE",
        "direction": "BULLISH",
        "option_type": "CE",
        "strike": 62600.0,
        "headline": "BANKNIFTY 62600 CE",
        "summary": "Test",
        "ltp": 635.7,
        "trigger_level": 635.7,
        "stop_loss": 520.0,
        "target_level": 800.0,
        "underlying_spot": 62728.0,
        "structural_spot_sl": 62438.9,
        "confidence": 90,
        "is_do_not_miss": True,
        "metrics": {"invalidation_spot": 62701.1},
    }
    assert "DO NOT MISS SETUP" not in render_auto_alert(dict_payload, in_market=True)
