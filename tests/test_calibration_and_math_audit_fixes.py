"""Regression tests for the 2026-12-31 deep calibration, scoring, and math audit fixes."""

from __future__ import annotations

import math
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


def test_aci_refuses_legacy_win_loss_rows_and_updates_on_conformal_bounds(tmp_path: Path) -> None:
    from engine.statistical_governance import (
        record_aci_interval_observation,
        sync_aci_from_recent_outcomes,
    )

    db_path = tmp_path / "alerts.db"
    aci_path = tmp_path / "aci_state.json"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE trade_episodes (
            episode_id TEXT PRIMARY KEY,
            alert_type TEXT,
            regime TEXT,
            realized_r REAL,
            outcome TEXT,
            closed_at TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO trade_episodes VALUES ('ep1', 'ORB', 'GLOBAL', 1.2, 'WIN', '2026-12-30T10:00:00+05:30')"
    )
    conn.commit()
    conn.close()

    applied = sync_aci_from_recent_outcomes(alerts_db_path=db_path, aci_state_path=aci_path)
    assert applied == 0

    ok = record_aci_interval_observation(
        y_obs=0.5,
        p_lower=0.2,
        p_upper=0.8,
        regime="GLOBAL",
        sleeve="S1_TEST",
        aci_state_path=aci_path,
    )
    assert ok is True


def test_sota_statistical_primitives() -> None:
    from engine.statistical_governance import (
        compute_hansen_spa_pvalue,
        compute_ks_drift_test,
        compute_overlapping_label_uniqueness,
        compute_population_stability_index,
        compute_venn_abers_bounds,
    )

    bounds = compute_venn_abers_bounds([0.1, 0.2, 0.7, 0.9], [0, 0, 1, 1], [0.5])
    assert len(bounds) == 1
    p0, p1 = bounds[0]
    assert 0.0 <= p0 <= p1 <= 1.0

    psi_same = compute_population_stability_index(np.linspace(0, 1, 100), np.linspace(0, 1, 100))
    assert psi_same["psi"] < 0.05

    ks_shift = compute_ks_drift_test(np.zeros(50), np.ones(50) * 5.0)
    assert ks_shift["drift_detected"] is True

    uniq = compute_overlapping_label_uniqueness([(0, 4), (2, 6), (10, 12)])
    assert uniq[2] == pytest.approx(1.0)
    assert uniq[0] < 1.0 and uniq[1] < 1.0

    rng = np.random.default_rng(7)
    spa_null = compute_hansen_spa_pvalue(rng.normal(0.0, 1.0, size=(3, 80)), n_bootstrap=100)
    assert spa_null["p_value"] is not None and 0.0 <= spa_null["p_value"] <= 1.0


def test_alpha_meta_model_blocks_negative_bss_and_preserves_zero_lot_floor() -> None:
    from alpha.meta_model import (
        LGBMPurgedMetaArtifact,
        is_meta_artifact_skill_qualified,
        score_sleeve_with_lgbm,
    )

    bad_artifact = LGBMPurgedMetaArtifact(
        status="CALIBRATED",
        sample_count=355,
        win_count=180,
        loss_count=175,
        avg_win_r=1.5,
        avg_loss_r=-1.0,
        oos_folds_evaluated=5,
        oos_brier_lgbm=0.2528,
        oos_brier_baseline=0.2490,
        beats_baseline=True,
        feature_names=("x",),
        trained_at="2026-12-30T15:30:00+05:30",
        provenance="TEST",
        oos_brier_constant=0.2487,
        brier_skill_score=-0.0165,
        brier_skill_score_causal=-0.019,
        expected_calibration_error=0.1007,
    )
    ok, reason = is_meta_artifact_skill_qualified(bad_artifact)
    assert ok is False
    assert reason

    res = score_sleeve_with_lgbm(
        {"x": 0.5},
        artifact=bad_artifact,
        budget_lots=2,
        sleeve="S1_TEST",
    )
    assert res.recommended_lots == 0
    assert res.cost_gate_passed is False
    assert res.abstain_recommended is True


