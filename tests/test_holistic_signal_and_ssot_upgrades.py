"""
tests/test_holistic_signal_and_ssot_upgrades.py
───────────────────────────────────────────────
Regression & verification suite for the holistic SSOT, calibration, microstructure,
ACI, contextual bandit, and multiple-testing integrity upgrades.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd


def test_gate_evaluator_handles_string_cvd_divergence_and_reuses_policy() -> None:
    from engine.alert_model import AutoAlert
    from engine.pipeline.gate_evaluator import evaluate_unified_candidate_gates
    from engine.signal_policy import evaluate_candidate_policy

    alert = AutoAlert(
        alert_id="aa-index-call-setup-nifty-20261204",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        contract_symbol="NFO:NIFTY26DEC25000CE",
        exchange="NFO",
        segment="FNO_INDEX",
        option_type="CE",
        direction="BULLISH",
        headline="NIFTY Call Setup",
        summary="Test string cvd_divergence safety",
        ltp=150.0,
        underlying_spot=25000.0,
        trigger_level=150.0,
        stop_loss=115.0,
        target_level=240.0,
        confidence=84,
        lot_size=65,
        metrics={
            "vix": 15.5,
            "adx_14": 26.0,
            "chop_14": 42.0,
            "nifty_change_pct": 0.45,
            "cvd_divergence": "BULLISH_ABSORPTION",
            "rvol": 1.9,
            "has_structural_sweep": True,
        },
        created_at="2026-12-04 10:30:00 IST",
    )
    pol_res = evaluate_candidate_policy(alert=alert)
    dec = evaluate_unified_candidate_gates(
        alert,
        policy_result=pol_res,
        enforce_tournament_quarantine=False,
    )
    assert dec.policy_result is pol_res
    assert dec.directional_regime != "UNAVAILABLE"


def test_meta_labeler_regime_bucket_mapping_and_aci_adaptation(tmp_path: Path) -> None:
    from engine.meta_labeler import (
        load_aci_state,
        normalize_conformal_regime_bucket,
        update_aci_coverage,
    )

    assert normalize_conformal_regime_bucket("TREND_EXPANSION") == "TREND"
    assert normalize_conformal_regime_bucket("BULL_TREND") == "TREND"
    assert normalize_conformal_regime_bucket("BALANCED_CHOP") == "CHOP"
    assert normalize_conformal_regime_bucket("MACRO_SHOCK") == "VOLATILE"

    aci_path = tmp_path / "aci_state.json"
    # Repeated miscoverages must lower effective alpha_t (widening conformal bands)
    for _ in range(5):
        update_aci_coverage(False, regime="TREND_EXPANSION", path=aci_path)
    st_after_miss = load_aci_state(aci_path)
    assert st_after_miss.alpha_by_regime["TREND"] < 0.20
    assert st_after_miss.updates_by_regime["TREND"] == 5

    # Covered outcomes gradually relax alpha_t back upward
    for _ in range(5):
        update_aci_coverage(True, regime="TREND_EXPANSION", path=aci_path)
    st_after_hit = load_aci_state(aci_path)
    assert st_after_hit.alpha_by_regime["TREND"] > st_after_miss.alpha_by_regime["TREND"]


def test_strategy_manifest_cost_assumptions_delegate_to_charges_ssot() -> None:
    from engine.strategy_manifest import CostAssumptions

    eq_del = CostAssumptions(segment="EQUITY_DELIVERY")
    fut = CostAssumptions(segment="FUTURES")
    opt = CostAssumptions(segment="OPTIONS")
    assert opt.stt_fno_options_pct == 0.0015
    assert fut.total_round_trip_bps() < eq_del.total_round_trip_bps()
    assert opt.total_round_trip_bps() > fut.total_round_trip_bps()


def test_learning_engine_snr_persistence_and_drift_singleton(monkeypatch, tmp_path: Path) -> None:
    from engine.drift import DriftReport, get_persisted_min_rr_override
    from engine.learning_engine import PatternLearningEngine, pattern_learning_engine

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    # Register env key with monkeypatch first so teardown pops any in-test mutation
    monkeypatch.setenv("CHANAKYA_MIN_RR_OVERRIDE", "0")
    monkeypatch.delenv("CHANAKYA_MIN_RR_OVERRIDE", raising=False)

    eng1 = PatternLearningEngine()
    w_before = eng1._factor_weights["trend_alignment"]
    eng1.recalibrate_from_snr({"trend_score": 0.85, "smc_score": 0.70})
    assert eng1._factor_weights["trend_alignment"] != w_before

    # Reload from disk in a fresh instance
    eng2 = PatternLearningEngine()
    assert eng2._factor_weights["trend_alignment"] == eng1._factor_weights["trend_alignment"]
    assert eng2._factor_weight_source == "MARKET_DATA_SNR"

    # Drift persistence & singleton recalibration
    rep = DriftReport(
        total_trades=15,
        trades_with_outcome=15,
        recent_win_rate=30.0,
        older_win_rate=60.0,
        win_rate_trend="DECLINING",
        win_rate_delta=-30.0,
    )
    corr = rep.apply_drift_corrections()
    assert corr["correction_applied"] is True
    assert get_persisted_min_rr_override() >= 1.6
    assert pattern_learning_engine is not None


def test_alert_scrutiny_no_synthetic_vix_15_floor() -> None:
    from engine.alert_scrutiny import get_dynamic_index_min_sl_floor

    # When VIX is None, floor uses neutral 1.0x scaling (not a fabricated 15.0 VIX)
    fl_none = get_dynamic_index_min_sl_floor("NIFTY", spot=25000.0, atr_14=30.0, vix=None)
    fl_15 = get_dynamic_index_min_sl_floor("NIFTY", spot=25000.0, atr_14=30.0, vix=15.0)
    fl_24 = get_dynamic_index_min_sl_floor("NIFTY", spot=25000.0, atr_14=30.0, vix=24.0)
    assert fl_none == fl_15
    assert fl_24 > fl_none


def test_persona_tracker_resolve_symbol_pending_calls(tmp_path: Path) -> None:
    from agent.persona_tracker import PersonaTrackerEngine

    tracker = PersonaTrackerEngine(db_path=tmp_path / "pt.db")
    tracker.record_recommendation("minervini", "NIFTY", 82.0, "BUY")
    tracker.record_recommendation("taleb", "NIFTY", 74.0, "SELL")
    resolved = tracker.resolve_symbol_pending_calls(
        "NIFTY",
        trade_direction="BULLISH",
        exit_price=25200.0,
        realized_r=2.0,
        status="T1_HIT",
        provenance="FORWARD_PATH_OBSERVATION",
    )
    assert resolved == 2
    assert tracker.get_track_record("minervini").avg_r_multiple == 2.0
    assert tracker.get_track_record("taleb").avg_r_multiple == -2.0


def test_order_book_ofi_hawkes_and_cvd_volume_clock_vpin_and_bse_guard(monkeypatch) -> None:
    from engine.cvd_engine import SymbolCVDTracker
    from market.order_book import BisectDepthBook, clear_depth_books, get_depth_book

    book = BisectDepthBook(max_depth=5)
    book.batch_update(
        [{"price": 100.0, "quantity": 500}],
        [{"price": 100.5, "quantity": 500}],
        timestamp=1000.0,
    )
    book.batch_update(
        [{"price": 100.2, "quantity": 900}],
        [{"price": 100.6, "quantity": 300}],
        timestamp=1001.0,
    )
    book.batch_update(
        [{"price": 100.3, "quantity": 1200}],
        [{"price": 100.8, "quantity": 250}],
        timestamp=1002.0,
    )
    ofi = book.compute_ofi_metrics()
    assert ofi["sample_count"] == 2
    assert ofi["ofi_normalized"] > 0.0
    assert ofi["hawkes_imbalance"] > 0.0

    tracker = SymbolCVDTracker("NIFTY")
    for i in range(25):
        tracker.record_tick(
            price=25000.0 + i * 2.0,
            volume=1000.0,
            best_bid=24999.0 + i * 2.0,
            best_ask=25000.0 + i * 2.0,
            timestamp=1000.0 + i,
        )
    metrics = tracker.get_metrics()
    assert metrics.vpin is not None and 0.5 <= metrics.vpin <= 1.0

    # BSE SENSEX must never invoke NSE-only resolve_tradable_tbt_symbol
    clear_depth_books()
    monkeypatch.setattr(
        "market.fyers_tbt_manager.resolve_tradable_tbt_symbol",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("BSE called NSE TBT resolver")),
    )
    bse_book = get_depth_book("SENSEX")
    assert bse_book.symbol == "SENSEX"


def test_feature_bus_causal_microstructure_and_supercharge_dsr(tmp_path: Path) -> None:
    from engine.feature_bus import compute_causal_bar_microstructure, compute_shared_features
    from engine.supercharge import evaluate_multi_payoff_supercharge_round

    idx = pd.date_range("2026-12-01 09:15", periods=40, freq="5min")
    c = np.linspace(25000.0, 25150.0, 40)
    df = pd.DataFrame(
        {
            "open": c - 2.0,
            "high": c + 6.0,
            "low": c - 4.0,
            "close": c,
            "volume": np.full(40, 25000.0),
        },
        index=idx,
    )
    arrs = compute_causal_bar_microstructure(df)
    feats = compute_shared_features("NIFTY", df, use_cache=False)
    assert feats["status"] == "AVAILABLE"
    assert feats["ofi_bar"] == round(float(arrs["ofi_bar"][-1]), 4)
    assert feats["vpin_bar"] == round(float(arrs["vpin_bar"][-1]), 4)

    # Supercharge real trade-sequence equity drawdown & DSR calculation
    payoff_matrix = {
        "NAKED_LONG": {
            "structure": "NAKED_LONG",
            "trades": 30,
            "win_rate_pct": 40.0,
            "net_expectancy_r": -0.15,
            "profit_factor": 0.80,
            "net_r_series": [-1.0, 1.5, -1.0, -1.0, 1.2] * 6,
        },
        "DEBIT_VERTICAL": {
            "structure": "DEBIT_VERTICAL",
            "trades": 30,
            "win_rate_pct": 66.7,
            "net_expectancy_r": 0.55,
            "profit_factor": 2.40,
            "net_r_series": [1.5, 1.4, -1.0, 1.6, 1.2, -1.0] * 5,
        },
    }
    best, variants, _ = evaluate_multi_payoff_supercharge_round(
        detector="ORB_BREAKOUT",
        symbol="NIFTY",
        payoff_matrix=payoff_matrix,
        log_path=tmp_path / "evo.jsonl",
    )
    assert best is not None
    assert best.scorecard["metric_source"] == "REAL_TRADE_SEQUENCE"
    assert best.scorecard["deflated_sharpe_prob"] is not None


def test_phase2_policy_fingerprint_and_regime_ssot_parity() -> None:
    from engine.alert_model import AutoAlert
    from engine.equity_adaptive_regime import compute_equity_adx, compute_equity_choppiness_index
    from engine.index_adaptive_regime import compute_adx, compute_choppiness_index
    from engine.market_dynamics_governor import get_volatility_regime, get_volatility_regime_strict
    from engine.pipeline.gate_evaluator import compute_alert_policy_fingerprint

    # 1. Policy fingerprint stays identical when untouched, and invalidates when contract/SL mutates
    alert = AutoAlert(
        alert_id="test-fp-20261204",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="RELIANCE breakout",
        summary="Test",
        ltp=3000.0,
        trigger_level=3000.0,
        target_level=3150.0,
        stop_loss=2925.0,
        environment="TEST",
    )
    fp_before = compute_alert_policy_fingerprint(alert)
    assert fp_before == compute_alert_policy_fingerprint(alert)
    alert.contract_symbol = "NFO:RELIANCE26DEC3000CE"
    alert.stop_loss = 45.0
    assert compute_alert_policy_fingerprint(alert) != fp_before

    # 2. Equity and Index adaptive regime ADX / CHOP share identical SSOT values
    idx = pd.date_range("2026-11-01 09:15", periods=30, freq="15min")
    c = np.linspace(1000.0, 1080.0, 30)
    df = pd.DataFrame({"high": c + 5.0, "low": c - 4.0, "close": c}, index=idx)
    assert compute_equity_adx(df) == compute_adx(df)
    assert compute_equity_choppiness_index(df) == compute_choppiness_index(df)

    # 3. Volatility regime parity with strict evaluator
    assert get_volatility_regime(None) == ("NORMAL_VIX", 14.0)
    assert get_volatility_regime_strict(None) == ("VIX_UNAVAILABLE", None, True)
    assert get_volatility_regime(19.0) == ("ELEVATED_VIX", 19.0)


def test_staged_detector_ablation_harness_and_uncalibrated_honesty() -> None:
    from engine.detector_tournament import run_family_staged_ablation
    from engine.options_replay import run_staged_detector_ablation

    # Construct 320 bars spanning 8 trading days (40 bars/day, 5-min bars) with enough
    # mixed winning and losing raw entries so triple-barrier sample is CALIBRATED.
    n = 320
    idx = pd.date_range("2026-10-01 09:15", periods=n, freq="5min")
    base = np.full(n, 25000.0)
    high = np.full(n, 25012.0)
    low = np.full(n, 24988.0)
    vol = np.full(n, 1000.0)

    raw_entries: list[int] = []
    # Mix: 20 low-volume choppy losing triggers + 35 high-volume impulsive winning triggers
    for k in range(55):
        bar_i = 20 + k * 5
        if bar_i + 4 >= n:
            break
        raw_entries.append(bar_i)
        if k % 3 == 0:
            # Low participation chop -> SL hit in next bar
            vol[bar_i] = 400.0
            base[bar_i] = 25000.0
            base[bar_i + 1] = 24970.0
            low[bar_i + 1] = 24950.0
            high[bar_i + 1] = 25002.0
        else:
            # Strong volume & directional follow-through -> TP hit
            vol[bar_i] = 4500.0
            base[bar_i - 1] = 24990.0
            base[bar_i] = 25008.0
            high[bar_i] = 25015.0
            low[bar_i] = 24998.0
            base[bar_i + 1] = 25060.0
            high[bar_i + 1] = 25075.0
            low[bar_i + 1] = 25005.0

    df = pd.DataFrame(
        {"open": base - 2.0, "high": high, "low": low, "close": base, "volume": vol},
        index=idx,
    )
    res = run_staged_detector_ablation(
        df,
        raw_entries,
        direction="BULLISH",
        horizon_bars=4,
        pt_r=1.5,
        sl_r=1.0,
        min_rvol=1.5,
        max_vpin=0.95,
        min_er=0.05,
    )
    assert "STAGE_0_PRICE_BASELINE" in res["stages"]
    assert "STAGE_1_PARTICIPATION" in res["stages"]
    assert "STAGE_2_MICROSTRUCTURE" in res["stages"]
    assert "STAGE_3_REGIME_AND_CONTEXT" in res["stages"]
    s0 = res["stages"]["STAGE_0_PRICE_BASELINE"]
    s1 = res["stages"]["STAGE_1_PARTICIPATION"]
    assert s1["entry_count"] < s0["entry_count"]
    assert res["keep_feature_verdict"] in ("KEEP", "NEUTRAL", "PRUNE", "INSUFFICIENT_SAMPLE")

    # Small-sample honesty: <30 trades MUST remain UNCALIBRATED / INSUFFICIENT_SAMPLE
    small_res = run_staged_detector_ablation(
        df, raw_entries[:6], direction="BULLISH", horizon_bars=4
    )
    assert small_res["status"] == "UNCALIBRATED"
    assert small_res["keep_feature_verdict"] == "INSUFFICIENT_SAMPLE"

    # Lot-size auto-resolution for F&O symbols avoids single-share ₹20/leg brokerage distortion
    lot_res = run_staged_detector_ablation(
        df,
        raw_entries[:6],
        symbol="NIFTY",
        segment="FUTURES",
        direction="BULLISH",
        horizon_bars=4,
    )
    qty1_res = run_staged_detector_ablation(
        df,
        raw_entries[:6],
        symbol="NIFTY",
        segment="FUTURES",
        quantity=1,
        direction="BULLISH",
        horizon_bars=4,
    )
    assert (
        lot_res["stages"]["STAGE_0_PRICE_BASELINE"]["net_expectancy_r"]
        > qty1_res["stages"]["STAGE_0_PRICE_BASELINE"]["net_expectancy_r"]
    )

    # Family convenience wrapper handles unknown families safely without fabrication
    unk = run_family_staged_ablation(df, "NON_EXISTENT_FAMILY")
    assert unk["status"] == "UNCALIBRATED"
    assert unk["keep_feature_verdict"] == "UNKNOWN_FAMILY"
