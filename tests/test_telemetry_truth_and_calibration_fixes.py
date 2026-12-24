"""
tests/test_telemetry_truth_and_calibration_fixes.py
───────────────────────────────────────────────────
Regression tests for the 24 Dec 2026 telemetry-truth, shadow-evaluator,
meta-label base-rate Brier skill gate, and A+ unlimited-daily-trade fixes.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

from config.constants import IST
from engine.alert_model import AutoAlert
from engine.alert_postmortem_runner import generate_session_scorecard, run_eod_alert_postmortems
from engine.episodic_memory import EpisodicTradeMemoryStore
from engine.meta_labeler import score_meta_label_and_kelly, train_purged_meta_model
from engine.risk_limits import RiskLimits
from engine.shadow_evaluator import (
    ShadowCandidate,
    ShadowCandidateEvaluator,
    evaluate_shadow_outcomes,
)


def _make_opt_shadow_cand(
    *,
    cid: str,
    direction: str,
    underlying_spot: float = 62172.0,
    entry: float = 536.0,
    sl: float = 464.0,
    tgt: float = 680.0,
    payoff_type: str | None = None,
) -> ShadowCandidate:
    snap = {"payoff_type": payoff_type} if payoff_type is not None else {}
    return ShadowCandidate(
        candidate_id=cid,
        symbol="BANKNIFTY",
        canonical_symbol="BANKNIFTY",
        direction=direction,
        alert_type="INDEX_PUT_SETUP" if direction == "BEARISH" else "INDEX_CALL_SETUP",
        entry_level=entry,
        stop_loss=sl,
        target_level=tgt,
        underlying_spot=underlying_spot,
        suppressed_by_gate="SCRUTINY_VETO",
        suppression_reason="TBT Order Book Imbalance Veto",
        session_id="20261224",
        recorded_at="2026-12-24 10:00:00 IST",
        recorded_ts=1798086600.0,
        episode_id=f"ep-{cid}",
        feature_snapshot=snap,
    )


def test_shadow_evaluator_blocks_unit_mismatch_and_fixes_long_pe_orientation(tmp_path: Path):
    # 1. Spot-scale bars (62,100-62,300) MUST NOT evaluate option-premium barriers (464-680)
    ev = ShadowCandidateEvaluator(storage_path=tmp_path / "sc.json")
    pe_cand = _make_opt_shadow_cand(cid="pe-mismatch", direction="BEARISH")
    ev._candidates.append(pe_cand)
    out = ev.evaluate_shadow_outcomes({"pe-mismatch": [(62300.0, 62100.0)]})
    assert out == []
    assert pe_cand.evaluated is False
    assert pe_cand.net_outcome_r is None
    assert "UNIT_MISMATCH" in pe_cand.evaluation_notes

    # 2. Functional helper also refuses unit mismatch
    pe_fn = _make_opt_shadow_cand(cid="pe-fn", direction="BEARISH")
    evaluate_shadow_outcomes([pe_fn], {"pe-fn": [(62300.0, 62100.0)]})
    assert pe_fn.evaluated is False
    assert pe_fn.missed_favorable_move is None

    # 3. Matching option-premium bars on BEARISH long PE (sl=464 < entry=536 < tgt=680)
    # MUST resolve as LONG premium -> touching 690 is a +2.0R MISSED winner, NOT a -1.0R SL!
    pe_ok = _make_opt_shadow_cand(cid="pe-ok", direction="BEARISH")
    ev._candidates.append(pe_ok)
    res_ok = ev.evaluate_shadow_outcomes({"pe-ok": [(690.0, 520.0)]})
    assert len(res_ok) == 1
    assert pe_ok.evaluated is True
    assert pe_ok.missed_favorable_move is True
    assert pe_ok.avoided_adverse_move is False
    assert pe_ok.net_outcome_r == 2.0


def test_shadow_summary_excludes_legacy_unit_mismatched_rows(tmp_path: Path):
    ev = ShadowCandidateEvaluator(storage_path=tmp_path / "sc_legacy.json")
    legacy_bad = _make_opt_shadow_cand(cid="legacy-bad", direction="BEARISH", payoff_type=None)
    legacy_bad.evaluated = True
    legacy_bad.avoided_adverse_move = True
    legacy_bad.missed_favorable_move = False
    legacy_bad.net_outcome_r = -1.0

    clean_spot = _make_opt_shadow_cand(
        cid="clean-spot",
        direction="BULLISH",
        underlying_spot=25500.0,
        entry=25500.0,
        sl=25400.0,
        tgt=25700.0,
        payoff_type="LONG_ASSET",
    )
    clean_spot.evaluated = True
    clean_spot.avoided_adverse_move = True
    clean_spot.missed_favorable_move = False
    clean_spot.net_outcome_r = -1.0

    ev._candidates.extend([legacy_bad, clean_spot])
    summary = ev.get_suppressor_ablation_summary()
    st = summary["SCRUTINY_VETO"]
    assert st["evaluated_count"] == 1
    assert st["excluded_unit_mismatch"] == 1
    assert st["net_r_saved"] == 1.0

    reg = ev.get_shadow_regime_attribution()
    assert reg["by_directional_regime"]["UNCLASSIFIED"]["evaluated_count"] == 1
    assert reg["by_directional_regime"]["UNCLASSIFIED"]["excluded_unit_mismatch"] == 1


def test_scorecard_filters_magicmock_and_reports_winsorized_outliers():
    mock_alert = MagicMock()
    mock_alert.alert_type = "<MAGICMOCK NAME='mock.alert_type'>"
    mock_alert.symbol = "NIFTY"

    outlier = SimpleNamespace(
        alert_id="aa-out-1",
        symbol="LICI",
        alert_type="ASYMMETRIC_OPPORTUNITY",
        direction="BULLISH",
        has_triggered=True,
        stage="RUNNER_EXIT",
        is_invalidated=False,
        achieved_milestones=["T1_ACHIEVED"],
        r_multiple=56.02,
        metrics={},
    )
    loss_a = SimpleNamespace(
        alert_id="aa-loss-1",
        symbol="NIFTY",
        alert_type="INDEX_CALL_SETUP",
        direction="BULLISH",
        has_triggered=True,
        stage="INVALIDATED",
        is_invalidated=True,
        achieved_milestones=[],
        r_multiple=-1.0,
        metrics={},
    )
    sc = generate_session_scorecard([mock_alert, outlier, loss_a], session_date="2026-12-24")
    assert sc["skipped_mock_alerts"] == 1
    assert sc["total_alerts"] == 2
    assert sc["net_realized_r"] == 55.02
    assert sc["winsorized_net_r"] == 4.0  # min(5.0, 56.02) + (-1.0)
    assert sc["outlier_count_ge_5r"] == 1
    assert sc["outlier_alerts"][0]["symbol"] == "LICI"
    assert sc["r_provenance"] == "ALERT_FORWARD_PATH_ESTIMATE_NOT_VERIFIED_FILLS"


def test_postmortem_episode_preserves_runner_r_and_avoids_fake_defaults(
    tmp_path: Path, monkeypatch
):
    mem_store = EpisodicTradeMemoryStore(db_path=tmp_path / "ep.db")
    monkeypatch.setattr("engine.episodic_memory.get_episodic_memory_store", lambda: mem_store)
    monkeypatch.setattr(
        "engine.daily_levels.daily_levels_store.get_levels",
        lambda sym: SimpleNamespace(
            day_high=25500.0, day_low=25300.0, day_open=25400.0, day_close=25380.0
        ),
    )

    alert = AutoAlert(
        alert_id="aa-order-flow-divergence-nifty-bear-exhaust-20261224",
        alert_type="ORDER_FLOW_DIVERGENCE",
        stage="RUNNER_EXIT",
        symbol="NIFTY",
        contract_symbol="NSE:NIFTY26DEC25350PE",
        exchange="NFO",
        segment="FNO_INDEX",
        option_type="PE",
        direction="BEARISH",
        headline="NIFTY PE Runner",
        summary="Test runner parity",
        ltp=111.85,
        option_premium=111.85,
        trigger_level=111.5,
        initial_entry_premium=111.5,
        stop_loss=112.55,
        initial_stop_loss=99.84,
        target_level=146.6,
        r_multiple=3.07,
        target_status="RUNNER_CLOSED",
        achieved_milestones=["T1_ACHIEVED", "RUNNER_EXIT"],
        peak_mfe_r=4.92,
        peak_mae_r=0.01,
        created_at="2026-12-24 13:14:05 IST",
        triggered_at="2026-12-24 13:14:05 IST",
        updated_at="2026-12-24 13:14:10 IST",  # 5s write bump -> MUST NOT record 0.1m hold
        is_live=False,
        environment="TEST",
    )
    fake_eng = SimpleNamespace(get_alerts=lambda: [alert])
    run_eod_alert_postmortems(
        auto_engine=fake_eng, force=True, broadcast=False, session_date="2026-12-24"
    )

    conn = mem_store._connect()
    try:
        row = conn.execute(
            "SELECT r_multiple, day_archetype, vix_regime, vpin_regime, holding_duration_mins "
            "FROM trade_episodes WHERE episode_id = ?",
            (alert.alert_id,),
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    r_mult, day_arch, vix_reg, vpin_reg, hold_mins = row
    assert r_mult == 3.07
    assert day_arch == "UNAVAILABLE"
    assert vix_reg == "UNAVAILABLE"
    assert vpin_reg == "UNAVAILABLE"
    assert hold_mins == 0.0


def test_meta_labeler_marks_no_edge_when_worse_than_base_rate():
    rng = np.random.default_rng(7)
    t0 = datetime(2026, 9, 1, 9, 30, tzinfo=IST)
    # Pure random outcomes uncorrelated with features -> cannot beat constant base-rate Brier
    noisy_recs = [
        {
            "trigger_time": (t0 + timedelta(hours=i * 3)).isoformat(),
            "features": {
                "tod_rvol": float(rng.normal(1.5, 0.5)),
                "spread_bps": float(abs(rng.normal(10.0, 4.0))),
                "extension_from_vwap_atr": float(rng.normal(0.5, 1.0)),
                "delta_cvd_slope": float(rng.normal(0.0, 1.0)),
            },
            "net_r": 1.0 if float(rng.random()) < 0.30 else -1.0,
        }
        for i in range(120)
    ]
    model = train_purged_meta_model(noisy_recs)
    assert model.base_rate_oos_brier is not None
    assert model.brier_skill_score is not None
    if model.oos_brier_score >= model.base_rate_oos_brier:
        assert model.status == "UNQUALIFIED_NO_EDGE"
        pred = score_meta_label_and_kelly({"tod_rvol": 2.0}, model=model, budget_lots=4)
        assert pred.status == "UNQUALIFIED_NO_EDGE"
        assert pred.recommended_lots == 0
        assert pred.cost_gate_passed is False


def test_risk_limits_never_caps_a_plus_daily_trade_count_but_keeps_loss_cap(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.setenv("MAX_DAILY_TRADES", "2")
    monkeypatch.setenv("MAX_DAILY_LOSS", "5000")
    monkeypatch.setenv("HARD_MAX_DAILY_LOSS", "10000")
    rl = RiskLimits()
    # Normal setup hits MAX_DAILY_TRADES non-overridable block under hard_caps
    normal = rl.evaluate_preflight(
        "NIFTY", "BUY", 65, 100.0, hard_caps=True, extra_daily_trades=3, record_breach=False
    )
    assert "MAX_DAILY_TRADES" in normal.flags
    assert "MAX_DAILY_TRADES" in normal.non_overridable_flags

    # Explicit A+ setup MUST NOT be blocked by MAX_DAILY_TRADES
    a_plus = rl.evaluate_preflight(
        "NIFTY",
        "BUY",
        65,
        100.0,
        hard_caps=True,
        extra_daily_trades=15,
        record_breach=False,
        setup_tier="A+",
    )
    assert "MAX_DAILY_TRADES" not in a_plus.flags
    assert "MAX_DAILY_TRADES" not in a_plus.non_overridable_flags

    # Capital protection: HARD_DAILY_LOSS_CAP still strictly blocks even A+ setups
    monkeypatch.setattr(rl, "_daily_loss", lambda account_id=None, mode=None: -15000.0)
    a_plus_loss = rl.evaluate_preflight(
        "NIFTY",
        "BUY",
        65,
        100.0,
        hard_caps=True,
        extra_daily_trades=15,
        record_breach=False,
        setup_tier="A+",
    )
    assert "HARD_DAILY_LOSS_CAP" in a_plus_loss.non_overridable_flags
    assert a_plus_loss.allowed is False