def test_e_process_linear_payoff_unbiased_on_asymmetric_zero_ev(tmp_path: Path) -> None:
    from engine.e_process_monitor import EProcessMonitor

    mon = EProcessMonitor(persist_path=tmp_path / "eproc.json", auto_persist=False, r_scale=2.0)
    # 0-EV sequence: +2R wins with p=1/3, -1R losses with p=2/3 (tanh would unfairly penalize +2R)
    for i in range(60):
        r = 2.0 if i % 3 == 0 else -1.0
        st = mon.record_observation("ASYM_DET", r, record_id=f"r-{i}")
    # Under exact 0-EV linear payoff, wealth must stay strictly <= 1.0
    assert st.wealth <= 1.0 + 1e-6


def test_cusum_respects_min_warmup_and_surfaces_severe_drift_alert(tmp_path: Path) -> None:
    from engine.cusum_watchdog import CusumWatchdog, STREAM_EXECUTION_SLIPPAGE_DRAG

    wd = CusumWatchdog(persist_path=tmp_path / "cusum.json")
    for i in range(5):
        res = wd.update("TEST_DET", STREAM_EXECUTION_SLIPPAGE_DRAG, 80.0, record_id=f"c-{i}")
    assert res.state == "NORMAL"
    assert res.to_dict()["warmup_drift_alert"] is True
    for i in range(5, 15):
        res = wd.update("TEST_DET", STREAM_EXECUTION_SLIPPAGE_DRAG, 80.0, record_id=f"c-{i}")
    assert res.state == "ALARM_THROTTLED"


def test_cusum_preserves_normal_with_flag_on_first_warmup_spike(tmp_path: Path) -> None:
    from engine.cusum_watchdog import CusumWatchdog, STREAM_EXECUTION_SLIPPAGE_DRAG

    wd = CusumWatchdog(persist_path=tmp_path / "cusum.json")
    res = wd.update("TEST_DET", STREAM_EXECUTION_SLIPPAGE_DRAG, 80.0, record_id="c-0")
    assert res.state == "NORMAL"
    assert res.to_dict()["warmup_drift_alert"] is True


def test_cap_apex_confluence_applies_cb_once_and_no_llm_inflation() -> None:
    from engine.pipeline.record_stages import cap_apex_confluence_confidence

    alert = SimpleNamespace(
        confidence=80,
        details={"_raw_base_confidence": 80, "_cb_multiplier": 0.75},
        alert_type="MOMENTUM",
    )
    capped = cap_apex_confluence_confidence(alert, 80, cb_multiplier=0.75, apply_cb=True)
    # 80 * 0.75 = 60 (never 80 * 0.75 * 0.75 = 45)
    assert capped == 60
    # Re-calling with same candidate does not double-discount
    capped_again = cap_apex_confluence_confidence(alert, 80, cb_multiplier=0.75, apply_cb=True)
    assert capped_again == 60


def test_council_entropy_monotonicity_and_stance_scale() -> None:
    from engine.council.aggregator import _STANCE_SCORE
    from engine.council.debate import compute_disagreement_entropy
    from engine.council.seats import EvidenceBallot

    assert _STANCE_SCORE["BULLISH"] == 100.0
    assert _STANCE_SCORE["BEARISH"] == 0.0
    assert _STANCE_SCORE["NEUTRAL"] == 50.0

    b_unanimous = [
        EvidenceBallot(
            seat_id=f"s{i}",
            seat_name=f"Seat {i}",
            stance="BULLISH",
            confidence=80,
            rationale=["ok"],
        )
        for i in range(4)
    ]
    b_split = [
        EvidenceBallot(
            seat_id="s0", seat_name="S0", stance="BULLISH", confidence=80, rationale=["ok"]
        ),
        EvidenceBallot(
            seat_id="s1", seat_name="S1", stance="BULLISH", confidence=80, rationale=["ok"]
        ),
        EvidenceBallot(
            seat_id="s2", seat_name="S2", stance="BULLISH", confidence=80, rationale=["ok"]
        ),
        EvidenceBallot(
            seat_id="s3", seat_name="S3", stance="BEARISH", confidence=80, rationale=["no"]
        ),
        EvidenceBallot(
            seat_id="red_team_critic",
            seat_name="Red Team",
            stance="BEARISH",
            confidence=90,
            rationale=["meta"],
        ),
    ]
    assert compute_disagreement_entropy(b_unanimous) == pytest.approx(0.0)
    assert compute_disagreement_entropy(b_split) > compute_disagreement_entropy(b_unanimous)


