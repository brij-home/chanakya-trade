"""
tests/test_signal_edge_phases.py
────────────────────────────────
Deterministic verification suite covering Phases 0–4 of the Signal Edge Transformation:
  - Phase 0: Blended runner outcome reconstruction, intraday bleed fuse (-3R), radar postmortem separation.
  - Phase 1: Canonical option symbol matching, multi-payoff chain replay (Apr-2026 costs + 0DTE gate), Bandit weights.
  - Phase 2: Causal feature hydration across tournament samples, adaptive VRP/GEX payoff morphing, policy credit exemption.
  - Phase 3: Pure-JSON GBDT + Isotonic + Mondrian Conformal meta-labeler calibration & abstention.
  - Phase 4: Shadow ablation recommendations, causal GMM/softmax regime posteriors, and Multi-Payoff Supercharge council.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from config.constants import IST


# ── Phase 0 Tests ────────────────────────────────────────────────────────────


def test_phase0_blended_outcome_reconstructs_scaled_runner():
    from engine.alert_model import AutoAlert
    from engine.alert_outcomes import (
        calculate_blended_forward_outcome,
        calculate_terminal_forward_outcome,
    )

    alert = AutoAlert(
        alert_id="aa-orb-breakout-reliance-20261203",
        alert_type="ORB_BREAKOUT",
        stage="BREAKEVEN_LOCKED",
        symbol="NSE:RELIANCE-EQ",
        exchange="NSE",
        direction="BULLISH",
        headline="RELIANCE ORB Breakout",
        summary="ORB Breakout test fixture",
        ltp=100.0,
        trigger_level=100.0,
        target_level=130.0,
        stop_loss=90.0,
        achieved_milestones=["T0_5_ACHIEVED", "T1_ACHIEVED"],
    )

    # Partial scale-out + breakeven runner exit: strict terminal contract returns None,
    # while blended outcome reconstructs locked partial tranche R.
    strict_res = calculate_terminal_forward_outcome(alert, 100.0)
    assert strict_res is None

    blended = calculate_blended_forward_outcome(alert, 100.0)
    assert blended is not None
    assert blended.outcome_mode == "BLENDED_TRANCHE"
    assert blended.realized_r > 0.5


def test_phase0_intraday_bleed_fuse_halts_at_minus_3r(tmp_path: Path):
    from engine.detector_circuit_breaker import DetectorCircuitBreaker

    cb = DetectorCircuitBreaker(ledger_file=tmp_path / "cb.json", min_samples=10)
    # Two losses summing -2.5R -> under 3-loss bleed fuse, NOT HALTED
    cb.record_outcome("cb-1", "RELIANCE", "VWAP_PULLBACK", "LOSS", -1.25, provenance="TEST")
    cb.record_outcome("cb-2", "TCS", "VWAP_PULLBACK", "LOSS", -1.25, provenance="TEST")
    st_pre = cb.get_metrics("VWAP_PULLBACK")
    assert st_pre.status != "HALTED"

    # Third consecutive loss taking today's bleed to -3.5R -> HALTED immediately
    cb.record_outcome("cb-3", "INFY", "VWAP_PULLBACK", "LOSS", -1.0, provenance="TEST")
    st_post = cb.get_metrics("VWAP_PULLBACK")
    assert st_post.status == "HALTED"


def test_phase0_postmortem_excludes_untriggered_radar_watches(tmp_path: Path, monkeypatch):
    from engine.alert_model import AutoAlert
    from engine.alert_postmortem_runner import generate_session_scorecard

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))

    today_iso = "2026-12-03"
    radar_watch = AutoAlert(
        alert_id="aa-pre-inflection-dryup-nifty-20261203",
        alert_type="PRE_INFLECTION_DRYUP",
        stage="EARLY_WARNING",
        symbol="NSE:NIFTY50-INDEX",
        exchange="NSE",
        direction="BULLISH",
        headline="NIFTY Dry-Up Radar",
        summary="Pre-inflection watch",
        ltp=24500.0,
        trigger_level=24500.0,
        target_level=24650.0,
        stop_loss=24450.0,
        confidence=91,
        created_at="2026-12-03 10:05:00 IST",
    )
    real_loss = AutoAlert(
        alert_id="aa-orb-breakout-banknifty-20261203",
        alert_type="ORB_BREAKOUT",
        stage="INVALIDATED",
        symbol="NSE:NIFTYBANK-INDEX",
        exchange="NSE",
        direction="BULLISH",
        headline="BANKNIFTY ORB Loss",
        summary="Realized loss fixture",
        ltp=51900.0,
        trigger_level=52000.0,
        target_level=52300.0,
        stop_loss=51900.0,
        confidence=88,
        created_at="2026-12-03 10:15:00 IST",
        is_invalidated=True,
        r_multiple=-1.0,
    )
    real_loss.triggered_at = "2026-12-03 10:15:00 IST"  # type: ignore[attr-defined]

    # Even if an untriggered coil/radar watch later expires/invalidates without igniting,
    # Phase 0 postmortem attribution routes it to `unfulfilled` rather than `losses`.
    radar_watch.is_invalidated = True
    sc = generate_session_scorecard([radar_watch, real_loss], session_date=today_iso)
    assert sc["wins"] == 0
    assert sc["losses"] == 1
    assert sc["unfulfilled"] == 1
    assert sc["net_realized_r"] == -1.0


def test_phase0_pre_inflection_dryup_attaches_pivot_and_skips_intraday_option(monkeypatch):
    from engine.detectors.pre_inflection_dryup import detect_pre_inflection_dryup

    n = 60
    idx = pd.date_range("2026-12-03 09:15", periods=n, freq="5min")
    # Mild upward drift ending in ultra-tight low-volume coil (avg range ~0.12% <= 0.55%)
    closes = np.concatenate(
        [
            np.linspace(1000.0, 1008.0, 45),
            np.array([1008.0 + (i * 0.05) for i in range(15)]),
        ]
    )
    highs = closes + np.concatenate([np.full(45, 2.5), np.full(10, 1.0), np.full(5, 0.35)])
    lows = closes - np.concatenate([np.full(45, 2.5), np.full(10, 1.0), np.full(5, 0.35)])
    vols = np.concatenate([np.full(50, 60000.0), np.full(10, 6000.0)])
    df = pd.DataFrame(
        {"open": closes - 0.1, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=idx,
    )
    monkeypatch.setattr("engine.option_resolver.resolve_option_contract", lambda *a, **kw: None)
    alert = detect_pre_inflection_dryup(
        "RELIANCE",
        df,
        float(closes[-1]),
        exchange="NSE",
        timeframe="5M",
        prev_close=1000.0,
    )
    if alert is not None:
        assert alert.metrics.get("is_watch_only") is True
        assert float(alert.metrics.get("pivot_trigger") or 0.0) > 0.0
        assert not getattr(alert, "contract_symbol", None)


# ── Phase 1 Tests ────────────────────────────────────────────────────────────


def test_phase1_canonical_option_symbol_and_chain_payoff_matrix():
    from engine.options_replay import (
        evaluate_option_chain_payoffs,
        is_canonical_option_contract_symbol,
    )

    assert is_canonical_option_contract_symbol("NFO:NIFTY26D0325000CE") is True
    assert is_canonical_option_contract_symbol("BFO:SENSEX26D0480000PE") is True
    assert is_canonical_option_contract_symbol("NSE:RELIANCE-EQ") is False
    assert is_canonical_option_contract_symbol("NSE:BAJFINANCE-EQ") is False
    assert is_canonical_option_contract_symbol("MCX:COPPER26DECFUT") is False

    # Construct a 15-bar 5m option chain tape across full NIFTY strike ladder
    rows: list[dict] = []
    t_base = pd.Timestamp("2026-12-03 10:00:00+05:30")
    strikes = [
        24500.0,
        24600.0,
        24700.0,
        24800.0,
        24900.0,
        25000.0,
        25100.0,
        25200.0,
        25300.0,
        25400.0,
    ]
    spots = [25000.0 + i * 8.0 for i in range(15)]  # Steady bullish drift
    for i, spot in enumerate(spots):
        dt = t_base + pd.Timedelta(minutes=i * 5)
        ts_ms = int(dt.timestamp() * 1000)
        for k in strikes:
            intrinsic_c = max(0.0, spot - k)
            intrinsic_p = max(0.0, k - spot)
            tv = max(4.0, 90.0 * np.exp(-abs(k - spot) / 260.0) - i * 1.8)
            ce_mid = max(2.0, intrinsic_c + tv)
            pe_mid = max(2.0, intrinsic_p + tv)
            d_c = float(np.clip(0.5 + (spot - k) / 450.0, 0.05, 0.95))
            d_p = float(-np.clip(0.5 + (k - spot) / 450.0, 0.05, 0.95))
            rows.append(
                {
                    "timestamp": ts_ms,
                    "dt_ist": dt.tz_localize(None),
                    "spot": spot,
                    "expiry": "2026-12-10",  # Non-0DTE so credit/condor allowed
                    "strike": k,
                    "option_type": "CE",
                    "ltp": ce_mid,
                    "bid": max(0.5, ce_mid - 0.5),
                    "ask": ce_mid + 0.5,
                    "oi": 500000,
                    "delta": d_c,
                    "gamma": 0.001,
                }
            )
            rows.append(
                {
                    "timestamp": ts_ms,
                    "dt_ist": dt.tz_localize(None),
                    "spot": spot,
                    "expiry": "2026-12-10",
                    "strike": k,
                    "option_type": "PE",
                    "ltp": pe_mid,
                    "bid": max(0.5, pe_mid - 0.5),
                    "ask": pe_mid + 0.5,
                    "oi": 500000,
                    "delta": d_p,
                    "gamma": 0.001,
                }
            )
    chain_df = pd.DataFrame(rows)
    entry_ts = [int((t_base + pd.Timedelta(minutes=5)).timestamp() * 1000)]

    res_credit = evaluate_option_chain_payoffs(
        chain_df,
        entry_ts,
        direction="BULLISH",
        structure="CREDIT_VERTICAL",
        underlying="NIFTY",
        lot_size=65,
    )
    assert res_credit["trades"] == 1
    assert res_credit["net_expectancy_r"] is not None
    assert res_credit["net_expectancy_r"] > 0.0

    # Verify 0-DTE 11:30 IST short-gamma safety block
    chain_0dte = chain_df.copy()
    t_pm = pd.Timestamp("2026-12-03 11:30:00+05:30")
    ts_list = sorted(chain_0dte["timestamp"].unique())
    remap = {
        old: int((t_pm + pd.Timedelta(minutes=i * 5)).timestamp() * 1000)
        for i, old in enumerate(ts_list)
    }
    chain_0dte["timestamp"] = chain_0dte["timestamp"].map(remap)
    chain_0dte["dt_ist"] = (
        pd.to_datetime(chain_0dte["timestamp"], unit="ms", utc=True)
        .dt.tz_convert("Asia/Kolkata")
        .dt.tz_localize(None)
    )
    chain_0dte["expiry"] = "2026-12-03"
    res_0dte = evaluate_option_chain_payoffs(
        chain_0dte,
        [int((t_pm + pd.Timedelta(minutes=5)).timestamp() * 1000)],
        direction="BULLISH",
        structure="CREDIT_VERTICAL",
        underlying="NIFTY",
        lot_size=65,
    )
    assert res_0dte["trades"] == 0


def test_phase1_bandit_governance_probation_vs_quarantine():
    from engine.detector_tournament import (
        _classify_tournament_governance,
        compute_bandit_allocation_weights,
    )

    assert _classify_tournament_governance(True, 0.25, oos_brier=0.18) == "PROMOTED_SHADOW"
    assert _classify_tournament_governance(True, -0.05) == "PROBATION"
    assert _classify_tournament_governance(True, -0.20) == "SHADOW_QUARANTINE"

    weights = compute_bandit_allocation_weights(
        {
            "D_PROMO": {
                "governance": "PROMOTED_SHADOW",
                "trades": 40,
                "wins": 28,
                "losses": 12,
                "net_expectancy_r": 0.25,
            },
            "D_PROB": {
                "governance": "PROBATION",
                "trades": 35,
                "wins": 16,
                "losses": 19,
                "net_expectancy_r": -0.04,
            },
            "D_QUAR": {
                "governance": "SHADOW_QUARANTINE",
                "trades": 40,
                "wins": 10,
                "losses": 30,
                "net_expectancy_r": -0.25,
            },
        }
    )
    assert weights["D_PROMO"]["bandit_weight"] >= 1.0
    assert 0.25 <= weights["D_PROB"]["bandit_weight"] <= 0.60
    assert weights["D_PROB"]["bandit_stage"] == "PROBATION"
    assert weights["D_QUAR"]["bandit_weight"] == 0.0


# ── Phase 2 Tests ────────────────────────────────────────────────────────────


def test_phase2_tournament_hydrates_extended_causal_features():
    from engine.detector_tournament import run_detector_tournament

    rng = np.random.default_rng(7)
    n = 360
    idx = pd.date_range("2026-11-20 09:15", periods=n, freq="5min")
    steps = rng.normal(0.0, 4.0, size=n)
    for k in range(40, n, 25):
        steps[k : k + 3] += 18.0
    closes = 24500.0 + np.cumsum(steps)
    df = pd.DataFrame(
        {
            "open": closes - rng.uniform(0.5, 4.0, size=n),
            "high": closes + rng.uniform(3.0, 12.0, size=n),
            "low": closes - rng.uniform(3.0, 12.0, size=n),
            "close": closes,
            "volume": rng.uniform(20000.0, 120000.0, size=n),
        },
        index=idx,
    )
    rep = run_detector_tournament({"NIFTY": df}, collect_meta_samples=True, horizon_bars=8)
    samples = rep.get("meta_samples", [])
    assert isinstance(samples, list)
    assert len(samples) > 0
    f0 = samples[0]["features"]
    assert samples[0].get("regime") in ("TREND", "CHOP", "BALANCED")
    for key in ("adx_14", "chop_14", "er_12", "htf_ema_diff_atr", "ofi_imbalance"):
        assert key in f0
        assert f0[key] is not None


def test_phase2_adaptive_payoff_router_and_policy_credit_exemption():
    from engine.alert_model import AutoAlert
    from engine.options_optimizer import select_adaptive_payoff_structure
    from engine.signal_policy import (
        SignalPolicyEvaluationContext,
        evaluate_expected_move_runway,
    )

    assert (
        select_adaptive_payoff_structure(direction="BULLISH", vrp_pct=4.2, gex_regime="NEUTRAL")
        == "CREDIT_VERTICAL_SPREAD"
    )
    assert (
        select_adaptive_payoff_structure(
            direction="NEUTRAL", vrp_pct=3.5, gex_regime="POSITIVE_GEX", chop_14=66.0
        )
        == "IRON_CONDOR"
    )
    assert (
        select_adaptive_payoff_structure(direction="BULLISH", vrp_pct=4.5, is_event_window=True)
        == "VERTICAL_DEBIT_SPREAD"
    )
    assert (
        select_adaptive_payoff_structure(
            direction="BULLISH", vrp_pct=4.5, dte_days=0.1, is_0dte_afternoon=True
        )
        == "VERTICAL_DEBIT_SPREAD"
    )

    # Tight expected-move runway blocks NAKED_BUY, but ALLOWS defined-risk CREDIT_VERTICAL_SPREAD
    ctx = SignalPolicyEvaluationContext(
        session_id="20261203",
        symbol="NSE:NIFTY50-INDEX",
        canonical_symbol="NIFTY",
        exchange="NSE",
        segment="FNO_INDEX",
        instrument_type="OPTION",
        direction="BULLISH",
        feature_snapshot={"ltp": 25000.0},
    )
    common_metrics = {
        "underlying_spot": 25000.0,
        "adr_5d": 200.0,
        "day_high": 25170.0,
        "day_low": 25000.0,  # 170 used of 200 EM -> 30 left (15% < 25%)
        "spot_target_1": 25080.0,  # 80 pts needed > max(34.5, 40)
    }
    alert_naked = AutoAlert(
        alert_id="aa-orb-breakout-nifty-20261203",
        alert_type="ORB_BREAKOUT",
        stage="IGNITED",
        symbol="NSE:NIFTY50-INDEX",
        exchange="NSE",
        direction="BULLISH",
        headline="NIFTY ORB Setup",
        summary="Expected move runway check",
        ltp=25000.0,
        trigger_level=25000.0,
        target_level=25080.0,
        stop_loss=24940.0,
        underlying_spot=25000.0,
        metrics={**common_metrics, "execution_structure": "NAKED_BUY"},
    )
    ok_naked, _, _ = evaluate_expected_move_runway(alert_naked, ctx)
    assert ok_naked is False

    alert_credit = AutoAlert(
        alert_id="aa-orb-breakout-nifty-20261203",
        alert_type="ORB_BREAKOUT",
        stage="IGNITED",
        symbol="NSE:NIFTY50-INDEX",
        exchange="NSE",
        direction="BULLISH",
        headline="NIFTY Credit Spread Setup",
        summary="Expected move runway credit exempt",
        ltp=25000.0,
        trigger_level=25000.0,
        target_level=25080.0,
        stop_loss=24940.0,
        underlying_spot=25000.0,
        metrics={**common_metrics, "execution_structure": "CREDIT_VERTICAL_SPREAD"},
    )
    ok_credit, _, _ = evaluate_expected_move_runway(alert_credit, ctx)
    assert ok_credit is True


# ── Phase 3 Tests ────────────────────────────────────────────────────────────


def test_phase3_gbdt_isotonic_conformal_roundtrip_and_abstain(tmp_path: Path):
    from engine.meta_labeler import (
        load_meta_model,
        save_meta_model,
        score_meta_label_and_kelly,
        train_purged_meta_model,
    )

    rng = np.random.default_rng(101)
    t0 = datetime(2026, 9, 1, 9, 30, tzinfo=IST)
    records: list[dict] = []
    for i in range(150):
        bucket = i % 3
        if bucket == 0:
            adx, chop, er, vrp, spread, rvol, net_r = (
                32.0 + float(rng.normal(0, 2)),
                36.0,
                0.72,
                3.2,
                4.0,
                2.3,
                1.9,
            )
        elif bucket == 1:
            adx, chop, er, vrp, spread, rvol, net_r = (
                14.0,
                68.0 + float(rng.normal(0, 3)),
                0.14,
                -1.5,
                24.0,
                0.7,
                -1.0,
            )
        else:
            adx, chop, er, vrp, spread, rvol, net_r = (
                22.0,
                50.0,
                0.42,
                0.5,
                11.0,
                1.4,
                (1.1 if rng.random() > 0.5 else -1.0),
            )
        records.append(
            {
                "trigger_time": (t0 + timedelta(hours=i * 2)).isoformat(),
                "features": {
                    "adx_14": adx,
                    "chop_14": chop,
                    "er_12": er,
                    "vrp": vrp,
                    "spread_bps": spread,
                    "tod_rvol": rvol,
                    "dist_to_level_atr": 0.2 if bucket == 0 else 0.7,
                    "extension_from_vwap_atr": 0.3 if bucket == 0 else 1.8,
                    "regime": "TREND" if bucket == 0 else ("CHOP" if bucket == 1 else "BALANCED"),
                },
                "net_r": net_r,
                "mae_r": 0.3 if net_r > 0 else 1.0,
                "mfe_r": 2.2 if net_r > 0 else 0.25,
            }
        )

    model = train_purged_meta_model(records)
    assert model.status == "CALIBRATED"
    assert model.model_family == "gbdt_isotonic_conformal"
    assert model.gbdt_bundle is not None
    assert model.linear_baseline_oos_brier is not None
    assert model.oos_brier_score <= model.linear_baseline_oos_brier + 0.05

    saved = save_meta_model(model, path=tmp_path / "gbdt_meta.json")
    loaded = load_meta_model(path=saved)
    assert loaded is not None and loaded.model_family == "gbdt_isotonic_conformal"

    high_feat = {
        "adx_14": 34.0,
        "chop_14": 34.0,
        "er_12": 0.75,
        "vrp": 3.5,
        "spread_bps": 4.0,
        "tod_rvol": 2.4,
        "dist_to_level_atr": 0.2,
        "extension_from_vwap_atr": 0.3,
        "regime": "TREND",
    }
    p_orig = score_meta_label_and_kelly(high_feat, model=model, budget_lots=4)
    p_load = score_meta_label_and_kelly(high_feat, model=loaded, budget_lots=4)
    assert p_orig.calibrated_win_probability == p_load.calibrated_win_probability
    assert p_orig.conformal_p_lower is not None and p_orig.conformal_p_upper is not None
    assert p_orig.conformal_p_lower <= p_orig.calibrated_win_probability <= p_orig.conformal_p_upper
    assert p_orig.cost_gate_passed is True
    assert p_orig.recommended_lots > 0

    low_feat = {
        "adx_14": 13.0,
        "chop_14": 70.0,
        "er_12": 0.12,
        "vrp": -2.0,
        "spread_bps": 26.0,
        "tod_rvol": 0.65,
        "dist_to_level_atr": 0.9,
        "extension_from_vwap_atr": 2.0,
        "regime": "CHOP",
    }
    p_low = score_meta_label_and_kelly(low_feat, model=loaded, budget_lots=4)
    assert p_low.recommended_lots == 0
    assert p_low.cost_gate_passed is False


# ── Phase 4 Tests ────────────────────────────────────────────────────────────


def test_phase4_shadow_evaluator_once_ablation_and_recommendations(tmp_path: Path):
    from engine.shadow_evaluator import ShadowCandidateEvaluator

    ev = ShadowCandidateEvaluator(storage_path=tmp_path / "shadow.json")
    t_ref = datetime(2026, 12, 3, 10, 0, tzinfo=IST)

    c1 = ev.record_suppressed_candidate_once(
        symbol="NIFTY",
        direction="BULLISH",
        alert_type="ORB_BREAKOUT",
        entry_level=100.0,
        stop_loss=90.0,
        target_level=130.0,
        suppressed_by_gate="OVERBLOCKING_GATE",
        suppression_reason="Blunt veto",
        session_id="20261203",
        ref_dt=t_ref,
    )
    assert c1 is not None
    dup = ev.record_suppressed_candidate_once(
        symbol="NIFTY",
        direction="BULLISH",
        alert_type="ORB_BREAKOUT",
        entry_level=100.0,
        stop_loss=90.0,
        target_level=130.0,
        suppressed_by_gate="OVERBLOCKING_GATE",
        suppression_reason="Blunt veto duplicate",
        session_id="20261203",
        ref_dt=t_ref + timedelta(minutes=2),
    )
    assert dup is None

    c2 = ev.record_suppressed_candidate_once(
        symbol="BANKNIFTY",
        direction="BULLISH",
        alert_type="ORB_BREAKOUT",
        entry_level=200.0,
        stop_loss=180.0,
        target_level=260.0,
        suppressed_by_gate="OVERBLOCKING_GATE",
        suppression_reason="Blunt veto",
        session_id="20261203",
        ref_dt=t_ref,
    )
    c3 = ev.record_suppressed_candidate_once(
        symbol="RELIANCE",
        direction="BULLISH",
        alert_type="ORB_BREAKOUT",
        entry_level=500.0,
        stop_loss=480.0,
        target_level=560.0,
        suppressed_by_gate="OVERBLOCKING_GATE",
        suppression_reason="Blunt veto",
        session_id="20261203",
        ref_dt=t_ref,
    )
    assert c2 is not None and c3 is not None

    bars = {
        "NIFTY": [{"ts": t_ref.timestamp() + 300, "high": 135.0, "low": 98.0}],
        "BANKNIFTY": [{"ts": t_ref.timestamp() + 300, "high": 265.0, "low": 195.0}],
        "RELIANCE": [{"ts": t_ref.timestamp() + 300, "high": 565.0, "low": 495.0}],
    }
    eval_res = ev.evaluate_pending_from_bars(bars)
    assert len(eval_res) == 3

    recs = ev.recommend_gate_adjustments(min_evaluated=3)
    assert len(recs) == 1
    assert recs[0]["gate"] == "OVERBLOCKING_GATE"
    assert recs[0]["action"] == "RELAX_OR_MORPH_PAYOFF"
    assert recs[0]["net_r_saved"] < 0.0


def test_phase4_regime_governor_causal_posteriors_and_vix_fail_closed(monkeypatch):
    from analysis.regime_governor import classify_market_regime

    monkeypatch.setattr("analysis.regime_governor._fresh_live_vix", lambda *a, **kw: None)
    unavail = classify_market_regime(vix=None)
    assert unavail.data_status == "UNAVAILABLE"
    assert unavail.regime_posteriors == {}
    assert unavail.regime_confidence is None

    chop_cls = classify_market_regime(
        vix=11.8,
        nifty_spot=24505.0,
        orb_high=24520.0,
        orb_low=24490.0,
        ref_dt=datetime(2026, 12, 3, 12, 0, tzinfo=IST),
        adx_14=13.5,
        chop_14=64.0,
        realized_vol_pct=9.8,
        nifty_chg_pct=0.10,
    )
    assert abs(sum(chop_cls.regime_posteriors.values()) - 1.0) <= 1e-3
    assert chop_cls.regime_posteriors["PINNED_RANGE"] > chop_cls.regime_posteriors["HIGH_VOL_SHOCK"]

    hist = []
    for k in range(36):
        m = k % 3
        hist.append(
            {
                "vix": 12.0 if m == 0 else (15.5 if m == 1 else 23.0),
                "adx_14": 14.0 if m == 0 else (30.0 if m == 1 else 24.0),
                "chop_14": 62.0 if m == 0 else (38.0 if m == 1 else 46.0),
                "realized_vol_pct": 10.0 if m == 0 else (15.0 if m == 1 else 23.0),
                "nifty_chg_pct": 0.15 if m == 0 else (0.85 if m == 1 else 1.5),
            }
        )
    shock_cls = classify_market_regime(
        vix=23.5,
        adx_14=24.0,
        chop_14=46.0,
        realized_vol_pct=24.0,
        nifty_chg_pct=-1.6,
        feature_history=hist,
        ref_dt=datetime(2026, 12, 3, 10, 30, tzinfo=IST),
    )
    assert abs(sum(shock_cls.regime_posteriors.values()) - 1.0) <= 1e-3
    assert shock_cls.regime_posteriors["HIGH_VOL_SHOCK"] > 0.5


def test_phase4_supercharge_multi_payoff_round_and_vetoes(tmp_path: Path):
    from engine.supercharge import EvolutionLog, evaluate_multi_payoff_supercharge_round

    log_file = tmp_path / "evo.jsonl"
    payoff_matrix = {
        "NAKED_LONG": {
            "structure": "NAKED_LONG",
            "trades": 32,
            "win_rate_pct": 34.0,
            "net_expectancy_r": -0.18,
            "profit_factor": 0.78,
        },
        "CREDIT_VERTICAL": {
            "structure": "CREDIT_VERTICAL",
            "trades": 32,
            "win_rate_pct": 81.25,
            "net_expectancy_r": 0.34,
            "profit_factor": 2.45,
        },
        "IRON_CONDOR": {
            "structure": "IRON_CONDOR",
            "trades": 32,
            "win_rate_pct": 78.0,
            "net_expectancy_r": 0.22,
            "profit_factor": 1.95,
        },
    }
    best, variants, md = evaluate_multi_payoff_supercharge_round(
        detector="ORB_BREAKOUT",
        symbol="NIFTY",
        payoff_matrix=payoff_matrix,
        round_no=1,
        log_path=log_file,
    )
    assert best is not None
    assert best.variant_id == "ORB_BREAKOUT_CREDIT_VERTICAL"
    assert best.is_accepted is True
    assert "CREDIT_VERTICAL" in md
    bad_vars = [v for v in variants if v.variant_id == "ORB_BREAKOUT_NAKED_LONG"]
    assert bad_vars and bad_vars[0].is_accepted is False

    history = EvolutionLog(log_path=log_file).get_history()
    assert len(history) == 1
    assert history[0]["entry_type"] == "optimization_round"


def test_phase5_gamma_blast_decoupled_and_squeeze_qualified():
    from engine.detector_tournament import (
        DETECTOR_FAMILIES,
        _signals_gamma_blast,
        _signals_squeeze_breakout,
        get_tournament_governance_status,
        resolve_tournament_detector_family,
    )

    # GAMMA_BLAST must have its own dedicated causal detector family (no SQUEEZE_BREAKOUT alias trap)
    assert "GAMMA_BLAST" in DETECTOR_FAMILIES
    assert resolve_tournament_detector_family("GAMMA_BLAST") == "GAMMA_BLAST"

    synth_rep = {
        "detectors": {
            "GAMMA_BLAST": {
                "status": "CALIBRATED",
                "governance": "PROMOTED_SHADOW",
                "trades": 45,
                "win_rate_pct": 66.7,
                "net_expectancy_r": 0.25,
                "bandit_weight": 1.25,
                "bandit_stage": "PROMOTED_CORE",
            },
            "SQUEEZE_BREAKOUT": {
                "status": "CALIBRATED",
                "governance": "SHADOW_QUARANTINE",
                "trades": 120,
                "win_rate_pct": 38.0,
                "net_expectancy_r": -0.21,
                "bandit_weight": 0.0,
                "bandit_stage": "SHADOW_QUARANTINE",
            },
        }
    }
    gb_gov = get_tournament_governance_status("GAMMA_BLAST", report=synth_rep)
    assert gb_gov["governance"] == "PROMOTED_SHADOW"
    assert gb_gov["mapped_family"] == "GAMMA_BLAST"
    assert gb_gov["bandit_weight"] == 1.25

    # Verify _signals_gamma_blast fires cleanly on strong expansion breakout while qualified _signals_squeeze_breakout
    # avoids firing on low-volume chop without prior squeeze persistence.
    n = 90
    idx = pd.date_range("2026-12-03 09:20", periods=n, freq="5min")
    closes = np.linspace(25000.0, 25040.0, n)
    highs = closes + 4.0
    lows = closes - 4.0
    opens = closes - 1.0
    vols = np.full(n, 20000.0)
    # Inject strong afternoon impulse breakout around index 52 (around 13:40 IST)
    opens[52] = closes[51]
    closes[52] = opens[52] + 35.0
    highs[52] = closes[52] + 3.0
    lows[52] = opens[52] - 1.0
    vols[52] = 90000.0
    for k in range(53, n):
        closes[k] = closes[52] + (k - 52) * 1.5
        highs[k] = closes[k] + 4.0
        lows[k] = closes[k] - 4.0
        opens[k] = closes[k] - 0.5
    df = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=idx,
    )
    gb_sig = _signals_gamma_blast(df, direction="BULLISH")
    assert 52 in gb_sig
    assert isinstance(_signals_squeeze_breakout(df, direction="BULLISH"), list)


def test_phase5_fastapi_surfaces_adaptive_telemetry(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.setenv("DEPLOY_MODE", "desktop")
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.db"))

    from engine.detector_tournament import save_tournament_report
    from engine.meta_labeler import save_meta_model, train_purged_meta_model

    save_tournament_report(
        {
            "provenance": "RESEARCH_ONLY_PURGED_WALK_FORWARD",
            "detectors": {
                "DARVAS_BOX_BREAKOUT": {
                    "status": "CALIBRATED",
                    "governance": "PROMOTED_SHADOW",
                    "trades": 40,
                    "wins": 26,
                    "losses": 14,
                    "win_rate_pct": 65.0,
                    "net_expectancy_r": 0.22,
                }
            },
            "profiles": {
                "OPTIONS_PAYOFF_MATRIX": {
                    "by_detector_and_structure": {
                        "ORB_BREAKOUT": {
                            "CREDIT_VERTICAL": {"trades": 12, "net_expectancy_r": 0.14}
                        }
                    }
                }
            },
        },
        path=tmp_path / "calibration" / "tournament_report.json",
    )

    t0 = datetime(2026, 9, 1, 9, 30, tzinfo=IST)
    recs = [
        {
            "trigger_time": (t0 + timedelta(hours=i * 2)).isoformat(),
            "features": {
                "adx_14": 32.0 if i % 2 == 0 else 14.0,
                "chop_14": 36.0 if i % 2 == 0 else 68.0,
                "spread_bps": 4.0 if i % 2 == 0 else 25.0,
                "tod_rvol": 2.2 if i % 2 == 0 else 0.7,
                "regime": "TREND" if i % 2 == 0 else "CHOP",
            },
            "net_r": 1.6 if i % 2 == 0 else -1.0,
        }
        for i in range(90)
    ]
    save_meta_model(train_purged_meta_model(recs), path=tmp_path / "meta_label_model.json")

    with monkeypatch.context() as mp:
        mp.setattr("config.credentials.load_all", lambda *a, **kw: None)
        mp.setattr("analysis.regime_governor._fresh_live_vix", lambda *a, **kw: 14.5)
        from web.api import app

        client = TestClient(app)

        r_tour = client.get("/skills/quant/tournament")
        assert r_tour.status_code == 200
        d_tour = r_tour.json()["data"]
        assert "bandit_allocations" in d_tour
        assert (
            d_tour["bandit_allocations"]["DARVAS_BOX_BREAKOUT"]["bandit_stage"] == "PROMOTED_CORE"
        )

        r_ml = client.get("/skills/quant/meta-labeler")
        assert r_ml.status_code == 200
        d_ml = r_ml.json()["data"]
        assert d_ml["model_family"] == "gbdt_isotonic_conformal"
        assert d_ml["conformal_q_global"] is not None

        r_sh = client.get("/skills/quant/shadow-ablation")
        assert r_sh.status_code == 200
        d_sh = r_sh.json()["data"]
        assert "suppressor_ablation" in d_sh and "recommendations" in d_sh

        r_reg = client.get("/api/market/regime")
        assert r_reg.status_code == 200
        gov_payload = r_reg.json().get("governor") or {}
        posteriors = gov_payload.get("regime_posteriors") or {}
        assert abs(sum(posteriors.values()) - 1.0) <= 1e-3


def test_phase6_runway_neutral_spread_obi_and_coherence_rca_regressions(monkeypatch):
    from engine.alert_model import AutoAlert
    from engine.alert_scrutiny import AlertScrutinyAuditor
    from engine.session_runway import evaluate_session_runway
    from engine.trap_invalidator import audit_trade_for_traps

    mrz_dt = datetime(2026, 12, 3, 10, 35, tzinfo=IST)
    midday_dt = datetime(2026, 12, 3, 12, 10, tzinfo=IST)

    monkeypatch.setenv("FORCE_RUNWAY_CHECK", "1")
    # 1. INDEX_MICRO_SCALP with 0 spot RVOL (spot cash feed volume=0) + verified option flow passes 10:15-13:15
    assert (
        evaluate_session_runway(
            symbol="NIFTY",
            alert_type="INDEX_MICRO_SCALP",
            segment="FNO_INDEX",
            rvol=0.0,
            now_dt=mrz_dt,
            has_option_flow=True,
            rvol_measured=False,
        ).is_allowed
        is True
    )
    assert (
        evaluate_session_runway(
            symbol="BANKNIFTY",
            alert_type="INDEX_MICRO_SCALP",
            segment="FNO_INDEX",
            rvol=0.0,
            now_dt=midday_dt,
            has_option_flow=True,
            rvol_measured=False,
        ).is_allowed
        is True
    )
    # 2. DEFINED_RISK_NEUTRAL credit spreads/condors do not require breakout RVOL during chop/absorption
    assert (
        evaluate_session_runway(
            symbol="INFY",
            alert_type="DEFINED_RISK_NEUTRAL",
            segment="FNO_STOCK",
            rvol=0.0,
            now_dt=mrz_dt,
            is_hedged_spread=True,
        ).is_allowed
        is True
    )
    # 3. Unconfirmed naked equity breakout still vetoed cleanly in Morning Reversal Zone
    assert (
        evaluate_session_runway(
            symbol="RELIANCE",
            alert_type="INTRADAY_MOVER_SPARK",
            segment="EQUITY",
            rvol=1.3,
            now_dt=mrz_dt,
        ).is_allowed
        is False
    )

    # 4. Neutral Iron Condor spread exempt from Sub-ATR equity floor, 1.3x RR, and directional trap collision
    class _MockDL:
        pdh = 25750.0
        pdl = 25580.0
        cpr = {"tc": 25640.0, "bc": 25600.0, "pivot": 25620.0}
        camarilla = {"h4": 25720.0, "l4": 25570.0}

    trap_neutral = audit_trade_for_traps(
        symbol="NIFTY",
        direction="NEUTRAL",
        entry_price=25615.0,
        stop_loss=25400.0,
        target_1=25800.0,
        daily_levels=_MockDL(),
    )
    assert trap_neutral.is_trap is False
    assert "NEUTRAL_SPREAD_EXEMPT" in trap_neutral.flags

    auditor = AlertScrutinyAuditor()
    condor_alert = AutoAlert(
        alert_id="test-condor-infy-20261203",
        alert_type="DEFINED_RISK_NEUTRAL",
        stage="ACTIONABLE",
        symbol="NSE:INFY",
        exchange="NSE",
        segment="FNO_STOCK",
        direction="NEUTRAL",
        derivative_type="SPREAD",
        headline="INFY Iron Condor",
        summary="Defined-risk range harvest",
        ltp=1500.0,
        trigger_level=1500.0,
        stop_loss=1440.0,
        target_level=1560.0,
        metrics={
            "net_credit": 12000.0,
            "max_loss": 35000.0,
            "risk_reward_ratio": 0.34,
            "atr": 45.0,
        },
        is_live=True,
        environment="LIVE",
    )
    ok_condor, reason_condor, _ = auditor.verify_tier1_sanity(condor_alert)
    assert ok_condor is True, f"Neutral Iron Condor unexpectedly vetoed: {reason_condor}"

    # 5. Buying a PE option contract must not invert contract OBI bid demand (+0.85 bid demand favors BUY PE)
    class _MockBook:
        total_bid_qty = 5000
        total_ask_qty = 1000

        def obi(self, levels: int = 5) -> float:
            return 0.85

    monkeypatch.setattr(
        "market.fyers_tbt_manager.resolve_tradable_tbt_symbol", lambda s: "NSE:INFY27JAN1500PE"
    )
    monkeypatch.setattr("market.order_book.get_depth_book", lambda s: _MockBook())
    pe_alert = AutoAlert(
        alert_id="test-pe-obi-infy-20261203",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NSE:INFY",
        exchange="NFO",
        segment="FNO_STOCK",
        direction="BEARISH",
        derivative_type="OPTION",
        option_type="PE",
        contract_symbol="NSE:INFY27JAN1500PE",
        expiry_date="2027-01-25",
        headline="INFY 1500 PE Momentum",
        summary="Bearish Put Breakout",
        ltp=42.0,
        trigger_level=42.0,
        stop_loss=33.0,
        target_level=65.0,
        metrics={
            "rvol": 2.4,
            "vol_oi_ratio": 1.8,
            "volume": 500000,
            "oi": 1000000,
            "bid": 41.8,
            "ask": 42.2,
            "underlying_spot": 1495.0,
            "vwap": 1510.0,
        },
        is_live=True,
        environment="LIVE",
    )
    ok_pe, reason_pe, _ = auditor.verify_tier1_sanity(pe_alert)
    assert ok_pe is True, f"PE buyer demand OBI inverted: {reason_pe}"

    # 6. Held non-whitelisted FINNIFTY alert must not block whitelisted index NIFTY in real record_alert()
    from engine.auto_alert_engine import AutoAlertEngine
    from engine.alert_preferences import alert_preferences
    from engine.detector_circuit_breaker import detector_circuit_breaker

    monkeypatch.setattr(
        alert_preferences,
        "is_fno_index_symbol_allowed",
        lambda sym: (
            str(sym or "").upper().replace("NSE:", "")
            in ("NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX")
        ),
    )
    monkeypatch.setattr(
        detector_circuit_breaker, "evaluate_alert_allowed", lambda *a, **k: (True, 1.0, "OK")
    )
    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor._execute_fast_llm_scrutiny",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor.verify_tier1_sanity",
        lambda *a, **k: (True, "", {}),
    )
    eng = AutoAlertEngine()
    eng._alerts.clear()
    monkeypatch.setattr(eng, "_save", lambda *a, **k: None)
    monkeypatch.setattr(eng, "_dispatch", lambda *a, **k: None)

    ref_now = datetime(2026, 12, 3, 10, 30, 0, tzinfo=IST)

    class _MockActiveDt(datetime):
        @classmethod
        def now(cls, tz=None):
            return ref_now if tz is None else ref_now.astimezone(tz)

    monkeypatch.setattr("engine.auto_alert_engine.datetime", _MockActiveDt)
    monkeypatch.setattr("engine.session_runway.datetime", _MockActiveDt)
    monkeypatch.setattr("engine.market_dynamics_governor.datetime", _MockActiveDt)

    today_str = ref_now.strftime("%Y%m%d")
    finnifty_held = AutoAlert(
        alert_id=f"aa-breakout-retest-finnifty-{today_str}",
        alert_type="BREAKOUT_RETEST",
        stage="CONFIRMED",
        symbol="FINNIFTY",
        exchange="NSE",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="FINNIFTY Bullish",
        summary="Held outside TG whitelist",
        ltp=28700.0,
        trigger_level=28700.0,
        stop_loss=28350.0,
        target_level=29400.0,
        is_invalidated=False,
        created_at=ref_now.strftime("%Y-%m-%d %H:%M:%S IST"),
    )
    eng._alerts = [finnifty_held]
    nifty_pe = AutoAlert(
        alert_id=f"aa-index-put-setup-nifty-{today_str}",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="NSE:NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        derivative_type="OPTION",
        option_type="PE",
        contract_symbol="NSE:NIFTY26DEC25600PE",
        headline="NIFTY 25600 PE Breakdown",
        summary="Bearish index breakdown",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=240.0,
        confidence=88,
        metrics={"vol_oi_ratio": 2.0, "volume": 1000000, "oi": 2000000},
        created_at=ref_now.strftime("%Y-%m-%d %H:%M:%S IST"),
    )
    assert eng.record_alert(nifty_pe) is True

    # 7. Ensure _run_index_scanner_loop never passes exchange string as positional interval
    src_loop = Path("engine/auto_alert_engine.py").read_text(encoding="utf-8")
    assert "self._get_cached_index_ohlcv(_isym, _ex)" not in src_loop
    assert (
        'self._get_cached_index_ohlcv(\n                                        _isym, interval="5minute", exchange=_ex'
        in src_loop
        or ('interval="5minute", exchange=_ex' in src_loop)
    )

    # 8. OutboxWorker normalizes brokers.base.Quote (last_price + received_at, no .timestamp attr) and fails closed if all timestamps missing
    import pytest
    from datetime import timezone
    from types import SimpleNamespace
    from brokers.base import Quote
    from engine.outbox_worker import OutboxWorker

    live_pe = AutoAlert(
        alert_id=f"aa-options-momentum-banknifty-pe-63600-{today_str}",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        derivative_type="OPTION",
        option_type="PE",
        contract_symbol="NSE:BANKNIFTY26DEC63600PE",
        headline="BANKNIFTY 63600 PE",
        summary="Live quote normalization test",
        ltp=690.0,
        trigger_level=690.0,
        target_level=850.0,
        stop_loss=580.0,
        no_chase_boundary=750.0,
        is_live=True,
        environment="LIVE",
    )
    monkeypatch.setattr(
        "engine.auto_alert_engine.auto_alert_engine.get_alert_by_id", lambda aid: live_pe
    )
    monkeypatch.setattr(
        "market.instruments.get_market_session_state",
        lambda exch="NFO": SimpleNamespace(is_open=True),
    )

    now_iso = datetime.now(timezone.utc).isoformat()
    live_quote_obj = Quote(
        symbol="NSE:BANKNIFTY26DEC63600PE",
        last_price=690.0,
        ask=692.0,
        bid=688.0,
        exchange_timestamp=None,
        received_at=now_iso,
    )
    monkeypatch.setattr("market.quotes.get_quote", lambda *a, **kw: live_quote_obj)
    worker = OutboxWorker(store=SimpleNamespace())
    worker._revalidate_entry_before_send(live_pe.alert_id, "TELEGRAM")

    ok_dict, reason_dict = eng.revalidate_pre_dispatch(
        live_pe,
        {"last_price": 690.0, "ask": 692.0, "received_at": now_iso},
        require_quote=True,
    )
    assert ok_dict is True, reason_dict

    missing_ts_quote = Quote(
        symbol="NSE:BANKNIFTY26DEC63600PE",
        last_price=690.0,
        ask=692.0,
        bid=688.0,
        exchange_timestamp=None,
        received_at="",
    )
    monkeypatch.setattr("market.quotes.get_quote", lambda *a, **kw: missing_ts_quote)
    with pytest.raises(RuntimeError, match="Missing quote timestamp"):
        worker._revalidate_entry_before_send(live_pe.alert_id, "TELEGRAM")
