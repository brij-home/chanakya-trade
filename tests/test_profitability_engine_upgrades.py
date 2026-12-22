"""
tests/test_profitability_engine_upgrades.py
───────────────────────────────────────────
Regression & contract tests for the structural profitability upgrades:
  1. Edge Playbook computes real tiers, reverse-payoff flags, midday window, and TCO audit.
  2. gate_evaluator blocks proven negative-EV SHADOW_QUARANTINE naked longs even at conf=95.
  3. signal_policy enforces MIDDAY_CHOP_SHIELD (11:30–13:15 IST) while exempting reversals.
  4. alert_evaluator tracks real-time peak_mfe_r / peak_mae_r on active checks before stop-out.
  5. alert_postmortem_runner skips neutral-spread breakeven-distance episodic spot-R distortion.
  6. PaperShadowExecutor rejects single-leg directional option longs under ₹25 (penny tax guard).
  7. detection_context institutional_reversal adapter falls back to 25x 5m bars intraday.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from engine.alert_model import AutoAlert


def test_edge_playbook_builds_complete_structure():
    from engine.edge_playbook import build_edge_playbook

    pb = build_edge_playbook()
    assert pb["provenance"] == "EMPIRICAL_WORKSPACE_AUDIT"
    assert set(pb["tiers"].keys()) == {"CORE_EDGE", "PROBATION", "SHADOW_QUARANTINE"}
    assert "operating_rules" in pb and len(pb["operating_rules"]) >= 4
    assert "live_readiness_blockers" in pb and len(pb["live_readiness_blockers"]) >= 1
    assert (
        "midday_shield_window" in pb["window_and_episode_audit"]
        or pb["window_and_episode_audit"]["status"] != "AVAILABLE"
    )


def test_gate_evaluator_blocks_proven_negative_ev_naked_long_despite_high_conf():
    from engine.pipeline.gate_evaluator import evaluate_unified_candidate_gates

    alert = AutoAlert(
        alert_id="aa-orb-breakout-nifty-ce-25500-20261222",
        alert_type="ORB_BREAKOUT",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY ORB Breakout",
        summary="Test",
        ltp=120.0,
        trigger_level=120.0,
        initial_entry_premium=120.0,
        stop_loss=95.0,
        target_level=170.0,
        option_type="CE",
        contract_symbol="NIFTY26DEC25500CE",
        expiry_date="2026-12-29",
        underlying_spot=25500.0,
        confidence=95,
        is_live=True,
        environment="LIVE",
        metrics={"rvol": 3.0, "tod_rvol": 3.0, "three_pillar_aligned": True, "cvd_confirmed": True},
    )
    fake_pol = SimpleNamespace(
        decision="ACCEPT",
        blocking_gate=None,
        verdicts=[],
        recommended_action="BUY",
        vehicle="NAKED_OPTION",
        to_dict=lambda: {},
    )
    fake_gov = {
        "governance": "SHADOW_QUARANTINE",
        "base_governance": "SHADOW_QUARANTINE",
        "trades": 650,
        "net_expectancy_r": -0.162,
        "mapped_family": "ORB_BREAKOUT",
        "bandit_weight": 0.0,
        "bandit_stage": "SHADOW_QUARANTINE",
    }
    with (
        patch("engine.detector_tournament.get_tournament_governance_status", return_value=fake_gov),
        patch(
            "engine.pipeline.gate_evaluator.score_meta_label_and_kelly",
            return_value=SimpleNamespace(
                status="UNCALIBRATED",
                is_research_only=False,
                cost_gate_passed=True,
                suggested_lots=1,
                reason="ok",
                to_dict=lambda: {},
            ),
        ),
    ):
        res = evaluate_unified_candidate_gates(
            alert,
            budget_lots=2,
            enforce_tournament_quarantine=True,
            policy_result=fake_pol,
        )
    assert res.accepted is False
    assert res.shadow_quarantined is True
    assert res.recommended_lots == 0
    assert "SHADOW_QUARANTINE" in res.reason


def test_signal_policy_midday_chop_shield_gates_momentum_and_exempts_reversals():
    from engine.signal_policy import evaluate_candidate_policy

    base_kw = dict(
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        stage="IGNITED",
        headline="Test",
        summary="Test",
        ltp=100.0,
        trigger_level=100.0,
        initial_entry_premium=100.0,
        stop_loss=80.0,
        target_level=150.0,
        option_type="PE",
        contract_symbol="NIFTY26DEC25300PE",
        expiry_date="2026-12-29",
        underlying_spot=25300.0,
        segment="FNO_INDEX",
        time_horizon="INTRADAY",
        created_at="2026-12-22 12:42:00 IST",
        triggered_at="2026-12-22 12:42:00 IST",
        confidence=72,
    )
    fake_tide = SimpleNamespace(
        is_vetoed=False,
        benchmark_symbol="NIFTY",
        is_decoupled=False,
        veto_reason="",
        benchmark_ltp=25300.0,
        benchmark_vwap=25400.0,
        benchmark_change_pct=-0.8,
    )

    mom_alert = AutoAlert(
        alert_id="aa-midday-mom-test-20261222",
        alert_type="GAMMA_BLAST",
        metrics={"tod_rvol": 0.9, "spot": 25300.0, "has_flow": True},
        **base_kw,
    )
    rev_alert = AutoAlert(
        alert_id="aa-midday-rev-test-20261222",
        alert_type="INSTITUTIONAL_BOTTOM_REVERSAL",
        metrics={"tod_rvol": 0.9, "spot": 25300.0, "has_flow": True},
        **{
            **base_kw,
            "direction": "BULLISH",
            "option_type": "CE",
            "contract_symbol": "NIFTY26DEC25300CE",
        },
    )

    with patch("engine.market_regime_gate.evaluate_index_tide_gate", return_value=fake_tide):
        mom_res = evaluate_candidate_policy(mom_alert)
        rev_res = evaluate_candidate_policy(rev_alert)

    assert mom_res.blocking_gate is not None
    assert mom_res.blocking_gate.gate_name == "MIDDAY_CHOP_SHIELD"
    assert mom_res.decision == "REJECT"
    assert not (rev_res.blocking_gate and rev_res.blocking_gate.gate_name == "MIDDAY_CHOP_SHIELD")


def test_alert_evaluator_tracks_mfe_mae_before_stopout():
    from engine.alert_evaluator import evaluate_alert_invalidation

    alert = AutoAlert(
        alert_id="aa-mfe-track-20261222",
        alert_type="INDEX_PUT_SETUP",
        stage="TRIGGERED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="Test",
        summary="Test",
        ltp=100.0,
        trigger_level=100.0,
        initial_entry_premium=100.0,
        stop_loss=80.0,
        initial_stop_loss=80.0,
        target_level=150.0,
        option_type="PE",
        contract_symbol="NIFTY26DEC25300PE",
        expiry_date="2026-12-29",
        underlying_spot=25300.0,
    )
    # First moves favorably to 116 (+0.8R) -> no invalidation, records peak_mfe_r
    assert evaluate_alert_invalidation(alert, current_ltp=116.0) is None
    assert alert.peak_mfe_r == pytest.approx(0.8, abs=0.01)

    # Then reverses straight to 75 (-1.25R) -> records peak_mae_r AND invalidates (bypass live spot lookup)
    with patch(
        "engine.synthetic_sl.evaluate_synthetic_spot_sl",
        return_value=SimpleNamespace(
            is_freak_wick_shielded=False, is_invalidated=False, rejection_reason=None
        ),
    ):
        reason = evaluate_alert_invalidation(alert, current_ltp=75.0)
    assert reason is not None
    assert alert.peak_mfe_r == pytest.approx(0.8, abs=0.01)
    assert alert.peak_mae_r == pytest.approx(1.25, abs=0.01)
    # Verify round-trip persistence via to_dict / from_dict
    reloaded = AutoAlert.from_dict(alert.to_dict())
    assert reloaded.peak_mfe_r == pytest.approx(0.8, abs=0.01)
    assert reloaded.peak_mae_r == pytest.approx(1.25, abs=0.01)


def test_postmortem_runner_skips_neutral_spread_spot_r_distortion():
    from engine.alert_postmortem_runner import run_eod_alert_postmortems

    condor = AutoAlert(
        alert_id="aa-defined-risk-neutral-drreddy-condor-20261222",
        alert_type="DEFINED_RISK_NEUTRAL",
        stage="INVALIDATED",
        symbol="DRREDDY",
        exchange="NSE",
        direction="NEUTRAL",
        headline="DRREDDY Iron Condor",
        summary="Test",
        ltp=1407.0,
        trigger_level=1380.6,
        stop_loss=1383.36,
        initial_stop_loss=1383.36,
        target_level=1350.0,
        is_invalidated=True,
        created_at="2026-12-22 10:00:00 IST",
        actionable_plan={},
    )
    recorded_eps = []
    with (
        patch("engine.learning_engine.pattern_learning_engine.record_trade_outcome"),
        patch("engine.learning_engine.pattern_learning_engine.conduct_invalidation_post_mortem"),
        patch(
            "engine.episodic_memory.get_episodic_memory_store",
            return_value=SimpleNamespace(record_episode=lambda ep: recorded_eps.append(ep)),
        ),
    ):
        run_eod_alert_postmortems(
            auto_engine=SimpleNamespace(get_alerts=lambda: [condor]),
            force=True,
            broadcast=False,
            session_date="2026-12-22",
        )
    assert len(recorded_eps) == 0, (
        "Neutral spread without max_loss must not log fake -9.5R spot episode"
    )


def test_paper_shadow_executor_skips_penny_directional_option(tmp_path, monkeypatch):
    from engine.paper_shadow_executor import PaperShadowExecutor

    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    monkeypatch.setenv("TRADING_MODE", "PAPER")

    exec_sim = PaperShadowExecutor(state_path=tmp_path / "shadow.json")
    alert = AutoAlert(
        alert_id="aa-penny-opt-20261222",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY Penny CE",
        summary="Test",
        ltp=7.10,
        trigger_level=7.10,
        option_premium=7.10,
        stop_loss=5.0,
        target_level=12.0,
        option_type="CE",
        contract_symbol="NIFTY26D2225600CE",
        expiry_date="2026-12-22",
        underlying_spot=25400.0,
        metrics={"golden_goose_sleeve": "S1_0DTE_BO_EMA"},
        actionable_plan={"golden_goose_sleeve": "S1_0DTE_BO_EMA"},
    )
    with (
        patch.object(exec_sim, "_is_eligible_alert", return_value=True),
        patch.object(
            exec_sim,
            "_resolve_trade_specs",
            return_value=("NSE:NIFTY26D2225600CE", "NFO", "OPTIONS", 65, False),
        ),
        patch.object(exec_sim, "_simulate_l2_fill", return_value=(7.05, 7.10)),
        patch("engine.order_lifecycle.record_execution_tco") as mock_tco,
    ):
        out = exec_sim.maybe_execute_entry(alert)
    assert out is None
    mock_tco.assert_not_called()


def test_institutional_reversal_adapter_uses_5m_fallback():
    from engine.detection_context import (
        DetectionContext,
        detector_registry,
        register_default_detectors,
    )

    df5 = pd.DataFrame(
        {
            "open": [100.0] * 30,
            "high": [101.0] * 30,
            "low": [99.0] * 30,
            "close": [100.5] * 30,
            "volume": [1000] * 30,
        }
    )
    ctx = DetectionContext(
        symbol="NIFTY",
        canonical_symbol="NIFTY",
        exchange="NSE",
        segment="FNO_INDEX",
        ltp=25350.0,
        candles_5m=df5,
        candles_15m=None,
        candles_daily=None,
    )
    with patch(
        "engine.detectors.institutional_reversal.detect_institutional_reversals",
        return_value=[],
    ) as mock_det:
        register_default_detectors()
        adapter = detector_registry.get("institutional_reversal")
        assert adapter is not None
        adapter.detect(ctx)
    mock_det.assert_called_once()
    assert mock_det.call_args.kwargs["timeframe"] == "5m"


def test_edge_playbook_badge_cache_and_mcp_parity():
    from engine.edge_playbook import (
        build_edge_playbook,
        get_detector_playbook_badge,
        invalidate_edge_playbook_cache,
    )
    from web.mcp import MCPServer

    invalidate_edge_playbook_cache()
    pb1 = build_edge_playbook()
    pb2 = build_edge_playbook()
    assert pb1 is pb2, "Expected 30s BoundedTTLCache hit on repeat build_edge_playbook() call"
    tco_a = pb1["execution_tco_audit"]
    assert tco_a["status"] in ("AVAILABLE", "EMPTY", "UNAVAILABLE")
    if tco_a["status"] in ("AVAILABLE", "EMPTY"):
        assert "cohort_shadow_trades_gg4" in tco_a
        assert "historical_tco_rows_gg4" in tco_a
    assert "midday_shield_active" in pb1

    badge = get_detector_playbook_badge("ORB_BREAKOUT")
    assert badge["tier"] in ("CORE_EDGE", "PROBATION", "SHADOW_QUARANTINE", "UNRATED")
    # Explicit alias map integrity: never mislabel INDEX_PUT_SETUP or drop INST_BOTTOM_REVERSAL
    if badge["tier"] != "UNRATED":
        assert get_detector_playbook_badge("INDEX_PUT_SETUP")["tier"] == "SHADOW_QUARANTINE"
        assert get_detector_playbook_badge("INDEX_CALL_SETUP")["tier"] == "SHADOW_QUARANTINE"
        assert get_detector_playbook_badge("INSTITUTIONAL_BOTTOM_REVERSAL")["tier"] == "CORE_EDGE"
        assert get_detector_playbook_badge("SMT_SWEEP")["tier"] == "PROBATION"

    alert = AutoAlert(
        alert_id="aa-pb-badge-20261222",
        alert_type="ORB_BREAKOUT",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Test",
        summary="Test",
        ltp=25400.0,
        trigger_level=25400.0,
        stop_loss=25300.0,
        target_level=25600.0,
    )
    d = alert.to_dict()
    assert "playbook_tier" in d and "playbook_size_mult" in d

    srv = MCPServer()
    uris = {r["uri"] for r in srv.get_resources_list()}
    assert "chanakya://analytics/edge-playbook" in uris
    res = srv.read_resource("chanakya://analytics/edge-playbook")
    assert res["provenance"] == "EMPIRICAL_WORKSPACE_AUDIT"