def test_orthogonal_scoring_requires_two_pillars_and_confluence_masks_missing() -> None:
    from engine.confluence_engine import evaluate_confluence
    from engine.orthogonal_scoring import compute_orthogonal_score

    single = compute_orthogonal_score(direction="BULLISH", structure_location=0.9)
    assert single.composite_alignment is None
    assert single.final_confidence is None

    neutral = compute_orthogonal_score(
        direction="NEUTRAL",
        structure_location=0.0,
        participation_momentum=0.0,
        options_surface=0.0,
    )
    assert neutral.conviction_score is not None and neutral.conviction_score <= 80

    conf = evaluate_confluence(
        symbol="RELIANCE",
        direction="BULLISH",
        ltp=2500.0,
        resolve_options=False,
    )
    assert conf.total_score == 0.0 or conf.is_qualified is False


def test_signal_ensemble_exact_tie_has_zero_confidence() -> None:
    from engine.signal_ensemble import ensemble_signal

    df = pd.DataFrame(
        {
            "open": [100.0] * 60,
            "high": [100.0] * 60,
            "low": [100.0] * 60,
            "close": [100.0] * 60,
            "volume": [1000.0] * 60,
        },
        index=pd.date_range("2026-10-01", periods=60, freq="D"),
    )
    sig = ensemble_signal(df)
    if sig.bull_score == sig.bear_score:
        assert sig.confidence == 0.0


def test_position_sizer_stop_adjusted_kelly_and_midpoint_spread() -> None:
    from engine.position_sizer import calculate_position_size, generate_execution_ticket

    res = calculate_position_size(
        symbol="RELIANCE",
        entry_price=1000.0,
        stop_loss=980.0,
        capital=100000.0,
        max_risk_pct=1.0,
        max_capital_pct=100.0,
        sizing_model="half_kelly",
        win_rate=0.60,
        payoff_ratio=2.0,
        vix=15.0,
        is_research=True,
    )
    # Stop distance = 20, max_risk_pct = 1% => risk budget <= 1000 => shares <= 50 (never binary Kelly stake!)
    assert 0 < res.shares <= 50

    ticket = generate_execution_ticket(
        symbol="NIFTY",
        entry_price=100.0,
        stop_loss=80.0,
        target_price=140.0,
        capital=100000.0,
        bid=99.0,
        ask=101.0,
        is_fno=True,
    )
    # Midpoint = 100.0 => (101-99)/100 * 100 = 2.0%
    assert ticket["midpoint_price"] == pytest.approx(100.0)
    assert "2.0% B/A spread" in ticket["notes"]


def test_dynamic_risk_zero_distance_and_expiry_date_lot_forwarding() -> None:
    from engine.dynamic_risk import calculate_hierarchical_position_size, clamp_dynamic_risk

    bad = calculate_hierarchical_position_size(
        symbol="NIFTY",
        entry_price=24000.0,
        stop_loss=24000.0,
        capital=500000.0,
    )
    assert bad["status"] == "INVALID_ZERO_RISK"
    assert bad["lots"] == 0

    dec_scale = clamp_dynamic_risk("SENSEX", 80000.0, 79500.0, expiry_date=date(2026, 12, 24))
    jan_scale = clamp_dynamic_risk("SENSEX", 80000.0, 79500.0, expiry_date=date(2027, 1, 28))
    assert dec_scale.lot_size == 20
    assert jan_scale.lot_size == 25


def test_order_book_obi5_and_yang_zhang_gap_handling() -> None:
    from analysis.volatility_estimators import yang_zhang_rv
    from market.order_book_analytics import compute_order_book_metrics

    bids = [
        {"price": 100.0 - i * 0.05, "quantity": 1000 if i < 5 else 10, "orders": 1}
        for i in range(15)
    ]
    asks = [
        {"price": 100.05 + i * 0.05, "quantity": 100 if i < 5 else 1000, "orders": 1}
        for i in range(15)
    ]
    snap = compute_order_book_metrics("TEST", {"bids": bids, "asks": asks}, ltp=100.0)
    # Top-5: bid=5000, ask=500 => obi_5 = (5000-500)/5500 = +0.818 (NOT diluted by levels 6-15 asks!)
    assert snap.obi_5 == pytest.approx(0.818, abs=0.01)

    o = [100.0, 102.0, 101.0, 103.0, 104.0, 102.0, 105.0, 106.0]
    h = [x + 1.5 for x in o]
    l = [x - 1.5 for x in o]
    c = [x + 0.5 for x in o]
    yz = yang_zhang_rv(o, h, l, c)
    assert yz is not None and math.isfinite(yz) and yz > 0.0


def test_charges_tax_2022_icai_and_sec73_intraday_loss() -> None:
    from engine.charges_tax_and_display import calculate_capital_gains_tax, calculate_fo_turnover

    loss = calculate_capital_gains_tax(
        gross_pnl=-5000.0, holding_period_days=0, segment="EQUITY_INTRADAY"
    )
    assert loss.tax_type == "SPECULATIVE_INTRADAY"
    assert "4 assessment years" in loss.rules_applied

    to = calculate_fo_turnover(
        [{"pnl": -1000.0, "sell_value": 50000.0}, {"pnl": 2500.0, "sell_value": 40000.0}]
    )
    # Revised 2022 ICAI Guidance Note: sum(|pnl|) only = 3500 (sell premium excluded)
    assert to["icai_tax_turnover"] == pytest.approx(3500.0)


def test_options_bs_vanna_collapse_put_and_ablation_charm_window() -> None:
    from engine.replay.options_bs import bs_all_greeks

    g_put = bs_all_greeks(spot=24000.0, strike=23000.0, dte=7, iv=0.18, option_type="PE")
    if g_put.get("vanna", 0.0) < -0.005:
        assert g_put.get("vanna_collapse_risk") is True


def test_risk_metrics_var_confidence_parameter() -> None:
    from engine.risk_metrics import compute_var

    rng = np.random.default_rng(123)
    rets = rng.normal(0.0, 0.02, size=500)
    var95 = compute_var("TEST", position_value=100000.0, confidence=0.95, returns=rets)
    var99 = compute_var("TEST", position_value=100000.0, confidence=0.99, returns=rets)
    # cvar_95 honors the requested confidence tail cutoff
    assert var99.cvar_95 >= var95.cvar_95


def test_option_target_calibration_forwards_exchange_and_trade_date() -> None:
    from engine.option_target_calibration import evaluate_option_friction_viability

    res_2026 = evaluate_option_friction_viability(
        entry_price=100.0,
        target_1=130.0,
        stop_loss=85.0,
        quantity=20,
        bid=99.5,
        ask=100.5,
        exchange="BSE",
        broker="FYERS",
        broker_plan="PRIME",
        trade_date=date(2026, 12, 24),
    )
    res_2027 = evaluate_option_friction_viability(
        entry_price=100.0,
        target_1=130.0,
        stop_loss=85.0,
        quantity=25,
        bid=99.5,
        ask=100.5,
        exchange="BSE",
        broker="FYERS",
        broker_plan="PRIME",
        trade_date=date(2027, 1, 15),
    )
    assert "viable" in res_2026 and "viable" in res_2027
    assert res_2027["total_friction_target"] > res_2026["total_friction_target"]


def test_gex_scalar_and_skew_metadata_fields() -> None:
    from market.options_gex_skew import compute_chain_gex, compute_options_iv_skew

    chain = [
        {"strike": 24000, "option_type": "CE", "oi": 10000, "iv": 14.0, "expiry": "2027-01-28"},
        {"strike": 24000, "option_type": "PE", "oi": 12000, "iv": 15.0, "expiry": "2027-01-28"},
        {"strike": 24100, "option_type": "CE", "oi": 8000, "iv": 13.5, "expiry": "2027-01-28"},
        {"strike": 23900, "option_type": "PE", "oi": 15000, "iv": 16.5, "expiry": "2027-01-28"},
    ]
    gex = compute_chain_gex(chain, spot=24000.0, underlying="NIFTY", lot_size=65)
    assert "net_gex_cr" in gex
    assert gex["gex_assumption"] == "DEALER_LONG_CALL_SHORT_PUT_PROXY"

    skew = compute_options_iv_skew(chain, spot=24000.0, underlying="NIFTY")
    assert "wing_skew_definition" in skew


def test_sabr_alpha_unclipped_for_high_spot_sensex() -> None:
    from analysis.vol_surface import calibrate_sabr, sabr_implied_volatility

    fwd = 80000.0
    t_yr = 7.0 / 365.0
    strikes = [78000.0, 79000.0, 80000.0, 81000.0, 82000.0]
    true_alpha = 39.6  # ~0.14 * sqrt(80000), far above old 10.0 cap!
    ivs = [sabr_implied_volatility(fwd, k, t_yr, true_alpha, 0.5, -0.35, 0.8) for k in strikes]
    params = calibrate_sabr(fwd, strikes, ivs, t_yr, beta=0.5)
    assert params.alpha > 15.0
    assert params.rmse < 2.0


def test_episodic_vix_regime_normalizer_unifies_legacy_aliases() -> None:
    from engine.episodic_memory import normalize_vix_regime_label

    assert normalize_vix_regime_label("NORMAL_IV") == "NORMAL"
    assert normalize_vix_regime_label("NORMAL_VOLATILITY") == "NORMAL"
    assert normalize_vix_regime_label("NORMAL_MOMENTUM") == "NORMAL"
    assert normalize_vix_regime_label("ULTRA_LOW_IV") == "LOW_VOL_COMPRESSED"
    assert normalize_vix_regime_label("INFLATED_IV") == "ELEVATED"
    assert normalize_vix_regime_label("TAIL_RISK") == "EXTREME_TAIL"
    assert normalize_vix_regime_label(None) == "UNAVAILABLE"


def test_monte_carlo_fat_tail_and_stress_corr_blend() -> None:
    from engine.monte_carlo_risk import run_portfolio_monte_carlo

    holdings = {"HDFCBANK": 100000.0, "ICICIBANK": 100000.0, "RELIANCE": 100000.0}
    vols = {"HDFCBANK": 0.015, "ICICIBANK": 0.016, "RELIANCE": 0.018}
    mc_gauss = run_portfolio_monte_carlo(
        holdings,
        vols,
        time_horizon_days=21,
        num_paths=6000,
        seed=42,
        student_t_df=None,
        stress_corr_blend=0.0,
    )
    mc_stress = run_portfolio_monte_carlo(
        holdings,
        vols,
        time_horizon_days=21,
        num_paths=6000,
        seed=42,
        student_t_df=5.0,
        stress_corr_blend=0.6,
    )
    assert mc_stress.cvar_99_inr > mc_gauss.cvar_99_inr


def test_edge_playbook_ledger_reconciliation_and_dsr_prob_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from engine import edge_playbook

    cal_dir = tmp_path / "calibration"
    cal_dir.mkdir(parents=True, exist_ok=True)
    rep = {
        "provenance": "TEST",
        "generated_at": "2026-12-31T10:00:00+05:30",
        "hansen_spa": {"status": "OK", "p_value": 0.42, "t_spa": 0.8, "rejects_null_p05": False},
        "detectors": {
            "GOOD_DET": {
                "governance": "PROBATION",
                "net_expectancy_r": 0.25,
                "dsr_probability": 0.97,
                "trades": 80,
            },
            "BAD_DET": {
                "governance": "PROBATION",
                "net_expectancy_r": -0.10,
                "dsr_probability": 0.02,
                "trades": 120,
            },
        },
    }
    (cal_dir / "tournament_report.json").write_text(json.dumps(rep), encoding="utf-8")
    monkeypatch.setattr(edge_playbook, "app_data_path", lambda rel: tmp_path / rel)
    pb = edge_playbook.build_edge_playbook(force_refresh=True)
    rec = pb.get("ledger_reconciliation")
    assert isinstance(rec, dict)
    assert "reconciled_broker_fills" in rec
    assert "kelly_edge_authorized" in rec
    assert (pb.get("tournament_meta") or {}).get("hansen_spa", {}).get("p_value") == pytest.approx(
        0.42
    )
    core_names = [x["detector"] for x in pb["tiers"]["CORE_EDGE"]]
    quar_names = [x["detector"] for x in pb["tiers"]["SHADOW_QUARANTINE"]]
    assert "GOOD_DET" in core_names
    assert "BAD_DET" in quar_names


def test_health_summary_cusum_uses_canonical_singleton_and_playbook_clean_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import web.services.health_summary_service as hss
    from engine import edge_playbook

    summary = (
        hss.build_system_status_summary() if hasattr(hss, "build_system_status_summary") else None
    )
    if summary is not None:
        assert summary["cusum"]["state"] != "UNAVAILABLE"

    monkeypatch.setattr(
        edge_playbook,
        "_load_db_window_and_episode_audit",
        lambda: {
            "status": "AVAILABLE",
            "clean_outcomes_overall": {"trades": 42},
            "directional_episodes_overall": {"trades": 15},
        },
    )
    pb = edge_playbook.build_edge_playbook(force_refresh=True)
    assert pb["ledger_reconciliation"]["paper_shadow_pattern_outcomes"] == 42
    assert pb["ledger_reconciliation"]["paper_shadow_episode_trades"] == 15


def test_options_simulator_conservative_default_and_gex_spot_shifted_flip() -> None:
    from engine.replay.options_simulator import OptionsBacktester
    from market.vectorized_greeks import vectorized_compute_gex

    bt = OptionsBacktester("SENSEX", period="1y")
    assert bt.conservative_fills is True

    chain = [
        {"strike": 23800, "option_type": "PE", "oi": 50000, "iv": 16.0, "expiry": "2027-01-28"},
        {"strike": 24000, "option_type": "CE", "oi": 40000, "iv": 14.5, "expiry": "2027-01-28"},
        {"strike": 24000, "option_type": "PE", "oi": 45000, "iv": 15.0, "expiry": "2027-01-28"},
        {"strike": 24200, "option_type": "CE", "oi": 60000, "iv": 13.5, "expiry": "2027-01-28"},
    ]
    gex = vectorized_compute_gex(chain, spot=24000.0, lot_size=65, underlying="NIFTY")
    assert "gex_flip_method" in gex
    assert "spot_shifted_gex" in gex


def test_episodic_memory_defaults_verified_only_true(tmp_path: Path) -> None:
    import inspect
    from engine.episodic_memory import EpisodicTradeMemoryStore

    sig = inspect.signature(EpisodicTradeMemoryStore.query_analogous_episodes)
    assert sig.parameters["verified_only"].default is True


def test_decision_envelope_4_output_governance_defaults() -> None:
    from engine.contracts.decision_envelope import GovernanceVerdict, build_envelope_from_alert

    gv = GovernanceVerdict()
    assert gv.edge_status == "UNCALIBRATED"
    assert gv.setup_quality_rank is None
    assert gv.calibrated_prob_lower is None
    assert gv.calibrated_prob_upper is None
    assert gv.expected_net_r is None
    assert gv.eligibility_reasons == ()

    env = build_envelope_from_alert(
        {
            "alert_id": "aa-test-nifty-20261231",
            "symbol": "NIFTY",
            "alert_type": "LEVEL_ARMED_TRIGGER",
            "confidence": 88,
            "metrics": {
                "orthogonal_score": {"conviction_score": 72.5},
                "meta_label": {
                    "status": "UNQUALIFIED_NO_EDGE",
                    "conformal_p_lower": 0.40,
                    "conformal_p_upper": 0.75,
                    "expected_net_r": 0.12,
                },
            },
        }
    )
    assert env.governance.setup_quality_rank == 72.5
    assert env.governance.edge_status == "UNQUALIFIED_NO_EDGE"
    assert env.governance.calibrated_prob_lower is None
    assert env.governance.calibrated_prob_upper is None


def test_calibration_runner_uses_skill_gate_not_raw_beats_baseline() -> None:
    import inspect
    from engine.calibration_runner import CalibrationRunner

    src = inspect.getsource(CalibrationRunner._collect_options_replay_diagnostics)
    assert "is_meta_artifact_skill_qualified" in src
    assert "existing_art.beats_baseline" not in src


def test_meta_trainers_accept_uniqueness_weights() -> None:
    from alpha.meta_model_trainer import train_lgbm_purged_meta_model
    from engine.meta_labeler import train_purged_meta_model

    rng = np.random.default_rng(7)
    base_ts = pd.date_range("2026-01-01 09:30", periods=100, freq="1D")
    recs = []
    for i in range(100):
        rvol = float(rng.uniform(0.6, 2.5))
        vrp = float(rng.uniform(-3.0, 7.0))
        is_win = rng.random() < (0.8 if rvol > 1.5 else 0.25)
        recs.append(
            {
                "timestamp": base_ts[i].isoformat(),
                "features": {"tod_rvol": rvol, "vrp": vrp},
                "net_r": 1.4 if is_win else -1.0,
                "uniqueness_weight": 0.1 if i % 2 == 0 else 1.0,
            }
        )
    art = train_lgbm_purged_meta_model(recs, n_splits=3, purge_bars=2, embargo_bars=2)
    mm = train_purged_meta_model(recs, n_splits=3, purge_bars=2, embargo_bars=2)
    assert art.sample_count == 100
    assert mm.sample_count == 100
